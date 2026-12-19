#!/usr/bin/env python3
"""Erzeugt die Konfiguration eines Home-Assistant-Dashboards „EOS-Planung“.

Das Dashboard zeigt, was `eos_plan_to_ha.py` nach Home Assistant schreibt:
den Zustand mit Begründung, die Stundentabelle der nächsten 24 Stunden und
den Verlauf von Preis und Ladeständen.

    eos_dashboard.py [--apex] > eos-dashboard.json

Mit `--apex` kommen zwei Diagramme dazu; sie brauchen die HACS-Karte
„apexcharts-card“. Ohne bleibt es bei den Bordmitteln von Home Assistant.

Einspielen, ohne Werkzeug: in Home Assistant ein neues Dashboard anlegen,
oben rechts „Bearbeiten“ → Drei-Punkte-Menü → „Raw-Konfigurationseditor“, den
Inhalt der Datei einfügen und speichern. (Der Editor nimmt YAML, und JSON ist
gültiges YAML.)

Oder über die WebSocket-Schnittstelle, mit Node ab Version 22:

    node ws.mjs '{"type":"lovelace/config/save","url_path":"eos-planung","config":'"$(cat eos-dashboard.json)"'}'

Die Entitätsnamen kommen aus derselben Umgebung wie bei den anderen Skripten
(siehe `.env.example`), dazu PRICE_ENTITY: der Sensor mit dem aktuellen
Strompreis in EUR/kWh.
"""
import json
import os
import sys

APEX = '--apex' in sys.argv

E3DC = os.environ.get('E3DC_PREFIX', 's10e')
GOE = os.environ.get('GOE_PREFIX', 'goe_000000')
AUTO = os.environ.get('EV_NAME', 'Auto')
ENT_AKKU_SOC = f'sensor.{E3DC}_state_of_charge'
ENT_AUTO_SOC = os.environ.get('EV_SOC_ENTITY', 'sensor.ev_soc')
ENT_PREIS = os.environ.get('PRICE_ENTITY', 'sensor.electricity_price')   # EUR/kWh
ENT_LADEZIEL = 'sensor.eos_auto_ladeziel'
ENT_WALLBOX_W = os.environ.get('EV_POWER_ENTITY', f'sensor.{GOE}_nrg_11')
ENT_AUTO_DA = f'binary_sensor.{GOE}_car_0'
ENT_AUTO_ONLINE = os.environ.get('EV_ONLINE_ENTITY', 'binary_sensor.ev_online')

# Plan aus sensor.eos_plan, Attribut `stunden` (ts, preis_ct, akku_soc, auto_soc …).
def plan_reihe(feld):
    return ("const h = entity.attributes.stunden || [];\n"
            f"return h.map(r => [new Date(r.ts).getTime(), r.{feld}]);")

# Winterreserve des Hausakkus als waagerechte Linie; ausserhalb der Reserve-
# Monate ist das Attribut leer und die Reihe hat keine Punkte.
RESERVE_REIHE = ("const h = entity.attributes.stunden || [], r = entity.attributes.akku_reserve;\n"
                 "if (r == null || !h.length) return [];\n"
                 "const t0 = new Date(h[0].ts).getTime(), t1 = new Date(h[h.length - 1].ts).getTime() + 3600000;\n"
                 "return [[t0, r], [t1, r]];")

APEX_PLAN = {
    'type': 'custom:apexcharts-card',
    'header': {'show': True, 'title': 'Plan: Preis und Ladestände (nächste 24 h)', 'show_states': False},
    'graph_span': '24h', 'span': {'start': 'hour'},
    'now': {'show': True, 'label': 'jetzt'},
    'apex_config': {'legend': {'show': True}, 'tooltip': {'x': {'format': 'ddd HH:mm'}}},
    'yaxis': [
        {'id': 'ct', 'min': '~0', 'decimals': 0, 'apex_config': {'title': {'text': 'ct/kWh'}}},
        {'id': 'soc', 'opposite': True, 'min': 0, 'max': 100, 'decimals': 0,
         'apex_config': {'title': {'text': '%'}}},
    ],
    'series': [
        {'entity': 'sensor.eos_plan', 'name': 'Preis', 'type': 'column', 'yaxis_id': 'ct',
         'color': '#9e9e9e', 'opacity': 0.6, 'data_generator': plan_reihe('preis_ct'),
         'color_threshold': [{'value': 0, 'color': '#43a047'}, {'value': 45, 'color': '#fdd835'},
                             {'value': 50, 'color': '#fb8c00'}, {'value': 55, 'color': '#e53935'}]},
        {'entity': 'sensor.eos_plan', 'name': 'Hausakku (Plan)', 'type': 'line', 'yaxis_id': 'soc',
         'color': '#1e88e5', 'stroke_width': 3, 'curve': 'stepline', 'data_generator': plan_reihe('akku_soc')},
        {'entity': 'sensor.eos_plan', 'name': f'{AUTO} (Plan)', 'type': 'line', 'yaxis_id': 'soc',
         'color': '#8e24aa', 'stroke_width': 3, 'curve': 'stepline', 'data_generator': plan_reihe('auto_soc')},
        {'entity': 'sensor.eos_plan', 'name': 'Akku-Reserve', 'type': 'line', 'yaxis_id': 'soc',
         'color': '#1e88e5', 'stroke_width': 1, 'opacity': 0.6, 'data_generator': RESERVE_REIHE},
    ],
}

APEX_RUECK = {
    'type': 'custom:apexcharts-card',
    'header': {'show': True, 'title': 'Rückblick: Preis und Ladestände (48 h)', 'show_states': False},
    'graph_span': '48h',
    'apex_config': {'legend': {'show': True}, 'tooltip': {'x': {'format': 'ddd HH:mm'}}},
    'yaxis': [
        {'id': 'ct', 'min': '~0', 'decimals': 0, 'apex_config': {'title': {'text': 'ct/kWh'}}},
        {'id': 'soc', 'opposite': True, 'min': 0, 'max': 100, 'decimals': 0,
         'apex_config': {'title': {'text': '%'}}},
    ],
    'series': [
        {'entity': ENT_PREIS, 'name': 'Preis', 'type': 'column', 'yaxis_id': 'ct',
         'color': '#9e9e9e', 'opacity': 0.6, 'transform': 'return x * 100;', 'unit': 'ct/kWh',
         'group_by': {'func': 'avg', 'duration': '1h'}},
        {'entity': ENT_AKKU_SOC, 'name': 'Hausakku', 'yaxis_id': 'soc',
         'color': '#1e88e5', 'stroke_width': 2, 'group_by': {'func': 'last', 'duration': '15min'}},
        {'entity': ENT_AUTO_SOC, 'name': AUTO, 'yaxis_id': 'soc',
         'color': '#8e24aa', 'stroke_width': 2, 'group_by': {'func': 'last', 'duration': '15min'}},
        {'entity': ENT_LADEZIEL, 'name': f'{AUTO} Ziel', 'yaxis_id': 'soc',
         'color': '#8e24aa', 'stroke_width': 1, 'curve': 'stepline', 'opacity': 0.5},
    ],
}

STATUS = """## 🤖 EOS-Planung
{% set an = is_state('binary_sensor.eos_steuerung','on') %}
{# Alter des Auto-Ladestands: `last_seen` kommt von tibber_ev_to_ha.py und läuft mit dem Wert mit. Ist das Auto offline, bleibt beides stehen und der angezeigte Ladestand ist alt. #}
{% set fu = state_attr('@AUTO_SOC@','last_seen') | as_datetime(none) %}{% set fa = ((now() - fu).total_seconds() / 60) | int if fu else none %}{% set auto_stand = '' if fa is none or fa < 30 else (', Stand ' ~ (fu | as_local).strftime('%H:%M' if fa < 1440 else '%d.%m. %H:%M') ~ ' — vor ' ~ ((fa // 60) ~ ' h ' if fa >= 60 else '') ~ (fa % 60) ~ ' min' ~ (', Auto offline' if is_state('@AUTO_ONLINE@','off') else '')) %}
**{{ '🟢 EOS steuert Akku und Auto' if an else '⚪ EOS steuert gerade nicht' }}**{% if state_attr('binary_sensor.eos_steuerung','pausiert') %} — ⏸️ pausiert{% endif %}

{% if is_state('binary_sensor.eos_ladeauftrag','on') %}{% set a = 'binary_sensor.eos_ladeauftrag' %}
> ### ⚡ Ladeauftrag überstimmt EOS
> **@AUTO@ {{ state_attr(a,'art') }} auf {{ state_attr(a,'ziel_soc') }} %** — jetzt {{ states('@AUTO_SOC@') }} %{{ auto_stand }}{% if state_attr(a,'fehlt_kwh') %}, es fehlen {{ state_attr(a,'fehlt_kwh') }} kWh{% endif %}
> {{ '🚗⚡ lädt jetzt' if state_attr(a,'laedt_jetzt') else ('✅ Ziel erreicht' if state_attr(a,'erfuellt') else '⏳ wartet') }} · {{ state_attr(a,'grund') }}{% if state_attr(a,'stunden') %}
> Ladestunden: {{ state_attr(a,'stunden') }}{% endif %}
{% if is_state('@AUTO_DA@','off') %}> ⚠️ Auto ist nicht angesteckt — der Auftrag greift erst beim Anstecken.
{% endif %}
{% endif %}
| | jetzt | warum |
|:--|:--|:--|
| 🔋 Hausakku | **{{ states('sensor.eos_akku_modus') }}** ({{ states('@AKKU_SOC@') }} %{% set res = state_attr('sensor.eos_akku_modus','reserve') %}{% if res is not none %}, Winterreserve {{ res }} %{{ ' — wird aufgefüllt' if states('@AKKU_SOC@') | float(100) < res }}{% endif %}) | {{ state_attr('sensor.eos_akku_modus','grund') }} |
| 🚗 Wallbox | **{{ states('sensor.eos_auto_modus') }}** (@AUTO@ {{ states('@AUTO_SOC@') }} %{{ auto_stand }}) | {{ state_attr('sensor.eos_auto_modus','grund') }} |
| 🎯 Ladeziel @AUTO@ | **{{ states('@LADEZIEL@') }} %** | {{ state_attr('@LADEZIEL@','grund') }} |

Netzkosten laut Plan, nächste 24 h: **{{ states('sensor.eos_kosten_24h') }} €** · Strompreis jetzt **{{ (states('@PREIS@')|float(0)*100)|round(1) }} ct**
<br>Plan {{ state_attr('sensor.eos_plan','alter_min') }} min alt · Tibber-Preise bekannt bis {{ state_attr('sensor.eos_plan','preise_bekannt_bis') or '?' }}, danach ≈ Prognose
"""

PLAN = """### Stundenplan (nächste 24 h)
{% set h = state_attr('sensor.eos_plan','stunden') or [] %}
{% set p = h | map(attribute='preis_ct') | select('number') | list %}
{% set lo, hi = (p|min if p else 0), (p|max if p else 1) %}
| Zeit | Preis | | PV | Netz | Akku | 🔋 | Auto | 🚗 |
|:--|--:|:--|--:|--:|:--|--:|:--|--:|
{% for r in h -%}
{% set rel = ((r.preis_ct - lo) / ((hi - lo) or 1)) if r.preis_ct is number else 0 -%}
| {{ r.zeit }} | {{ '≈' if r.prognose }}{{ r.preis_ct }} | {{ '🟩' if rel < 0.34 else ('🟨' if rel < 0.67 else '🟥') }} | {{ r.pv_kwh }} | {{ r.netz_kwh }} | {{ r.akku_icon }} {{ r.akku }} | {{ r.akku_soc }} % | {{ '⚡ Auftrag' if r.auftrag else ((r.auto_icon ~ ' ' ~ r.auto) if r.auto == 'Laden' else '') }} | {{ r.auto_soc }} % |
{% endfor %}

_Preis in ct/kWh (≈ = Prognose), PV/Netz in kWh je Stunde, 🔋/🚗 = geplanter Ladestand am Stundenbeginn. 🟩🟨🟥 = billigstes / mittleres / teuerstes Drittel des Tages. **⚡ Auftrag** = Stunde, in der ein Ladeauftrag das Auto lädt, egal was EOS plant; die 🚗-Spalte bleibt EOS' eigene Rechnung._
"""

HILFE = """### Was die Akku-Modi heißen
**Normal** = PV laden, Haus versorgen · **Halten** = nur PV-Überschuss laden, nicht entladen (für teurere Stunden aufheben) · **Netzladen** = aus dem Netz laden, weil es jetzt billig ist · **Ruhe** = weder laden noch entladen.

Solange das Auto lädt, entlädt der Hausakku nie.

### Winterreserve
Ist eine Reserve eingestellt (`BATTERY_RESERVE_SOC`, z. B. 20 % von November bis Februar), bleibt der Hausakku in diesen Monaten darüber (Linie im Plan-Diagramm). An der Grenze entlädt er nicht weiter und lädt in günstigen Stunden aus dem Netz nach.

### Ladeauftrag
Ein Ladeauftrag (*„Auto sofort auf 80 %“* oder *„bis 6 Uhr auf 80 %“*) lässt die Wallbox laden, auch wenn EOS es anders plant. Mit Uhrzeit in den billigsten Stunden davor. Gesetzt wird er über die Absichtsdatei, von Hand oder durch einen Agenten.

### Notbremse
Die Pausendatei anlegen — dann regeln Speicher und Wallbox wieder selbst. Achtung: die Wallbox lädt dann sofort mit voller Leistung.
"""


def fuelle(vorlage):
    """Setzt die Entitätsnamen in eine Vorlage ein. Platzhalter mit @, weil die
    Vorlagen selbst geschweifte Klammern für Home Assistant enthalten."""
    for name, wert in (('AUTO_SOC', ENT_AUTO_SOC), ('AUTO_DA', ENT_AUTO_DA), ('AUTO_ONLINE', ENT_AUTO_ONLINE), ('AKKU_SOC', ENT_AKKU_SOC),
                       ('LADEZIEL', ENT_LADEZIEL), ('PREIS', ENT_PREIS), ('AUTO', AUTO)):
        vorlage = vorlage.replace(f'@{name}@', wert)
    return vorlage


STATUS, PLAN, HILFE = fuelle(STATUS), fuelle(PLAN), fuelle(HILFE)

config = {
    'title': 'EOS-Planung',
    'views': [{
        'title': 'Planung', 'path': 'planung', 'icon': 'mdi:calendar-clock',
        'cards': [
            {'type': 'vertical-stack', 'cards': [
                {'type': 'markdown', 'content': STATUS},
                {'type': 'glance', 'columns': 4, 'entities': [
                    {'entity': ENT_AKKU_SOC, 'name': 'Hausakku'},
                    {'entity': ENT_AUTO_SOC, 'name': AUTO},
                    {'entity': f'sensor.{E3DC}_solar_production', 'name': 'PV'},
                    {'entity': f'sensor.{E3DC}_house_consumption', 'name': 'Haus'},
                    {'entity': f'sensor.{E3DC}_consumption_from_grid', 'name': 'Netzbezug'},
                    {'entity': f'sensor.{E3DC}_battery_charge', 'name': 'Akku lädt'},
                    {'entity': f'sensor.{E3DC}_battery_discharge', 'name': 'Akku entlädt'},
                    {'entity': ENT_WALLBOX_W, 'name': 'Wallbox'},
                ]},
            ]},
            {'type': 'markdown', 'content': PLAN},
            *([APEX_PLAN] if APEX else []),
            {'type': 'vertical-stack', 'cards': [
                *([APEX_RUECK] if APEX else []),
                *([] if APEX else [{'type': 'history-graph', 'title': 'Ladestände (48 h)', 'hours_to_show': 48,
                 'entities': [{'entity': ENT_AKKU_SOC, 'name': 'Hausakku'},
                              {'entity': ENT_AUTO_SOC, 'name': AUTO},
                              {'entity': ENT_LADEZIEL, 'name': f'{AUTO} Ziel'}]},
                {'type': 'history-graph', 'title': 'Strompreis (48 h)', 'hours_to_show': 48,
                 'entities': [{'entity': ENT_PREIS, 'name': 'Strompreis'}]}]),
                {'type': 'history-graph', 'title': 'Was EOS geschaltet hat (48 h)', 'hours_to_show': 48,
                 'entities': [{'entity': 'sensor.eos_akku_modus', 'name': 'Akku'},
                              {'entity': 'sensor.eos_auto_modus', 'name': 'Wallbox'},
                              {'entity': 'binary_sensor.eos_ladeauftrag', 'name': 'Ladeauftrag'}]},
                {'type': 'markdown', 'content': HILFE},
            ]},
        ],
    }],
}
print(json.dumps(config, ensure_ascii=False))
