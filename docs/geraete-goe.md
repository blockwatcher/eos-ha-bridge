# go-e Wallbox: Übersetzung der EOS-Modi

Gemessen an einer go-e mit einem VW ID.3, gesteuert über die Entitäten der HACS-Integration „go-e APIv2 Connect“ ([marq24/ha-goecharger-api2](https://github.com/marq24/ha-goecharger-api2)) in Home Assistant. Umgesetzt in `ev_executor.py`.

## Welcher Befehl

| Entität | Bedeutung |
|---|---|
| `select.<goe>_frc` | `0` neutral (die Wallbox entscheidet selbst), `1` Laden aus, `2` Laden erzwungen |
| `number.<goe>_amp` | Ladestrom in A, 6 bis 16 |
| `binary_sensor.<goe>_car_0` | Auto angesteckt |

`<goe>` ist das Präfix der Integration, `goe_` plus Seriennummer (`GOE_PREFIX`).

## Zuordnung

| EOS-Modus | go-e |
|---|---|
| `IDLE` | `frc=1` |
| `GRID_SUPPORT_IMPORT` | `frc=2`, volle Leistung (siehe unten) |
| keine fällige Anweisung, unbekannter Modus | `frc=0` |
| Plan nicht abrufbar oder älter als 30 min, Pausendatei | `frc=0` |
| kein Auto angesteckt | `frc=0` |

In 16 Tagen Trockenlauf hat EOS für das Auto nur `IDLE` und `GRID_SUPPORT_IMPORT` ausgegeben.

## Regeln über die reine Zuordnung hinaus

**Aus dem Netz wird nie gedrosselt geladen.** Der Lader im ID.3 hat einen festen Verlustanteil: bei 6 A kommen etwa 83 % an, bei voller Leistung etwa 91 %. EOS' Faktor verteilt nur Energie über Stunden. Wurde er in Ampere übersetzt, lief jedes dritte Intervall auf 6 A. Ausnahme: Liefert die PV die gedrosselte Leistung gerade selbst, bleibt es beim Faktor, denn bei voller Leistung käme der Rest aus dem Netz. In der EOS-Config stehen die Ladestufen des Autos passend dazu auf `[0, 1]`.

**Ziel erreicht heißt Laden aus.** EOS lässt `GRID_SUPPORT_IMPORT` auch stehen, wenn das Auto schon bei `max_soc_percentage` ist. Der Executor vergleicht deshalb den Ladestand mit dem Ziel und setzt `frc=1`.

**Nachholen vor der Abfahrt.** EOS nimmt an, das Auto sei immer angesteckt, und legt das Laden gern auf den billigen Mittag des nächsten Tages. Ist morgen ein Fahrtag oder Wochenende, rechnet der Executor aus, was bis zur Abfahrt (`EV_DEPARTURE_HOUR`) fehlt, und lädt den Rest in den billigsten Stunden bis dahin. Ob ein Fahrtag ansteht, sagen zwei `binary_sensor` in Home Assistant, die man selbst bereitstellt; ohne sie greift die Regel nur am Wochenende.

**Ladeauftrag.** Ein geprüfter Auftrag aus `override-state.json` überstimmt den Plan: sofort laden oder so, dass ein Ladestand zu einer Uhrzeit erreicht ist. Im zweiten Fall werden die billigsten Stunden bis zur Frist gewählt, mit 10 % und einer Viertelstunde Reserve; fehlen Preise, wird geladen. Siehe [agent.md](agent.md).

## Schreiblast

Geschrieben wird nur bei Abweichung, an der Anlage hier rund 14 Befehle am Tag. Sind die Entitäten der Wallbox in Home Assistant `unavailable`, wird nichts geschrieben; vorher liefen an zwei Tagen je etwa 70 Befehle ins Leere.

Ob `frc` und `amp` über diesen Weg im Flash der Wallbox landen, ist nicht dokumentiert. Wer das für sein Gerät weiß, möge es bitte melden.

## Was vorher abzuschalten ist

Eigene Lademodi der Wallbox, die selbst nach Preis oder Abfahrtszeit laden (Eco, Next Trip), konkurrieren mit EOS und sollten aus sein.
