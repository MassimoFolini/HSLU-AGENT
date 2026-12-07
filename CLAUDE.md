# HSLU KI-Studienassistent (Projekt-CLAUDE.md)

Globale Regeln (Sicherheit, Live-Systeme, Aufgaben) stehen in `~/.claude-global/CLAUDE.md` und gelten zusätzlich. Server-Details: `~/.claude-global/wissen/server.md`. Ausführliche Doku: `README.md` (Datenfluss, Konten, Dienste, zoomrec, Störungen).

## Zweck
Agent für Massimos Studium an der HSLU: ILIAS-Material holen, Zoom-Vorlesungen als Ton aufnehmen, zu Text machen (Gemini), nach Fach und Schulwoche in Google Drive ablegen, NotebookLM-Notebooks mit Audio-Zusammenfassung pro Fach und Woche füllen und jeden Sonntag Aufgaben für die nächste Schulwoche in Todoist anlegen. In Drive und auf dem Server bleibt nur Text, Audio und Video werden nach dem Transkribieren gelöscht.

## Aufbau (Kurzfassung)
- `main.py`, `scraper.py`, `registry.py`: ILIAS-Lauf (Sonntag 18:00), `google_integration.py`: Drive/Docs (bricht ohne `GOOGLE_DRIVE_FOLDER_ID` ab).
- `maintenance/process_inbox.py`: Drive-Eingang und zoomrec-Aufnahmen zu Transkript und Dossier. `sync_notebooklm_api.py`, `weekly_notebooklm_audio.py`: NotebookLM. `weekly_tasks.py`: Todoist. `authenticate_gelso.py`, `authenticate_google.py`: OAuth.
- `weeks.py`: Schulwochen (SW01 = Woche ab 14.09.2026, SW14 endet 20.12.2026).
- `dashboard.py`: Flask-Dashboard (Status, Logs, Live-Bildschirm, Zugangsdaten, Warnbalken für Zoom und Wochen-Aufgaben).
- `deploy/`: systemd-Units, nginx, `zoomrec/` (Dockerfile, `audiorec.py`, Warnskript, AppArmor, Seccomp). `laptop/`: Systemton-Rekorder als Ausweichweg.

## Systeme
- Server: Infomaniak VPS `179.237.110.120`, `ubuntu`, Projekt `/opt/KiAgentHSLU`, zoomrec `/opt/zoomrec` (siehe server.md). Dashboard `https://179.237.110.120:8443/`.
- Google: Drive-Ablage und NotebookLM mit dem Gelso-Konto (`token_gelso.json`, über `GOOGLE_TOKEN_FILE`), Projekt `hslu-511808`. Gmail-Konto nur noch Rückfall.
- Todoist: Projekt «HSLU», Token in `.env` (`TODOIST_API_TOKEN`).

## Deploy-Ablauf
Kein Git-Checkout auf dem Server. Datei lokal ändern, testen, mit `scp` nach `/opt/KiAgentHSLU/...` kopieren, betroffenen Dienst neu starten (Timer-Dienste nehmen die neue Datei beim nächsten Lauf). Danach committen und pushen (`MassimoFolini/HSLU-AGENT`, Branch `main`). Zoomrec: Dateien aus `deploy/zoomrec/` nach `/opt/zoomrec` kopieren, Container neu starten (Befehl im README). Nur das HSLU-Projekt auf dem Server ändern, step2real und andere Instanzen nicht.

## Regeln für dieses Projekt
- Geheimnisse (`.env`, `token*.json`, `credentials*.json`, `client_secret*.json`, `notify.env`, VNC-Passwort, Zoom-Profil, `meetings.csv` mit Passcodes) nie ausgeben, nie committen. Nur sagen, wo sie liegen.
- Passwörter und 2FA-Codes für HSLU, Microsoft und Zoom gibt nur Massimo ein. Keine automatische Passwort-Eingabe, keine vorgetäuschte Aktivität gegen den 120-Minuten-Logout von HSLU.
- Aufnehmen fremder Vorlesungen nur, wo es erlaubt ist.
- Aufräumen in Drive nur mit Papierkorb (30 Tage wiederherstellbar) und auf Ansage; Besitz prüfen, bevor etwas verschoben wird (Zielordner gehört dem Gelso-Konto).
- Tests mit echten Konten nur auf Ansage; Testtermine und Testdateien danach wieder entfernen.

## Stand (letzte Arbeit 2026-11-05, eingetragen 2026-12-07)
Alles läuft bis auf die Zoom-Anmeldung: HSLU/Microsoft meldet den Server-Client nach 120 Minuten Leerlauf ab und fragt zeitweise den 2FA-Code. Neu anmelden geht nur durch Massimo per VNC (SSH-Tunnel auf Port 5901, TigerVNC, Passwort liegt in `/opt/zoomrec/.vnc_pw`). Der aktuelle Zustand seit dem 05.11. ist nicht geprüft.

## Offene Punkte
- Zoom-Login zuverlässig vor den Terminen (Do 12:50 DBS, Do 15:30 VSK, Do 18:30 AEDCIT, Fr 09:05 VSK, Mo 15:30 ASTAT).
- nginx-Route `/vnc/` (Dashboard-Button «Zoom anmelden») ist im Repo, aber nicht auf dem Server aktiv (Internet-Zugang zum Zoom-Bildschirm: Entscheidung bei Massimo).
- Gmail-App-Passwort für die Mail-Warnung in `/opt/zoomrec/notify.env`; ntfy-Push war wegen Kontingent unzuverlässig.
- OAuth-App des Gmail-Kontos auf «In Produktion» stellen.
- Anthropic- und Todoist-Schlüssel erneuern (waren am 2026-11-05 in einem Chat sichtbar).
- Auf dem Server lief zuletzt eine fremde Version von `audiorec.py`, die auf der Microsoft-Seite das vorausgefüllte Passwort absendet. Im Repo bewusst nicht enthalten; Sicherungskopien unter dem damaligen Scratchpad (`*_fremde_version*`).
- Drive-Aufräumen: Papierkorb leert sich nach 30 Tagen von selbst.
