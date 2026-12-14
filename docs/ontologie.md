# Die Ontologie: eine Beschreibung der Anlage, die sich selbst prüft

Nach drei Monaten bestand der Aufbau aus zwei Dutzend Skripten, rund sechzig Entitäten in Home Assistant, einer EOS-Config und neunzehn Timern. Was zusammengehört, stand verteilt in Docstrings, Unit-Dateien und im Kopf. Für einen Menschen ist das mühsam. Für einen KI-Agenten, der in jeder Sitzung bei null anfängt, ist es die Hauptfehlerquelle.

Die Ontologie ist eine einzige YAML-Datei, die beschreibt, was es gibt, wie es zusammenhängt und wer was steuern darf. Daneben liegt ein Lint, der diese Beschreibung gegen die Wirklichkeit hält. Die Datei steuert nichts und wird von keinem Steuerskript gelesen.

Die Datei selbst ist durchweg anlagenspezifisch und liegt deshalb nicht in diesem Repo, der Lint ist an ihren Aufbau gebunden. Hier steht, wie beides gebaut ist, damit man es nachbauen kann.

## Was in der Datei steht

Fünf Abschnitte:

| Abschnitt | Inhalt |
|---|---|
| `anlagen` | PV, Hausakku, Netzanschluss, Hauslast, Wallbox, Auto, später auch Wärmepumpe und Haushaltsgeräte: Stammdaten, Energiefluss (`speist`), Messpunkte, Stellgrößen |
| `abgeleitet` | Entitäten, die die eigenen Skripte in Home Assistant anlegen, mit dem Skript als Herkunft |
| `eos_grenzen` | Config-Pfade in EOS, die zur Laufzeit verstellt werden: Ruhewert, erlaubter Bereich, wer schreiben darf |
| `skripte` | jedes Skript mit Rolle, systemd-Unit, Scharf-Schalter und dem, was es nach EOS schreibt |
| `steuerung` | die Vorrangregeln und die Notbremse |

Ein Ausschnitt, gekürzt:

```yaml
anlagen:
  akku:
    typ: Batteriespeicher
    eos_device_id: e3dc_s10e
    stammdaten:
      kapazitaet_wh: 19660
      min_soc_prozent: 10
    eos_abgleich:                       # dieselben Werte, wie sie in EOS stehen müssen
      kapazitaet_wh: devices/batteries/0/capacity_wh
      min_soc_prozent: devices/batteries/0/min_soc_percentage
    speist: [haus, wallbox]
    messpunkte:
      laden:
        entity: sensor.s10e_battery_charge
        einheit: kW
        quelle: integration:e3dc_rscp
        bedeutung: Ladeleistung, ≥ 0. Laden und Entladen sind zwei getrennte Sensoren, kein Vorzeichen.
    stellgroessen:
      betriebsmodus:
        dienst: e3dc_rscp.set_power_mode
        geschrieben_von: battery_executor.py      # genau EIN Skript
        werte: {0: NORMAL, 1: IDLE (halten), 3: CHARGE (zieht auch Netzstrom)}
        rueckfall: NORMAL
        fluechtig: true
        grenzen:
          - kein Entladen, solange die Wallbox > 1 kW zieht

skripte:
  battery_executor.py: {rolle: steller, unit: eos-battery-executor, scharf: BATTERY_EXECUTOR_ARM}
  ha_to_eos.py:        {rolle: zulieferer, unit: eos-measurements, eos_schreibt: [measurement]}

steuerung:
  vorrang:                              # oben schlägt unten
    - {wer: notbremse,           wirkt_auf: [akku, wallbox]}
    - {wer: schutzregeln,        wirkt_auf: [akku, wallbox]}
    - {wer: ladeauftrag,         wirkt_auf: [wallbox]}
    - {wer: energieziel,         wirkt_auf: [akku, auto], hoechstdauer_h: 12}
    - {wer: fahrmuster,          wirkt_auf: [auto]}
    - {wer: eos_plan,            wirkt_auf: [akku, wallbox]}
```

Die Rollen der Skripte sind `zulieferer` (füttert EOS), `steller` (schreibt auf Hardware), `anzeige` (schreibt Zustände nach Home Assistant), `waechter`, `auswertung` und `abgeloest`.

## Die Regel, die sie am Leben hält

> Von Hand steht nur drin, was der Code nicht hergibt. Alles andere wird abgeleitet.

Von Hand gepflegt werden Bedeutung, Einheit, Vorzeichen, Herkunft eines Werts, und wer schreiben darf. Welches Skript eine Entität **liest**, steht dagegen nirgends: Das holt der Lint aus dem Quelltext. Eine von Hand geführte Liste der Leser wäre nach der ersten Änderung falsch, und eine Beschreibung, der man einmal nicht trauen konnte, liest niemand mehr.

Aus demselben Grund gibt es die Datei nicht ohne den Lint. Eine Beschreibung ohne Prüfung ist Dokumentation und veraltet wie jede andere.

## Der Lint: fünf Blickrichtungen

`lint.py` liest nur. Jede Richtung lässt sich einzeln abschalten, falls ihr Gegenüber gerade nicht erreichbar ist.

| Richtung | geprüft wird |
|---|---|
| **aufbau** | die Datei selbst: Verweise zeigen auf vorhandene Anlagen und Skripte, jede Stellgröße hat genau einen Schreiber, der Schreiber hat die Rolle `steller`, jeder Steller hat einen Scharf-Schalter, keine Entität ist doppelt deklariert |
| **code** | Jede Entität, die ein Skript nennt, ist deklariert. Jeder Dienstaufruf gehört zu einer Stellgröße mit genau diesem Skript als Schreiber. Schreibzugriffe auf EOS stimmen mit `eos_schreibt` überein. Konstanten, die dasselbe im Code noch einmal führen (Ruhewerte im Health-Check, erlaubte Bereiche im Override), sind gleich. Jeder Steller prüft die Pausendatei. |
| **systemd** | Zu jedem Skript gibt es die Unit, sie startet dieses Skript, ihr Timer läuft. Abgelöste Skripte haben keinen aktiven Timer mehr. Keine Unit startet ein Skript, das die Ontologie nicht kennt. |
| **ha** | Jede Entität gibt es, sie ist nicht `unavailable`, ihre Einheit stimmt, und sie ist nicht älter als erlaubt. |
| **eos** | Die Stammdaten stimmen mit der EOS-Config überein, die Geräte-IDs gibt es, und die Grenzen stehen im erlaubten Bereich. |

Dazu zwei Abfragen (Ausgabe gekürzt):

```
lint.py --wer sensor.s10e_state_of_charge
sensor.s10e_state_of_charge: anlagen.akku.messpunkte.soc (integration:e3dc_rscp)
  battery_executor.py              steller
  ha_to_eos.py                     zulieferer
  override_executor.py             steller
  pv_calibration.py                auswertung

lint.py --inventar        # Skript → Entitäten und Dienste, wie der Code sie nennt
```

An der Anlage hier prüft der Lint 13 Anlagen, 62 Mess- und Stellpunkte und 24 Skripte.

Technisch ist er schlicht: Entitäten und Dienstaufrufe findet er mit regulären Ausdrücken im Quelltext, Konstanten liest er über den Syntaxbaum (`ast`), den Rest fragt er bei systemd, Home Assistant und EOS ab.

## Wie sie entstanden ist

An einem Tag, zusammen mit einem KI-Agenten (Claude Code). Datei und Lint sind gemeinsam entstanden, die übrigen Schritte danach in dieser Reihenfolge:

1. **Inventar aus dem Code.** Welche Entitäten und Dienste nennt jedes Skript, welche Units starten was. Das liefert das Gerüst der Datei und ist bis heute der Teil des Lints, auf dem alles andere aufbaut.
2. **Von Hand ergänzen, was der Code nicht weiß.** Bedeutung und Vorzeichen jedes Messpunkts, die Herkunft, die Stammdaten, die Vorrangregeln. Dieser Teil ist Wissen aus drei Monaten Betrieb und der eigentliche Wert der Datei.
3. **Den Lint dazu schreiben**, Richtung für Richtung, bis er gegen die laufende Anlage ohne Befund durchlief. Jeder Befund auf dem Weg war entweder ein Fehler in der Beschreibung oder einer in der Anlage.
4. **Einen Wächter davorsetzen.** Er lässt den Lint stündlich laufen und meldet nur Wechsel. Ein Befund wird erst gemeldet, wenn er in zwei Läufen hintereinander steht; ein Neustart von Home Assistant macht sonst jedes Mal Lärm. Sind Home Assistant oder EOS nicht erreichbar, bleiben deren Befunde stehen, wie sie waren.
5. **Dem Chat-Agenten eine Kopie hinlegen.** Der Wächter legt die Datei und den letzten Befund in das Verzeichnis des Agenten, nur zum Lesen.
6. **Weitere Geräte aufnehmen**, auch solche, die nichts mit EOS zu tun haben (Wärmepumpe, Öltank, Raumklima, Haushaltsgeräte), mit dem Kennzeichen `nur_beobachtung`.
7. **Eine Ansicht erzeugen.** Ein kleines Skript baut aus der Datei eine Seite mit Energiefluss, Vorrang und Details.

Drei Kennzeichen sind erst durch Fehlalarme dazugekommen:

- `nur_beobachtung`: ein Messpunkt, den kein Skript benutzt und der trotzdem dazugehört. Ohne das Kennzeichen meldet der Lint ihn als ungenutzt.
- `darf_fehlen`: ein Messpunkt, der im Ruhezustand planmäßig `unavailable` ist, etwa der Fortschritt einer Waschmaschine, die nicht läuft.
- `max_alter_min` nur an Werten, die sich laufend ändern. Home Assistant hebt den Zeitstempel bei gleichbleibendem Wert nicht an; ein Ladestand, der zwei Stunden bei 20 % steht, sähe sonst veraltet aus.

## Wozu das beim Programmieren mit KI gut ist

Ein KI-Agent schreibt schnell und plausibel, kennt die Anlage aber nur aus dem, was er in der Sitzung liest. Die typischen Fehler entstehen nicht im Code, den er schreibt, sondern an dessen Rändern: eine Entität mit falscher Einheit, ein zweites Skript, das dieselbe Stellgröße schreibt, ein neuer Timer, den niemand überwacht. Dagegen hilft die Ontologie auf fünf Arten.

**1. Kontext in einer Datei statt in zwanzig.** Am Anfang einer Sitzung liest der Agent die Ontologie und weiß, welche Geräte es gibt, welche Einheit und welches Vorzeichen jeder Sensor hat, wer wohin schreibt und was Vorrang hat. Ohne sie muss er sich das aus allen Skripten zusammensuchen, und was er nicht findet, nimmt er an. „Laden und Entladen sind zwei getrennte Sensoren, kein Vorzeichen“ steht in keinem Typ und in keiner Signatur.

**2. Der Lint als Abnahme.** Die Regel im Repo lautet: Wer eine Entität neu benutzt, ein Skript anlegt oder ablöst oder einen Grenzwert ändert, trägt es in der Ontologie nach, und der Lint muss danach sauber sein. Benutzt ein neues Skript eine Entität, die nicht deklariert ist, ist das ein Fehler. Der Agent muss sie eintragen und dabei festlegen, was sie bedeutet und woher sie kommt. Aus „es läuft bei mir“ wird eine Prüfung, die der Agent selbst ausführen kann und deren Ergebnis er nicht schönreden kann.

**3. Verbote, die sich prüfen lassen.** „Jede Stellgröße hat genau einen Schreiber“ ist die wichtigste Regel der Steuerung. Als Satz in einer Anleitung wird sie irgendwann übersehen. Als Lint-Regel schlägt sie an, sobald ein zweites Skript denselben Dienst aufruft. Dasselbe gilt für „jeder Steller prüft die Notbremse“ und „jeder Steller hat einen Scharf-Schalter“.

**4. Folgen einer Änderung vorher sehen.** `--wer <entität>` zeigt, welche Skripte eine Entität anfassen. Bevor ein Sensor umbenannt oder ersetzt wird, ist das eine Zeile statt einer Suche, bei der man hofft, nichts übersehen zu haben.

**5. Abdriften fällt auf, auch wenn niemand etwas geändert hat.** Ein Update von Home Assistant ändert eine Einheit, ein EOS-Update verschiebt Config-Pfade, ein Timer wird beim Aufräumen deaktiviert. Der stündliche Lauf meldet das, bevor der Agent in der nächsten Sitzung auf falschen Annahmen weiterbaut.

Dazu kommt der Nutzen im Betrieb: Der Chat-Agent beantwortet Fragen zum Aufbau („wer schaltet die Wallbox?“, „was gewinnt, Ladeauftrag oder EOS?“) aus der Kopie der Ontologie und nicht aus dem Gedächtnis. Fehlt die Datei, sagt er das, statt zu raten.

## Was sie nicht kann

- **Sie beschreibt, sie erzwingt nichts zur Laufzeit.** Ein Skript, das am Lint vorbei geändert und nie geprüft wird, läuft trotzdem.
- **Der Lint sieht nur, was im Quelltext steht.** Entitätsnamen, die erst zur Laufzeit zusammengesetzt werden oder aus Umgebungsvariablen kommen, findet eine Suche im Text nicht. Die Skripte in diesem Repo sind für die Veröffentlichung genau so umgebaut worden; ein Lint dafür müsste zusätzlich die `.env` lesen.
- **Die Bedeutung prüft niemand.** Ob „≥ 0“ an einem Sensor stimmt, weiß der Lint nicht. Er prüft, dass die Einheit passt, nicht, dass die Beschreibung wahr ist.
- **Sie kostet Pflege.** Jedes neue Skript und jede neue Entität braucht einen Eintrag. Der Lint sorgt dafür, dass man es nicht vergisst, aber nicht dafür, dass der Eintrag gut ist.

## Für den Nachbau

Die Reihenfolge, die sich bewährt hat:

1. Mit dem Inventar anfangen, nicht mit dem Schema. Was der Code nennt, bestimmt, was die Datei braucht.
2. Nur Felder aufnehmen, zu denen es eine Prüfung gibt oder die ein Mensch braucht, um den Wert zu verstehen.
3. Lesende Beziehungen ableiten, schreibende von Hand festlegen.
4. Den Lint so lange gegen die laufende Anlage laufen lassen, bis er ohne Befund ist, und erst dann einen Wächter davorsetzen.
5. Dem Agenten in seiner Arbeitsanweisung zwei Sätze geben: die Ontologie zuerst lesen, den Lint nach jeder Änderung laufen lassen.
