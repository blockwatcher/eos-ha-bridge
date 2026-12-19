# Voraussetzungen, für Einsteiger erklärt

Diese Seite beschreibt, welche Rechner und Programme der Aufbau braucht und was sie tun. Sie setzt kein Vorwissen über Linux oder Programmieren voraus. Wer das alles schon kennt, findet die Kurzfassung in der [README](../README.md#einrichten).

## Das Bild im Ganzen

Vier Dinge arbeiten zusammen:

| Baustein | Aufgabe | Vergleich |
|---|---|---|
| **Home Assistant** | spricht mit den Geräten im Haus: Speicher, Wallbox, Stromzähler | der Dolmetscher |
| **EOS** | rechnet aus, wann Akku und Auto am günstigsten laden | der Planer |
| **die Skripte aus diesem Repo** | bringen Daten zu EOS und setzen den Plan an den Geräten um | die Boten |
| **die Geräte** | Speicher, Wallbox, Auto | die, die es ausführen |

EOS steuert selbst nichts. Es bekommt Strompreise, Wetterprognose und Ladestände und gibt einen Plan für die nächsten 24 Stunden zurück. Home Assistant kann Geräte schalten, weiß aber nicht, wann. Die Skripte verbinden beides: Alle paar Minuten holen sie den Plan ab und sagen Home Assistant, was jetzt zu tun ist.

## Welcher Rechner

**Ein Raspberry Pi 5 mit 8 GB Arbeitsspeicher reicht für alles.** Das ist ein Rechner in der Größe einer Zigarettenschachtel, der nur wenige Watt braucht. Darauf laufen Home Assistant, EOS und die Skripte nebeneinander.

Wichtig ist, dass der Rechner **rund um die Uhr läuft**. Ein Laptop, der zugeklappt wird, scheidet aus: Sobald er schläft, steuert nichts mehr.

Was dazugehört:

| | Empfehlung | Warum |
|---|---|---|
| Arbeitsspeicher | 8 GB | Home Assistant, EOS und eine Datenbank teilen ihn sich |
| Datenträger | SSD statt SD-Karte | SD-Karten gehen bei Dauerbetrieb kaputt, erst recht mit einer Datenbank |
| Netzwerk | Kabel statt WLAN | die Steuerung soll nicht am Funk hängen |
| Betriebssystem | Raspberry Pi OS (ein Debian-Linux) | die Skripte werden über ein Linux-Werkzeug gestartet (siehe unten) |
| Netzteil, Gehäuse mit Kühlung | das Original-Netzteil | ein schwaches Netzteil sorgt für Abstürze, die schwer zu finden sind |

Die Skripte selbst sind genügsam: Jedes läuft ein paar Sekunden und beendet sich wieder. Die Rechenarbeit macht EOS. Eine Planrechnung dauert mit EOS 0.4.1 auf dem Raspberry Pi 5 knapp 4 Sekunden, bei einem Lauf alle fünf Minuten ist das reichlich. Nur der allererste Lauf nach der Installation braucht etwa eine Minute, weil EOS seinen Rechenkern einmalig übersetzt. Mit dem genetischen Optimierer bis EOS 0.3 waren es rund 35 bis 40 Sekunden je Lauf.

Windows und macOS sind nicht vorgesehen. Die Skripte würden dort laufen, aber das regelmäßige Starten müsste man anders lösen, und beschrieben ist es hier nicht.

### Optional: auf zwei Rechner verteilen

An der Anlage, für die die Skripte entstanden sind, laufen sie auf einem Raspberry Pi 5, während Home Assistant, EOS und die Datenbank auf einem kleinen Heimserver liegen. Das ist gewachsen und nicht nötig; EOS lief vorher monatelang mit auf dem Raspberry Pi. Wer schon einen Server oder ein NAS hat, kann es so machen. Die Skripte brauchen dann nur die Adressen von EOS und Home Assistant in ihrer Einstellungsdatei.

## Welche Programme

### Auf dem Rechner mit den Skripten

Auf einem frischen Raspberry Pi OS oder Debian ist fast alles schon da.

| Programm | Wozu | Schon dabei? |
|---|---|---|
| **Python 3**, Version 3.10 oder neuer | die Sprache, in der die Skripte geschrieben sind | ja |
| **git** | lädt die Skripte von GitHub herunter und später Aktualisierungen | meist ja, sonst `sudo apt install git` |
| **systemd** | startet jedes Skript im richtigen Takt, etwa jede Minute oder jede Stunde | ja, Teil des Betriebssystems |

Mehr braucht es nicht. Die Skripte benutzen nur, was Python von Haus aus mitbringt; es muss nichts nachinstalliert werden. Die eine Ausnahme ist `pv_calibration.py`, ein Messwerkzeug, das man zum Betrieb nicht braucht.

So prüft man, ob alles da ist. Die drei Befehle tippt man in ein Terminal:

```sh
python3 --version     # sollte 3.10 oder höher zeigen
git --version
systemctl --version
```

### Home Assistant

Home Assistant ist ein freies Programm für die Haussteuerung. Damit auf demselben Raspberry Pi auch EOS und die Skripte laufen können, installiert man es als Docker-Container („Home Assistant Container“) auf Raspberry Pi OS. Die fertige Fassung „Home Assistant OS“ ist einfacher einzurichten, aber als geschlossenes System gedacht: Die Skripte aus diesem Repo lassen sich dort nicht ohne Weiteres über systemd betreiben. Wer sie nutzt, nimmt für EOS und die Skripte einen zweiten Rechner.

In Home Assistant müssen die eigenen Geräte eingebunden sein. Dafür gibt es **Integrationen**, das sind Erweiterungen für je einen Hersteller. Manche bringt Home Assistant mit, andere kommen über **HACS**, einen Katalog für Erweiterungen aus der Community.

An der Anlage hier:

| Gerät | Integration | Herkunft |
|---|---|---|
| E3DC-Speicher | `e3dc_rscp` ([torbennehmer/hacs-e3dc](https://github.com/torbennehmer/hacs-e3dc)) | HACS |
| go-e Wallbox | „go-e APIv2 Connect“ ([marq24/ha-goecharger-api2](https://github.com/marq24/ha-goecharger-api2)) | HACS |
| Strompreise | Tibber | in Home Assistant enthalten |
| Werktag und Feiertag | Workday | in Home Assistant enthalten |
| Auto (VW) | „VW Group EU Data Act“ oder Tibber, siehe [auto-ladestand.md](auto-ladestand.md) | HACS bzw. Skript aus diesem Repo |

Außerdem braucht es ein **Zugriffstoken**. Das ist ein langes Passwort, mit dem die Skripte bei Home Assistant anklopfen dürfen. Man erzeugt es in Home Assistant im eigenen Benutzerprofil unter „Sicherheit“ → „Langlebige Zugriffstoken“.

### EOS

EOS wird als **Docker-Container** betrieben. Docker ist ein Programm, das andere Programme fertig verpackt startet, mit allem, was sie brauchen. Man muss EOS also nicht selbst zusammenbauen, sondern lädt ein fertiges Paket und startet es. Die Anleitung dazu steht beim [EOS-Projekt](https://github.com/Akkudoktor-EOS/EOS).

In EOS trägt man die eigene Anlage ein: Standort, PV-Flächen mit Ausrichtung und Leistung, Kapazität des Speichers, das Auto.

## Von Anfang an mitschreiben: eine Datenbank

Das ist kein Muss für den Betrieb, aber der Rat, den man am liebsten früher bekommen hätte: **Alle Messwerte von Anfang an dauerhaft speichern.** Fast jede Verbesserung an diesem Aufbau kam aus dem Blick zurück in die Daten, und was nicht aufgezeichnet wurde, lässt sich nicht nachholen.

Beispiele aus diesem Repo:

- Ob die PV-Prognose systematisch daneben liegt, zeigt erst der Vergleich mit zwei Monaten gemessener Erzeugung ([zubringer.md](zubringer.md)).
- Welche von zwei Quellen für den Ladestand des Autos die bessere ist, ließ sich aus fünf Wochen Historie beantworten ([auto-ladestand.md](auto-ladestand.md)).
- Dass das Auto mittags meist nicht an der Wallbox hängt, stand in den Daten und nicht in der Erinnerung.
- Was die Steuerung an Geld bringt, lässt sich nur sagen, wenn man eine Zeit ohne sie zum Vergleich hat.

Home Assistant zeichnet von sich aus auf, aber mit zwei Grenzen: Die Einzelwerte werden nach 10 Tagen gelöscht, und die mitgelieferte Datenbank (SQLite, eine einzelne Datei) wird bei viel Historie langsam. Dauerhaft bleiben nur Stundenmittel („Langzeitstatistik“).

Was sich bewährt hat:

- **Eine richtige Datenbank für Home Assistant.** PostgreSQL oder MariaDB laufen als Docker-Container auf demselben Rechner. In Home Assistant trägt man sie beim „Recorder“ ein und stellt die Aufbewahrung von 10 Tagen auf ein Jahr oder mehr.
- **Vor dem ersten Tag überlegen, was nicht hineingehört.** Manche Geräte melden jede Sekunde Dutzende Werte. An der Anlage hier kamen drei Viertel aller Zeilen von der Wallbox. Solche Entitäten schließt man im Recorder aus, sonst wächst die Datenbank schneller, als man sichern kann.
- **Die Datenbank sichern**, und zwar auf einen anderen Datenträger. Daten von zwei Jahren sind nicht wiederzubeschaffen.
- **Die Protokolle der Skripte aufheben.** Jedes Steuerskript schreibt bei jedem Lauf eine Zeile mit Ist-Zustand, Plan, Entscheidung und Begründung (`*.jsonl`). Das ist das Gedächtnis der Steuerung und die Grundlage für die Auswertung des Trockenlaufs.
- **Auch aufzeichnen, was EOS vorhergesagt hat**, nicht nur, was eingetreten ist. Eine Prognose lässt sich nur prüfen, wenn man sie am Tag danach noch hat.

Für den Einstieg genügt es, in Home Assistant die Aufbewahrung hochzusetzen. Die eigene Datenbank kann später kommen; die Daten bis dahin fehlen dann allerdings.

## Was man können sollte

Ehrlich gesagt: Das ist kein Projekt zum Anklicken. Andreas vom Akkudoktor nennt die Einrichtung „heute noch Bastelkram“, und das stimmt. Man sollte bereit sein,

- Befehle in ein **Terminal** zu tippen, also in das Textfenster, über das man einen Linux-Rechner bedient,
- eine **Textdatei zu bearbeiten**, in der die eigenen Einstellungen stehen (`.env`),
- **Fehlermeldungen zu lesen** und danach zu suchen.

Programmieren muss man nicht können. Die Skripte werden über die Einstellungsdatei angepasst, nicht durch Ändern des Codes. Wer andere Geräte hat als E3DC und go-e, kommt allerdings ohne Änderungen am Code nicht aus.

Ein KI-Assistent hilft dabei viel. Dieser Aufbau ist zusammen mit einem entstanden (Claude Code). Er kann Befehle erklären, Fehlermeldungen einordnen und Einstellungen vorschlagen. Die Verantwortung für das, was am eigenen Speicher geschaltet wird, nimmt er einem nicht ab.

## Ein paar Begriffe

| Begriff | Bedeutung |
|---|---|
| **Skript** | ein kleines Programm, das eine Aufgabe erledigt und sich wieder beendet |
| **Terminal** | das Textfenster, in das man Befehle tippt |
| **SSH** | der Weg, einen Rechner ohne Bildschirm von einem anderen aus zu bedienen |
| **Repository, Repo** | ein Ordner mit Programmdateien und ihrer Änderungsgeschichte, hier auf GitHub |
| **`.env`-Datei** | eine Textdatei mit den eigenen Einstellungen, eine je Zeile |
| **Token** | ein langes Passwort für ein Programm statt für einen Menschen |
| **Entität** | ein einzelner Wert oder Schalter in Home Assistant, etwa „Ladestand des Speichers“ |
| **Timer** | die Stelle im Betriebssystem, die ein Skript regelmäßig startet |
| **Container** | ein fertig verpacktes Programm, das Docker startet |
| **Trockenlauf** | das Skript rechnet und schreibt auf, was es tun würde, schaltet aber nichts |
| **scharf** | das Skript schaltet wirklich |

## In welcher Reihenfolge

1. **Home Assistant einrichten** und die eigenen Geräte einbinden. Das lohnt sich auch ohne EOS und ist die Grundlage für alles Weitere.
2. **Prüfen, ob sich die Geräte aus Home Assistant schalten lassen**, von Hand: Speicher auf „nicht entladen“, Wallbox auf „nicht laden“. Geht das nicht, hilft auch EOS nicht.
3. **EOS starten** und die eigene Anlage eintragen.
4. **Die Zubringer einrichten**, damit EOS Preise, PV-Prognose und Ladestände bekommt ([zubringer.md](zubringer.md)). Jetzt rechnet EOS Pläne, und man kann sie sich ansehen.
5. **Die Steuerskripte im Trockenlauf laufen lassen**, ein paar Wochen lang, und in den Protokollen nachlesen, was sie getan hätten.
6. **Erst dann scharfschalten**, zuerst ein Gerät.

Die Schritte 1 bis 4 sind ungefährlich, weil nichts geschaltet wird. Wer bis Schritt 4 kommt, hat schon etwas davon: eine Prognose, wann der Strom billig ist und wie viel die PV morgen liefert.

## Was es kostet

Die Programme sind alle frei und kostenlos: Home Assistant, EOS, die Skripte hier. Kosten entstehen für den Raspberry Pi 5 mit SSD, Netzteil und Gehäuse und für seinen Strom. Ein dynamischer Stromtarif ist die Voraussetzung dafür, dass sich das Verschieben von Ladezeiten überhaupt lohnt.
