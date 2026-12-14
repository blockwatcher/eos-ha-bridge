# E3DC: Übersetzung der EOS-Modi

Gemessen an einem S10E über die Home-Assistant-Integration `e3dc_rscp` aus HACS ([torbennehmer/hacs-e3dc](https://github.com/torbennehmer/hacs-e3dc)). Umgesetzt in `battery_executor.py`.

## Welcher Befehl

Geschrieben wird ausschließlich über den Dienst `e3dc_rscp.set_power_mode`:

| Wert | Bedeutung am Gerät |
|---|---|
| `0` NORMAL | der E3DC regelt selbst, wie ohne EOS |
| `1` IDLE | weder laden noch entladen |
| `3` CHARGE | laden mit vorgegebener Leistung (`power_value` in W) |

Der Befehl ist flüchtig. Die Integration wiederholt den Modus alle zehn Sekunden; bleibt die Wiederholung aus, etwa nach einem Neustart von Home Assistant, fällt der Speicher von selbst auf NORMAL zurück.

`set_power_limits` wird nicht benutzt. Das ist eine dauerhafte Einstellung im Gerät und bliebe nach einem Ausfall des Skripts stehen.

## Was die EOS-Modi bedeuten

| EOS-Modus | Bedeutung |
|---|---|
| `SELF_CONSUMPTION` | aus PV laden und entladen |
| `PEAK_SHAVING` | nur entladen, nicht laden |
| `NON_EXPORT` | nur aus PV laden, **nicht entladen** |
| `GRID_SUPPORT_IMPORT` | aus dem Netz laden, Faktor = Anteil der Ladeleistung |
| `FORCED_CHARGE` | aus Netz und PV laden, nicht entladen |
| `IDLE` | weder laden noch entladen |

`NON_EXPORT` ist keine Einspeisebegrenzung, wie der Name vermuten lässt, sondern die Entladesperre: Energie für eine teurere Stunde zurückhalten.

## Zuordnung

| EOS-Modus | E3DC |
|---|---|
| `SELF_CONSUMPTION`, `PEAK_SHAVING` | `0` NORMAL |
| `IDLE` | `1` IDLE |
| `GRID_SUPPORT_IMPORT`, `FORCED_CHARGE` | `3` CHARGE, Leistung = Faktor × maximale Ladeleistung, auf 100 W gerundet, mindestens 500 W |
| `NON_EXPORT` | wechselt zwischen `0` und `1`, siehe unten |
| unbekannt, keine fällige Anweisung | `0` NORMAL |

## Zwei Messungen, die die Zuordnung bestimmen

**Modus 3 zieht Netzstrom.** Er lädt mit der vorgegebenen Leistung und nimmt dafür zuerst PV, den Rest aus dem Netz. Gemessen: 4,5 kW Vorgabe bei 1,6 kW PV ergaben 3,6 kW Netzbezug. Modus 3 ist also Zwangsladen und taugt nicht für „nur aus PV laden“.

**Ein reines „PV laden, nicht entladen“ gibt es nicht.** `NON_EXPORT` wird deshalb aus dem beobachteten Fluss gebildet:

- Steht der Speicher auf NORMAL und entlädt mit mehr als 0,15 kW, geht er auf IDLE.
- Steht er auf IDLE und es fließen mehr als 0,2 kW Überschuss ins Netz, geht er zurück auf NORMAL und lädt.

Nachts bleibt er so auf IDLE, tagsüber lädt er, was übrig ist. Der Takt ist eine Minute; eine Minute falscher Zustand kostet Wattstunden.

## Zwei Schutzregeln, die den Plan überstimmen

1. **Lädt das Auto mit mehr als 1 kW, wird der Hausakku nicht entladen.** Sonst leert die Wallbox den Speicher mit voller Entladeleistung. Gesehen vor Einführung der Regel: 76 % auf 8 % in drei Stunden, abends zum teuersten Preis war der Akku leer.
2. **Netzladen nur, wenn es sich nach Wirkungsgrad lohnt.** Der aktuelle Preis muss unter dem teuersten Preis der nächsten 24 Stunden mal Rundlauf-Wirkungsgrad (Standard 0,85) liegen, abzüglich einer Marge (Standard 2 ct/kWh). Sonst wird nur gehalten. Das ist eine Plausibilitätsprüfung gegen Fehlpläne, keine zweite Optimierung. Über 98 % Ladestand wird nicht mehr aus dem Netz geladen.

## Schreiblast

Geschrieben wird nur, wenn der Ist-Modus vom Soll abweicht oder die Ladeleistung um 100 W oder mehr. In 42 Tagen Betrieb waren das 1.407 Aufrufe, im Median 34 am Tag. Eine offizielle Aussage von E3DC zur Lebensdauer bei häufigen RSCP-Befehlen ist mir nicht bekannt; der flüchtige Modus ist nach allem, was zu finden war, kein Schreibzugriff auf dauerhaften Speicher.

## Was vorher abzuschalten ist

Eine herstellereigene Optimierung, die selbst aus dem Netz lädt, konkurriert mit EOS. An der Anlage hier war das die KI-Ladefunktion im E3DC-Portal; sie ist seit dem Scharfschalten aus.

## Benötigte Entitäten

Mit `E3DC_PREFIX=s10e`:

`sensor.s10e_current_operation_mode`, `sensor.s10e_current_power_value`, `sensor.s10e_state_of_charge`, `sensor.s10e_solar_production`, `sensor.s10e_house_consumption`, `sensor.s10e_battery_charge`, `sensor.s10e_battery_discharge`, `sensor.s10e_export_to_grid`, `sensor.s10e_consumption_from_grid`

Leistungen in kW, wie die Integration sie liefert.
