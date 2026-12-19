# Health-Check

`eos_health_check.py` prüft alle 15 Minuten die ganze Kette und meldet, wenn sich der Zustand ändert. Es schreibt nichts an die Anlage und repariert nichts.

Der Anlass: Die Ausfälle in so einem Aufbau sind fast nie laut. An einem Tag standen drei Dinge still, ohne dass etwas abstürzte. EOS rechnete seit Monaten gegen ein Standardlastprofil, weil die Messwert-Schlüssel nie gesetzt waren, ein Dienst lief seit Monaten nicht mehr, und der Ausfall einer fremden API nahm die PV-Prognose und damit den ganzen Plan mit.

## Was geprüft wird

| Schlüssel | Befund |
|---|---|
| `eos_down` | EOS antwortet nicht. Alle weiteren Prüfungen entfallen. |
| `no_persistence` | `database.provider` ist leer: Messdaten leben nur im Arbeitsspeicher. |
| `vacuum_armed` | `keep_duration_h` ist gesetzt: EOS löscht ältere Historie endgültig. |
| `ev_discharge_freigegeben` | Das Auto darf rechnerisch entladen werden (siehe unten). |
| `emr_keys_missing` | Einer der vier `*_emr_keys` fehlt: EOS rechnet gegen ein Standardlastprofil statt gegen dieses Haus. |
| `no_plan`, `plan_stale` | kein Plan, oder er ist älter als 3 Stunden |
| `soc_fehlt` | EOS (ab 0.4) plant ohne Ladestand und nimmt 0 % an: Warnung `*_soc_missing` in der Lösung. |
| `no_pv_forecast` | keine PV-Prognose in EOS |
| `no_prices`, `prices_short` | keine Preise, oder sie reichen keine 3 Stunden voraus |
| `writer_…` | Ein Zubringer hat zu lange keinen erfolgreichen Lauf. |
| `unit_failed_…` | systemd meldet einen Dienst als fehlgeschlagen, und die Karenz ist abgelaufen. |
| `grenze_…` | Eine feste Grenze in der EOS-Config weicht ab, ohne dass eine Absicht sie hält. |
| `watchdog_down` | Ein zweiter Wächter steht (optional). |

**Auto ohne Rückspeisung.** EOS modelliert das Auto wie einen Hausakku und plant damit, es zu entladen. Das Gegenmittel an der Anlage hier ist ein absichtlich falscher Entlade-Wirkungsgrad von 0,01 in der EOS-Config, damit der Optimierer das Entladen von selbst meidet. Weil der Wert fachlich falsch ist, wird er bewacht: Springt er nach einem Update zurück, plant EOS wieder mit Energie, die nie zurückkommt.

**Feste Grenzen.** Mindest- und Höchstladestand des Hausakkus und die Ladeleistungen darf nur eine Absicht vorübergehend verschieben ([agent.md](agent.md)). Steht dort ein anderer Wert und hält keine Absicht den Pfad, ist er hängengeblieben. Die Sollwerte kommen aus `BATTERY_MIN_SOC_FLOOR`, `BATTERY_MAX_CHARGE_W` und `EV_MAX_CHARGE_W`.

## Wie gemeldet wird

**Nur Wechsel.** Ein Prüfer, der alle 15 Minuten dasselbe Problem meldet, wird nach dem dritten Mal ignoriert. Gemeldet wird ein neuer Befund, eine Entwarnung und alle 12 Stunden eine Erinnerung, solange ein Befund steht.

**Ein Schlüssel je Befund und je Dienst.** Ein Sammelschlüssel für „irgendein Dienst ist ausgefallen“ verschluckt Folgeausfälle: Fällt ein zweiter Dienst, während der erste noch gemeldet ist, ändert sich am Schlüssel nichts, und es gibt keine Meldung.

**Ursache vor Folge.** Ohne PV-Prognose gibt es keinen Plan. Gemeldet wird dann nur die Prognose.

Der Meldeweg ist wählbar:

- `HEALTH_NOTIFY_CMD`: ein eigenes Programm, das den Befund als JSON auf der Standardeingabe bekommt (`problems`, `new`, `resolved`, `since`, `reminder`, `checked_at`).
- `NOTIFY_DIR`: ein Verzeichnis, in das ein Markdown-Bericht gelegt wird. An der Anlage hier ist das der Eingang eines Agenten, der daraus eine kurze Chat-Nachricht macht.
- Ohne beides steht der Befund nur im Journal.

## Was beim Messen schiefgehen kann

Diese Punkte haben jeweils Fehlalarme oder übersehene Ausfälle verursacht:

- **`failed` allein reicht nicht.** Ein Dienst, dessen Timer nicht mehr läuft, ist nicht fehlgeschlagen, er läuft nur nie wieder. Gemessen wird deshalb, wann der Dienst zuletzt erfolgreich war.
- **Ein einzelner Fehllauf ist kein Ausfall.** Jeder Dienst hat eine Karenz von etwa 2,5 Takten. Gemeldet wird erst, wenn der letzte Erfolg länger zurückliegt.
- **Ein gerade laufender Dienst hat keinen Endzeitpunkt.** Treffen sich zwei Timer in derselben Sekunde, sieht der laufende Dienst wie ein stehender aus. Der Check wertet einen aktiven Dienst als gesund.
- **Nach einem Fehllauf kennt systemd den letzten Erfolg nicht mehr.** Dann wird im Journal nach dem letzten „Finished“ gesucht. Das setzt ein persistentes Journal voraus (`Storage=persistent`).
- **Die Anzahl der Werte einer Reihe sagt nichts.** EOS schneidet vergangene Stunden ab. Geprüft wird, wie weit die Reihe in die Zukunft reicht.
- **Die Messreihe in EOS abzufragen ist teuer.** `/v1/measurement/series` kennt kein Zeitfenster und liefert alles. Ob Daten fließen, wird deshalb am schreibenden Dienst gemessen.

## Einrichten

Die überwachten Dienste und ihre Karenzen stehen in `UNITS` und passen zu den Beispiel-Units in `systemd/`. Wer andere Namen verwendet, setzt `HEALTH_UNITS`:

```
HEALTH_UNITS=eos-prices.service:150,eos-measurements.service:30,eos-battery-executor.service:10
```

Die Karenz ist in Minuten; `0` heißt sofort melden.

Der Check selbst kann ebenfalls ausfallen. An der Anlage hier überwacht ihn ein zweiter, allgemeiner Wächter für systemd-Units, und der Health-Check prüft umgekehrt dessen letzten Lauf (`HEALTH_WATCHDOG_UNIT`). Ohne zweiten Wächter bleibt der Health-Check der einzige Punkt, dessen Ausfall niemand bemerkt.

`--dry-run` prüft und zeigt die Befunde, ohne zu melden und ohne den Zustand zu speichern.
