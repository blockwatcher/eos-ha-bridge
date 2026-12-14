# Ladestand des Autos über die Tibber Data API

EOS braucht den Ladestand des Autos. `tibber_ev_to_ha.py` holt ihn alle zehn Minuten aus der Tibber Data API und legt ihn als Sensoren in Home Assistant ab. Von dort bringt ihn `ha_to_eos.py` nach EOS.

Der Weg ist für alle gedacht, deren Auto in der Tibber-App verbunden ist und für das es keine eigene Integration in Home Assistant mehr gibt. An der Anlage hier ist das ein VW ID.3: Seit VW die WeConnect-Schnittstelle für Community-Clients gesperrt hat, liefern die freien Integrationen nichts mehr. Wer den Ladestand schon anders in Home Assistant hat, braucht dieses Skript nicht und trägt seine Entität in `EV_SOC_ENTITY` ein.

## Was geschrieben wird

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

`sensor.ev_soc` gehört in `EV_SOC_ENTITY`, `sensor.ev_target_soc` in `EV_CHARGE_LIMIT_ENTITY` ([fahrtag.md](fahrtag.md)).

## Einrichten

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

## Zugangsdaten

Die Token-Datei (`.tibber-vehicle-tokens.json`) enthält ein Refresh-Token und wird nur für den Besitzer lesbar geschrieben. Das Skript erneuert das Access-Token selbst, sobald es abläuft, und verwendet ein noch gültiges weiter, statt bei jedem Lauf das Refresh-Token zu verbrauchen. Geht die Datei verloren, hilft nur eine neue Anmeldung. Sie gehört in die Datensicherung und nie in ein Repository.

## Stolperfallen

- **Der Ladestand kommt nur über die Data API.** Das Feld `electricVehicles` der älteren GraphQL-API ist für so verbundene Autos leer. Der Weg ist `homes` → `devices` → Gerät → `storage.stateOfCharge`.
- **Ein fehlender Wert darf nicht als `null` nach Home Assistant gehen.** Die API lässt Werte weg, etwa die Zeit bis voll, sobald nicht geladen wird. Home Assistant antwortet auf `null` mit HTTP 400. Der Lauf brach dadurch mitten im Durchgang ab: Ladestand und Reichweite standen noch, Lade- und Steckerstatus froren ein, und der Timer sah gesund aus. Fehlende Werte werden deshalb als `unknown` geschrieben.
- **`last_updated` sagt nichts über das Alter.** Bei einem geparkten Auto ändert sich der Wert nicht, und Home Assistant hebt den Zeitstempel dann nicht an. Ob die Abfrage läuft, misst `ha_to_eos.py` deshalb am Dienst selbst (`EV_SOC_POLLER_UNIT`).
- **Die Werte sind so alt wie die letzte Meldung des Autos.** Das Attribut `last_seen` zeigt, wann Tibber zuletzt etwas vom Auto gehört hat.
