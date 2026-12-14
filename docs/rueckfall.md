# Rückfall-Konzept

Die Steuerung besteht aus mehreren Teilen, von denen jeder ausfallen kann: EOS, Home Assistant, das Netzwerk, die Skripte selbst. Der Grundsatz für alle Fälle:

> Fällt etwas aus, verhält sich das Gerät so, als gäbe es EOS nicht.

Der letzte Zustand bleibt nie stehen. Ein „nicht laden“ aus einer alten Anweisung würde das Auto beliebig lange nicht laden, ohne dass etwas meldet.

## Was „neutral“ je Gerät heißt

| Gerät | neutral | Wirkung |
|---|---|---|
| E3DC | `set_power_mode 0` (NORMAL) | der Speicher regelt selbst |
| go-e | `frc=0` | die Wallbox entscheidet nach ihrer eigenen Einstellung |

## Wann zurückgefallen wird

| Ereignis | Verhalten |
|---|---|
| Plan bei EOS nicht abrufbar | neutral |
| Plan älter als 30 min (`generated_at`) | neutral. EOS rechnet alle 5 min neu, 30 min heißt sechs ausgefallene Läufe. |
| `generated_at` unlesbar | neutral |
| keine fällige Anweisung für das Gerät | neutral |
| unbekannter EOS-Modus | neutral |
| Pausendatei vorhanden | neutral, für beide Geräte |
| Zustände aus Home Assistant nicht lesbar | Speicher: neutral. Wallbox: nichts schreiben. |
| kein Auto angesteckt | eine stehende Erzwingung an der Wallbox wird freigegeben |
| das Skript selbst läuft nicht mehr | Speicher: fällt von selbst zurück (siehe unten). Wallbox: **bleibt im letzten Zustand.** |

## Drei Ebenen

1. **Das Skript entscheidet sich für neutral.** Das deckt alle Fälle, in denen das Skript noch läuft.
2. **Der Befehl verfällt von selbst.** Der Betriebsmodus des E3DC muss alle zehn Sekunden wiederholt werden. Stirbt das Skript, Home Assistant oder das Netz, fällt der Speicher ohne Zutun zurück. Für Geräte mit dieser Eigenschaft ist das die stärkste Sicherung, weil sie keinen funktionierenden Rechner voraussetzt.
3. **Ein Wächter meldet den Ausfall.** Die go-e hat keine solche Eigenschaft: `frc` bleibt stehen, wenn das Skript nicht mehr läuft. Diese Lücke schließt an der Anlage hier ein Health-Check, der die Timer und das Alter des letzten Plans prüft und Zustandswechsel meldet. Er ist noch nicht Teil dieses Repos.

Für eine Gerätevorlage heißt das: Zu jedem Gerät gehört die Angabe, welcher Befehl „neutral“ ist und ob er von selbst verfällt. Verfällt er nicht, braucht es einen Wächter außerhalb des Steuerskripts.

## Die Notbremse

Eine Datei anlegen (`EOS_PAUSE_FILE`), und beide Steuerskripte gehen beim nächsten Lauf auf neutral. Das geht ohne root, ohne Dienste anzuhalten und auch für einen Agenten. Die Timer laufen weiter und halten die Geräte auf neutral, statt sie im letzten Zustand zu verlassen.

## Randbedingungen in EOS

Für Werte in der EOS-Config gilt dasselbe, mit umgekehrtem Vorzeichen: Sie verfallen nicht, sondern sind klebriger als jeder Gerätebefehl, weil EOS seine Config automatisch auf Platte speichert. `override_executor.py` hält deshalb vor dem ersten Setzen die Vorwerte fest und schreibt sie zurück, wenn das Ziel erreicht, die Frist abgelaufen oder die Absicht gelöscht ist. Die Höchstdauer ist 12 Stunden, für einen reinen Ladeauftrag am Auto 24 Stunden.

Ein Fall aus dem Betrieb: Eine laufende Absicht wurde um die Untergrenze des Hausakkus erweitert. Der Vorwert für den neuen Pfad fehlte, der Rückweg ließ 100 % stehen, und EOS hat den Akku zwei Tage nicht entladen. Seitdem werden Vorwerte auch für nachträglich ergänzte Pfade erfasst, und ein Test stellt genau diesen Ablauf nach.
