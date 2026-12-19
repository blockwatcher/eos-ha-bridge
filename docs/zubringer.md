# Zubringer: was EOS zum Rechnen braucht

Vier Skripte liefern EOS seine Eingangsdaten und bringen den Plan zurück nach Home Assistant. Ein fünftes misst, wie gut die PV-Prognose ist.

| Skript | liefert | Takt |
|---|---|---|
| `tibber_to_eos.py` | Strompreise, verlängert bis +30 Stunden | stündlich |
| `openmeteo_pv_to_eos.py` | PV-Prognose für 72 Stunden | stündlich |
| `ha_to_eos.py` | Ladestände und Zählerstände | alle 5 min |
| `eos_plan_to_ha.py` | den Plan als Sensoren für ein Dashboard | alle 5 min |
| `pv_calibration.py` | Modellfehler der PV-Prognose | von Hand, etwa je Quartal |

## Preise und PV-Prognose kommen als Datei

Beide Skripte schreiben eine JSON-Datei und stellen EOS auf den Import-Provider (`ElecPriceImport`, `PVForecastImport`). Der Weg über den Import-Endpunkt scheitert in EOS 0.3.0-dev an einem Fehler beim Serialisieren.

EOS liest die Datei aus seinem eigenen Dateisystem. Läuft EOS im Container, braucht jede Datei deshalb zwei Pfade: `PRICE_EOS_FILE` bzw. `PV_EOS_FILE` ist der Ort, an den das Skript schreibt, `…_EOS_CONTAINER_FILE` derselbe Ort aus Sicht von EOS. Läuft EOS auf einem anderen Rechner, kann das eine Netzwerkfreigabe sein, die im Container eingehängt ist. Geschrieben wird atomar, EOS liest nie eine halbe Datei.

**Der Reload-Aufruf lügt.** `POST /v1/prediction/update/<Provider>` nennt einen Provider, EOS aktualisiert aber alle und meldet einen Fehler, sobald ein einziger scheitert. Beide Skripte werten deshalb nicht den Statuscode aus, sondern prüfen, ob die eigene Reihe in EOS so weit reicht wie geschrieben. Sonst steht der Preisdienst auf „failed“, weil die PV-Prognose eines anderen Anbieters gerade nicht antwortet.

**Der Reload wartet auf die laufende Optimierung.** Ein Lauf des genetischen Optimierers (bis EOS 0.3) dauert auf einem Raspberry Pi 5 rund 35 Sekunden; mit 0.4.1 sind es knapp 4 Sekunden. Mit 30 Sekunden Timeout brach das PV-Skript in etwa 8 % der Läufe ab, mit 120 Sekunden ist Ruhe.

## Strompreise

`tibber_to_eos.py` ruft in Home Assistant den Dienst `tibber.get_prices` auf, mit ausdrücklichem Zeitraum von heute 0 Uhr bis übermorgen. Ohne Zeitraum liefert der Dienst nur den laufenden Tag, der Horizont schrumpft dann bis Mitternacht auf null.

Tibber veröffentlicht den Folgetag gegen 13 Uhr. Bis dahin endet die Reihe um Mitternacht; um 10 Uhr sah EOS also nur 14 Stunden voraus und plante die Nacht blind. Die Lücke füllt eine Prognose des Börsenpreises von EpexPredictor (`epexpredictor.batzill.com`), umgerechnet in den Endpreis:

> Endpreis = Aufschlag + 1,19 × Börsenpreis

Der Aufschlag (Netzentgelt, Abgaben, Marge) wird bei jedem Lauf als Median aus den Stunden bestimmt, die Tibber und die Prognose beide kennen. Ändert sich ein Netzentgelt, zieht die Prognose von selbst nach. An der Anlage hier liegt der Restfehler dieser Abbildung bei 3e-5 €/kWh. Liegt der Aufschlag außerhalb von 5 bis 40 ct/kWh, wird keine Prognose angehängt.

Fehlt die Prognose, bleibt es bei den Tibber-Stunden. Das ist der alte Zustand, kein Fehler.

## PV-Prognose

`openmeteo_pv_to_eos.py` rechnet die Prognose lokal, statt sie von `api.akkudoktor.net` zu holen. Anlass: Fällt diese API aus, reißt der scheiternde Provider in EOS 0.3 den ganzen Optimierungslauf mit, und EOS erzeugt keine Pläne mehr (EOS-Issue #1221). Die Akkudoktor-API bezieht ihre Einstrahlung ebenfalls von open-meteo und legt die PV-Modellierung darüber. Das Skript macht dasselbe ohne den Zwischenschritt.

Standort und Modulflächen werden zur Laufzeit aus der EOS-Config gelesen (`general.latitude/longitude`, `pvforecast.planes`), nicht dupliziert. Gerechnet wird je Fläche:

Sonnenstand nach NOAA → Hay-Davies-Transposition auf die Modulebene → ASHRAE-Korrektur für flachen Einfallswinkel → Modultemperatur nach Faiman → Temperaturkoeffizient → Verluste → Kappung am Wechselrichter

Die Korrektur für den Einfallswinkel ist bei flachen Dächern wichtig: Bei 10° Neigung trifft die Morgensonne die Ostfläche unter etwa 65°, ohne Korrektur liegt das Modell vormittags sichtbar zu hoch.

Betriebsarten (`--mode`):

- `auto` (Standard) schreibt die Datei bei jedem Lauf und schaltet EOS nur dann auf den Import, wenn die Akkudoktor-API gerade nicht antwortet. Erholt sie sich, schaltet es zurück.
- `import` legt EOS fest auf die eigene Prognose.
- `akkudoktor` stellt den Standard-Provider wieder her.
- `--dry-run` rechnet nur und zeigt die Kurve.

### Kalibrierung

```sh
./pv_calibration.py --days 60 --verbose
```

Eine Prognose trägt zwei Fehler: den der Wettervorhersage und den des Modells. Nur der zweite darf mit einem festen Faktor korrigiert werden. Das Skript füttert das Modell deshalb mit der **rückblickenden** Einstrahlung von open-meteo und vergleicht mit der gemessenen Erzeugung aus der Langzeitstatistik von Home Assistant. Der Wetterfehler fällt so heraus. Stunden mit vollem Akku ohne Einspeisung werden ausgelassen, weil dort abgeregelt worden sein kann.

Messung an der Anlage hier über 61 Tage und 854 Tagstunden: Modell 3.987 kWh, gemessen 3.928 kWh, Faktor 0,985. Der mittlere Fehler je Stunde (0,77 kW) wird durch den Faktor praktisch nicht kleiner. Das ist Streuung, keine Schieflage, und gegen Streuung hilft kein Faktor. `PV_CALIBRATION` steht deshalb auf 1,0.

Das Skript liest die Statistik direkt aus der Datenbank und setzt voraus, dass der Recorder von Home Assistant in PostgreSQL schreibt und `psycopg2` installiert ist. Mit `--report-dir` legt es das Ergebnis als Markdown-Datei ab, etwa in den Eingang eines Agenten.

## Ladestände und Zählerstände

`ha_to_eos.py` schreibt in einem PUT auf `/v1/measurement/data`:

- die Ladestände von Hausakku und Auto als Faktor 0 bis 1 unter `<device_id>-soc-factor`,
- vier fortlaufende Zählerstände in kWh: Netzbezug, Einspeisung, PV-Erzeugung, Hausverbrauch.

Was es dabei zu wissen gibt:

- **Geschrieben wird auf den Stundenanfang.** EOS rundet die Startzeit auf die Stunde ab und sucht per genauem Treffer. Wiederholte Läufe in derselben Stunde überschreiben, pro Stunde zählt der letzte Stand.
- **Zähler müssen fortlaufend sein.** Sensoren, die um Mitternacht auf null springen, taugen nicht. Für PV und Hausverbrauch hat der E3DC keinen Lebensdauer-Zähler; dort helfen Riemann-Integral-Helfer in Home Assistant über die kW-Sensoren.
- **`last_updated` taugt nicht als Alterskontrolle.** Home Assistant hebt den Zeitstempel nicht an, wenn Zustand und Attribute gleich bleiben. Bei einem geparkten Auto steht er stundenlang still, obwohl der Wert alle zehn Minuten frisch geschrieben wird. Wer den Ladestand über einen eigenen Abfrage-Dienst holt, gibt dessen Unit in `EV_SOC_POLLER_UNIT` an; dann wird geprüft, wann der Dienst zuletzt erfolgreich lief.
- **Fehlt ein Wert, fehlt nur sein Schlüssel.** Der Rest wird geschrieben.
- **EOS ab 0.4 braucht den Ladestand zusätzlich mit frischem Stempel.** Es nimmt einen Ladestand nur, wenn er höchstens `optimization/measurement_max_age_seconds` alt ist. Der Stundenanfang ist das fast nie. Ohne frischen Wert plant EOS Akku und Auto mit 0 %, ohne Fehler, nur mit den Warnungen `battery_soc_missing` und `vehicle_soc_missing` in der Lösung. Das Skript schreibt die Ladestände deshalb ein zweites Mal mit dem Stempel von jetzt. Die Grenze in EOS muss über dem Takt des Skripts liegen: Mit 300 s bei einem 5-Minuten-Takt fehlte der Ladestand immer wieder, mit 900 s nicht mehr (`PUT /v1/config/optimization/measurement_max_age_seconds`, danach `PUT /v1/config/file`).

## Plan nach Home Assistant

`eos_plan_to_ha.py` legt per REST diese Entitäten an:

| Entität | Inhalt |
|---|---|
| `sensor.eos_plan` | Stundentabelle der nächsten 24 Stunden im Attribut `stunden`: Preis, PV, Last, Netzbezug, Modus und Ladestand von Akku und Auto |
| `sensor.eos_akku_modus` | was der Speicher gerade tut, mit Begründung des Executors; Attribut `reserve`, solange eine Reserve gilt |
| `sensor.eos_auto_modus` | was die Wallbox gerade tut, mit Begründung |
| `sensor.eos_kosten_24h` | Netzkosten laut Plan |
| `binary_sensor.eos_steuerung` | an, wenn mindestens ein Executor scharf und nichts pausiert ist |
| `binary_sensor.eos_ladeauftrag` | an, wenn ein Ladeauftrag den Plan an der Wallbox überstimmt |

Zustände, die per REST gesetzt werden, verschwinden bei einem Neustart von Home Assistant, bis der nächste Lauf sie neu anlegt.

So sieht ein Dashboard aus, das aus diesen Entitäten gebaut ist:

![Beispiel-Dashboard in Home Assistant](bilder/eos-ha-dashboard.png)

Links oben steht, was Speicher und Wallbox gerade tun und warum, mit der Begründung des jeweiligen Executors. In der Mitte die Stundentabelle aus dem Attribut `stunden` von `sensor.eos_plan`: Preis, PV, Netzbezug, Modus und Ladestand für Akku und Auto. Rechts der geplante Verlauf und der Rückblick über 48 Stunden. Die Definition liegt unter `ha/eos_dashboard.py`. Das Skript gibt die Konfiguration als JSON aus, mit den Entitätsnamen aus der `.env`:

```sh
set -a; . ./.env; set +a
ha/eos_dashboard.py --apex > eos-dashboard.json
```

Einspielen geht ohne weiteres Werkzeug: in Home Assistant ein neues Dashboard anlegen, „Bearbeiten“ → Drei-Punkte-Menü → „Raw-Konfigurationseditor“, den Inhalt der Datei einfügen und speichern. Der Editor erwartet YAML, und JSON ist gültiges YAML.

- `--apex` fügt die beiden Diagramme rechts hinzu. Sie brauchen die HACS-Karte „apexcharts-card“. Ohne die Option bleibt es bei den Verlaufskarten, die Home Assistant mitbringt.
- `PRICE_ENTITY` ist der Sensor mit dem aktuellen Strompreis in EUR/kWh, bei Tibber der Preissensor des eigenen Anschlusses.
- Die Stundentabelle ist eine Markdown-Karte mit einer Schleife über das Attribut `stunden`. Die Farbfelder teilen den Tag in das billigste, mittlere und teuerste Drittel.
- `ha/ws.mjs` ist ein kleiner Helfer, der einen Befehl an die WebSocket-Schnittstelle von Home Assistant schickt (Node ab Version 22). Damit lässt sich das Dashboard auch per Skript einspielen; der Aufruf steht im Kopf von `eos_dashboard.py`.

Das Skript importiert `ev_executor.py` und benutzt dessen Funktionen für den Ladeauftrag, statt die letzte Protokollzeile zu lesen: Beide Timer laufen zur selben Sekunde, die Zeile wäre mal alt, mal neu. Ob die Executoren scharf sind, liest es aus der Umgebung; alle Units müssen deshalb dieselbe `.env` laden.

In der Tabelle zählt eine Stunde nur dann als „Laden“, wenn der Ladestand des Autos darin steigt. EOS lässt den Lademodus auch bei vollem Auto stehen.
