#!/usr/bin/env python3
"""
famepilot_earner.py - Naturals First / FamePilot "Santa Catch" auto-earner CLI.

What it does
------------
* Reads the supplied HAR capture (rewards.naturalicecreams.in new capture.har)
  and pulls out the signed loyalty token, device id, phone, endpoints, config
  and the hourly play gate.
* Logs in through the OTP endpoints, or reuses a saved session (session.json).
* Starts Santa Catch rounds, waits out the server-side minimum-play window
  (the "too_fast" gate), then submits a mechanically exact score payload
  computed from a simulated event log using the game's own scoring rules.
* Runs a non-stop multi-device loop on one account (device IDs rotate per round,
  one active session at a time), syncs the real server balance after every win,
  and pauses until reset when the account hits the hourly play limit
  (10 plays/hour, 429 hourly_limit_reached).
* Saves progress to session.json.

Dependencies: Python 3.9+, requests (pip install requests)
"""
from __future__ import annotations

import argparse
import base64
import email.utils
import json
import math
import os
import random
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    sys.stderr.write("Missing dependency: pip install requests\n")
    raise SystemExit(1)

APP = "santacatch-earner"
VERSION = "2.0"
BASE_URL = "https://api.famepilot.com/loyalty/public/"
SITE_DOMAIN = "rewards.naturalicecreams.in"
ORIGIN = "https://rewards.naturalicecreams.in"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)
HERE = Path(__file__).resolve().parent
DEFAULT_SESSION_FILE = HERE / "session.json"
DEFAULT_HAR_FILE = HERE / "rewards.naturalicecreams.in new capture.har"
LEGACY_HAR_FILE = HERE / "rewards.naturalicecreams.in.har"

# Measured against the live backend (new capture rules):
#   ~29.9s after start -> 400 too_fast
#   ~31.4s after start -> 200 accepted (HAR capture played at 33.8s)
# Keep a margin for HTTP Date rounding and clock skew.
DEFAULT_WAIT = 31.0
WAIT_GUARD = 0.5

DEFAULT_DEVICES = 20

TRANSIENT_CODES = {"timeout", "network", "server"}
AUTH_CODES = {"token_invalid", "unauthorized", "forbidden", "invalid_token"}
HARD_FATAL_CODES = {
    "draw_closed",
    "no_open_draw",
    "feature_off",
    "program_not_live",
    "wrong_entry_mode",
    "not_eligible",
}
FATAL_CODES = AUTH_CODES | HARD_FATAL_CODES

# The account-level today-lock is disabled (max_plays_per_day=0), but a play
# request landing while the previous write is still in flight can come back as
# a spurious already_played. Serialise plays and retry; only this many in a row
# with zero wins in between means a real daily lock.
ALREADY_PLAYED_STREAK_FATAL = 5


def _is_transient(err: "ApiError") -> bool:
    # hourly_limit_reached is a 429 but it is a scheduled gate, not a glitch.
    if err.code == "hourly_limit_reached":
        return False
    return err.code in TRANSIENT_CODES or err.status in (0, 408, 425, 429, 500, 502, 503, 504)


def _is_auth_error(err: "ApiError") -> bool:
    return err.code in AUTH_CODES or err.status in (401, 403)


def _backoff(attempt: int, base: float = 1.5, cap: float = 10.0) -> float:
    return min(cap, base * (2 ** max(0, attempt - 1))) + random.uniform(0.1, 0.7)


# --------------------------------------------------------------------------
# terminal colours
# --------------------------------------------------------------------------
def _colour_on() -> bool:
    return bool(sys.stdout.isatty()) and os.environ.get("NO_COLOR") is None


class C:
    _on = _colour_on()

    @classmethod
    def _w(cls, code: str, s: Any) -> str:
        return f"\033[{code}m{s}\033[0m" if cls._on else str(s)

    @classmethod
    def green(cls, s: Any) -> str:
        return cls._w("32", s)

    @classmethod
    def red(cls, s: Any) -> str:
        return cls._w("31", s)

    @classmethod
    def yellow(cls, s: Any) -> str:
        return cls._w("33", s)

    @classmethod
    def cyan(cls, s: Any) -> str:
        return cls._w("36", s)

    @classmethod
    def mag(cls, s: Any) -> str:
        return cls._w("35", s)

    @classmethod
    def dim(cls, s: Any) -> str:
        return cls._w("2", s)

    @classmethod
    def bold(cls, s: Any) -> str:
        return cls._w("1", s)


def stamp() -> str:
    return datetime.now().strftime("%H:%M:%S")


def say(tag: str, msg: str) -> None:
    print(f"{C.dim('[' + stamp() + ']')} {tag} {msg}", flush=True)


def iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fmt_num(x: Any) -> str:
    try:
        f = float(x)
        return f"{int(f):,}" if f == int(f) else f"{f:,.2f}"
    except Exception:
        return str(x)


def ascii_safe(value: Any) -> str:
    return re.sub(r"[^\x20-\x7e]", "*", str(value or ""))


# --------------------------------------------------------------------------
# session storage
# --------------------------------------------------------------------------
def load_session(path: Path) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def save_session(path: Path, data: dict) -> None:
    data["updated_at"] = iso_now()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def new_state() -> dict:
    return {
        "app": APP,
        "version": VERSION,
        "domain": SITE_DOMAIN,
        "token": None,
        "device_id": None,
        "devices": [],
        "phone": None,
        "points": None,
        "member": None,
        "santa": None,
        "history": [],
        "total_earned": 0.0,
        "created_at": iso_now(),
        "updated_at": iso_now(),
    }


def ensure_device(state: dict) -> str:
    if not state.get("device_id"):
        state["device_id"] = str(uuid.uuid4())
    return state["device_id"]


def ensure_device_pool(state: dict, count: int, reset: bool = False) -> list[str]:
    """Persist a stable pool of distinct device IDs in session.json."""
    count = max(1, int(count))
    devices = [] if reset else [str(d) for d in (state.get("devices") or []) if d]
    if not devices:
        base = None if reset else state.get("device_id")
        if base:
            devices.append(base)
    seen: set[str] = set()
    devices = [d for d in devices if not (d in seen or seen.add(d))]
    while len(devices) < count:
        devices.append(str(uuid.uuid4()))
    state["devices"] = devices[:count]
    if reset or not state.get("device_id"):
        state["device_id"] = state["devices"][0]
    return state["devices"]


def rotate_device(state: dict, lock: "threading.Lock", old_device: str) -> str:
    """Swap a device ID that the backend rejected with device_reused for a fresh one."""
    with lock:
        new_device = str(uuid.uuid4())
        devices = state.setdefault("devices", [])
        if old_device in devices:
            devices[devices.index(old_device)] = new_device
        else:
            devices.append(new_device)
        if state.get("device_id") == old_device:
            state["device_id"] = new_device
        return new_device


# --------------------------------------------------------------------------
# HAR parsing
# --------------------------------------------------------------------------
def _decode_har_text(content: dict) -> str:
    text = content.get("text") or ""
    if content.get("encoding") == "base64" and text:
        try:
            return base64.b64decode(text).decode("utf-8", "replace")
        except Exception:
            return ""
    return text


def _har_json(text: Optional[str]) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def parse_har(path: Path) -> dict:
    """Pull auth material and endpoint inventory out of a Chrome/Inspector HAR."""
    har = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    entries = har.get("log", {}).get("entries", [])
    info: dict = {
        "har": str(path),
        "entries": len(entries),
        "token": None,
        "device_id": None,
        "phone": None,
        "phone_otp_requests": 0,
        "start_sessions": 0,
        "play_payloads": [],
        "endpoints": {},
        "seconds": None,
        "config": None,
        "min_required_points": None,
        "home_points": None,
    }
    for e in entries:
        req = e.get("request", {})
        res = e.get("response", {})
        url = req.get("url", "")
        u = urlparse(url)
        if u.netloc != "api.famepilot.com":
            continue
        key = f"{req.get('method', 'GET')} {u.path}"
        info["endpoints"][key] = info["endpoints"].get(key, 0) + 1

        req_json = _har_json((req.get("postData") or {}).get("text"))
        res_json = _har_json(_decode_har_text(res.get("content") or {}))

        if u.path.endswith("/loyalty/public/otp/") and isinstance(req_json, dict):
            if req_json.get("phone"):
                info["phone"] = str(req_json["phone"])
            info["phone_otp_requests"] += 1

        elif u.path.endswith("/loyalty/public/verify/") and isinstance(req_json, dict):
            if req_json.get("phone"):
                info["phone"] = str(req_json["phone"])
            if isinstance(res_json, dict):
                data = res_json.get("data") or {}
                if data.get("token"):
                    info["token"] = data["token"]

        elif u.path.endswith("/games/santa-catch/start/"):
            if isinstance(res_json, dict) and res_json.get("success"):
                data = res_json.get("data") or {}
                info["start_sessions"] += 1
                if data.get("seconds"):
                    info["seconds"] = data["seconds"]
                if data.get("config"):
                    info["config"] = data["config"]

        elif u.path.endswith("/games/santa-catch/play/") and isinstance(req_json, dict):
            if req_json.get("device_id"):
                info["device_id"] = str(req_json["device_id"])
            info["play_payloads"].append(req_json)

        elif u.path.endswith("/loyalty/public/home/"):
            if isinstance(res_json, dict) and res_json.get("success"):
                data = res_json.get("data") or {}
                pts = data.get("points") or {}
                if pts.get("balance") is not None:
                    info["home_points"] = pts.get("balance")
                sc = data.get("santa_catch") or {}
                if sc.get("min_required_points") is not None:
                    info["min_required_points"] = sc["min_required_points"]

    if not info["device_id"]:
        for p in info["play_payloads"]:
            if p.get("device_id"):
                info["device_id"] = p["device_id"]
                break
    return info


# --------------------------------------------------------------------------
# API client
# --------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, code: str, message: str, status: int = 0, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.data = data

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def _parse_http_date(value: Optional[str]) -> Optional[float]:
    if not value:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def parse_iso_epoch(value: Any) -> Optional[float]:
    """Parse the ISO-8601 timestamps the hourly gate sends (with +05:30 / Z)."""
    if not value:
        return None
    s = str(value).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def limit_wait_from_error(err: "ApiError") -> tuple[float, Optional[float]]:
    """Seconds to wait + reset epoch from an hourly_limit_reached error."""
    payload = err.data if isinstance(err.data, dict) else {}
    now = time.time()
    epoch = parse_iso_epoch(payload.get("next_play_at"))
    retry = payload.get("retry_after_seconds")
    try:
        retry_f = max(0.0, float(retry)) if retry is not None else None
    except (TypeError, ValueError):
        retry_f = None
    if epoch is not None:
        wait = max(0.0, epoch - now)
        if retry_f is not None:
            wait = max(wait, retry_f)
        return wait, epoch
    if retry_f is not None:
        return retry_f, now + retry_f
    return 60.0, now + 60.0


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def fmt_clock(epoch: Optional[float]) -> str:
    if epoch is None:
        return "?"
    return datetime.fromtimestamp(epoch).strftime("%I:%M %p").lstrip("0")


def hourly_from_home(data: dict) -> dict:
    """Normalise the santa_catch.hourly_limit block from a home/ response."""
    sc = (data or {}).get("santa_catch") or {}
    hl = sc.get("hourly_limit") or {}
    left = hl.get("plays_left")
    try:
        left_i = int(left) if left is not None else None
    except (TypeError, ValueError):
        left_i = None
    retry = hl.get("retry_after_seconds")
    try:
        retry_f = float(retry) if retry is not None else 0.0
    except (TypeError, ValueError):
        retry_f = 0.0
    return {
        "enabled": bool(hl.get("enabled")),
        "max": hl.get("max"),
        "plays_left": left_i,
        "plays_this_hour": hl.get("plays_this_hour"),
        "resets_at": hl.get("resets_at"),
        "reset_epoch": parse_iso_epoch(hl.get("resets_at")),
        "retry_after_seconds": retry_f,
    }


class ApiClient:
    def __init__(
        self,
        token: Optional[str] = None,
        device_id: Optional[str] = None,
        domain: str = SITE_DOMAIN,
        timeout: float = 45.0,
    ):
        self.token = token
        self.device_id = device_id
        self.domain = domain
        self.timeout = timeout

    def _headers(self, auth: bool) -> dict:
        h = {
            "Content-Type": "application/json",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "X-Loyalty-Domain": self.domain,
            "Origin": ORIGIN,
            "Referer": ORIGIN + "/play/game",
            "User-Agent": UA,
        }
        if auth:
            h["Authorization"] = "Bearer " + (self.token or "")
            h["X-Device-Id"] = self.device_id or ""
        return h

    def request(
        self,
        method: str,
        path: str,
        body: Optional[dict] = None,
        auth: bool = True,
        timeout: Optional[float] = None,
        with_meta: bool = False,
    ):
        url = path if path.startswith("http") else BASE_URL + path
        local_before = time.time()
        try:
            resp = requests.request(
                method.upper(),
                url,
                headers=self._headers(auth),
                json=body if (body is not None and method.upper() != "GET") else None,
                timeout=timeout or self.timeout,
            )
        except requests.Timeout:
            raise ApiError("timeout", "request timed out", 0)
        except requests.RequestException as ex:
            raise ApiError("network", str(ex), 0)
        local_after = time.time()

        try:
            payload = resp.json()
        except ValueError:
            payload = None

        if not isinstance(payload, dict):
            raise ApiError("server", f"non-JSON response (HTTP {resp.status_code})", resp.status_code)

        meta = {
            "local_before": local_before,
            "local_after": local_after,
            "server_date": _parse_http_date(resp.headers.get("Date")),
            "status": resp.status_code,
        }

        if not payload.get("success"):
            raise ApiError(
                str(payload.get("code") or f"http_{resp.status_code}"),
                str(payload.get("message") or "request failed"),
                resp.status_code,
                payload,
            )
        data = payload.get("data")
        return (data, meta) if with_meta else data

    def get(self, path: str, auth: bool = True, with_meta: bool = False):
        return self.request("GET", path, None, auth=auth, with_meta=with_meta)

    def post(self, path: str, body: Optional[dict] = None, auth: bool = True, with_meta: bool = False):
        return self.request("POST", path, body if body is not None else {}, auth=auth, with_meta=with_meta)


# --------------------------------------------------------------------------
# Santa Catch mechanics simulator (mirrors the client game code)
# --------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "version": 0,
    "points": {"scoop": 1, "gold": 2, "coal": -1.5, "serve": 10},
    "combo_step": 4,
    "max_multiplier": 5,
    "max_stack": 4,
    "coal_floors_at_zero": True,
    "spawn": {"coal_chance": 0.15, "coal_from_s": 3, "gold_chance": 0.1, "gold_from_s": 5, "gold_speed_mult": 1.25},
    "rank_thresholds": [20, 45, 80],
}


def merge_config(config: Optional[dict]) -> dict:
    merged = json.loads(json.dumps(DEFAULT_CONFIG))
    if config:
        for k, v in config.items():
            if k in ("points", "spawn") and isinstance(v, dict):
                merged[k].update(v)
            else:
                merged[k] = v
    return merged


def js_round2(x: float) -> float:
    return (1 if x >= 0 else -1) * int(abs(x) * 100 + 0.5) / 100


class GameSim:
    """Event types: scoop, gold, miss, coal_hit, coal_miss."""

    def __init__(self, config: Optional[dict] = None, seed: Optional[int] = None):
        self.cfg = merge_config(config)
        self.rng = random.Random(seed)

    def multiplier(self, combo_after_catch: int) -> int:
        return min(1 + combo_after_catch // int(self.cfg["combo_step"]), int(self.cfg["max_multiplier"]))

    def run(self, events: list[str]) -> dict:
        pts = self.cfg["points"]
        score = 0.0
        combo = 0
        top_streak = 0
        serves = 0
        scoops = 0
        golds = 0
        coal_hits = 0
        misses = 0
        stack = 0
        max_stack = int(self.cfg["max_stack"])
        for ev in events:
            if ev in ("scoop", "gold"):
                combo += 1
                mult = self.multiplier(combo)
                gain = pts["gold" if ev == "gold" else "scoop"] * mult
                score = js_round2(score + gain)
                top_streak = max(top_streak, combo)
                if ev == "gold":
                    golds += 1
                else:
                    scoops += 1
                stack += 1
                if stack >= max_stack:
                    stack = 0
                    serves += 1
                    score = js_round2(score + pts["serve"])
            elif ev == "coal_hit":
                score = js_round2(score + pts["coal"])
                if self.cfg.get("coal_floors_at_zero", True) and score < 0:
                    score = 0.0
                combo = 0
                coal_hits += 1
                if stack > 0:
                    stack -= 1
            elif ev == "miss":
                combo = 0
                misses += 1
            elif ev == "coal_miss":
                pass
            else:
                raise ValueError(f"unknown event {ev!r}")

        return {
            "score": int(score) if float(score).is_integer() else float(score),
            "scoops": scoops,
            "golds": golds,
            "coal_hits": coal_hits,
            "serves": serves,
            "top_streak": top_streak,
            "misses": misses,
        }

    def generate(self, profile: str = "safe") -> tuple[dict, list[str]]:
        profile = (profile or "safe").lower()
        if profile == "safe":
            # Proven accepted by the live backend: 35 catches, score 226.
            events = ["gold"] * 5 + ["scoop"] * 30
            return self.run(events), events

        if profile == "random":
            for _ in range(40):
                n_scoops = self.rng.randint(26, 36)
                n_golds = self.rng.randint(3, 7)
                events = ["scoop"] * n_scoops + ["gold"] * n_golds
                if self.rng.random() < 0.75:
                    events += ["miss"] * self.rng.randint(1, 3)
                if self.rng.random() < 0.45:
                    events += ["coal_hit"] * self.rng.randint(1, 2)
                self.rng.shuffle(events)
                stats = self.run(events)
                if stats["score"] >= 130:
                    return stats, events
            events = ["gold"] * 5 + ["scoop"] * 30
            return self.run(events), events

        if profile == "perfect":
            # All 30 seconds of catches, golds placed late for the highest multipliers.
            events = ["scoop"] * 30 + ["gold"] * 8
            return self.run(events), events

        raise ValueError(f"unknown profile {profile!r} (use safe, random, or perfect)")


# --------------------------------------------------------------------------
# round plumbing
# --------------------------------------------------------------------------
def decode_session_payload(token: str) -> dict:
    try:
        first = token.split(":")[0]
        first += "=" * (-len(first) % 4)
        obj = json.loads(base64.urlsafe_b64decode(first).decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def start_session(client: ApiClient) -> dict:
    data, meta = client.post("games/santa-catch/start/", {}, with_meta=True)
    token = data.get("session")
    if not token:
        raise ApiError("server", "start/ returned no session token")
    payload = decode_session_payload(token)
    server_date = meta.get("server_date")
    local_mid = (meta["local_before"] + meta["local_after"]) / 2.0
    # HTTP Date has 1s resolution; its floor can only make the estimate early,
    # which means we wait slightly longer, never less.
    offset = (server_date - local_mid) if server_date is not None else 0.0
    server_t = payload.get("t")
    if not isinstance(server_t, (int, float)):
        server_t = meta["local_after"] + offset
    return {
        "session": token,
        "seconds": data.get("seconds", 30),
        "config": data.get("config"),
        "payload": payload,
        "server_t": float(server_t),
        "offset": offset,
        "meta": meta,
    }


def due_in(sess: dict, wait_target: float) -> float:
    server_now_est = time.time() + sess["offset"]
    elapsed_est = server_now_est - sess["server_t"]
    return max(0.0, (wait_target + WAIT_GUARD) - elapsed_est)


def play_session(client: ApiClient, sess: dict, stats: dict, device_id: str) -> dict:
    payload = dict(stats)
    payload["session"] = sess["session"]
    payload["device_id"] = device_id
    return client.post("games/santa-catch/play/", payload)


# --------------------------------------------------------------------------
# state helpers
# --------------------------------------------------------------------------
def client_from_state(state: dict, args: Any = None) -> ApiClient:
    token = getattr(args, "token", None) if args is not None else None
    device = getattr(args, "device_id", None) if args is not None else None
    token = token or state.get("token")
    device = device or state.get("device_id")
    if not token:
        raise ApiError("no_token", "no loyalty token saved - run `import-har` or `login` first")
    if not device:
        device = ensure_device(state)
    return ApiClient(token=token, device_id=device, domain=state.get("domain", SITE_DOMAIN))


def fetch_home(client: ApiClient, attempts: int = 5) -> dict:
    """GET home/ with backoff for the CDN's intermittent 502 / non-JSON replies."""
    last_ex: Optional[ApiError] = None
    for i in range(max(1, attempts)):
        try:
            data = client.get("home/")
            if isinstance(data, dict):
                return data
            last_ex = ApiError("server", "home/ returned unexpected data")
        except ApiError as ex:
            last_ex = ex
            if not _is_transient(ex) or i + 1 >= attempts:
                raise
        if i + 1 < attempts:
            time.sleep(_backoff(i + 1, base=1.5, cap=8.0))
    assert last_ex is not None
    raise last_ex


def apply_home(state: dict, data: dict) -> None:
    pts = data.get("points") or {}
    if pts.get("balance") is not None:
        state["points"] = pts.get("balance")
    state["member"] = data.get("member")
    sc = data.get("santa_catch") or {}
    state["santa"] = {
        "enabled": sc.get("enabled"),
        "reward_points": sc.get("points"),
        "min_required_points": sc.get("min_required_points"),
        "my_best_score": sc.get("my_best_score"),
        "top_score": sc.get("top_score"),
        "played_today": sc.get("played_today"),
        "plays_today": sc.get("plays_today"),
        "max_plays_per_day": sc.get("max_plays_per_day"),
        "hourly_limit": sc.get("hourly_limit"),
        "play_gap": sc.get("play_gap"),
        "plays_left": sc.get("plays_left"),
        "draw": sc.get("draw"),
    }
    state["config"] = sc.get("config") or state.get("config")


def refresh_home(client: ApiClient, state: dict, attempts: int = 5) -> dict:
    data = fetch_home(client, attempts)
    apply_home(state, data)
    return data


def record_history(state: dict, entry: dict, cap: int = 400) -> None:
    hist = state.setdefault("history", [])
    hist.append(entry)
    if len(hist) > cap:
        del hist[: len(hist) - cap]


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_import_har(args: Any, state: dict, state_path: Path) -> None:
    har_path = Path(getattr(args, "har_path", None) or DEFAULT_HAR_FILE)
    if not har_path.exists():
        print(C.red(f"HAR not found: {har_path}"))
        return
    info = parse_har(har_path)
    print(C.bold("\nHAR capture summary"))
    print(f"  file: {info['har']}")
    print(f"  entries: {info['entries']}")
    print(f"  API endpoints seen:")
    for k in sorted(info["endpoints"]):
        print(f"    {k}  x{info['endpoints'][k]}")
    print(f"  phone: {info['phone'] or '-'}")
    print(f"  token: {info['token'] or '-'}")
    print(f"  device_id: {info['device_id'] or '-'}")
    print(f"  start sessions seen: {info['start_sessions']}")
    print(f"  play payloads seen: {len(info['play_payloads'])}")
    print(f"  game seconds: {info['seconds']}  min points: {info['min_required_points']}")
    if info["config"]:
        print(f"  config: {json.dumps(info['config'], separators=(',', ':'))}")

    if info["token"]:
        state["token"] = info["token"]
    if info["device_id"]:
        state["device_id"] = info["device_id"]
    if info["phone"]:
        state["phone"] = info["phone"]
    if info["config"]:
        state["config"] = info["config"]
    if info["home_points"] is not None:
        state["points"] = info["home_points"]
    state["har"] = str(har_path)
    if not getattr(args, "no_save", False):
        save_session(state_path, state)
        print(C.green(f"  saved session -> {state_path}"))


def cmd_login(args: Any, state: dict, state_path: Path) -> None:
    ensure_device(state)
    phone = args.phone or state.get("phone")
    if not phone:
        phone = input("Phone number (10 digits): ").strip()
    phone = re.sub(r"\D", "", phone)[-10:]
    if len(phone) != 10:
        print(C.red("phone must be 10 digits"))
        return
    client = ApiClient(token=None, device_id=state["device_id"], domain=state.get("domain", SITE_DOMAIN))
    otp = args.otp
    if not otp:
        data = client.post("otp/", {"phone": phone}, auth=False)
        say(C.cyan("OTP"), f"sent={data.get('sent')} to +91 ******{phone[-4:]}")
        otp = input("Enter 4-digit OTP: ").strip()
    data = client.post("verify/", {"phone": phone, "otp": otp, "consent": True}, auth=False)
    token = data.get("token")
    if not token:
        print(C.red("verify/ returned no token"))
        return
    state["token"] = token
    state["phone"] = phone
    state["token_iat"] = iso_now()
    save_session(state_path, state)
    print(C.green(f"login ok  new_member={data.get('new_member')}"))
    print(f"  token saved to {state_path}")
    try:
        refresh_home(client_from_state(state), state)
        save_session(state_path, state)
        print(f"  balance: {fmt_num(state.get('points'))} points")
    except ApiError as ex:
        print(C.yellow(f"  (home refresh failed: {ex})"))


def cmd_status(args: Any, state: dict, state_path: Path) -> None:
    client = client_from_state(state, args)
    data = refresh_home(client, state)
    save_session(state_path, state)
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return
    member = state.get("member") or {}
    pts = data.get("points") or {}
    sc = state.get("santa") or {}
    draw = sc.get("draw") or {}
    print(C.bold("\nNaturals First - session status"))
    print(f"  member       : {ascii_safe(member.get('name') or 'Guest')}  {ascii_safe(member.get('phone_masked'))}")
    print(f"  points       : {C.green(fmt_num(state.get('points')))}  (Rs. {fmt_num(pts.get('value_rupees'))})")
    print(f"  device_id    : {state.get('device_id')}")
    print(f"  device pool  : {len(state.get('devices') or [])} device id(s) saved")
    print(f"  token        : {C.dim((state.get('token') or '')[:36] + '...')}")
    print(f"  santa catch  : enabled={sc.get('enabled')}  reward={sc.get('reward_points')} pts  min_score={sc.get('min_required_points')}")
    print(f"  best score   : {fmt_num(sc.get('my_best_score'))}   top score: {fmt_num(sc.get('top_score'))}")
    print(f"  played today : {sc.get('played_today')}   plays today: {sc.get('plays_today')}   max/day: {sc.get('max_plays_per_day')}")
    hl = sc.get("hourly_limit") or {}
    if hl:
        reset_epoch = parse_iso_epoch(hl.get("resets_at"))
        print(f"  hourly limit : enabled={hl.get('enabled')}  left={hl.get('plays_left')}/{hl.get('max')}  resets={fmt_clock(reset_epoch)} ({hl.get('resets_at')})")
    pg = sc.get("play_gap") or {}
    if pg.get("enabled"):
        print(f"  play gap     : {pg.get('minutes')} min  next={pg.get('next_play_at')}")
    if draw:
        steps = draw.get("steps") or []
        step_txt = ", ".join(f"{s.get('title')}={'done' if s.get('done') else 'open'}" for s in steps)
        print(f"  draw         : {draw.get('name')}  ({draw.get('draw_date')})  {step_txt}")
    hist = state.get("history") or []
    if hist:
        earned = sum(float(h.get("points") or 0) for h in hist)
        print(f"  local history: {len(hist)} plays, {fmt_num(earned)} pts logged")


def cmd_leaderboard(args: Any, state: dict, state_path: Path) -> None:
    client = client_from_state(state, args)
    data = client.get(f"games/santa-catch/leaderboard/?period={args.period}&limit={args.limit}")
    print(C.bold(f"\nLeaderboard ({args.period})"))
    for e in data.get("entries") or []:
        mark = C.bold("*") if e.get("rank") == (data.get("me") or {}).get("rank") else " "
        print(
            f" {mark} #{str(e.get('rank')):>4}  {str(e.get('name'))[:18]:<18} "
            f"best={fmt_num(e.get('best_score')):<6} avg={fmt_num(e.get('avg_score')):<7} plays={e.get('plays')}"
        )
    me = data.get("me") or {}
    print(f"  you: rank={me.get('rank')} best={fmt_num(me.get('best_score'))} avg={fmt_num(me.get('avg_score'))} plays={me.get('plays')}")
    print(f"  totals: {data.get('total')} players")


def _run_play_once(client: ApiClient, state: dict, sim: GameSim, profile: str, wait_target: float, verbose: bool = True) -> dict:
    sess = start_session(client)
    due = due_in(sess, wait_target)
    if verbose:
        say(C.cyan("START"), f"session issued, waiting {due:.1f}s before submit")
    if due > 0:
        time.sleep(due)
    stats, events = sim.generate(profile)
    too_fast = 0
    for attempt in range(8):
        try:
            data = play_session(client, sess, stats, state["device_id"])
            return {"ok": True, "data": data, "stats": stats, "events": events, "sess": sess}
        except ApiError as ex:
            if ex.code == "too_fast" and too_fast < 4:
                too_fast += 1
                delay = 1.5 * too_fast
                if verbose:
                    say(C.yellow("RETRY"), f"too_fast - waiting {delay:.1f}s (attempt {too_fast + 1})")
                time.sleep(delay)
                continue
            if _is_transient(ex) and attempt < 6:
                delay = _backoff(attempt + 1)
                if verbose:
                    say(C.yellow("RETRY"), f"{ex.code} - waiting {delay:.1f}s")
                time.sleep(delay)
                continue
            return {"ok": False, "error": ex, "stats": stats, "sess": sess}
    return {"ok": False, "error": ApiError("retry_exhausted", "play failed after retries"), "stats": stats, "sess": sess}


def cmd_play(args: Any, state: dict, state_path: Path) -> None:
    client = client_from_state(state, args)
    sim = GameSim(state.get("config"), seed=args.seed)
    try:
        res = _run_play_once(client, state, sim, args.profile, args.wait)
    except ApiError as ex:
        print(C.red(f"error: {ex}"))
        return
    if not res["ok"]:
        ex: ApiError = res["error"]
        if ex.code == "hourly_limit_reached":
            wait, epoch = limit_wait_from_error(ex)
            print(C.yellow(f"hourly limit reached - next play from {fmt_clock(epoch)} (in {fmt_duration(wait)})"))
        else:
            print(C.red(f"play failed: {ex}"))
        return
    data = res["data"]
    pts = float(data.get("points") or 0)
    state["total_earned"] = float(state.get("total_earned") or 0) + pts
    if data.get("my_best_score") is not None:
        state.setdefault("santa", {})["my_best_score"] = data["my_best_score"]
    record_history(state, {
        "time": iso_now(), "mode": "single", "profile": args.profile,
        "device_id": client.device_id,
        "stats": res["stats"], "points": pts, "score": data.get("score"),
        "my_best_score": data.get("my_best_score"), "entries": data.get("entries"),
    })
    if state.get("points") is not None:
        state["points"] = float(state["points"]) + pts
    save_session(state_path, state)
    # pull the real balance after the round so the printed number is the server's
    balance_txt = f"{fmt_num(state.get('points'))} pts (est)"
    try:
        server_bal, _err = _fetch_balance(client, state, state_path)
        if server_bal is not None:
            balance_txt = f"{fmt_num(state.get('points'))} pts (server)"
    except ApiError:
        pass
    print(C.green("\nWIN"))
    print(f"  stats   : {json.dumps(res['stats'], separators=(',', ':'))}")
    print(f"  awarded : +{fmt_num(pts)} points")
    print(f"  balance : {balance_txt}")
    print(f"  best    : {fmt_num(data.get('my_best_score'))}   top: {fmt_num(data.get('top_score'))}   draw entries: {data.get('entries')}")
    if data.get("draw"):
        print(f"  draw    : {data.get('draw')}")
    dp = data.get("draw_progress")
    if dp:
        print(f"  progress: {dp.get('steps_done')}/{dp.get('steps_total')} steps")


def _fetch_balance(client: ApiClient, state: dict, state_path: Path, attempts: int = 4) -> tuple[Optional[float], Optional[ApiError]]:
    """Fetch home/, apply it, never let an older snapshot pull the running balance down."""
    try:
        data = fetch_home(client, attempts)
    except ApiError as ex:
        return None, ex
    apply_home(state, data)
    server_bal = (data.get("points") or {}).get("balance")
    if server_bal is not None:
        current = state.get("points")
        state["points"] = float(server_bal) if current is None else max(float(server_bal), float(current))
    save_session(state_path, state)
    return (float(server_bal) if server_bal is not None else None), None


class FatalStop(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _start_one(client: ApiClient, attempts: int = 6) -> dict:
    last: Optional[ApiError] = None
    for i in range(max(1, attempts)):
        try:
            return start_session(client)
        except ApiError as ex:
            last = ex
            if _is_transient(ex) and i + 1 < attempts:
                time.sleep(_backoff(i + 1))
                continue
            raise
    assert last is not None
    raise last


def cmd_autoearn(args: Any, state: dict, state_path: Path) -> None:
    """Sequential non-stop loop: N device IDs on one account, one play in flight.

    The updated backend keeps only the newest active start/ session per account
    (a newer start/ makes older sessions return session_invalid) and allows 10
    plays per hour. So rounds run strictly one at a time while the device ID
    rotates through the persisted pool on every round:
        start/ -> wait out too_fast -> play/ -> home/ balance sync -> print WIN.
    On hourly_limit_reached the loop pauses until the server's reset instant.
    """
    token = getattr(args, "token", None) or state.get("token")
    if not token:
        raise ApiError("no_token", "no loyalty token saved - run `import-har` or `login` first")
    domain = state.get("domain", SITE_DOMAIN)

    count = max(1, int(getattr(args, "devices", None) or DEFAULT_DEVICES))
    devices = ensure_device_pool(state, count)
    requested_workers = getattr(args, "concurrency", None) or getattr(args, "batch", None) or len(devices)

    primary = ApiClient(token=token, device_id=state.get("device_id") or devices[0], domain=domain)
    try:
        refresh_home(primary, state)
    except ApiError as ex:
        print(C.red(f"cannot load home: {ex}"))
        return
    save_session(state_path, state)

    sc = state.get("santa") or {}
    reward_per_play = float(sc.get("reward_points") or 100.0)
    wait_target = float(args.wait)
    profile = args.profile
    config_snapshot = json.loads(json.dumps(state.get("config") or {}))
    start_time = time.time()

    lock = threading.Lock()
    abort_event = threading.Event()
    shared: dict = {
        "claimed": 0,
        "done": 0,
        "wins": 0,
        "fails": 0,
        "earned": 0.0,
        "device_cursor": 0,
    }
    stop: dict = {"reason": None, "fatal": None}

    def set_reason(reason: str) -> None:
        if stop["reason"] is None:
            stop["reason"] = reason

    def reserve_attempt() -> bool:
        with lock:
            if abort_event.is_set():
                return False
            if args.rounds is not None and shared["claimed"] >= args.rounds:
                set_reason("rounds limit reached")
                return False
            if args.max_plays is not None and shared["wins"] >= args.max_plays:
                set_reason("max plays reached")
                return False
            if args.target_points is not None and shared["earned"] >= args.target_points:
                set_reason("points target reached")
                return False
            if args.minutes is not None and (time.time() - start_time) >= args.minutes * 60.0:
                set_reason("time limit reached")
                return False
            shared["claimed"] += 1
            return True

    def pick_device() -> str:
        pool = state.get("devices") or devices
        dev = pool[shared["device_cursor"] % len(pool)]
        shared["device_cursor"] += 1
        return dev

    def handle_win(client: ApiClient, device: str, data: dict, stats: dict) -> None:
        pts = float(data.get("points") or 0.0)
        with lock:
            shared["wins"] += 1
            shared["done"] += 1
            shared["earned"] += pts
            game_no = shared["done"]
            wins_at = shared["wins"]
            fails_at = shared["fails"]
            earned_at = shared["earned"]
            prev_estimate = float(state.get("points") or 0.0)
            state["points"] = prev_estimate + pts
            state["total_earned"] = float(state.get("total_earned") or 0.0) + pts
            if data.get("my_best_score") is not None:
                state.setdefault("santa", {})["my_best_score"] = data["my_best_score"]
            record_history(state, {
                "time": iso_now(), "mode": "auto", "round": game_no, "device_id": device,
                "profile": profile, "stats": stats, "points": pts,
                "score": data.get("score"), "my_best_score": data.get("my_best_score"),
                "entries": data.get("entries"),
            })
            save_session(state_path, state)

        server_bal: Optional[float] = None
        sync_err: Optional[ApiError] = None
        plays_left_txt = ""
        try:
            hdata = fetch_home(client, attempts=4)
            hl_now = hourly_from_home(hdata)
            with lock:
                prev_estimate = float(state.get("points") or 0.0)
                apply_home(state, hdata)
                bal_obj = (hdata.get("points") or {}).get("balance")
                if bal_obj is not None:
                    server_bal = float(bal_obj)
                    state["points"] = max(server_bal, prev_estimate)
                save_session(state_path, state)
            if hl_now.get("enabled") and hl_now.get("plays_left") is not None:
                plays_left_txt = f" | plays_left={hl_now['plays_left']}"
        except ApiError as ex:
            sync_err = ex

        with lock:
            bal = state.get("points")
        tag = "server" if server_bal is not None else "est"
        say(
            C.green("WIN "),
            f"game #{game_no} dev {device[:8]} score={fmt_num(data.get('score'))} +{fmt_num(pts)} pts | "
            f"BALANCE {fmt_num(bal)} pts ({tag}) | best={fmt_num(data.get('my_best_score'))} | "
            f"run +{fmt_num(earned_at)} | W{wins_at}/F{fails_at}{plays_left_txt}",
        )
        if sync_err is not None:
            say(C.yellow("SYNC FAIL"), f"dev {device[:8]} {sync_err}")

    def handle_fail(device: str, err: ApiError, stage: str) -> None:
        with lock:
            shared["fails"] += 1
            shared["done"] += 1
            game_no = shared["done"]
            wins_now = shared["wins"]
            fails_now = shared["fails"]
            bal = state.get("points")
            save_session(state_path, state)
        say(
            C.red("FAIL "),
            f"game #{game_no} dev {device[:8]} [{stage}] {err.code}: {err.message} | "
            f"BALANCE {fmt_num(bal)} pts | W{wins_now}/F{fails_now}",
        )

    def pause_until_hourly_reset(err: ApiError, source: str) -> None:
        wait, epoch = limit_wait_from_error(err)
        now = time.time()
        if epoch is None or epoch <= now:
            epoch = now + max(wait, 1.0)
        until = max(now + wait, epoch) + 1.5
        say(
            C.yellow("LIMIT"),
            f"hourly play limit reached ({source}) - next plays from {fmt_clock(epoch)} "
            f"(in {fmt_duration(max(0.0, epoch - now))}); pausing until reset",
        )
        while not abort_event.is_set():
            now = time.time()
            if now >= until:
                return
            if args.minutes is not None and (now - start_time) >= args.minutes * 60.0:
                with lock:
                    set_reason("time limit reached")
                abort_event.set()
                return
            abort_event.wait(min(5.0, max(0.05, until - now)))

    sim = GameSim(config_snapshot, seed=getattr(args, "seed", None))
    print(C.bold("\nAuto-earn ready  (sequential multi-device non-stop loop)"))
    member = state.get("member") or {}
    print(f"  account     : {ascii_safe(member.get('phone_masked') or state.get('phone') or '-')}")
    print(f"  balance now : {fmt_num(state.get('points'))} pts")
    print(f"  reward      : {fmt_num(reward_per_play)} pts per accepted play (min score {sc.get('min_required_points')})")
    print(f"  best score  : {fmt_num(sc.get('my_best_score'))}")
    hl_now = hourly_from_home({"santa_catch": sc})
    if hl_now.get("enabled"):
        print(
            f"  hourly gate : {hl_now.get('plays_left')}/{hl_now.get('max')} plays left now, "
            f"resets {fmt_clock(hl_now.get('reset_epoch'))} (auto-pauses until reset)"
        )
    print(f"  devices     : {len(devices)} in rotation  (one device per round, pool in session.json)")
    if requested_workers and int(requested_workers) > 1:
        print(f"  workers     : 1 sequential  (--concurrency {requested_workers} ignored: backend keeps only the newest session per account)")
    else:
        print("  workers     : 1 sequential  (backend allows one active start/ session per account)")
    print(f"  strategy    : start -> wait {wait_target:.0f}s -> submit -> server balance sync after every win")
    limits = []
    if args.rounds is not None:
        limits.append(f"rounds={args.rounds}")
    if args.max_plays is not None:
        limits.append(f"max_plays={args.max_plays}")
    if args.target_points is not None:
        limits.append(f"target_points={fmt_num(args.target_points)}")
    if args.minutes is not None:
        limits.append(f"minutes={args.minutes:g}")
    print(f"  limits      : {', '.join(limits) if limits else 'none - runs until Ctrl+C'}")
    print(f"  profile     : {profile}")

    try:
        while not abort_event.is_set():
            if not reserve_attempt():
                break
            restarts = 0
            while not abort_event.is_set():
                device = pick_device()
                client = ApiClient(token=token, device_id=device, domain=domain)

                # ---- start session ----
                sess = None
                start_err: Optional[ApiError] = None
                start_tries = 0
                rotations = 0
                while not abort_event.is_set():
                    try:
                        sess = start_session(client)
                        break
                    except ApiError as err:
                        if err.code == "device_reused" and rotations < 3:
                            rotations += 1
                            device = rotate_device(state, lock, client.device_id or "")
                            client.device_id = device
                            save_session(state_path, state)
                            say(C.yellow("ROTATE"), f"device_reused on start - new device {device[:8]}")
                            continue
                        if err.code == "hourly_limit_reached":
                            with lock:
                                shared["claimed"] -= 1
                            pause_until_hourly_reset(err, "start")
                            start_err = err
                            break
                        if _is_auth_error(err) or err.code in HARD_FATAL_CODES:
                            with lock:
                                if stop["fatal"] is None:
                                    stop["fatal"] = err
                                set_reason(f"stopped: {err.code} - {err.message}")
                            abort_event.set()
                            break
                        if _is_transient(err) and start_tries < 6:
                            start_tries += 1
                            delay = _backoff(start_tries)
                            if args.verbose:
                                say(C.yellow("START RETRY"), f"dev {device[:8]} {err.code} - waiting {delay:.1f}s (try {start_tries}/6)")
                            if abort_event.wait(delay):
                                break
                            continue
                        start_err = err
                        break
                if abort_event.is_set():
                    break
                if sess is None:
                    if start_err is not None and start_err.code != "hourly_limit_reached":
                        handle_fail(device, start_err, "start")
                    break

                # ---- wait out too_fast window ----
                due = due_in(sess, wait_target)
                if args.verbose and due > 0:
                    say(C.dim("WAIT "), f"dev {device[:8]} ready in {due:.1f}s")
                if due > 0 and abort_event.wait(due):
                    break
                if abort_event.is_set():
                    break

                stats, _events = sim.generate(profile)

                # ---- submit play (one in flight; retries; session restarts) ----
                data = None
                perr: Optional[ApiError] = None
                hourly_err: Optional[ApiError] = None
                restart_needed = False
                too_fast = 0
                already = 0
                trans = 0
                prot = 0
                while not abort_event.is_set():
                    try:
                        data = play_session(client, sess, stats, client.device_id or device)
                        break
                    except ApiError as err:
                        if err.code == "hourly_limit_reached":
                            hourly_err = err
                            break
                        if err.code == "session_invalid" and restarts < 2:
                            restarts += 1
                            say(C.yellow("RESTART"), f"dev {device[:8]} session_invalid - starting a fresh session ({restarts}/2)")
                            restart_needed = True
                            break
                        if err.code == "device_reused" and prot < 3:
                            prot += 1
                            device = rotate_device(state, lock, client.device_id or "")
                            client.device_id = device
                            save_session(state_path, state)
                            say(C.yellow("ROTATE"), f"device_reused on play - new device {device[:8]}")
                            continue
                        if err.code == "too_fast" and too_fast < 4:
                            too_fast += 1
                            time.sleep(min(8.0, 1.5 * too_fast))
                            continue
                        if err.code == "already_played" and already < 3:
                            already += 1
                            time.sleep(1.5 + 1.5 * already)
                            continue
                        if _is_transient(err) and trans < 4:
                            trans += 1
                            time.sleep(_backoff(trans))
                            continue
                        perr = err
                        break

                if abort_event.is_set():
                    break
                if hourly_err is not None:
                    with lock:
                        shared["claimed"] -= 1
                    pause_until_hourly_reset(hourly_err, "play")
                    break
                if restart_needed:
                    continue
                if data is None and perr is None:
                    perr = ApiError("aborted", "play loop ended without a response")
                if data is not None:
                    handle_win(client, device, data, stats)
                    break
                if perr is not None:
                    if _is_auth_error(perr) or perr.code in HARD_FATAL_CODES:
                        with lock:
                            if stop["fatal"] is None:
                                stop["fatal"] = perr
                            set_reason(f"stopped: {perr.code} - {perr.message}")
                        abort_event.set()
                        break
                    handle_fail(device, perr, "play")
                    break
    except KeyboardInterrupt:
        with lock:
            set_reason("interrupted (Ctrl+C)")
        abort_event.set()

    # final server truth
    try:
        refresh_home(primary, state)
    except ApiError as ex:
        say(C.yellow("SYNC FAIL"), f"final balance refresh: {ex}")
    save_session(state_path, state)

    with lock:
        wins_now = shared["wins"]
        fails_now = shared["fails"]
        done_now = shared["done"]
        earned_now = shared["earned"]
        fatal_err = stop["fatal"]
    print(C.bold("\nAuto-earn summary"))
    print(f"  reason      : {stop['reason'] or 'finished'}")
    print(f"  wins        : {wins_now}    fails: {fails_now}    attempts: {done_now}")
    print(f"  earned      : +{fmt_num(earned_now)} points")
    print(f"  balance     : {fmt_num(state.get('points'))} points")
    print(f"  devices     : {len(state.get('devices') or [])}  |  workers: 1 sequential")
    print(f"  elapsed     : {time.time() - start_time:.1f}s")
    print(f"  session file: {state_path}")
    if fatal_err is not None:
        print(C.red(f"  FATAL: {fatal_err.code}: {fatal_err.message}"))


def cmd_sim(args: Any, state: dict, state_path: Path) -> None:
    sim = GameSim(state.get("config"), seed=args.seed)
    stats, events = sim.generate(args.profile)
    if args.events:
        print("events:", " ".join(events))
    print("payload:")
    print(json.dumps(stats, indent=2))
    print("\nre-verified by simulator:")
    print(json.dumps(sim.run(events), indent=2))


def cmd_session(args: Any, state: dict, state_path: Path) -> None:
    shown = dict(state)
    if not args.show_token and shown.get("token"):
        tok = shown["token"]
        shown["token"] = tok[:24] + "..." + tok[-6:] if len(tok) > 32 else "***"
    print(f"session file: {state_path}")
    print(json.dumps(shown, indent=2, ensure_ascii=False))


def cmd_devices(args: Any, state: dict, state_path: Path) -> None:
    count = args.count or len(state.get("devices") or []) or DEFAULT_DEVICES
    devices = ensure_device_pool(state, count, reset=getattr(args, "reset", False))
    save_session(state_path, state)
    print(C.bold(f"\nDevice pool ({len(devices)} ids, same account/token on every device)"))
    for i, d in enumerate(devices, 1):
        mark = "  <- default (captured)" if d == state.get("device_id") else ""
        print(f"  {i:>2}. {d}{mark}")
    print(f"  saved to {state_path}")


# --------------------------------------------------------------------------
# interactive menu
# --------------------------------------------------------------------------
def interactive_menu(state: dict, state_path: Path) -> None:
    while True:
        print()
        bal = fmt_num(state.get("points")) if state.get("points") is not None else "?"
        tok = "yes" if state.get("token") else "NO"
        print(C.bold(f"== {APP} v{VERSION} ==  balance={bal}  token={tok}  device={state.get('device_id') or '-'}"))
        print("  1) status")
        print("  2) import HAR capture")
        print("  3) OTP login")
        print("  4) auto earn (continuous)")
        print("  5) play one round")
        print("  6) leaderboard")
        print("  7) show session file")
        print("  8) simulate payload (offline)")
        print("  9) device pool")
        print("  0) exit")
        try:
            choice = input("select> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        try:
            if choice == "1":
                cmd_status(argparse.Namespace(session_file=str(state_path), token=None, device_id=None, json=False), state, state_path)
            elif choice == "2":
                hp = input(f"HAR path [{DEFAULT_HAR_FILE}]: ").strip() or str(DEFAULT_HAR_FILE)
                cmd_import_har(argparse.Namespace(session_file=str(state_path), token=None, device_id=None, har_path=hp, no_save=False), state, state_path)
            elif choice == "3":
                ph = input("phone (leave blank to use saved): ").strip() or None
                cmd_login(argparse.Namespace(session_file=str(state_path), token=None, device_id=None, phone=ph, otp=None), state, state_path)
            elif choice == "4":
                r = input("rounds (blank = unlimited): ").strip()
                d = input(f"devices in rotation [{DEFAULT_DEVICES}]: ").strip() or str(DEFAULT_DEVICES)
                c = input("concurrent workers (blank = all devices): ").strip()
                p = input("profile safe/random [safe]: ").strip() or "safe"
                ns = argparse.Namespace(
                    session_file=str(state_path), token=None, device_id=None, rounds=int(r) if r else None,
                    minutes=None, target_points=None, max_plays=None, devices=int(d),
                    concurrency=int(c) if c else None, batch=None, wait=DEFAULT_WAIT,
                    profile=p, seed=None, refresh_every=5, verbose=True,
                )
                cmd_autoearn(ns, state, state_path)
            elif choice == "5":
                p = input("profile safe/random [safe]: ").strip() or "safe"
                ns = argparse.Namespace(session_file=str(state_path), token=None, device_id=None, profile=p, seed=None, wait=DEFAULT_WAIT)
                cmd_play(ns, state, state_path)
            elif choice == "6":
                per = input("period all/weekly/daily [all]: ").strip() or "all"
                ns = argparse.Namespace(session_file=str(state_path), token=None, device_id=None, period=per, limit=10)
                cmd_leaderboard(ns, state, state_path)
            elif choice == "7":
                cmd_session(argparse.Namespace(session_file=str(state_path), token=None, device_id=None, show_token=False), state, state_path)
            elif choice == "8":
                p = input("profile safe/random/perfect [safe]: ").strip() or "safe"
                cmd_sim(argparse.Namespace(session_file=str(state_path), token=None, device_id=None, profile=p, seed=None, events=True), state, state_path)
            elif choice == "9":
                n = input(f"device count [{DEFAULT_DEVICES}]: ").strip()
                rs = input("regenerate pool? y/N: ").strip().lower() == "y"
                cmd_devices(argparse.Namespace(session_file=str(state_path), token=None, device_id=None, count=int(n) if n else DEFAULT_DEVICES, reset=rs), state, state_path)
            elif choice in ("0", "q", "quit", "exit"):
                return
            else:
                print("unknown choice")
        except Exception as ex:  # keep the menu alive on typos / API errors
            print(C.red(f"error: {ex}"))


# --------------------------------------------------------------------------
# argument parsing / entry point
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--session-file", default=str(DEFAULT_SESSION_FILE), help="path to session.json")
    common.add_argument("--token", default=None, help="override loyalty token")
    common.add_argument("--device-id", default=None, help="override X-Device-Id")

    p = argparse.ArgumentParser(
        prog=APP,
        description="Naturals First 'Santa Catch' auto-earner CLI (HAR import, session save, auto play).",
        parents=[common],
    )
    p.add_argument("--version", action="version", version=f"{APP} {VERSION}")
    sub = p.add_subparsers(dest="command")

    sp = sub.add_parser("import-har", parents=[common], help="extract token/device/endpoints from a HAR capture")
    sp.add_argument("har_path", nargs="?", default=str(DEFAULT_HAR_FILE))
    sp.add_argument("--no-save", action="store_true")

    sp = sub.add_parser("login", parents=[common], help="OTP login (sends OTP, verifies, saves token)")
    sp.add_argument("--phone", default=None)
    sp.add_argument("--otp", default=None)

    sp = sub.add_parser("status", parents=[common], help="show account, points and game status")
    sp.add_argument("--json", action="store_true")

    sp = sub.add_parser("play", parents=[common], help="play one round")
    sp.add_argument("--profile", default="safe", choices=["safe", "random", "perfect"])
    sp.add_argument("--wait", type=float, default=DEFAULT_WAIT)
    sp.add_argument("--seed", type=int, default=None)

    sp = sub.add_parser("autoearn", parents=[common], help="sequential multi-device non-stop auto earn loop with live balance")
    sp.add_argument("--rounds", type=int, default=None, help="number of play attempts (blank = unlimited)")
    sp.add_argument("--minutes", type=float, default=None, help="stop after N minutes")
    sp.add_argument("--target-points", type=float, default=None, help="stop after earning N points this run")
    sp.add_argument("--max-plays", type=int, default=None, help="stop after N successful plays")
    sp.add_argument("--devices", type=int, default=DEFAULT_DEVICES, help=f"device IDs rotated per round, same account on each (default {DEFAULT_DEVICES})")
    sp.add_argument("--concurrency", type=int, default=None, help="accepted for compatibility; backend allows one active session per account so rounds are sequential")
    sp.add_argument("--batch", type=int, default=None, help=argparse.SUPPRESS)
    sp.add_argument("--wait", type=float, default=DEFAULT_WAIT, help=f"minimum seconds after server session timestamp (default {DEFAULT_WAIT:g})")
    sp.add_argument("--profile", default="safe", choices=["safe", "random", "perfect"])
    sp.add_argument("--seed", type=int, default=None)
    sp.add_argument("--refresh-every", type=int, default=5, help="(kept for compatibility; balance now syncs after every win)")
    sp.add_argument("--verbose", action="store_true", default=True)
    sp.add_argument("--quiet", dest="verbose", action="store_false")

    sp = sub.add_parser("devices", parents=[common], help="show/generate the multi-device pool saved in session.json")
    sp.add_argument("--count", type=int, default=None, help=f"pool size (default {DEFAULT_DEVICES})")
    sp.add_argument("--reset", action="store_true", help="generate a fresh pool")

    sp = sub.add_parser("leaderboard", parents=[common], help="show Santa Catch leaderboard")
    sp.add_argument("--period", default="all", choices=["all", "weekly", "daily"])
    sp.add_argument("--limit", type=int, default=10)

    sp = sub.add_parser("sim", parents=[common], help="offline payload simulation")
    sp.add_argument("--profile", default="safe", choices=["safe", "random", "perfect"])
    sp.add_argument("--seed", type=int, default=None)
    sp.add_argument("--events", action="store_true")

    sub.add_parser("session", parents=[common], help="print saved session.json").add_argument("--show-token", action="store_true")

    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_path = Path(args.session_file).resolve() if getattr(args, "session_file", None) else DEFAULT_SESSION_FILE
    state = load_session(state_path)
    if not state:
        state = new_state()
    if getattr(args, "token", None):
        state["token"] = args.token
    if getattr(args, "device_id", None):
        state["device_id"] = args.device_id

    if not args.command:
        if sys.stdin.isatty():
            interactive_menu(state, state_path)
            return 0
        parser.print_help()
        return 0

    dispatch = {
        "import-har": cmd_import_har,
        "login": cmd_login,
        "status": cmd_status,
        "play": cmd_play,
        "autoearn": cmd_autoearn,
        "leaderboard": cmd_leaderboard,
        "sim": cmd_sim,
        "session": cmd_session,
        "devices": cmd_devices,
    }
    try:
        dispatch[args.command](args, state, state_path)
    except ApiError as ex:
        print(C.red(f"API error: {ex}"))
        return 1
    except KeyboardInterrupt:
        print(C.yellow("\ninterrupted"))
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
