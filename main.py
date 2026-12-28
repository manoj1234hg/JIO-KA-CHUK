#!/usr/bin/env python3
"""
telegram_bot.py - multi-user Telegram bot for Naturals First "Santa Catch" auto-earning.

What it does
------------
* Users log in inside Telegram with phone + OTP (same otp/ + verify/ endpoints).
* Every user gets their own 20-device UUID pool; all plays for one account use
  the same loyalty token and rotate device IDs.
* Single grinder thread, strictly sequential:
      user #1 full round -> user #2 full round -> user #3 ... -> wait for reset -> repeat.
  A round = every play still available in the current hourly window (10 plays/hour).
  Play submissions are never parallel, which keeps writes race-free and keeps CPU/RAM
  tiny (fits 0.1 vCPU / 700 MB with room to spare).
* After every play the user gets points before -> points after and the live server
  balance. After the round: "ALL PLAYS REACHED", points before/after, next play time.
* On hourly_limit_reached (HTTP 429) the user round closes cleanly with the server's
  reset time and the worker moves on to the next user.
* Flask health endpoint on PORT (default 8080):
      GET /  -> {"status": "Bot Running", "time": <epoch>}
  Falls back to a stdlib HTTP server if Flask is not installed.

Run
---
    set TELEGRAM_BOT_TOKEN=123456:ABC...
    python telegram_bot.py

Env
---
    TELEGRAM_BOT_TOKEN     required, token from @BotFather
    PORT                   health endpoint port (default 8080)
    BOT_STATE_FILE         user/session store (default bot_users.json)
    BOT_DEVICES_PER_USER   device pool size per user (default 20)
    BOT_WAIT               seconds after start/ session timestamp before play (default 26)
    BOT_PROFILE            safe | random (default safe)
    BOT_HOURLY_MAX         fallback plays per hour if the API omits the gate (default 10)

Dependencies: Python 3.9+, requests, flask (optional)
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

try:
    import requests
except ImportError:
    sys.stderr.write("Missing dependency: pip install requests\n")
    raise SystemExit(1)

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import famepilot_earner as fp

try:
    from flask import Flask, jsonify
except ImportError:  # low-RAM box without flask: stdlib health server takes over
    Flask = None  # type: ignore
    jsonify = None  # type: ignore

# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
BOT_TOKEN = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
PORT = int(os.environ.get("PORT", "8080"))
STATE_FILE = Path(os.environ.get("BOT_STATE_FILE", str(HERE / "bot_users.json")))
POOL_SIZE = max(1, int(os.environ.get("BOT_DEVICES_PER_USER", str(fp.DEFAULT_DEVICES))))
WAIT_TARGET = float(os.environ.get("BOT_WAIT", str(fp.DEFAULT_WAIT)))
PROFILE = (os.environ.get("BOT_PROFILE", "safe") or "safe").strip().lower()
DEFAULT_HOURLY_MAX = max(1, int(os.environ.get("BOT_HOURLY_MAX", "10")))

IST = timezone(timedelta(hours=5, minutes=30))
TG_API = "https://api.telegram.org/bot{token}/{method}"


def log(tag: str, msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {tag:<6} {msg}", flush=True)


def fmt_ist(epoch: Optional[float]) -> str:
    if epoch is None:
        return "?"
    return datetime.fromtimestamp(float(epoch), IST).strftime("%I:%M %p").lstrip("0") + " IST"


def masked_phone(phone: Any) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    return "+91 ******" + digits[-4:] if len(digits) >= 4 else "+91 ******"


# --------------------------------------------------------------------------
# state store (bot_users.json)
# --------------------------------------------------------------------------
STATE_LOCK = threading.RLock()
BOT_STATE: dict = {"users": {}, "next_order": 1}


def load_state() -> None:
    global BOT_STATE
    if not STATE_FILE.exists():
        return
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("users", {})
            data.setdefault("next_order", 1)
            BOT_STATE = data
    except Exception as ex:
        log("STATE", f"load failed ({ex}); starting fresh")


def save_state() -> None:
    with STATE_LOCK:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(BOT_STATE, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, STATE_FILE)


def live_user(chat_id: Any) -> Optional[dict]:
    with STATE_LOCK:
        u = BOT_STATE["users"].get(str(chat_id))
        return copy.deepcopy(u) if u else None


def ordered_users() -> list[dict]:
    with STATE_LOCK:
        users = [copy.deepcopy(u) for u in BOT_STATE["users"].values() if u.get("token")]
    users.sort(key=lambda u: int(u.get("order") or 999999))
    return users


def pick_device(chat_id: str) -> str:
    with STATE_LOCK:
        u = BOT_STATE["users"].get(chat_id)
        if not u:
            return str(uuid.uuid4())
        if not u.get("devices"):
            fp.ensure_device_pool(u, POOL_SIZE)
        pool = u["devices"]
        idx = int(u.get("device_cursor") or 0) % len(pool)
        u["device_cursor"] = idx + 1
        save_state()
        return pool[idx]


def rotate_user_device(chat_id: str, old_device: str) -> str:
    with STATE_LOCK:
        u = BOT_STATE["users"].get(chat_id)
        if not u:
            return str(uuid.uuid4())
        new_device = str(uuid.uuid4())
        pool = u.setdefault("devices", [])
        if old_device in pool:
            pool[pool.index(old_device)] = new_device
        else:
            pool.append(new_device)
        if u.get("device_id") == old_device:
            u["device_id"] = new_device
        save_state()
        return new_device


# --------------------------------------------------------------------------
# flask health endpoint
# --------------------------------------------------------------------------
if Flask is not None:
    flask_app = Flask(__name__)

    @flask_app.route('/')
    def home():
        return jsonify({"status": "Bot Running", "time": time.time()})

    @flask_app.route('/health')
    def health():
        users = ordered_users()
        return jsonify({
            "status": "Bot Running",
            "time": time.time(),
            "users": len(users),
            "queue": [
                {
                    "order": u.get("order"),
                    "phone": masked_phone(u.get("phone")),
                    "points": u.get("points"),
                    "active": bool(u.get("active")),
                    "next_play": u.get("next_play_epoch"),
                }
                for u in users
            ],
        })
else:
    flask_app = None


def run_flask():
    port = int(os.environ.get("PORT", 8080))
    if flask_app is not None:
        flask_app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
        return
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = {"status": "Bot Running", "time": time.time()}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


# --------------------------------------------------------------------------
# telegram api (raw HTTP, long polling)
# --------------------------------------------------------------------------
TG_SESSION = requests.Session()


def tg_call(method: str, _timeout: float = 40.0, **params: Any) -> Any:
    url = TG_API.format(token=BOT_TOKEN, method=method)
    for attempt in range(4):
        try:
            resp = TG_SESSION.post(url, json=params, timeout=_timeout)
            data = resp.json()
        except Exception as ex:
            if attempt >= 3:
                log("TG", f"{method} failed: {ex}")
                return None
            time.sleep(1.5 * (attempt + 1))
            continue
        if data.get("ok"):
            return data.get("result")
        code = data.get("error_code")
        if code == 429:
            retry = float((data.get("parameters") or {}).get("retry_after") or 3)
            time.sleep(min(30.0, retry))
            continue
        log("TG", f"{method} error {code}: {data.get('description')}")
        return None
    return None


def send(chat_id: Any, text: str) -> None:
    text = str(text)
    if len(text) > 4000:
        text = text[:3990] + "\n..."
    params: dict = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    if BOT_TOKEN:
        tg_call("sendMessage", **params)
    else:
        log("SEND", f"[{chat_id}] {text.replace(chr(10), ' | ')}")


# --------------------------------------------------------------------------
# conversation state (pending logins)
# --------------------------------------------------------------------------
PENDING: dict[str, dict] = {}
PENDING_LOCK = threading.Lock()
STATUS_SEM = threading.Semaphore(3)


def reset_epoch_from_hl(hl: dict) -> float:
    """Next hourly reset as epoch seconds (+2s guard)."""
    ep = hl.get("reset_epoch")
    if ep:
        return float(ep) + 2.0
    retry = float(hl.get("retry_after_seconds") or 0.0)
    if retry > 0:
        return time.time() + retry + 2.0
    now_ist = datetime.now(IST)
    nxt = now_ist.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return nxt.timestamp() + 2.0


def mark_auth_dead(chat_id: str, err: "fp.ApiError", failed_token: Optional[str] = None) -> None:
    """Flag a session dead only if it is still the current token (a fresh /login wins)."""
    phone = ""
    with STATE_LOCK:
        u = BOT_STATE["users"].get(str(chat_id))
        if u:
            if failed_token is not None and u.get("token") != failed_token:
                return
            u["auth_dead"] = True
            u["active"] = False
            u["auth_error"] = f"{err.code}: {err.message}"
            phone = masked_phone(u.get("phone"))
            save_state()
    if phone:
        send(chat_id, (
            f"Login expired for {phone} ({err.code}).\n"
            f"Send /login to verify OTP again. Meanwhile the queue continues with the next user."
        ))


# --------------------------------------------------------------------------
# grinder (one thread, strict queue order)
# --------------------------------------------------------------------------
def run_user_round(chat_id: str, stop_event: threading.Event) -> None:
    snap = live_user(chat_id)
    if not snap or snap.get("auth_dead") or not snap.get("token"):
        return
    cid = str(chat_id)
    token = snap["token"]
    order = snap.get("order")
    if not snap.get("devices"):
        with STATE_LOCK:
            u = BOT_STATE["users"].get(cid)
            if u:
                fp.ensure_device_pool(u, POOL_SIZE)
                save_state()
        snap = live_user(cid) or snap
    phone_txt = masked_phone(snap.get("phone"))
    log("ROUND", f"user #{order} {phone_txt} round check")

    device = pick_device(cid)
    client = fp.ApiClient(token=token, device_id=device, domain=fp.SITE_DOMAIN)

    # ---- 1) home snapshot: points before + hourly gate ----
    try:
        home_data = fp.fetch_home(client, attempts=4)
    except fp.ApiError as ex:
        if fp._is_auth_error(ex):
            mark_auth_dead(cid, ex, token)
            return
        log("HOME", f"user #{order} home failed: {ex}")
        with STATE_LOCK:
            u = BOT_STATE["users"].get(cid)
            if u:
                u["next_play_epoch"] = time.time() + 45.0
                save_state()
        return

    with STATE_LOCK:
        u = BOT_STATE["users"].get(cid)
        if not u:
            return
        fp.apply_home(u, home_data)
        u["active"] = True
        u["auth_dead"] = False
        save_state()
        config_snap = copy.deepcopy(u.get("config"))
        points_before = float(u.get("points") or 0.0)

    sc = home_data.get("santa_catch") or {}
    hl = fp.hourly_from_home(home_data)
    max_per_day = sc.get("max_plays_per_day")

    # daily lock only when the backend actually enables one (max_plays_per_day=0 means off)
    if max_per_day and max_per_day > 0 and sc.get("played_today"):
        with STATE_LOCK:
            u = BOT_STATE["users"].get(cid)
            if u:
                u["active"] = False
                u["next_play_epoch"] = time.time() + 3600.0
                save_state()
        send(chat_id, (
            f"ROUND SKIPPED — daily play limit reached ({sc.get('plays_today')}/{max_per_day}).\n"
            f"Points: {fp.fmt_num(points_before)} pts. Retrying automatically later.\n"
            f"Moving to next user in queue."
        ))
        return

    if hl.get("enabled") and hl.get("plays_left") is not None:
        total_this_round = int(hl["plays_left"])
        if total_this_round <= 0:
            reset_epoch = reset_epoch_from_hl(hl)
            with STATE_LOCK:
                u = BOT_STATE["users"].get(cid)
                if not u:
                    return
                u["active"] = False
                u["next_play_epoch"] = reset_epoch
                sig = f"{reset_epoch:.0f}"
                already_notified = u.get("last_limit_notice") == sig
                u["last_limit_notice"] = sig
                save_state()
            log("LIMIT", f"user #{order} already at hourly limit; next {fmt_ist(reset_epoch)}")
            if not already_notified:
                send(chat_id, (
                    f"ROUND COMPLETE — user #{order} {phone_txt}\n"
                    f"All plays reached for this hour ({hl.get('max')}/{hl.get('max')}).\n"
                    f"Points before: {fp.fmt_num(points_before)} pts\n"
                    f"Points after: {fp.fmt_num(points_before)} pts\n"
                    f"Next play: {fmt_ist(reset_epoch)} (in {fp.fmt_duration(reset_epoch - time.time())})\n"
                    f"Moving to next user in queue."
                ))
            return
    else:
        total_this_round = DEFAULT_HOURLY_MAX

    send(chat_id, (
        f"ROUND START — user #{order} {phone_txt}\n"
        f"Points before: {fp.fmt_num(points_before)} pts\n"
        f"Plays left this hour: {total_this_round}\n"
        f"Devices: {len(snap.get('devices') or [])} in rotation\n"
        f"Grinding all plays now. Next user waits until this round is complete."
    ))
    log("ROUND", f"user #{order} start | points_before={fp.fmt_num(points_before)} plays={total_this_round}")

    done_plays = 0
    earned = 0.0
    failed = 0
    points_shown = points_before
    last_reset = reset_epoch_from_hl(hl)
    end_reason = "complete"
    end_wait = 0.0

    while done_plays < total_this_round and not stop_event.is_set():
        pdata = None
        round_stop = False
        retry_outer = False
        # The backend keeps only the newest active session per account, so a
        # session_invalid just means restart start/ with a fresh session (max 2).
        for session_try in range(3):
            device = pick_device(cid)
            client = fp.ApiClient(token=token, device_id=device, domain=fp.SITE_DOMAIN)

            # ---- start/ ----
            sess = None
            start_err: Optional[fp.ApiError] = None
            limit_err: Optional[fp.ApiError] = None
            tries = 0
            while not stop_event.is_set():
                try:
                    sess = fp.start_session(client)
                    break
                except fp.ApiError as ex:
                    if ex.code == "hourly_limit_reached":
                        limit_err = ex
                        break
                    if ex.code == "device_reused":
                        device = rotate_user_device(cid, device)
                        client.device_id = device
                        continue
                    if fp._is_auth_error(ex):
                        with STATE_LOCK:
                            u = BOT_STATE["users"].get(cid)
                            if u:
                                u["active"] = False
                                save_state()
                        mark_auth_dead(cid, ex, token)
                        return
                    if ex.code in fp.HARD_FATAL_CODES:
                        start_err = ex
                        break
                    if fp._is_transient(ex) and tries < 5:
                        tries += 1
                        time.sleep(fp._backoff(tries))
                        continue
                    start_err = ex
                    break

            if stop_event.is_set():
                end_reason = "stopped"
                round_stop = True
                break
            if limit_err is not None:
                wait, epoch = fp.limit_wait_from_error(limit_err)
                end_reason = "limit"
                end_wait = wait
                last_reset = float(epoch) if epoch else time.time() + wait
                round_stop = True
                break
            if sess is None:
                failed += 1
                err = start_err or fp.ApiError("unknown", "start failed without a response")
                log("START", f"user #{order} start failed: {err.code}")
                send(chat_id, (
                    f"PLAY {done_plays + 1}/{total_this_round} START FAILED\n"
                    f"{err.code}: {err.message}\n"
                    f"Points: {fp.fmt_num(points_shown)} pts"
                ))
                if failed >= 3:
                    end_reason = "errors"
                    end_wait = 120.0
                    round_stop = True
                else:
                    retry_outer = True
                break

            # ---- wait out too_fast window ----
            due = fp.due_in(sess, WAIT_TARGET)
            log("WAIT", f"user #{order} dev {device[:8]} ready in {due:.1f}s")
            wake_at = time.time() + due
            while not stop_event.is_set() and time.time() < wake_at:
                stop_event.wait(min(1.0, max(0.05, wake_at - time.time())))
            if stop_event.is_set():
                end_reason = "stopped"
                round_stop = True
                break

            # ---- play/ ----
            stats, _events = fp.GameSim(config_snap).generate(PROFILE)
            perr: Optional[fp.ApiError] = None
            limit_err = None
            restart_session = False
            too_fast = 0
            already = 0
            trans = 0
            rot = 0
            while not stop_event.is_set():
                try:
                    pdata = fp.play_session(client, sess, stats, device)
                    break
                except fp.ApiError as ex:
                    if ex.code == "hourly_limit_reached":
                        limit_err = ex
                        break
                    if ex.code == "session_invalid" and session_try < 2:
                        restart_session = True
                        break
                    if ex.code == "device_reused" and rot < 3:
                        rot += 1
                        device = rotate_user_device(cid, device)
                        client.device_id = device
                        continue
                    if ex.code == "too_fast" and too_fast < 4:
                        too_fast += 1
                        time.sleep(min(6.0, 1.5 * too_fast))
                        continue
                    if ex.code == "already_played" and already < 3:
                        already += 1
                        time.sleep(1.5 + 1.5 * already)
                        continue
                    if fp._is_transient(ex) and trans < 4:
                        trans += 1
                        time.sleep(fp._backoff(trans))
                        continue
                    perr = ex
                    break

            if stop_event.is_set():
                end_reason = "stopped"
                round_stop = True
                break
            if limit_err is not None:
                wait, epoch = fp.limit_wait_from_error(limit_err)
                end_reason = "limit"
                end_wait = wait
                last_reset = float(epoch) if epoch else time.time() + wait
                round_stop = True
                break
            if restart_session:
                log("RESTART", f"user #{order} dev {device[:8]} session_invalid - fresh session ({session_try + 1}/2)")
                continue
            if pdata is None:
                failed += 1
                err = perr or fp.ApiError("unknown", "play failed without a response")
                if fp._is_auth_error(err):
                    with STATE_LOCK:
                        u = BOT_STATE["users"].get(cid)
                        if u:
                            u["active"] = False
                            save_state()
                    mark_auth_dead(cid, err, token)
                    return
                log("FAIL", f"user #{order} play failed: {err}")
                send(chat_id, (
                    f"PLAY {done_plays + 1}/{total_this_round} FAILED\n"
                    f"{err.code}: {err.message}\n"
                    f"Points: {fp.fmt_num(points_shown)} pts"
                ))
                if err.code in fp.HARD_FATAL_CODES or failed >= 3:
                    end_reason = "errors"
                    end_wait = 300.0 if err.code in fp.HARD_FATAL_CODES else 120.0
                    round_stop = True
                else:
                    retry_outer = True
                break
            break  # pdata won; leave session retry loop

        if round_stop:
            break
        if pdata is None:
            if retry_outer:
                if stop_event.wait(1.5):
                    end_reason = "stopped"
                    break
                continue
            # three session_invalid attempts in a row
            failed += 1
            log("FAIL", f"user #{order} session_invalid x3 - could not hold a session")
            send(chat_id, (
                f"PLAY {done_plays + 1}/{total_this_round} FAILED\n"
                f"session_invalid: could not hold a session (another device may be playing this account)\n"
                f"Points: {fp.fmt_num(points_shown)} pts"
            ))
            if failed >= 3:
                end_reason = "errors"
                end_wait = 120.0
                break
            if stop_event.wait(1.5):
                end_reason = "stopped"
                break
            continue

        # ---- win: sync real balance, report before -> after ----
        pts = float(pdata.get("points") or 0.0)
        earned += pts
        done_plays += 1
        before_this = points_shown
        est_after = points_before + earned

        server_bal: Optional[float] = None
        plays_left_now = max(0, total_this_round - done_plays)
        try:
            hdata = fp.fetch_home(client, attempts=3)
            hl_now = fp.hourly_from_home(hdata)
            if hl_now.get("enabled"):
                if hl_now.get("reset_epoch"):
                    last_reset = float(hl_now["reset_epoch"]) + 2.0
                if hl_now.get("plays_left") is not None:
                    plays_left_now = int(hl_now["plays_left"])
            with STATE_LOCK:
                u = BOT_STATE["users"].get(cid)
                if u:
                    fp.apply_home(u, hdata)
                    b = (hdata.get("points") or {}).get("balance")
                    if b is not None:
                        server_bal = float(b)
                        u["points"] = max(server_bal, est_after)
                    u["total_points"] = float(u.get("total_points") or 0.0) + pts
                    u["plays_total"] = int(u.get("plays_total") or 0) + 1
                    save_state()
        except fp.ApiError as ex:
            log("SYNC", f"user #{order} balance sync failed: {ex}")
            with STATE_LOCK:
                u = BOT_STATE["users"].get(cid)
                if u:
                    u["points"] = max(float(u.get("points") or 0.0), est_after)
                    u["total_points"] = float(u.get("total_points") or 0.0) + pts
                    u["plays_total"] = int(u.get("plays_total") or 0) + 1
                    save_state()

        after_this = server_bal if server_bal is not None else est_after
        points_shown = after_this
        tag = "server" if server_bal is not None else "est"
        log(
            "WIN",
            f"user #{order} play {done_plays}/{total_this_round} dev {device[:8]} "
            f"score={fp.fmt_num(pdata.get('score'))} +{fp.fmt_num(pts)} pts | "
            f"points {fp.fmt_num(before_this)} -> {fp.fmt_num(after_this)} ({tag}) | left={plays_left_now}",
        )
        send(chat_id, (
            f"PLAY {done_plays}/{total_this_round} WON — user #{order} {phone_txt}\n"
            f"Score: {fp.fmt_num(pdata.get('score'))} | +{fp.fmt_num(pts)} pts\n"
            f"Points before: {fp.fmt_num(before_this)} pts\n"
            f"Points after: {fp.fmt_num(after_this)} pts ({tag})\n"
            f"Best score: {fp.fmt_num(pdata.get('my_best_score'))}\n"
            f"Plays left this hour: {plays_left_now}"
        ))
        if plays_left_now <= 0:
            end_reason = "complete"
            break

    # ---- round end ----
    now = time.time()
    if end_reason == "stopped" or stop_event.is_set():
        with STATE_LOCK:
            u = BOT_STATE["users"].get(cid)
            if u:
                u["active"] = False
                save_state()
        return

    if end_reason == "limit":
        if last_reset <= now + 1.0:
            last_reset = now + max(2.0, end_wait)
    elif end_reason == "errors":
        last_reset = now + max(5.0, end_wait)
    elif end_reason == "complete":
        if last_reset <= now + 1.0:
            last_reset = now + 60.0
    else:
        last_reset = now + 60.0

    with STATE_LOCK:
        u = BOT_STATE["users"].get(cid)
        if u:
            u["active"] = False
            u["next_play_epoch"] = last_reset
            if end_reason == "complete" and done_plays > 0:
                u["rounds_done"] = int(u.get("rounds_done") or 0) + 1
            u["last_round_at"] = fp.iso_now()
            save_state()

    in_txt = fp.fmt_duration(max(0.0, last_reset - time.time()))
    if end_reason == "complete":
        reached = f"{done_plays}/{total_this_round}" if done_plays >= total_this_round else f"{done_plays} done"
        head = (
            f"ROUND COMPLETE — user #{order} {phone_txt}\n"
            f"All plays reached: {reached}\n"
            f"Points before: {fp.fmt_num(points_before)} pts\n"
            f"Points after: {fp.fmt_num(points_shown)} pts\n"
            f"Round earned: +{fp.fmt_num(earned)} pts\n"
            f"Next play: {fmt_ist(last_reset)} (in {in_txt})\n"
            f"Moving to next user in queue."
        )
    elif end_reason == "limit":
        head = (
            f"ROUND COMPLETE — user #{order} {phone_txt}\n"
            f"All plays reached for this hour ({done_plays}/{total_this_round} this pass)\n"
            f"Points before: {fp.fmt_num(points_before)} pts\n"
            f"Points after: {fp.fmt_num(points_shown)} pts\n"
            f"Round earned: +{fp.fmt_num(earned)} pts\n"
            f"Next play: {fmt_ist(last_reset)} (in {in_txt})\n"
            f"Moving to next user in queue."
        )
    else:
        head = (
            f"ROUND PAUSED — user #{order} {phone_txt}\n"
            f"Done: {done_plays}/{total_this_round} plays, {failed} error(s)\n"
            f"Points before: {fp.fmt_num(points_before)} pts\n"
            f"Points after: {fp.fmt_num(points_shown)} pts\n"
            f"Round earned: +{fp.fmt_num(earned)} pts\n"
            f"Next try: {fmt_ist(last_reset)} (in {in_txt})\n"
            f"Moving to next user in queue."
        )
    log(
        "ROUND",
        f"user #{order} end reason={end_reason} done={done_plays}/{total_this_round} "
        f"earned={fp.fmt_num(earned)} points {fp.fmt_num(points_before)} -> {fp.fmt_num(points_shown)} "
        f"next={fmt_ist(last_reset)}",
    )
    send(chat_id, head)


def bot_worker(stop_event: threading.Event) -> None:
    log("WORKER", "grinder thread started")
    while not stop_event.is_set():
        users = ordered_users()
        if not users:
            stop_event.wait(3.0)
            continue
        did_work = False
        for snap in users:
            if stop_event.is_set():
                return
            cid = str(snap.get("chat_id") or "")
            live = live_user(cid)
            if not live or live.get("auth_dead") or not live.get("token"):
                continue
            nxt = live.get("next_play_epoch")
            if nxt and time.time() < float(nxt) - 1.0:
                continue
            did_work = True
            try:
                run_user_round(cid, stop_event)
            except Exception as ex:  # keep the queue alive on any unexpected bug
                traceback.print_exc()
                log("ERROR", f"round crashed for user {cid}: {ex}")
                with STATE_LOCK:
                    u = BOT_STATE["users"].get(cid)
                    if u:
                        u["active"] = False
                        u["next_play_epoch"] = time.time() + 120.0
                        save_state()
                try:
                    send(int(cid), "Round hit an unexpected error; retrying automatically shortly.")
                except Exception:
                    pass
        if not did_work:
            wait_s = 5.0
            nxts = [
                float(u["next_play_epoch"])
                for u in ordered_users()
                if u.get("next_play_epoch") and not u.get("auth_dead")
            ]
            if nxts:
                wait_s = max(1.0, min(30.0, min(nxts) - time.time() + 1.0))
            stop_event.wait(wait_s)


# --------------------------------------------------------------------------
# texts
# --------------------------------------------------------------------------
HELP_TEXT = (
    "Naturals First Santa Catch auto-earner bot\n\n"
    "Commands:\n"
    "/start  - login with phone + OTP (first time)\n"
    "/login  - re-login or relink a number\n"
    "/status - live balance, plays left, queue position\n"
    "/queue  - current grinding queue and next play times\n"
    "/help   - this message\n"
    "/cancel - cancel a login in progress\n\n"
    "How it works:\n"
    "- Each user logs in once with phone + OTP; the session is saved.\n"
    "- Every account gets its own device pool (20 device IDs, same account).\n"
    "- Strict queue: one user is ground fully before the next user starts.\n"
    "- A round = all plays available in the current hour (10 per hour).\n"
    "- Every play reports points before -> points after and server balance.\n"
    "- Round end reports: all plays reached, points before/after, next play time.\n"
    "- When all users are out of plays the bot waits for the earliest hourly\n"
    "  reset and starts again from the first user. Non-stop."
)

LOGIN_PHONE_PROMPT = (
    "Login — step 1 of 2\n"
    "Send your 10-digit mobile number registered with Naturals First rewards.\n"
    "Example: 9876543210\n"
    "/cancel to stop."
)


def welcome_text(u: dict) -> str:
    users = ordered_users()
    pos = next((i for i, x in enumerate(users, 1) if str(x.get("chat_id")) == str(u.get("chat_id"))), "?")
    pts = u.get("points")
    return (
        f"Already logged in as {masked_phone(u.get('phone'))}.\n"
        f"Queue position: #{pos} of {len(users)}\n"
        f"Last known balance: {fp.fmt_num(pts) if pts is not None else '?'} pts\n"
        f"/status for live balance | /queue for schedule | /help for commands"
    )


def queue_text() -> str:
    users = ordered_users()
    if not users:
        return "Queue is empty. Send /start to login."
    now = time.time()
    lines = ["Grinding queue (strict order):"]
    for i, u in enumerate(users, 1):
        ph = masked_phone(u.get("phone"))
        pts = u.get("points")
        if u.get("auth_dead"):
            status = "login expired - needs /login"
        elif u.get("active"):
            status = "grinding now"
        else:
            nxt = u.get("next_play_epoch")
            if nxt and float(nxt) > now + 1.0:
                status = f"next play {fmt_ist(float(nxt))} (in {fp.fmt_duration(float(nxt) - now)})"
            else:
                status = "ready"
        lines.append(
            f"#{u.get('order', i)} {ph} | {fp.fmt_num(pts) if pts is not None else '?'} pts | {status}"
        )
    lines.append("Round = all hourly plays for one user; next user starts only after that round ends.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# status command
# --------------------------------------------------------------------------
def send_status(chat_id: Any) -> None:
    cid = str(chat_id)
    u = live_user(cid)
    if not u or not u.get("token"):
        send(chat_id, "Not logged in. Send /start.")
        return
    if u.get("auth_dead"):
        send(chat_id, "Session expired. Send /login to login again.")
        return
    device = u.get("device_id") or pick_device(cid)
    client = fp.ApiClient(token=u["token"], device_id=device, domain=fp.SITE_DOMAIN)
    try:
        data = fp.fetch_home(client, attempts=3)
    except fp.ApiError as ex:
        if fp._is_auth_error(ex):
            mark_auth_dead(cid, ex, u["token"])
        else:
            send(chat_id, f"Status fetch failed: {ex.code} - {ex.message}")
        return
    with STATE_LOCK:
        live = BOT_STATE["users"].get(cid)
        if not live:
            return
        fp.apply_home(live, data)
        b = (data.get("points") or {}).get("balance")
        if b is not None:
            live["points"] = float(b)
        live["auth_dead"] = False
        save_state()
        snap = copy.deepcopy(live)

    sc = data.get("santa_catch") or {}
    hl = fp.hourly_from_home(data)
    users = ordered_users()
    pos = next((i for i, x in enumerate(users, 1) if str(x.get("chat_id")) == cid), "?")
    lines = [
        f"Account status — {masked_phone(snap.get('phone'))}",
        f"Balance: {fp.fmt_num((data.get('points') or {}).get('balance'))} pts",
        f"Best score: {fp.fmt_num(sc.get('my_best_score'))}",
    ]
    if hl.get("enabled"):
        reset_ep = reset_epoch_from_hl(hl)
        lines.append(
            f"Hourly plays: {hl.get('plays_left')}/{hl.get('max')} left (resets {fmt_ist(reset_ep)})"
        )
    now = time.time()
    nxt = snap.get("next_play_epoch")
    if snap.get("active"):
        state_txt = "grinding now"
    elif nxt and float(nxt) > now:
        state_txt = f"next play {fmt_ist(float(nxt))} (in {fp.fmt_duration(float(nxt) - now)})"
    elif hl.get("plays_left") == 0:
        state_txt = "all plays reached this hour - waiting for reset"
    else:
        state_txt = "in queue / ready"
    lines.append(f"Queue position: #{pos} of {len(users)}")
    lines.append(f"Status: {state_txt}")
    lines.append(
        f"Total via bot: +{fp.fmt_num(snap.get('total_points') or 0)} pts across "
        f"{snap.get('plays_total') or 0} plays, {snap.get('rounds_done') or 0} rounds"
    )
    send(chat_id, "\n".join(lines))


def spawn_status(chat_id: Any) -> None:
    if not STATUS_SEM.acquire(blocking=False):
        send(chat_id, "Status checks are busy right now. Try again in a few seconds.")
        return

    def run() -> None:
        try:
            send_status(chat_id)
        except Exception:
            traceback.print_exc()
        finally:
            STATUS_SEM.release()

    threading.Thread(target=run, name="status", daemon=True).start()


# --------------------------------------------------------------------------
# login flow
# --------------------------------------------------------------------------
def start_login_prompt(chat_id: Any, text: str = LOGIN_PHONE_PROMPT) -> None:
    with PENDING_LOCK:
        PENDING[str(chat_id)] = {"stage": "phone", "started_at": time.time()}
    send(chat_id, text)


def handle_phone(chat_id: Any, raw: str) -> None:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[-10:]
    elif len(digits) > 10:
        digits = digits[-10:]
    if len(digits) != 10:
        send(chat_id, "That is not a 10-digit mobile number. Send 10 digits, e.g. 9876543210. /cancel to stop.")
        return
    device = str(uuid.uuid4())
    client = fp.ApiClient(token=None, device_id=device, domain=fp.SITE_DOMAIN)
    try:
        client.post("otp/", {"phone": digits}, auth=False)
    except fp.ApiError as ex:
        send(chat_id, f"OTP send failed: {ex.code} - {ex.message}\nSend the number again or /cancel.")
        return
    with PENDING_LOCK:
        PENDING[str(chat_id)] = {
            "stage": "otp",
            "phone": digits,
            "device": device,
            "sent_at": time.time(),
        }
    log("LOGIN", f"otp sent to {masked_phone(digits)} chat={chat_id}")
    send(chat_id, (
        f"Login — step 2 of 2\n"
        f"OTP sent to {masked_phone(digits)}.\n"
        f"Send the 4-digit OTP here.\n"
        f"/cancel to stop."
    ))


def handle_otp(chat_id: Any, frm: dict, raw: str, pend: dict) -> None:
    code = re.sub(r"\D", "", raw)
    if len(code) != 4:
        send(chat_id, "Send the 4-digit OTP (numbers only). /cancel to restart.")
        return
    phone = str(pend.get("phone") or "")
    device = str(pend.get("device") or uuid.uuid4())
    client = fp.ApiClient(token=None, device_id=device, domain=fp.SITE_DOMAIN)
    try:
        data = client.post("verify/", {"phone": phone, "otp": code, "consent": True}, auth=False)
    except fp.ApiError as ex:
        send(chat_id, f"OTP verify failed: {ex.code} - {ex.message}\nCheck the code and send it again, or /login to restart.")
        return
    token = data.get("token")
    if not token:
        send(chat_id, "Verify returned no token. Send /login to try again.")
        return
    new_member = bool(data.get("new_member"))
    cid = str(chat_id)
    with STATE_LOCK:
        existing = BOT_STATE["users"].get(cid)
        if existing:
            user = existing
            user["token"] = token
            user["phone"] = phone
            user["auth_dead"] = False
            user.pop("auth_error", None)
            user["name"] = frm.get("first_name") or user.get("name") or "user"
            user["username"] = frm.get("username") or user.get("username")
        else:
            user = {
                "chat_id": int(chat_id),
                "name": frm.get("first_name") or frm.get("username") or "user",
                "username": frm.get("username"),
                "phone": phone,
                "token": token,
                "order": int(BOT_STATE.get("next_order") or 1),
                "added_at": fp.iso_now(),
                "device_id": None,
                "devices": [],
                "device_cursor": 0,
                "points": None,
                "santa": None,
                "config": None,
                "total_points": 0.0,
                "plays_total": 0,
                "rounds_done": 0,
                "next_play_epoch": None,
                "last_limit_notice": None,
                "auth_dead": False,
                "active": False,
            }
            BOT_STATE["next_order"] = int(BOT_STATE.get("next_order") or 1) + 1
            BOT_STATE["users"][cid] = user
        fp.ensure_device_pool(user, POOL_SIZE)
        order = user["order"]
        device_main = user["device_id"]
        pool_n = len(user["devices"])
        save_state()
    with PENDING_LOCK:
        PENDING.pop(cid, None)

    bal_txt = "?"
    hl_txt = ""
    client2 = fp.ApiClient(token=token, device_id=device_main, domain=fp.SITE_DOMAIN)
    try:
        hdata = fp.fetch_home(client2, attempts=3)
        with STATE_LOCK:
            live = BOT_STATE["users"].get(cid)
            if live:
                fp.apply_home(live, hdata)
                b = (hdata.get("points") or {}).get("balance")
                if b is not None:
                    live["points"] = float(b)
                save_state()
                bal_txt = f"{fp.fmt_num(live.get('points'))} pts"
        hl = fp.hourly_from_home(hdata)
        if hl.get("enabled"):
            reset_ep = reset_epoch_from_hl(hl)
            hl_txt = f"\nHourly plays: {hl.get('plays_left')}/{hl.get('max')} left (resets {fmt_ist(reset_ep)})"
    except fp.ApiError as ex:
        log("LOGIN", f"home fetch after login failed: {ex}")

    queue_users = ordered_users()
    pos = next((i for i, x in enumerate(queue_users, 1) if str(x.get("chat_id")) == cid), len(queue_users))
    log("LOGIN", f"user #{order} logged in {masked_phone(phone)} new_member={new_member}")
    send(chat_id, (
        f"Login successful{' (new member)' if new_member else ''}.\n"
        f"Account: {masked_phone(phone)}\n"
        f"Balance: {bal_txt}\n"
        f"Queue position: #{pos} of {len(queue_users)}\n"
        f"Device pool: {pool_n} device IDs"
        f"{hl_txt}\n"
        f"Auto earning is queued now: one user is ground through all hourly plays before the next user starts."
    ))


# --------------------------------------------------------------------------
# update handling
# --------------------------------------------------------------------------
def handle_command(chat_id: Any, frm: dict, cmd: str) -> None:
    cid = str(chat_id)
    u = live_user(cid)
    if cmd == "/start":
        if u and u.get("token") and not u.get("auth_dead"):
            send(chat_id, welcome_text(u))
        else:
            start_login_prompt(chat_id)
    elif cmd == "/login":
        start_login_prompt(
            chat_id,
            "Login — send your 10-digit mobile number to receive the OTP.\n/cancel to stop.",
        )
    elif cmd == "/cancel":
        with PENDING_LOCK:
            PENDING.pop(cid, None)
        send(chat_id, "Cancelled.")
    elif cmd == "/help":
        send(chat_id, HELP_TEXT)
    elif cmd in ("/queue", "/users"):
        send(chat_id, queue_text())
    elif cmd in ("/status", "/points", "/balance"):
        if not (u and u.get("token")):
            send(chat_id, "Not logged in yet. Send /start to login.")
        elif u.get("auth_dead"):
            send(chat_id, "Session expired. Send /login to login again with OTP.")
        else:
            spawn_status(chat_id)
    else:
        send(chat_id, "Unknown command. /help for the list.")


def handle_text(chat_id: Any, frm: dict, text: str) -> None:
    cid = str(chat_id)
    with PENDING_LOCK:
        pend = dict(PENDING.get(cid) or {})
    stage = pend.get("stage")
    if stage == "phone":
        handle_phone(chat_id, text)
    elif stage == "otp":
        handle_otp(chat_id, frm, text, pend)
    else:
        u = live_user(cid)
        if u and u.get("token") and not u.get("auth_dead"):
            send(chat_id, "Already logged in. /status for balance, /queue for schedule, /help for commands.")
        else:
            start_login_prompt(chat_id)


def handle_update(msg: dict) -> None:
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return
    text = (msg.get("text") or "").strip()
    if not text:
        send(chat_id, "Text only. /help for commands.")
        return
    frm = msg.get("from") or {}
    try:
        if text.startswith("/"):
            cmd = text.split()[0].split("@")[0].lower()
            handle_command(chat_id, frm, cmd)
        else:
            handle_text(chat_id, frm, text)
    except Exception as ex:
        traceback.print_exc()
        log("ERROR", f"update failed: {ex}")
        send(chat_id, "Something went wrong. Try again or /help.")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main() -> int:
    if not BOT_TOKEN:
        print("TELEGRAM_BOT_TOKEN is not set.\n  Windows: set TELEGRAM_BOT_TOKEN=123456:ABC...\n  Linux  : export TELEGRAM_BOT_TOKEN=123456:ABC...")
        return 1
    load_state()
    stop_event = threading.Event()

    health_thread = threading.Thread(target=run_flask, name="health", daemon=True)
    health_thread.start()
    worker_thread = threading.Thread(target=bot_worker, args=(stop_event,), name="grinder", daemon=True)
    worker_thread.start()

    log(
        "BOT",
        f"started | users={len(ordered_users())} | state={STATE_FILE} | port={PORT} | "
        f"devices/user={POOL_SIZE} | profile={PROFILE} | flask={'on' if flask_app is not None else 'stdlib'}",
    )
    # polling needs no webhook; clear any leftover webhook so getUpdates does not 409
    tg_call("deleteWebhook", _timeout=15.0, drop_pending_updates=False)

    offset: Optional[int] = None
    try:
        while not stop_event.is_set():
            params: dict = {"timeout": 25, "allowed_updates": json.dumps(["message"])}
            if offset is not None:
                params["offset"] = offset
            updates = tg_call("getUpdates", _timeout=40.0, **params)
            if not updates:
                continue
            for upd in updates:
                try:
                    offset = max(int(offset or 0), int(upd["update_id"]) + 1)
                except Exception:
                    continue
                msg = upd.get("message")
                if msg:
                    handle_update(msg)
    except KeyboardInterrupt:
        log("BOT", "shutting down")
        stop_event.set()
        try:
            save_state()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
