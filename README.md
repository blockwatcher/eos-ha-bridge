# eos-ha-bridge

Kleine Python-Skripte, die den Plan von [EOS](https://github.com/Akkudoktor-EOS/EOS) (Akkudoktor) über Home Assistant in echte Steuerbefehle übersetzen: für einen **E3DC-Speicher** und eine **go-e-Wallbox**. Dazu eine Schnittstelle, über die ein **KI-Agent** (oder ein Mensch) Ziele wie „Auto bis 6 Uhr auf 80 %“ setzen kann, ohne an EOS vorbei zu steuern.

Der Code läuft seit dem 1. November 2026 scharf an einer Anlage. Er ist auf diese Anlage zugeschnitten und wird hier Stück für Stück veröffentlicht. Lizenz: MIT.

![Beispiel-Dashboard in Home Assistant: aktueller Zustand, Stundenplan der nächsten 24 Stunden, Preis und Ladestände](docs/bilder/eos-ha-dashboard.png)

*Beispiel-Dashboard in Home Assistant, gespeist aus den Sensoren von `eos_plan_to_ha.py`.*

## Grundsätze

Wie der Aufbau beschrieben und laufend gegen die Wirklichkeit geprüft wird, und was das beim Programmieren mit KI bringt, steht in [docs/ontologie.md](docs/ontologie.md).

1. **Der sichere Rückfall ist „neutral“, nicht „letzter Zustand“.** Ist der Plan nicht abrufbar oder älter als 30 Minuten, geht der Speicher in den Normalbetrieb und die Wallbox entscheidet wieder selbst. Ein stehengebliebenes „nicht laden“ wäre der gefährlichere Fehler. Details: [docs/rueckfall.md](docs/rueckfall.md).
2. **Nur flüchtige Befehle.** Am E3DC wird nur der Betriebsmodus gesetzt, den die Integration alle zehn Sekunden wiederholen muss. Fällt etwas aus, fällt das Gerät von selbst zurück. Einstellungen, die im Gerät stehen bleiben, werden nicht angefasst.
3. **Nur bei Abweichung schreiben.** Vor jedem Befehl wird der Ist-Zustand gelesen. Ist das Gerät in Home Assistant nicht erreichbar, wird nichts geschrieben.
4. **Die Übersetzung der EOS-Modi ist am Gerät gemessen, nicht angenommen.** Siehe [docs/geraete-e3dc.md](docs/geraete-e3dc.md) und [docs/geraete-goe.md](docs/geraete-goe.md).
5. **Wünsche gehen als Randbedingung an EOS, nicht an EOS vorbei.** Jede Randbedingung hat eine Verfallszeit, weil EOS seine Config auf Platte speichert. Siehe [docs/agent.md](docs/agent.md).
6. **Erst trocken laufen lassen.** Ohne `…_ARM=1` protokollieren alle drei Skripte nur, was sie tun würden.

## Stand

Vom Plan zur Hardware:

| Datei | Zweck | Takt |
|---|---|---|
| `battery_executor.py` | setzt den EOS-Plan am E3DC um (`e3dc_rscp.set_power_mode`) | 1 min |
| `ev_executor.py` | setzt den EOS-Plan an der go-e um (`frc`, `amp`), dazu Nachhol-Regel und Ladeaufträge | 5 min |
| `override_executor.py` | prüft Absichten eines Agenten, setzt sie als EOS-Randbedingung mit Verfallszeit und nimmt sie zurück | 1 min |

Hinein nach EOS und zurück nach Home Assistant ([docs/zubringer.md](docs/zubringer.md)):

| Datei | Zweck | Takt |
|---|---|---|
| `tibber_to_eos.py` | Tibber-Preise aus Home Assistant, verlängert bis +30 h mit einer Preisprognose | stündlich |
| `openmeteo_pv_to_eos.py` | PV-Prognose aus open-meteo, lokal modelliert | stündlich |
| `pv_calibration.py` | misst den Modellfehler der PV-Prognose gegen die Erzeugung | von Hand |
| `ha_to_eos.py` | Ladestände und Zählerstände | 5 min |
| `eos_plan_to_ha.py` | der Plan als Sensoren für ein Dashboard | 5 min |
| `ha/eos_dashboard.py` | erzeugt das Dashboard aus dem Bild oben | von Hand |

Fahrmuster des Autos und Aufsicht ([docs/fahrtag.md](docs/fahrtag.md), [docs/health-check.md](docs/health-check.md)):

| Datei | Zweck | Takt |
|---|---|---|
| `tibber_ev_to_ha.py` | Ladestand des Autos aus der Tibber Data API als Sensoren ([docs/auto-ladestand.md](docs/auto-ladestand.md)) | 10 min |
| `fahrtag_to_ha.py` | Schulferien und „fährt das Auto heute/morgen?“ als Sensoren | stündlich |
| `min_soc_to_eos.py` | Mindestladestand des Autos nach Fahrtag, Wochenende und Preislage | 30 min |
| `eos_health_check.py` | prüft die ganze Kette und meldet nur Zustandswechsel | 15 min |
| `eos_schema.py` | Hilfsmodul: übersetzt Config-Pfade in das Schema der laufenden EOS-Version | – |

Nicht Teil des Repos sind die anlagenspezifischen Auswertungen und das Dashboard.

## Die Anlage, an der es läuft

- PV 12,75 kWp Ost/West, E3DC S10E mit 19,7 kWh
- go-e Wallbox, VW ID.3
- Tibber (dynamischer Stromtarif)
- Home Assistant mit den HACS-Integrationen `e3dc_rscp` ([torbennehmer/hacs-e3dc](https://github.com/torbennehmer/hacs-e3dc)) und „go-e APIv2 Connect“ ([marq24/ha-goecharger-api2](https://github.com/marq24/ha-goecharger-api2))
- EOS als Docker-Container, seit 18.12.2026 in Version 0.4.1 (siehe [EOS-Versionen](#eos-versionen))

## Aufbau

```
 tibber_to_eos ───────┐
 openmeteo_pv_to_eos ─┼──────────►  EOS  ──►  Plan (/v1/energy-management/plan)
 ha_to_eos ───────────┘              ▲                 │
                                     │                 ├──► eos_plan_to_ha ────► HA (Dashboard)
                  Randbedingung mit  │                 ├──► battery_executor ──► HA ──► E3DC
                  Verfallszeit       │                 └──► ev_executor ──────► HA ──► go-e
                                     │                             ▲
 Agent ──► Absicht (JSON) ──► override_executor ── geprüfter Ladeauftrag
```

EOS rechnet nur. Jedes Skript macht genau eine Sache, läuft als systemd-Timer und beendet sich wieder. Es gibt keinen Dienst, der dauerhaft läuft, und keinen gemeinsamen Zustand außer zwei kleinen JSON-Dateien.

## Einrichten

Wer neu im Thema ist: [docs/voraussetzungen.md](docs/voraussetzungen.md) erklärt ohne Vorwissen, welcher Rechner und welche Programme nötig sind und in welcher Reihenfolge man vorgeht.

Voraussetzung ist Python ab 3.10. Die Skripte kommen mit der Standardbibliothek aus; nur `pv_calibration.py` braucht `psycopg2`.

```sh
git clone https://github.com/blockwatcher/eos-ha-bridge.git /opt/eos-ha-bridge
cd /opt/eos-ha-bridge
cp .env.example .env && chmod 600 .env     # Werte eintragen
python3 -m unittest discover tests          # 47 Tests, brauchen weder EOS noch HA
```

Trockenlauf von Hand, mit allen Zwischenwerten:

```sh
set -a; . ./.env; set +a
./battery_executor.py --verbose
./ev_executor.py --verbose
```

Dann die Units aus `systemd/` nach `/etc/systemd/system/` kopieren, Benutzer und Pfade anpassen und die Timer aktivieren:

```sh
systemctl daemon-reload
systemctl enable --now eos-prices.timer eos-pvforecast.timer eos-measurements.timer \
    eos-plan-to-ha.timer eos-ev-soc.timer eos-driveday.timer eos-minsoc.timer eos-health-check.timer \
    eos-battery-executor.timer eos-ev-executor.timer eos-override.timer
```

Jeder Lauf hängt eine Zeile an `battery-executor.jsonl`, `ev-executor.jsonl` bzw. `override.jsonl` an: Ist-Zustand, Anweisung aus dem Plan, Soll und Begründung. Diese Protokolle ein paar Wochen ansehen und erst dann in `.env` scharfschalten.

**Notbremse:** Die Datei `eos-steuerung-pause` neben den Skripten anlegen (`EOS_PAUSE_FILE`). Beim nächsten Lauf gehen Speicher und Wallbox auf neutral und bleiben dort, bis die Datei wieder weg ist.

## Stolperfallen

- **`NON_EXPORT` ist die Entladesperre**, keine Einspeisebegrenzung: PV darf laden, entladen wird nicht.
- **E3DC-Modus 3 ist Zwangsladen.** Er nimmt zuerst PV und zieht den Rest bis zur Vorgabe aus dem Netz.
- **EOS weiß nicht, wann das Auto weg ist.** Ohne Zusatzregel plant es Ladestunden, in denen das Auto nicht angesteckt ist.
- **EOS lässt „laden“ stehen, wenn das Auto schon am Ziel ist.** In der Simulation ist das folgenlos, an der Wallbox würde bis zur Ladegrenze im Auto weitergeladen.
- **Gedrosselt aus dem Netz laden lohnt nicht.** Der Lader im ID.3 kommt bei 6 A auf etwa 83 %, bei voller Leistung auf etwa 91 %.
- **Akku und Auto laden und entladen gegeneinander.** Ohne Schutzregel leert die Wallbox den Hausakku.
- **`Requires=` in einer `.timer`-Unit** auf den EOS-Dienst: Beim Neustart von EOS stirbt der Timer und kommt nicht wieder, steht aber weiter auf „enabled“. `Wants=` und `After=` nehmen, prüfen mit `systemctl list-timers --all`.
- **Ausfälle sind fast nie laut.** Ein Timer, der nicht mehr läuft, ist nicht „failed“. Der Health-Check misst deshalb am letzten erfolgreichen Lauf.
- **Der Mindestladestand in EOS hält den Speicher nicht.** `min_soc_percentage` bindet nur den Plan. Im Normalbetrieb entlädt der E3DC bis zu seiner eigenen Grenze. Wer eine Reserve halten will, braucht die Entladesperre im Executor (`BATTERY_RESERVE_SOC`), siehe [docs/geraete-e3dc.md](docs/geraete-e3dc.md).
- **EOS ab 0.4 plant mit 0 %, wenn der Ladestand zu alt ist**, ohne Fehler, nur mit einer Warnung in der Lösung. Siehe [docs/zubringer.md](docs/zubringer.md).
- **EOS speichert seine Config automatisch.** Ein gesetzter Mindestladestand überlebt jeden Neustart. Ohne Verfallszeit und gesicherten Rückweg bleibt er für immer stehen.

## EOS-Versionen

Die Skripte laufen seit dem 18.12.2026 gegen EOS 0.4.1 und weiterhin gegen den 0.3.0-dev-Stand davor. `eos_schema.py` erkennt das Schema der laufenden Instanz und übersetzt an der HTTP-Grenze. Derselbe Code läuft also vor und nach einem Update, und nach einem Rollback.

Was sich mit 0.4 für diese Skripte ändert:

- **Geräte per ID statt per Index.** `devices/batteries/0/…` gibt 404, es heißt `devices/batteries/<device_id>/…`. `EOS_EV_CONFIG_PATH` und `EOS_BATTERY_CONFIG_PATH` dürfen in beiden Schreibweisen stehen.
- **Einige Felder liegen unter `profile_adjustment/`**: maximale Ladeleistung, Kapazität und die Wirkungsgrade. Der alte Name ist als Einzelpfad noch lesbar, aber nicht mehr setzbar (400).
- **Ladestände brauchen einen frischen Zeitstempel.** EOS nimmt einen Ladestand nur bis zum Alter `optimization/measurement_max_age_seconds`. `ha_to_eos.py` schreibt ihn deshalb zusätzlich mit dem Stempel von jetzt; die Grenze muss über dem Takt des Skripts liegen (hier 900 s bei 5 min).
- **Ein Planer statt mehrerer.** OHMRAKEL42 ersetzt den genetischen Optimierer und rechnet auf einem Raspberry Pi 5 in knapp 4 Sekunden statt in 35 bis 40. Die Lösung umfasst 24 Stunden.
- **Neue Betriebsmodi im Plan**: Netzladen des Speichers kommt als `FORCED_CHARGE`. Die Zuordnung in [docs/geraete-e3dc.md](docs/geraete-e3dc.md) deckt beide Versionen ab.
- **Neue Möglichkeiten**: eine Reserve für den Speicher (`reserve_soc_percentage`), Abfahrtszeit und Ladebeginn für das Auto (`min_soc_deadline_datetime`, `charge_start_datetime`). Die Reserve ist umgesetzt, die Fristen laufen im Trockenlauf mit.

## Mitmachen

Rückmeldungen und Messungen an anderen Geräten sind willkommen, am liebsten als Issue. Wer die Zuordnung der Modi für ein weiteres Gerät gemessen hat, kann sie nach dem Muster in `docs/` beitragen.
