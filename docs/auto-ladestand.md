# Ladestand des Autos

EOS braucht den Ladestand des Autos. Die Skripte in diesem Repo lesen ihn aus einer Entität in Home Assistant (`EV_SOC_ENTITY`) und fragen nicht danach, woher sie kommt. Wer den Ladestand schon in Home Assistant hat, trägt die Entität ein und ist fertig.

Für Autos aus dem VW-Konzern ist das seit 2026 nicht mehr selbstverständlich: VW hat die App-Schnittstelle für Community-Clients gesperrt, die freien Integrationen über WeConnect liefern nichts mehr. An der Anlage hier (VW ID.3) laufen zwei Wege, die beide funktionieren:

| | Weg A: EU-Data-Act-Portal | Weg B: Tibber Data API |
|---|---|---|
| Voraussetzung | VW-ID, Auto im Portal des VW-Konzerns | Tibber-Kunde, Auto in der Tibber-App verbunden |
| Stromtarif | egal | Tibber |
| Code aus diesem Repo | keiner, nur die Entität eintragen | `tibber_ev_to_ha.py` |
| liefert | Ladestand, Ladeziel, Kilometerstand, Ladeleistung, Batterietemperatur und mehr | Ladestand, Ladeziel, Reichweite, Stecker, Ladestatus |
| Alter der Werte, gemessen | Median 96 min | Median 46 min |
| steuern | nein, nur lesen | nein, nur lesen |

**Wer keinen Tibber-Tarif hat, nimmt Weg A.** Er ist an keinen Stromanbieter gebunden. Er liefert aber spürbar ältere Werte, vor allem während des Ladens; die Messung dazu steht [unten](#beide-wege-im-vergleich-gemessen).

## Weg A: EU-Data-Act-Portal des VW-Konzerns

Der EU Data Act verpflichtet Hersteller, Fahrzeugdaten für den Halter bereitzustellen. Der VW-Konzern tut das über ein Portal, aus dem eine Integration in Home Assistant die Daten abholt. Das gilt für VW, Audi, Škoda, SEAT, Cupra und Bentley.

### Im Portal

1. Auf `eu-data-act.vwgroup-datahub.com` mit der VW-ID anmelden.
2. Das Fahrzeug in der Fahrzeugübersicht öffnen, falls nötig vorher verbinden.
3. Eine benutzerdefinierte Datenanfrage anlegen („Request customized data“) und der Vereinbarung nach Art. 4 EU Data Act zustimmen.
4. Als Umfang **„All data“** wählen, als Häufigkeit **alle 15 Minuten**, als Laufzeit **kein Enddatum**.

Was das Portal dabei vorgibt (Stand November 2026):

- Es gibt nur eine benutzerdefinierte Anfrage gleichzeitig.
- Die Dateien liegen höchstens 7 Tage bereit. Werden sie nicht abgeholt, löscht VW die Anfrage.
- Die Anfrage muss etwa alle 12 Monate erneuert werden.
- Die Einstellungen stehen in den Fahrzeugdetails. Der Menüpunkt „Data Clusters“ ist nur Information.

### In Home Assistant

An der Anlage hier läuft die HACS-Integration „VW Group EU Data Act“ ([TommiG1/HA_VAG-EU-Data-Act](https://github.com/TommiG1/HA_VAG-EU-Data-Act)), als benutzerdefiniertes Repository in HACS hinzugefügt und mit Marke, Land und VW-ID eingerichtet. Es gibt weitere Integrationen für denselben Weg; die hier genannte ist die, mit der die Angaben unten gemessen sind.

Nach dem Einrichten zeigt das Gerät zunächst nur leere Schnappschüsse. Die Sensoren erscheinen mit der ersten Datei, die Daten enthält. Laut Dokumentation der Integration dauert das zwischen 15 Minuten und einigen Tagen und geht nach einer Fahrt oder einem Ladevorgang schneller.

Die Entitäten heißen nach dem Fahrzeug. Bei einem „ID.3 Pure Performance“ zum Beispiel:

```
EV_SOC_ENTITY=sensor.id_3_pure_performance_batterie
EV_CHARGE_LIMIT_ENTITY=sensor.id_3_pure_performance_ladeziel
EV_SOC_POLLER_UNIT=
```

`EV_SOC_POLLER_UNIT` bleibt leer, weil kein eigener Dienst den Wert holt. `tibber_ev_to_ha.py` und seine Unit werden nicht gebraucht.

### Womit man rechnen muss

- **Nur lesen.** Laden starten oder stoppen, Klima und Position gibt es über diesen Weg nicht. Für EOS reicht das: gesteuert wird an der Wallbox.
- **Daten kommen nur, wenn das Auto wach war.** Ein geparktes Auto liefert stundenlang nichts Neues. Der Sensor „letztes Fahrzeug-Update“ zeigt, wie alt der Stand ist.
- **Der Weg hängt an Änderungen bei VW.** Ende Oktober 2026 hat VW die Anmeldung am Portal umgestellt, mehrere Integrationen und evcc waren kurz ausgesperrt, bis ihre Autoren nachgezogen hatten. Mitte November ist das Portal auf eine neue Adresse umgezogen: An der Anlage hier kamen drei Tage lang keine Daten, bei sauberem Status und ohne eine einzige Fehlermeldung, bis ein Update der Integration das behob. Bleiben die Daten aus, zuerst die Versionshinweise der Integration lesen.
- **Die Ladegrenze im Auto als Sicherung setzen.** Hinkt der Ladestand beim Laden hinterher, merkt die Steuerung zu spät, dass das Ziel erreicht ist, und lädt weiter. Die Grenze im Auto beendet das Laden unabhängig davon.
- **VW hat eine offizielle Schnittstelle angekündigt** („Vehicle Data API“, nur lesend, mit Schwerpunkt Laden und Energie). Eine geschlossene Beta ist für Anfang 2027 angekündigt. Bis dahin ist das Portal der einzige Weg, der direkt bei VW ansetzt.

## Weg B: Tibber Data API

`tibber_ev_to_ha.py` holt den Ladestand alle zehn Minuten aus der Tibber Data API (`data-api.tibber.com`) und legt ihn als Sensoren in Home Assistant ab. Der Weg setzt voraus, dass das Auto in der Tibber-App verbunden ist.

### Was geschrieben wird

Mit `EV_ENTITY_PREFIX=ev`:

| Entität | Inhalt |
|---|---|
| `sensor.ev_soc` | Ladestand in % |
| `sensor.ev_target_soc` | Ladegrenze, die im Auto eingestellt ist |
| `sensor.ev_range` | Reichweite in km |
| `sensor.ev_time_to_full` | Zeit bis voll |
| `sensor.ev_charging_status` | Ladestatus |
| `sensor.ev_plug_status` | Stecker |
| `binary_sensor.ev_online` | Auto erreichbar |

`sensor.ev_soc` gehört in `EV_SOC_ENTITY`, `sensor.ev_target_soc` in `EV_CHARGE_LIMIT_ENTITY` ([fahrtag.md](fahrtag.md)), `eos-ev-soc.service` in `EV_SOC_POLLER_UNIT`.

### Einrichten

1. Im Entwicklerportal von Tibber einen OAuth2-Client für die Data API anlegen. Benötigte Scopes: `openid profile email offline_access data-api-user-read data-api-vehicles-read`. Als Redirect-URI `http://localhost:8765/callback` hinterlegen, oder eine eigene in `TIBBER_REDIRECT_URI`.
2. `TIBBER_CLIENT_ID` und `TIBBER_CLIENT_SECRET` in die `.env` eintragen.
3. Einmal anmelden:

   ```sh
   set -a; . ./.env; set +a
   ./tibber_ev_to_ha.py --login
   ```

   Das Skript zeigt eine Adresse für den Browser. Nach der Anmeldung leitet Tibber auf die Redirect-URI weiter; die Seite lädt nicht, aber die Adresszeile enthält den Code. Diese Adresse fügt man im Terminal ein.
4. Prüfen: `./tibber_ev_to_ha.py --dry-run` zeigt die Werte, ohne zu schreiben. `--list` zeigt die Geräte im Konto; bei mehreren gehört die gewünschte ID in `TIBBER_DEVICE_ID`.

Die Anmeldung per `--login` ist für dieses Repo geschrieben und noch nicht an einem echten Konto durchlaufen; der laufende Betrieb mit vorhandener Token-Datei ist erprobt. Rückmeldungen dazu sind willkommen.

### Zugangsdaten

Die Token-Datei (`.tibber-vehicle-tokens.json`) enthält ein Refresh-Token und wird nur für den Besitzer lesbar geschrieben. Das Skript erneuert das Access-Token selbst, sobald es abläuft, und verwendet ein noch gültiges weiter, statt bei jedem Lauf das Refresh-Token zu verbrauchen. Geht die Datei verloren, hilft nur eine neue Anmeldung. Sie gehört in die Datensicherung und nie in ein Repository.

### Stolperfallen

- **Der Ladestand kommt nur über die Data API.** Das Feld `electricVehicles` der älteren GraphQL-API ist für so verbundene Autos leer. Der Weg ist `homes` → `devices` → Gerät → `storage.stateOfCharge`.
- **Ein fehlender Wert darf nicht als `null` nach Home Assistant gehen.** Die API lässt Werte weg, etwa die Zeit bis voll, sobald nicht geladen wird. Home Assistant antwortet auf `null` mit HTTP 400. Der Lauf brach dadurch mitten im Durchgang ab: Ladestand und Reichweite standen noch, Lade- und Steckerstatus froren ein, und der Timer sah gesund aus. Fehlende Werte werden deshalb als `unknown` geschrieben.
- **Tibber liefert keinen Kilometerstand.** Wer ihn braucht, nimmt Weg A dazu.

## Beide Wege im Vergleich, gemessen

An der Anlage hier laufen beide Wege seit dem 8. November 2026 nebeneinander. Ausgewertet sind 35 Tage aus der Historie von Home Assistant auf einem 5-Minuten-Raster, also in dem Takt, in dem `ha_to_eos.py` liest.

| | Tibber Data API | EU-Data-Act-Portal |
|---|---|---|
| Zeit ohne Wert | 0 % | 0,2 % |
| Alter der letzten Meldung des Autos, Median | 46 min | 96 min |
| 90 % der Zeit jünger als | 2,6 h | 5,1 h |
| längste Lücke | 4,6 h | 75 h |
| Änderungen des Ladestands in der Historie | 1.254 | 224 |

Die beiden Werte stimmen in 74 % der Zeit auf weniger als 2 Prozentpunkte überein. **Während geladen wird, sind es nur 23 %**: Der Wert aus dem Portal liegt dann im Mittel 5,5 Punkte unter dem von Tibber, in einzelnen Stunden über 40 Punkte. Er kommt in größeren Sprüngen und später an.

Was das für die Steuerung heißt:

- **Für die Planung reicht der Portal-Weg.** EOS rechnet in Stunden, und ein geparktes Auto ändert seinen Ladestand nicht.
- **Für das Ende eines Ladevorgangs ist er zu träge.** „Ziel erreicht, Laden aus“ und ein Ladeauftrag bis zu einem Ladestand treffen mit einem Wert, der eine Stunde oder mehr hinterherhinkt, das Ziel nicht genau. Mit der Ladegrenze im Auto als Sicherung bleibt das folgenlos, ohne sie wird überladen.
- **Eine mehrtägige Lücke muss auffallen.** Der Sensor „letztes Fahrzeug-Update“ eignet sich für eine Benachrichtigung in Home Assistant, wenn er älter als ein Tag ist.

Die Messung gilt für ein Auto, eine Integration und fünf Wochen. Wer beide Wege hat, nimmt nach diesen Zahlen Tibber für den Ladestand und das Portal für den Kilometerstand.

## Für beide Wege

- **`last_updated` sagt nichts über das Alter.** Bei einem geparkten Auto ändert sich der Wert nicht, und Home Assistant hebt den Zeitstempel dann nicht an. Ein Ladestand, der zwei Stunden bei 60 % steht, ist nicht veraltet.
- **Der Ladestand ist so alt wie die letzte Meldung des Autos**, egal wie oft abgefragt wird. Die Steuerung rechnet deshalb beim Ladeauftrag eine Reserve ein ([geraete-goe.md](geraete-goe.md)).
- **Beide Wege lassen sich nebeneinander betreiben.** An der Anlage hier kommt der Ladestand für EOS über Tibber und der Kilometerstand über das Portal.
