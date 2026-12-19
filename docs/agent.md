# Steuerung durch einen Agenten

Ein KI-Agent soll Sätze wie „Auto bis morgen 6 Uhr auf 80 %“ oder „Hausakku heute Nacht nicht unter 50 % entladen“ umsetzen können. Er bekommt dafür keinen Zugriff auf die Geräte und keinen auf die EOS-Config. Er schreibt eine **Absicht** als JSON-Datei, und `override_executor.py` entscheidet auf dem Host, was davon passiert.

```
Agent ──► energy-override.json ──► override_executor.py ──► EOS-Config (Randbedingung)
          (Absicht, ungeprüft)     prüft, kappt, merkt       └► override-state.json
                                   Vorwerte, nimmt zurück        (geprüfter Ladeauftrag)
                                                                        │
                                                                 ev_executor.py ──► Wallbox
```

Die Schnittstelle ist eine Datei, kein Protokoll. Sie funktioniert mit jedem Agenten, der eine Datei schreiben kann, und ebenso von Hand.

## Warum so

- **EOS optimiert, der Agent setzt nur das Ziel.** EOS kennt Preise, PV-Prognose und Hauslast und rechnet aus, wann geladen wird. Ein Agent, der die Wallbox direkt schaltet, wäre ein zweiter, schlechterer Optimierer.
- **Der Agent kann sich irren.** Deshalb prüft ein Skript ohne Sprachmodell jede Absicht gegen eine feste Liste erlaubter Pfade und Wertebereiche. Was nicht auf der Liste steht, wird verworfen.
- **Der Agent kann ausfallen.** Deshalb hat jede Absicht eine Verfallszeit, und der Executor stellt danach die Vorwerte wieder her, auch wenn der Agent nie wieder etwas schreibt.

## Format der Absicht

Die Datei liegt unter `OVERRIDE_INTENT`. Alle Zeiten sind ISO 8601 mit Zeitzone.

### Randbedingung: EOS entscheidet, wann

```json
{
  "ziel": "Hausakku heute Nacht nicht unter 50 %",
  "gueltig_bis": "2026-12-15T06:00:00+01:00",
  "eos": {
    "devices/batteries/0/min_soc_percentage": 50
  },
  "ziel_pruefung": {"art": "akku_soc", "min": 50}
}
```

| Feld | Bedeutung |
|---|---|
| `ziel` | freier Text, erscheint in Protokoll und Meldung |
| `gueltig_bis` | Verfallszeit, Pflicht. Wird auf höchstens 12 Stunden ab Beginn gekappt. |
| `eos` | Config-Pfade unter `/v1/config/` mit Zahlenwert. Das Gerät darf per Index (`devices/batteries/0/…`) oder per ID (`devices/batteries/<device_id>/…`) genannt sein. |
| `ziel_pruefung` | optional: ist der Messwert (`ev_soc` oder `akku_soc`) erreicht, endet die Absicht vorzeitig |

Erlaubt sind für Auto und Hausakku je `min_soc_percentage`, `max_soc_percentage` und `max_charge_power_w`. Die Grenzen stehen in `ERLAUBTE_PFADE`. Die Untergrenze für den Mindestladestand des Hausakkus ist die eigentliche Sicherung: anheben ist harmlos, absenken wäre der gefährliche Weg.

Eine Absicht ist für Stunden gedacht, nicht für eine Saison: Nach höchstens 12 Stunden stellt der Executor den alten Wert wieder her. Dauerhafte Vorgaben wie eine Winterreserve gehören fest in die EOS-Config und in den Executor, siehe [geraete-e3dc.md](geraete-e3dc.md).

### Ladeauftrag: überstimmt EOS an der Wallbox

```json
{
  "ziel": "Auto bis 6 Uhr auf 80 %",
  "laden": {"ziel_soc": 80, "bis": "2026-12-15T06:00:00+01:00"}
}
```

| Feld | Bedeutung |
|---|---|
| `laden.ziel_soc` | Ladestand in %, 10 bis 100 |
| `laden.bis` | Frist. Fehlt sie oder ist sie `null`, wird sofort geladen. |

Ein Ladeauftrag ist eine Zusage, kein Wunsch an den Optimierer. Anlass war ein Fall, in dem „Auto auf 35 %“ bei 29 % nur die EOS-Config änderte, EOS weiter „nicht laden“ plante und das Auto stand. Der Executor setzt das Ziel zusätzlich als `min_soc_percentage` in EOS, damit der Plan für den Hausakku dazu passt, und zieht `max_soc_percentage` mit, wenn das Ziel darüber liegt. Ohne `gueltig_bis` endet der Auftrag an der Frist, spätestens nach 24 Stunden.

Eine unlesbare Frist wird nicht als „sofort“ gedeutet. Der Auftrag wird verworfen.

## Was der Executor tut

Bei jedem Lauf, einmal pro Minute:

1. Absicht lesen, Pfade und Werte prüfen, Fristen kappen. Eine kaputte Datei gilt als keine.
2. Beim ersten Anwenden die Vorwerte aus EOS lesen und in `override-state.json` festhalten.
3. Werte nach EOS schreiben, den geprüften Ladeauftrag in `override-state.json` ablegen.
4. Ziel erreicht, Frist abgelaufen oder Absicht gelöscht: Vorwerte zurückschreiben. Die erledigte Absicht wird nach `energy-override.done.json` verschoben.

`ev_executor.py` liest nur `override-state.json`, nie die Absicht selbst, und prüft die Frist noch einmal. Die Absicht darf also in einem Verzeichnis liegen, das der Agent beschreiben kann; die State-Datei gehört dorthin, wo er nicht schreiben kann.

## Rückmeldung an den Agenten

Ist `NOTIFY_DIR` gesetzt, legt der Executor am Ende eines Ladeauftrags eine Markdown-Datei dorthin: Ziel, Ausgang (erreicht oder Frist abgelaufen) und Ladestand. An der Anlage hier ist das der Eingang des Agenten, der daraufhin einen Satz in den Chat schreibt. In dasselbe Verzeichnis schreiben der Health-Check und der Hinweis zur Ladegrenze im Auto.

## Zurücknehmen

- Die Absicht löschen: beim nächsten Lauf stehen die Vorwerte wieder.
- `override_executor.py --revert-now`: sofort zurück.
- Die Pausendatei (`EOS_PAUSE_FILE`) hält Speicher und Wallbox auf neutral, auch gegen einen laufenden Ladeauftrag.

## Was der Agent wissen muss

Ein Agent braucht dafür wenige Sätze Anleitung:

- Wünsche zum Laden von Auto oder Hausakku als Absicht in die Datei schreiben, nie Geräte direkt schalten.
- „Sofort“ und „bis Uhrzeit“ sind Ladeaufträge (`laden`). „Nicht unter“, „mindestens“ ohne Zeitdruck sind Randbedingungen (`eos`).
- Immer eine Verfallszeit setzen, Zeiten mit Zeitzone schreiben.
- Zum Abbrechen die Datei löschen. Im Notfall die Pausendatei anlegen.
- Nach dem Schreiben eine Minute warten und in `override.jsonl` nachlesen, was angenommen, gekappt oder verworfen wurde.
