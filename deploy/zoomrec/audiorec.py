"""Audio-only Zoom-Aufnahme: tritt per zoommtg://-Deeplink bei und schneidet nur den Ton als MP3 mit.

Liest meetings.csv (weekday;time;duration;id;password;description;record;) in Europe/Zurich.
Lebenszyklus:
  - Ausserhalb der Vorlesungen ist Zoom im Standby geschlossen (kein 120-Minuten-Inaktivitaets-Logout).
  - 10 Minuten vor jeder Vorlesung startet Zoom automatisch und meldet sich bei Bedarf per SSO (hslu) an.
  - Jederzeit steuerbar ueber zoom_cmd.json / Dashboard ("login" / "logout") oder CLI (--login / --logout / --status).
"""
import csv
import fcntl
import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta

HOME = os.environ.get("HOME", "/home/zoomrec")
CSV_PATH = os.path.join(HOME, "meetings.csv")
REC_PATH = os.path.join(HOME, "recordings")
SOURCE = os.environ.get("AUDIO_SOURCE", "speaker.monitor")   # Null-Sink, auf den Zoom ausgibt
STATUS_FILE = os.path.join(REC_PATH, "zoom_status.json")
CMD_FILE = os.path.join(REC_PATH, "zoom_cmd.json")
LIVE_PNG = os.path.join(REC_PATH, "live.png")                # Bildschirm fuers Dashboard (Live-Ansicht)
ZOOM_CONF = os.path.join(HOME, ".config", "zoomus.conf")
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

PRECHECK_MINUTES = 10                                        # 10 Min. vor Vorlesung starten & Login sicherstellen
IDLE_CLOSE_SECONDS = 60                                      # angemeldet & kein Termin in Sicht -> nach 60 s in Standby
KEEPALIVE_SECONDS = 600                                      # X11-Wachhalter alle 10 Min.

_misses = 0
_last_signed_in = None
_idle_since = None
_manual_logout = False
_last_relogin_try = 0


def ensure_zoom_conf():
    """Stellt sicher, dass PulseAudio auf 'speaker' zeigt und Zoom Audio automatisch & stumm verbindet."""
    subprocess.run(["pactl", "set-default-sink", "speaker"], capture_output=True)
    if zoom_running():
        return
    os.makedirs(os.path.dirname(ZOOM_CONF), exist_ok=True)
    lines = []
    if os.path.exists(ZOOM_CONF):
        try:
            with open(ZOOM_CONF, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
    want = {"autoConnectAudio": "true", "MuteVoipWhenJoin": "true"}
    seen = set()
    out = []
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line else ""
        if k in want:
            out.append(f"{k}={want[k]}")
            seen.add(k)
        else:
            out.append(line)
    if not any(l.strip() == "[General]" for l in out):
        out.insert(0, "[General]")
    idx = next((i + 1 for i, l in enumerate(out) if l.strip() == "[General]"), 1)
    for k, v in want.items():
        if k not in seen:
            out.insert(idx, f"{k}={v}")
    try:
        with open(ZOOM_CONF, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
    except OSError as e:
        logging.warning(f"zoomus.conf nicht schreibbar: {e}")


def zoom_running():
    return subprocess.run(["pgrep", "-f", "/opt/zoom/[z]oom"], capture_output=True).returncode == 0


def start_client():
    if not zoom_running():
        ensure_zoom_conf()
        logging.info("Starte Zoom-Client")
        subprocess.Popen(["zoom"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, preexec_fn=os.setsid)


def stop_client():
    if zoom_running():
        logging.info("Beende Zoom-Client (Standby)")
        subprocess.run(["pkill", "-f", "/opt/zoom/[z]oom"], capture_output=True)
        for _ in range(16):
            if not zoom_running():
                return
            time.sleep(0.5)
        subprocess.run(["pkill", "-9", "-f", "/opt/zoom/[z]oom"], capture_output=True)


def wmctrl_windows():
    res = subprocess.run(["wmctrl", "-lG"], capture_output=True, text=True)
    wins = []
    for line in res.stdout.splitlines():
        parts = line.split(None, 7)
        if len(parts) >= 8:
            try:
                wins.append({
                    "id": parts[0],
                    "desk": parts[1],
                    "x": int(parts[2]),
                    "y": int(parts[3]),
                    "w": int(parts[4]),
                    "h": int(parts[5]),
                    "title": parts[7],
                })
            except ValueError:
                continue
    return wins


def zoom_state():
    """True = wirklich angemeldet ('Zoom Workplace - Licensed/Basic...'), False = Anmeldefenster offen, None = Client aus / im Gast-Meeting / startet noch."""
    if not zoom_running():
        return None
    titles = [w["title"] for w in wmctrl_windows()]
    if any(t.startswith("Zoom Workplace - ") for t in titles):
        return True
    if any(t == "Zoom Workplace" for t in titles):
        return False
    return None


def wait_zoom_ready(timeout=28):
    """Startet Zoom falls noetig und wartet bis der Anmeldezustand eindeutig feststeht."""
    start_client()
    saw_unsigned = 0
    for _ in range(timeout):
        st = zoom_state()
        if st is True:
            return True
        if st is False:
            saw_unsigned += 1
            if saw_unsigned >= 4:
                return False
        time.sleep(1)
    return zoom_state()


def snapshot():
    tmp = LIVE_PNG + ".tmp.png"
    if subprocess.run(["scrot", "-o", tmp], capture_output=True).returncode == 0:
        try:
            os.replace(tmp, LIVE_PNG)
        except OSError:
            pass


def keep_awake():
    try:
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.moveRel(10, 10)
        time.sleep(0.2)
        pyautogui.moveRel(-10, -10)
    except Exception:
        pass


def load_last_state():
    global _last_signed_in
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            _last_signed_in = json.load(f).get("signed_in")
    except Exception:
        _last_signed_in = None


def save_status(signed_in, idle=False):
    try:
        tmp = STATUS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({
                "signed_in": signed_in,
                "idle": idle,
                "checked": datetime.now().isoformat(timespec="seconds"),
            }, f)
        os.replace(tmp, STATUS_FILE)
    except OSError as e:
        logging.error(f"Status nicht schreibbar: {e}")


def write_status():
    """Aktualisiert zoom_status.json anhand der offenen Fenster oder des Standby-Zustands."""
    global _misses, _last_signed_in
    if not zoom_running():
        if _last_signed_in is not None:
            save_status(_last_signed_in, idle=bool(_last_signed_in))
        return _last_signed_in
    st = zoom_state()
    if st is True:
        _misses = 0
        signed_in = True
    elif st is False:
        _misses += 1
        signed_in = False if _misses >= 2 else None
    else:
        signed_in = None
    if signed_in is None:
        return None
    prev = _last_signed_in
    _last_signed_in = signed_in
    save_status(signed_in, idle=False)
    if signed_in and prev is not True:
        logging.info("Zoom ist angemeldet")
    elif not signed_in and not _manual_logout:
        logging.warning("Zoom ist NICHT angemeldet")
    return signed_in


def _has_left_sidebar():
    """Erkennt den Bildschirm direkt nach 'Sign out' (graue linke Seitenleiste um x=40, y=300)."""
    snapshot()
    try:
        from PIL import Image
        with Image.open(LIVE_PNG) as im:
            r, g, b = im.convert("RGB").getpixel((40, 300))
        return 195 <= min(r, g, b) and max(r, g, b) <= 245
    except Exception:
        return False


def _get_ms_totp_secret():
    sec = os.environ.get("HSLU_MS_TOTP_SECRET", "").strip()
    if sec:
        return sec
    for p in (os.path.join(REC_PATH, ".ms_totp"), os.path.join(HOME, ".config", "ms_totp")):
        try:
            if os.path.exists(p):
                with open(p, "r", encoding="utf-8") as f:
                    s = f.read().strip()
                    if s:
                        return s
        except Exception:
            pass
    return ""


def _generate_totp(secret):
    import base64
    import hashlib
    import hmac
    import struct
    secret = secret.strip().replace(" ", "").upper()
    pad = (8 - len(secret) % 8) % 8
    key = base64.b32decode(secret + "=" * pad)
    counter = int(time.time() // 30)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1000000
    return f"{code:06d}"


def _is_ms_blue(rgb):
    r, g, b = int(rgb[0]), int(rgb[1]), int(rgb[2])
    return b > 140 and r < 60 and 60 < g < 155


def _clean_firefox_stale_tabs():
    """Schliesst veraltete Firefox-Instanzen und loescht Wiederherstellungs-Tabs,
    damit Microsoft-SAML-Anfragen immer mit einer frischen Einzelsitzung starten."""
    try:
        subprocess.run(["pkill", "-9", "-f", "firefox"], capture_output=True)
        time.sleep(0.5)
        import glob
        for f in glob.glob(os.path.join(HOME, ".mozilla", "firefox", "*default-release", "sessionstore*")):
            try:
                os.remove(f)
            except OSError:
                pass
        for f in glob.glob(os.path.join(HOME, ".mozilla", "firefox", "*default-release", "sessionstore-backups", "*")):
            try:
                os.remove(f)
            except OSError:
                pass
    except Exception as e:
        logging.warning(f"Firefox-Bereinigung: {e}")


def _has_ms_red_error(rgb_im):
    """Erkennt rote Microsoft-Fehlermeldungen (z. B. 'Sorry, we're having trouble...' / Error 500121)."""
    red_px = 0
    for dy in range(280, 420, 2):
        for dx in range(320, 680, 2):
            r, g, b = rgb_im.getpixel((dx, dy))
            if r > 180 and g < 60 and b < 60:
                red_px += 1
                if red_px >= 15:
                    return True
    return False


def _click_firefox_sso_if_needed(counters=None):
    """Bestaetigt Microsoft-Login im Firefox: 'Use my password', Passwort, 2FA-Code (TOTP) oder 'Angemeldet bleiben?'.
    Gibt 'error' zurueck bei roter Microsoft-Fehlermeldung (sofortiger Abbruch gegen MFA-Sperre),
    True wenn eine Aktion ausgefuehrt wurde, sonst False."""
    import pyautogui
    pyautogui.FAILSAFE = False
    if counters is None:
        counters = {"choose_pw": 0, "verify_tile": 0, "totp": 0, "pw": 0, "handoff": 0}
    for w in wmctrl_windows():
        t = w["title"]
        if "Mozilla Firefox" in t and ("Per SSO anmelden" in t or "Sign in with SSO" in t):
            if counters["handoff"] >= 2:
                return False
            counters["handoff"] += 1
            logging.info(f"Zoom SSO-Uebergabe im Browser erkannt — klicke 'Zoom Workplace-App starten' ({t})")
            subprocess.run(["wmctrl", "-i", "-a", w["id"]], capture_output=True)
            pyautogui.click(w["x"] + 200, w["y"] + 15)
            time.sleep(0.4)
            pyautogui.press("escape")
            time.sleep(0.3)
            pyautogui.click(512, 515)
            time.sleep(2.5)
            return True
        if "Mozilla Firefox" in t and ("Sign in to your account" in t or "Anmelden" in t or "SAML" in t or "Microsoft" in t):
            subprocess.run(["wmctrl", "-i", "-a", w["id"]], capture_output=True)
            # Klicke Titelleiste um Fokus in xfwm4 sicherzustellen
            pyautogui.click(w["x"] + 200, w["y"] + 15)
            time.sleep(0.8)
            snapshot()
            is_2fa = False
            is_pw_or_stay = False
            is_not_now = False
            btn_y = 406
            second_opt_y = None
            is_verify_identity = False
            has_red_error = False
            try:
                from PIL import Image
                with Image.open(LIVE_PNG) as im:
                    rgb_im = im.convert("RGB")
                    has_red_error = _has_ms_red_error(rgb_im)
                    if not has_red_error:
                        # Dynamisch den blauen Microsoft-Button bei x=616 im Bereich y=380..520 finden
                        blue_ys = [y for y in range(380, 522, 2) if _is_ms_blue(rgb_im.getpixel((616, y)))]
                        if blue_ys:
                            blocks = []
                            cur = [blue_ys[0]]
                            for y in blue_ys[1:]:
                                if y - cur[-1] <= 6:
                                    cur.append(y)
                                else:
                                    blocks.append(cur)
                                    cur = [y]
                            blocks.append(cur)
                            btn_blocks = [b for b in blocks if (b[-1] - b[0]) >= 18]
                            if btn_blocks:
                                best = btn_blocks[-1]
                                btn_y = (best[0] + best[-1]) // 2
                                p_autofill = rgb_im.getpixel((550, 320))
                                has_pw_autofill = p_autofill[0] > 240 and p_autofill[1] > 235 and p_autofill[2] < 220
                                # Nach 2FA: "Let's keep your account secure" -> Link "Not now" bei (370, 413) statt "Next"
                                if counters["totp"] >= 1 and 435 <= btn_y <= 475 and not has_pw_autofill:
                                    not_now_px = [
                                        1 for dy in range(402, 424) for dx in range(335, 410)
                                        if _is_ms_blue(rgb_im.getpixel((dx, dy)))
                                    ]
                                    if len(not_now_px) > 50:
                                        is_not_now = True
                                if not is_not_now:
                                    if btn_y >= 480 and not has_pw_autofill:
                                        is_2fa = True
                                    else:
                                        is_pw_or_stay = True

                        # 3. Auswahlmaske mit grauer Passkey-Option oben ('Choose a way to sign in' / 'Verify your identity')
                        #    Darunter liegt die 2. Option ('Use my password' bei y~376 bzw. 'Use a verification code' bei y~411)
                        if not is_2fa and not is_pw_or_stay:
                            grey_ys = [
                                y for y in range(260, 410, 2)
                                if all(210 <= c <= 242 for c in rgb_im.getpixel((650, y)))
                            ]
                            if grey_ys and (max(grey_ys) - min(grey_ys)) >= 45:
                                cand_y = max(grey_ys) + 36
                                if cand_y < 470:
                                    dark_icon = [
                                        1 for dy in range(cand_y - 20, cand_y + 20) for dx in range(335, 375)
                                        if max(rgb_im.getpixel((dx, dy))) < 100
                                    ]
                                    if len(dark_icon) > 50:
                                        second_opt_y = cand_y

                        # 4. Fallback: Einzelkachel "Verify your identity" mit grauem "[123] Use a verification code" bei (507, 391)
                        if not is_2fa and not is_pw_or_stay and second_opt_y is None:
                            p_tile = rgb_im.getpixel((507, 391))
                            if 190 <= p_tile[0] <= 245 and 190 <= p_tile[1] <= 245 and 190 <= p_tile[2] <= 245:
                                dark_px = [
                                    1 for dy in range(365, 395) for dx in range(335, 370)
                                    if max(rgb_im.getpixel((dx, dy))) < 100
                                ]
                                if len(dark_px) > 40:
                                    is_verify_identity = True
            except Exception as e:
                logging.warning(f"Screenshot-Pruefung fuer SSO: {e}")

            if has_red_error:
                logging.error("Microsoft-Fehlermeldung erkannt (z. B. MFA-Sperre 500121) — breche Login sofort ab!")
                return "error"

            if is_not_now:
                logging.info(f"Microsoft SSO: Ueberspringe 'Let's keep your account secure' ('Not now') ({t})")
                pyautogui.click(370, 413)
                time.sleep(2.5)
                return True

            if second_opt_y is not None:
                if counters["choose_pw"] >= 2:
                    logging.warning("Microsoft SSO: 2. Auswahloption bereits 2x geklickt — breche ab.")
                    return "error"
                counters["choose_pw"] += 1
                logging.info(f"Microsoft SSO: Waehle 2. Option (Passwort / Code) bei y={second_opt_y} ({t})")
                pyautogui.click(450, second_opt_y)
                time.sleep(2.0)
                return True

            if is_verify_identity:
                if counters["verify_tile"] >= 1:
                    logging.warning("Microsoft SSO: 'Use a verification code' bereits geklickt — breche ab gegen Schleife.")
                    return "error"
                counters["verify_tile"] += 1
                logging.info(f"Microsoft SSO: Waehle 'Use a verification code' ({t})")
                pyautogui.click(507, 391)
                time.sleep(1.5)
                return True

            if is_2fa:
                if counters["totp"] >= 1:
                    logging.warning("Microsoft 2FA: TOTP-Code bereits eingegeben — kein zweiter Versuch.")
                    return "error"
                secret = _get_ms_totp_secret()
                if secret:
                    counters["totp"] += 1
                    code = _generate_totp(secret)
                    logging.info(f"Microsoft 2FA erkannt — gebe TOTP-Code ein ({code[:2]}****)")
                    pyautogui.click(450, 385)
                    time.sleep(0.2)
                    pyautogui.hotkey("ctrl", "a")
                    pyautogui.press("backspace")
                    pyautogui.write(code, interval=0.08)
                    time.sleep(0.4)
                    pyautogui.click(616, btn_y)
                    time.sleep(3.0)
                    return True
                else:
                    logging.warning("Microsoft 2FA-Abfrage erkannt, aber kein HSLU_MS_TOTP_SECRET hinterlegt!")
                    return "error"

            if is_pw_or_stay:
                if counters["pw"] >= 2:
                    return False
                counters["pw"] += 1
                logging.info(f"Bestaetige Microsoft-SSO im Browser bei y={btn_y} ({t})")
                pyautogui.click(616, btn_y)
                time.sleep(0.4)
                pyautogui.press("enter")
                time.sleep(2.0)
                return True

            return False
    return False


LOCKOUT_FILE = os.path.join(REC_PATH, ".mfa_lockout_until")
LOCKOUT_HOURS = 6


def _is_mfa_locked_out():
    try:
        if os.path.exists(LOCKOUT_FILE):
            until = float(open(LOCKOUT_FILE, "r", encoding="utf-8").read().strip())
            if time.time() < until:
                return until
    except Exception:
        pass
    return 0


def _set_mfa_lockout(hours=LOCKOUT_HOURS):
    try:
        until = time.time() + hours * 3600
        with open(LOCKOUT_FILE, "w", encoding="utf-8") as f:
            f.write(f"{until:.0f}\n")
        logging.error(f"MFA-Schutzsperre gesetzt fuer {hours}h (bis {datetime.fromtimestamp(until):%H:%M}) — keine automatischen Logins bis dahin.")
    except Exception:
        pass


def _clear_mfa_lockout():
    try:
        if os.path.exists(LOCKOUT_FILE):
            os.remove(LOCKOUT_FILE)
    except Exception:
        pass


def relogin(manual=False):
    """Meldet Zoom einmalig per SSO (hslu) an (mit Schutz gegen MFA-Sperren)."""
    global _last_signed_in, _misses, _last_relogin_try
    import pyautogui
    pyautogui.FAILSAFE = False
    _last_relogin_try = time.time()

    if not manual:
        until = _is_mfa_locked_out()
        if until:
            logging.warning(f"Ueberspringe automatischen SSO-Login (MFA-Schutzsperre aktiv bis {datetime.fromtimestamp(until):%H:%M})")
            return False

    st = wait_zoom_ready(timeout=25)
    if st is True:
        _misses = 0
        _last_signed_in = True
        _clear_mfa_lockout()
        save_status(True, idle=False)
        snapshot()
        logging.info("Zoom ist angemeldet")
        return True

    _clean_firefox_stale_tabs()

    zwin = next((w for w in wmctrl_windows() if w["title"] == "Zoom Workplace"), None)
    if zwin:
        subprocess.run(["wmctrl", "-i", "-a", zwin["id"]], capture_output=True)
        time.sleep(1.5)
        wx, wy = zwin["x"], zwin["y"]

        if _has_left_sidebar():
            logging.info("Versuche einmalige Anmeldung ueber SSO-Button (Post-Sign-out-Ansicht)")
            pyautogui.click(wx + 320, wy + 480)             # (320, 507) bei wx=0, wy=27
            time.sleep(3.0)
        else:
            logging.info("Versuche einmalige Anmeldung ueber gespeicherte Karte / SSO hslu")
            pyautogui.click(wx + 465, wy + 406)             # (362, 346) bei wx=-103, wy=-60
            time.sleep(2.0)

        # Trage 'hslu' in die Unternehmens-Domaene ein und bestaetige
        z2 = next((w for w in wmctrl_windows() if w["title"] == "Zoom Workplace"), zwin)
        subprocess.run(["wmctrl", "-i", "-a", z2["id"]], capture_output=True)
        time.sleep(0.5)
        pyautogui.click(z2["x"] + 465, z2["y"] + 364)       # Feld 'Enter your company domain'
        pyautogui.hotkey("ctrl", "a")
        pyautogui.write("hslu", interval=0.05)
        time.sleep(0.5)
        pyautogui.press("enter")
        time.sleep(1.0)
        pyautogui.click(z2["x"] + 465, z2["y"] + 426)       # 'Continue'-Button

        counters = {"choose_pw": 0, "verify_tile": 0, "totp": 0, "pw": 0, "handoff": 0}
        for _ in range(30):
            time.sleep(1)
            if zoom_state() is True:
                _misses = 0
                _last_signed_in = True
                _clear_mfa_lockout()
                save_status(True, idle=False)
                snapshot()
                logging.info("Zoom ist angemeldet (SSO-Login erfolgreich)")
                return True
            res = _click_firefox_sso_if_needed(counters)
            if res == "error":
                _set_mfa_lockout(LOCKOUT_HOURS)
                _clean_firefox_stale_tabs()
                break
            if res is True:
                time.sleep(2)

    _last_signed_in = False
    save_status(False, idle=False)
    snapshot()
    logging.warning("Zoom-Anmeldung fehlgeschlagen oder abgebrochen (kein automatischer Wiederholungsversuch)")
    return False


def signout():
    """Meldet den Zoom-Client sauber ueber das Profilmenue ('Sign out') ab."""
    global _last_signed_in, _misses
    import pyautogui
    pyautogui.FAILSAFE = False
    logging.info("Melde Zoom-Client ab ...")

    st = wait_zoom_ready(timeout=25)
    if st is False:
        _misses = 2
        _last_signed_in = False
        save_status(False, idle=False)
        snapshot()
        logging.info("Zoom ist bereits abgemeldet")
        return True

    zwin = next((w for w in wmctrl_windows() if w["title"].startswith("Zoom Workplace - ")), None)
    if not zwin:
        logging.warning("Kein angemeldetes Zoom-Fenster zum Abmelden gefunden")
        return False

    subprocess.run(["wmctrl", "-i", "-a", zwin["id"]], capture_output=True)
    time.sleep(1.0)
    if zwin["w"] < 800:
        pyautogui.click(zwin["x"] + zwin["w"] - 89, zwin["y"] + 28)   # Fenster maximieren
        time.sleep(1.5)
        zwin = next((w for w in wmctrl_windows() if w["id"] == zwin["id"]), zwin)

    pyautogui.click(zwin["x"] + zwin["w"] - 206, zwin["y"] + 28)      # Profilbild oben rechts (818, 55)
    time.sleep(1.5)
    pyautogui.click(zwin["x"] + zwin["w"] - 409, zwin["y"] + 493)     # 'Sign out' im Menue (615, 520)

    for _ in range(12):
        time.sleep(1)
        if zoom_state() is False:
            _misses = 2
            _last_signed_in = False
            save_status(False, idle=False)
            snapshot()
            logging.info("Zoom wurde sauber abgemeldet")
            return True

    snapshot()
    logging.warning("Abmeldung konnte nicht bestaetigt werden")
    return False


def ensure_signed_in(reason="", allow_relogin=False, manual=False):
    """Prueft, ob Zoom laeuft und angemeldet ist.
    Fuer automatische Aufrufe (manual=False) gilt die 6h-MFA-Schutzsperre und max. 1 Versuch."""
    global _last_signed_in, _misses, _manual_logout
    if allow_relogin:
        _manual_logout = False
    st = wait_zoom_ready(timeout=25)
    if st is True:
        _misses = 0
        _last_signed_in = True
        _clear_mfa_lockout()
        save_status(True, idle=False)
        snapshot()
        logging.info(f"Zoom ist angemeldet{f' ({reason})' if reason else ''}")
        return True
    if not allow_relogin:
        _last_signed_in = False
        save_status(False, idle=False)
        snapshot()
        logging.warning(
            f"Zoom ist NICHT angemeldet{f' ({reason})' if reason else ''} — "
            "kein automatischer SSO-Login (Schutz vor MFA-Sperre)"
        )
        return False
    return relogin(manual=manual)


def join_uri(meet_id, pw):
    tk = ""
    if meet_id.startswith("http"):
        m = re.search(r"/j/(\d+)", meet_id)
        q = re.search(r"pwd=([^&#]+)", meet_id)
        t = re.search(r"tk=([^&#]+)", meet_id)
        meet_id = m.group(1) if m else meet_id
        pw = q.group(1) if q else pw
        tk = t.group(1) if t else ""
    uri = f"zoommtg://zoom.us/join?action=join&confno={meet_id}"
    if pw:
        uri += f"&pwd={pw}"
    if tk:
        uri += f"&tk={tk}"
    uri += "&zc=0&uname=Massimo%20Folini"
    return uri


def meetings():
    try:
        with open(CSV_PATH, newline="", encoding="utf-8") as f:
            return [r for r in csv.DictReader(f, delimiter=";") if (r.get("weekday") or "").strip()]
    except Exception as e:
        logging.error(f"meetings.csv nicht lesbar: {e}")
        return []


def window(row, now):
    day = WEEKDAYS.index(row["weekday"].strip().lower())
    h, m = map(int, row["time"].strip().split(":"))
    dur = timedelta(minutes=int(row["duration"]))
    candidates = []
    for delta_days in range(-1, 8):
        cand_date = (now + timedelta(days=delta_days)).date()
        if cand_date.weekday() == day:
            s = datetime(cand_date.year, cand_date.month, cand_date.day, h, m, 0)
            candidates.append((s, s + dur))
    for s, e in candidates:
        if s - timedelta(minutes=PRECHECK_MINUTES + 5) <= now < e:
            return s, e
    return candidates[0]


def leave_meeting():
    stop_client()
    if _last_signed_in is not None:
        save_status(_last_signed_in, idle=bool(_last_signed_in))
    snapshot()


def _in_meeting_window():
    wins = wmctrl_windows()
    titles = [w["title"] for w in wins]
    if any(t in ("Meeting", "Zoom Meeting") or "meeting" in t.lower() for t in titles):
        return True
    zoom_wins = [t for t in titles if "zoom" in t.lower()]
    return len(zoom_wins) >= 2


def record(row, end):
    name = re.sub(r"[^\w.-]+", "_", row["description"].strip()) or "Meeting"
    mp3 = os.path.join(REC_PATH, f"{datetime.now():%Y-%m-%d_%H-%M}_{name}.mp3")
    part_mp3 = mp3 + ".part"
    uri = join_uri(row["id"].strip(), (row.get("password") or "").strip())

    logging.info(f"Vorbereitung Beitritt: {name} (bis {end:%H:%M})")
    ensure_signed_in(reason=f"Vorlesung {name}")
    subprocess.run(["pactl", "set-default-sink", "speaker"], capture_output=True)

    logging.info(f"Trete bei: {name} (bis {end:%H:%M})")
    subprocess.Popen(["xdg-open", uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    joined = False
    for _ in range(20):
        time.sleep(1)
        if _in_meeting_window():
            joined = True
            break
    if not joined:
        logging.warning(f"Kein Meeting-Fenster nach 20s erkannt — sende Beitrittslink erneut ({name})")
        subprocess.Popen(["xdg-open", uri], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        time.sleep(8)

    snapshot()
    ffmpeg = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "pulse", "-i", SOURCE,
         "-vn", "-acodec", "libmp3lame", "-b:a", "128k", "-f", "mp3", part_mp3],
        stdin=subprocess.DEVNULL,
    )
    logging.info(f"Aufnahme laeuft: {mp3}")
    last_awake = time.time()
    while datetime.now() < end and ffmpeg.poll() is None:
        time.sleep(10)
        if int(time.time()) % 30 < 10:
            snapshot()
        if int(time.time()) % 120 < 10:
            write_status()
        if time.time() - last_awake >= KEEPALIVE_SECONDS:
            keep_awake()
            last_awake = time.time()

    if ffmpeg.poll() is None:
        ffmpeg.send_signal(signal.SIGINT)
        try:
            ffmpeg.wait(30)
        except subprocess.TimeoutExpired:
            ffmpeg.kill()
    else:
        logging.error(f"ffmpeg vorzeitig beendet (Exit {ffmpeg.returncode})")

    if os.path.exists(part_mp3):
        os.replace(part_mp3, mp3)
    logging.info(f"Aufnahme beendet: {mp3}")
    leave_meeting()


def next_window(now):
    """True, wenn gerade ein aufzunehmender Termin laeuft oder in PRECHECK_MINUTES + 3 Minuten beginnt."""
    for row in meetings():
        if (row.get("record") or "").strip().lower() != "true":
            continue
        try:
            start, end = window(row, now)
        except Exception:
            continue
        if start - timedelta(minutes=PRECHECK_MINUTES + 3) <= now < end:
            return True
    return False


def process_pending_cmd(now):
    """Verarbeitet Steuerbefehle aus zoom_cmd.json ('login' / 'logout') atomar."""
    global _manual_logout, _idle_since
    if not os.path.exists(CMD_FILE):
        return
    busy_file = CMD_FILE + ".busy"
    try:
        os.replace(CMD_FILE, busy_file)
    except OSError:
        return
    try:
        with open(busy_file, "r", encoding="utf-8") as f:
            cmd = json.load(f)
    except Exception:
        cmd = {}

    try:
        action = (cmd.get("action") or "").strip().lower()
        if action == "login":
            logging.info("Steuerbefehl erhalten: Zoom-Anmeldung pruefen / einloggen")
            ok = ensure_signed_in(reason="Manuelle Anforderung", allow_relogin=True, manual=True)
            if ok and not next_window(now):
                time.sleep(2)
                stop_client()
                save_status(True, idle=True)
                snapshot()
                logging.info("Zoom ist angemeldet (Standby aktiv — Start erfolgt 10 Min. vor Vorlesung)")
            _idle_since = None
        elif action == "logout":
            logging.info("Steuerbefehl erhalten: Zoom abmelden")
            _manual_logout = True
            signout()
            _idle_since = None
    finally:
        try:
            os.remove(busy_file)
        except OSError:
            pass


def send_cli_cmd(action):
    """Hilfsmodus fuer CLI: python3 audiorec.py --login | --logout | --status."""
    os.makedirs(REC_PATH, exist_ok=True)
    if action == "status":
        try:
            with open(STATUS_FILE, encoding="utf-8") as f:
                print(f.read().strip())
        except Exception as e:
            print(json.dumps({"error": str(e)}))
        return 0

    before = ""
    try:
        before = open(STATUS_FILE, encoding="utf-8").read()
    except Exception:
        pass
    req_time = datetime.now().isoformat(timespec="seconds")
    tmp = CMD_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"action": action, "requested_at": req_time}, f)
    os.replace(tmp, CMD_FILE)
    print(f"Befehl '{action}' gesendet, warte auf Ausfuehrung ...", flush=True)

    busy_file = CMD_FILE + ".busy"
    for _ in range(75):
        time.sleep(1)
        if not os.path.exists(CMD_FILE) and not os.path.exists(busy_file):
            try:
                cur = json.load(open(STATUS_FILE, encoding="utf-8"))
                if cur.get("checked", "") >= req_time or json.dumps(cur) != before:
                    expected = (action == "login")
                    if cur.get("signed_in") == expected:
                        print(json.dumps(cur))
                        return 0
            except Exception:
                pass
    try:
        print(open(STATUS_FILE, encoding="utf-8").read().strip())
    except Exception:
        pass
    return 1


def main():
    global _idle_since, _manual_logout
    lock_fp = open("/tmp/audiorec.lock", "w")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("audiorec.py laeuft bereits — beende doppelte Instanz.", flush=True)
        return
    os.makedirs(REC_PATH, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(os.path.join(REC_PATH, "audiorec.log"))],
    )
    ensure_zoom_conf()
    load_last_state()
    done, prechecked = set(), set()
    logging.info(f"audiorec bereit (letzter Login-Zustand: {_last_signed_in}, Vorlauf: {PRECHECK_MINUTES} Min.)")

    now = datetime.now()
    if _last_signed_in is True and not zoom_running():
        save_status(True, idle=True)
        logging.info("Zoom ist angemeldet (Standby aktiv — Start 10 Min. vor Vorlesung)")
    elif _last_signed_in is not True:
        save_status(False, idle=True)
        logging.info("Zoom ist abgemeldet (automatisches SSO-Login deaktiviert zum Schutz vor MFA-Sperre)")

    last_check = time.time()
    last_awake = time.time()

    while True:
        now = datetime.now()
        process_pending_cmd(now)

        if time.time() - last_awake >= KEEPALIVE_SECONDS:
            keep_awake()
            last_awake = time.time()

        if time.time() - last_check >= 120:
            write_status()
            last_check = time.time()

        snapshot()

        # Angemeldet und kein Termin in Sicht: Client beenden (Standby gegen 120-Min.-Inaktivitaets-Timer)
        if zoom_running() and _last_signed_in and not next_window(now):
            _idle_since = _idle_since or time.time()
            if time.time() - _idle_since >= IDLE_CLOSE_SECONDS:
                stop_client()
                save_status(True, idle=True)
                snapshot()
                logging.info("Zoom ist angemeldet (Standby aktiv — naechster Start 10 Min. vor Vorlesung)")
                _idle_since = None
        else:
            _idle_since = None

        for row in meetings():
            if (row.get("record") or "").strip().lower() != "true":
                continue
            try:
                start, end = window(row, now)
            except Exception as e:
                logging.error(f"Ungueltige Zeile {row}: {e}")
                continue
            key = (row["description"].strip(), start)

            # 10 Minuten vor Vorlesung: Zoom starten & einmalig Login sicherstellen (max. 1 Versuch, 6h MFA-Schutzsperre)
            if start - timedelta(minutes=PRECHECK_MINUTES) <= now < start and key not in prechecked:
                prechecked.add(key)
                logging.info(f"Vorab-Check ({PRECHECK_MINUTES} Min. vor {row['description'].strip()}): pruefe Zoom-Status ...")
                ensure_signed_in(reason=f"Vorab-Check {row['description'].strip()}", allow_relogin=True, manual=False)

            if start <= now < end - timedelta(minutes=1) and key not in done:
                done.add(key)
                record(row, end)

        for _ in range(10):
            if os.path.exists(CMD_FILE):
                break
            time.sleep(2)


if __name__ == "__main__":
    if "--login" in sys.argv:
        sys.exit(send_cli_cmd("login"))
    if "--logout" in sys.argv:
        sys.exit(send_cli_cmd("logout"))
    if "--status" in sys.argv:
        sys.exit(send_cli_cmd("status"))
    main()
