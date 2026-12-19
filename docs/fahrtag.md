# Fahrtag und Mindestladestand des Autos

EOS kennt für das Auto weder Abfahrtszeit noch Fahrtage, nur ein festes Band für den Ladestand. Ohne Zutun hält es an jedem Tag denselben Mindeststand vor. Zwei Skripte bringen das Fahrmuster von außen hinein:

| Skript | Aufgabe | Takt |
|---|---|---|
| `fahrtag_to_ha.py` | beantwortet „fährt das Auto heute, fährt es morgen?“ als Sensoren in Home Assistant | stündlich |
| `min_soc_to_eos.py` | setzt daraus und aus der Preislage `min_soc_percentage` des Autos in EOS | 30 min |

Dazu kommt die Nachhol-Regel in `ev_executor.py` ([geraete-goe.md](geraete-goe.md)), die dieselben Sensoren liest.

## Fahrtag

Ein Fahrtag ist ein Werktag, an dem keine Schulferien sind. Die Werktage kommen aus der Workday-Integration von Home Assistant, die Wochenenden und gesetzliche Feiertage kennt. Schulferien kennt sie nicht; die holt das Skript von openholidaysapi.org für das Bundesland in `SCHOOL_SUBDIVISION`. Bleibt die Variable leer, ist jeder Werktag ein Fahrtag.

In Home Assistant braucht es zwei Workday-Sensoren: einen für heute und einen zweiten mit Versatz +1 Tag für morgen. Der Blick auf morgen ist der Kern: EOS plant 24 Stunden voraus, die Entscheidung über das Laden in der Nacht fällt am Abend für den nächsten Morgen.

Was es dabei zu wissen gibt:

- **Die Sensoren verschwinden bei einem Neustart von Home Assistant**, weil sie per REST gesetzt werden. Deshalb läuft das Skript stündlich und nicht täglich.
- **Die Ferienliste wird eine Woche zwischengespeichert.** Ist die Quelle nicht erreichbar, gilt der alte Stand weiter.
- **Fehlt der Workday-Sensor, wird kein Fahrtag geschrieben.** Ein geratener Wert wäre schlechter als keiner.

Wer ein anderes Fahrmuster hat (Schichtdienst, Kalender), ersetzt dieses Skript durch eine eigene Automation, die dieselben zwei `binary_sensor` setzt.

## Mindestladestand

`min_soc_to_eos.py` entscheidet in dieser Reihenfolge:

1. **Teure Tage voraus:** ein teurer Tag in den nächsten vier Tagen ergibt 80 %, zwei ergeben 90 %, drei oder mehr 100 %.
2. **Jetzt billig:** Liegen die billigsten Stunden bis morgen unter `EV_BILLIG_EUR`, wird auf 80 % geladen.
3. **Billigerer Tag voraus:** Dann nur so viel, wie das Auto bis dahin braucht (`EV_WAIT_RESERVE_PCT` plus `EV_DRIVEDAY_USE_PCT` je Werktag).
4. **Sonst** der Grundwert (`MIN_SOC_FAHRTAG` bzw. `MIN_SOC_RUHETAG`).

Am Wochenende gilt zusätzlich die Untergrenze `MIN_SOC_WOCHENENDE`, egal was die Preisregeln sagen.

**Was „teuer“ heißt.** Verglichen wird das billigste 7-Stunden-Fenster eines Tages (18 Uhr am Vorabend bis 18 Uhr) mit dem billigsten Fenster der nächsten 24 Stunden. Liegt es mindestens `EV_TEUER_CT` darüber, ist der Tag teuer. Fenster gegen Fenster und nicht Tagesmittel gegen Tagesmittel, weil das Auto auch an einem teuren Tag in dessen billigsten Stunden lädt. Sieben Stunden sind etwa ein voller Ladevorgang mit 7,2 kW.

Ein Tag gilt auch dann als teuer, wenn sein Fenster über dem üblichen Preis liegt: dem Median der Ladefenster der letzten 30 Tage aus den eingetretenen Börsenpreisen (energy-charts.info). So wandert der Maßstab mit Jahreszeit und Preisniveau mit. Ist ein Tag nur gegen das Übliche teuer und nicht gegen die nächsten 24 Stunden, wird bei 80 % gedeckelt: Vollladen sichert dann nur gegen weiter steigende Preise ab, es spart nichts.

**Welcher Tag zählt.** Nicht heute, sondern der nächste Morgen, an dem das Auto losfährt. Vor `EV_DEPARTURE_HOUR` ist das der laufende Tag, danach der folgende.

Weitere Eigenschaften:

- **Geschrieben wird nur bei Änderung.** Jeder Schreibvorgang lässt EOS seine Config speichern.
- **Liegt das Ziel über 80 %, wird `max_soc_percentage` mit angehoben**, in der Reihenfolge, bei der das Minimum nie über dem Maximum liegt.
- **Eine laufende Absicht hat Vorrang.** Hält `override_executor.py` gerade den Ladestand des Autos, ändert das Skript nichts.
- **Die Ladegrenze im Auto kann das Ziel deckeln.** Ist `EV_CHARGE_LIMIT_ENTITY` gesetzt und liegt das Ziel darüber, legt das Skript einmal je Phase einen Hinweis nach `NOTIFY_DIR`: die Grenze in der App des Autos hochsetzen, später wieder zurück.
- **Fehlt der Fahrtag-Sensor, bleibt alles, wie es ist.** Nach einem Neustart von Home Assistant ist das der Normalfall und kein Fehler.

`--dry-run` zeigt, was gesetzt würde, mit der Bewertung jedes Tages.

## Abfahrtszeit und Ladebeginn (EOS ab 0.4, Trockenlauf)

EOS 0.4 kennt zwei Felder, die das Fahrmuster genauer abbilden als der Mindestladestand allein:

- `min_soc_deadline_datetime`: bis wann der Mindestladestand erreicht sein muss. Das Skript setzt die nächste Abfahrt (`EV_DEPARTURE_HOUR`), wenn der maßgebliche Morgen ein Fahrtag oder Wochenende ist.
- `charge_start_datetime`: ab wann überhaupt geladen werden kann. Ist das Auto nicht angesteckt (`EV_PLUGGED_ENTITY`), setzt das Skript die Stunde `EV_ANSTECK_H` (Standard 18), damit EOS keine Ladestunden plant, in denen das Auto weg ist.

Ohne `EV_FRISTEN_ARM=1` wird nur protokolliert, was gesetzt würde (`ev-fristen-trockenlauf.jsonl`). Scharf ist das bisher nur an einer Testinstanz geprüft. Zu beachten: Nach einer verpassten Frist lädt EOS nicht weiter und meldet `vehicle_target_unreachable`.
