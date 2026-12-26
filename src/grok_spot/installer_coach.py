"""Live AI Setup Coach for the NOIC Beacon installer.

Two modes
---------
1. Offline / built-in deterministic coach (zero API key).
2. Live Grok (xAI chat completions) or an optional NOIC coach endpoint.

The coach receives a *sanitized* diagnostic snapshot only. Wi-Fi passwords,
API keys, and personal filesystem paths are stripped before any model call and
never logged. The model may only return a whitelisted ``action_id`` — never a
shell command. The installer engine is the only thing that runs an action.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import Request, urlopen

from grok_spot.installer.engine import SAFE_ACTIONS
from grok_spot.installer.plan import MODEL
from grok_spot.installer.probe import HOLD_BOOT_HINT

REDACT = "***"
XAI_CHAT_URL = "https://api.x.ai/v1/chat/completions"
DEFAULT_MODEL = os.environ.get("NOIC_COACH_MODEL", "grok-3")

ALLOWED_SNAPSHOT_KEYS = frozenset(
    {
        "os",
        "platform",
        "step",
        "step_name",
        "flash_stage",
        "device_kind",
        "vid",
        "pid",
        "boot_mode",
        "error_code",
        "retry_count",
        "waiver_accepted",
        "dry_run",
        "driver_ok",
        "serial_busy",
        "last_action",
        "stage_status",
    }
)

SECRET_KEY_RE = re.compile(
    r"(api[_-]?key|xai[_-]?api[_-]?key|xai[_-]?key|authorization|wifi[_-]?psk|"
    r"wifi[_-]?password|password|psk|ha[_-]?token|token|secret|bearer|ssid)",
    re.I,
)
SECRET_VALUE_RE = re.compile(
    r"(?:xai-|sk-|Bearer\s+)[A-Za-z0-9_\-]{8,}",
    re.I,
)
HOME_PATH_RE = re.compile(
    r"(?:/Users/[^/\s]+|/home/[^/\s]+|C:\\Users\\[^\\\s]+|~(?:/[^\s]+)?)",
    re.I,
)
ASSIGNMENT_RE = re.compile(
    r"(?i)(xai_api_key|api_key|wifi_psk|wifi_password|password|psk|ha_token)\s*[:=]\s*\S+"
)

SYSTEM_PROMPT = """You are the NOIC Beacon setup coach for complete beginners flashing a 1st-gen Amazon Echo Spot (model VN94DQ, NOT the 2024 Echo Spot).

Rules you must follow:
- Reply with JSON only: {"say": "one or two friendly beginner sentences", "action_id": "<id or null>"}
- action_id MUST be one of: """ + ", ".join(sorted(SAFE_ACTIONS)) + """
- NEVER include shell commands, fastboot/adb flags, Python, paths, Wi-Fi passwords, or API keys.
- NEVER invent a flash procedure. The installer already has hardcoded safe stages.
- Explain the live diagnostic snapshot in plain English.
- If you are unsure, tell them to hold Mute + Volume Down for 5 seconds and wait for the green card.
"""


class SnapshotUnsafe(ValueError):
    """Sanitizer refused to send this payload to a model."""


def redact_text(text: str | None) -> str:
    if not text:
        return ""
    out = ASSIGNMENT_RE.sub(lambda m: m.group(1) + "=***", str(text))
    out = SECRET_VALUE_RE.sub(REDACT, out)
    out = HOME_PATH_RE.sub(REDACT, out)
    return out


def sanitize_user_message(text: str | None, extra_secrets: list[str] | tuple[str, ...] = ()) -> str:
    out = redact_text(text)
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, REDACT)
    return out[:500]


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if SECRET_KEY_RE.search(str(key)):
                continue
            cleaned[str(key)] = _sanitize_value(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return REDACT


def sanitize_snapshot(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Drop unknown keys, secret-shaped fields, home paths, and key material."""
    if not isinstance(raw, dict):
        return {"os": "unknown", "step": 0, "device_kind": "none", "retry_count": 0}
    out: dict[str, Any] = {}
    for key in ALLOWED_SNAPSHOT_KEYS:
        if key in raw:
            out[key] = _sanitize_value(raw[key])
    assert_snapshot_safe(out)
    return out


def snapshot_leaks(payload: Any) -> list[str]:
    """Return human-readable leak descriptions (empty means safe)."""
    leaks: list[str] = []
    blob = json.dumps(payload, default=str)
    if SECRET_VALUE_RE.search(blob):
        leaks.append("secret_value")
    if HOME_PATH_RE.search(blob):
        leaks.append("home_path")
    if ASSIGNMENT_RE.search(blob):
        leaks.append("secret_assignment")
    if isinstance(payload, dict):
        for key in payload:
            if SECRET_KEY_RE.search(str(key)) and str(key) not in ALLOWED_SNAPSHOT_KEYS:
                leaks.append(f"key:{key}")
    return leaks


def assert_snapshot_safe(payload: dict[str, Any]) -> None:
    leaks = snapshot_leaks(payload)
    if leaks:
        raise SnapshotUnsafe("refusing to send snapshot to coach: " + ",".join(leaks))
    extra = set(payload) - ALLOWED_SNAPSHOT_KEYS
    if extra:
        raise SnapshotUnsafe("unknown coach keys: " + ",".join(sorted(extra)))


def whitelist_action(action_id: str | None) -> str | None:
    if not action_id:
        return None
    ident = str(action_id).strip()
    if ident in SAFE_ACTIONS:
        return ident
    return None


# ----- offline rule table (top 15 real failure modes) -------------------------

FailureMatch = Callable[[dict[str, Any]], bool]


def _ec(snapshot: dict[str, Any], *codes: str) -> bool:
    return snapshot.get("error_code") in codes


FAILURE_MODES: list[dict[str, Any]] = [
    {
        "id": "waiver_blocked",
        "match": lambda s: s.get("step") in {2, "flash"} and not s.get("waiver_accepted"),
        "say": (
            "Flash and unlock stay locked until you tick the DIY waiver on Step 0. "
            "Read https://noicsurvival.com/terms, then check the box — no terminal needed."
        ),
        "action_id": "open_terms",
    },
    {
        "id": "wrong_spot",
        "match": lambda s: s.get("error_code") == "wrong_model_2024_spot",
        "say": (
            f"This installer only supports the 2017 Echo Spot, model {MODEL}. "
            "Flip the unit over — if you see anything else (including the 2024 Echo Spot), stop. Do not flash it."
        ),
        "action_id": "confirm_vn94dq",
    },
    {
        "id": "charge_only",
        "match": lambda s: s.get("device_kind") == "charge_only" or _ec(s, "charge_only"),
        "say": (
            "USB is not carrying data. That usually means a charge-only Micro-USB cable. "
            "Grab a data cable, skip hubs, and plug into a rear port."
        ),
        "action_id": "check_cable",
    },
    {
        "id": "windows_driver",
        "match": lambda s: s.get("os") == "windows" and s.get("driver_ok") is False or _ec(s, "windows_driver"),
        "say": (
            "Windows often hides MediaTek BootROM as an unknown USB device. "
            "Install the MediaTek Preloader / VCOM (WinUSB) driver in Device Manager, then replug."
        ),
        "action_id": "check_windows_driver",
    },
    {
        "id": "serial_busy",
        "match": lambda s: bool(s.get("serial_busy")) or _ec(s, "serial_busy"),
        "say": (
            "Something else is using the Spot's serial port. Close any serial monitor, "
            "Arduino IDE, or putty window, unplug, wait three seconds, and plug back in."
        ),
        "action_id": "check_serial_lock",
    },
    {
        "id": "usb_hub",
        "match": lambda s: _ec(s, "usb_hub"),
        "say": (
            "BootROM hates USB hubs and docks. Plug the Micro-USB cable straight into the computer."
        ),
        "action_id": "unplug_hub",
    },
    {
        "id": "usb3_brom",
        "match": lambda s: _ec(s, "usb3_brom"),
        "say": (
            "MediaTek 0e8d:0003 is flaky on blue USB 3 ports. Move to a USB 2 port and try again."
        ),
        "action_id": "use_usb2_port",
    },
    {
        "id": "not_boot_mode",
        "match": lambda s: _ec(s, "not_boot_mode", "no_device")
        or (
            s.get("error_code") in {None, "not_boot_mode", "no_device"}
            and s.get("device_kind") in {"none", "adb"}
            and s.get("step") in {1, 2, "detect", "flash"}
        ),
        "say": (
            HOLD_BOOT_HINT + ". The big card turns green the instant BootROM or fastboot appears."
        ),
        "action_id": "hold_boot_buttons",
    },
    {
        "id": "already_techo5",
        "match": lambda s: s.get("device_kind") == "techo5"
        and s.get("error_code") in {None, "", "already_techo5"},
        "say": (
            "This Spot already speaks TECHO5 USB serial, so unlock is done. "
            "You can skip ahead to deploy / Wi-Fi — existing .env, config.yaml, and grok-spot.db stay put."
        ),
        "action_id": "retry_stage",
    },
    {
        "id": "tools_missing",
        "match": lambda s: _ec(s, "tools_missing"),
        "say": (
            "The computer does not see adb/fastboot yet. The wizard still works in simulation. "
            "For a live flash, install Android platform-tools, then hit Retry probe."
        ),
        "action_id": "retry_probe",
    },
    {
        "id": "backup_missing",
        "match": lambda s: _ec(s, "backup_missing"),
        "say": (
            "There is no automatic backup to restore yet. Run Step 2 backup first "
            "(it saves under backups/<serial>/ on this computer, never into git)."
        ),
        "action_id": "retry_stage",
    },
    {
        "id": "adb_unauthorized",
        "match": lambda s: _ec(s, "adb_unauthorized"),
        "say": (
            "The Spot is asking you to authorize USB debugging. Tap Allow on the round screen, then Retry probe."
        ),
        "action_id": "retry_probe",
    },
    {
        "id": "disconnected",
        "match": lambda s: _ec(s, "disconnected", "stage_failed") and (s.get("retry_count") or 0) >= 1,
        "say": (
            "USB dropped mid-step. Unplug, wait three seconds, replug, hold Mute + Volume Down, then Retry."
        ),
        "action_id": "retry_probe",
    },
    {
        "id": "wifi_5ghz",
        "match": lambda s: _ec(s, "wifi_5ghz"),
        "say": (
            "The 2017 Spot is 2.4 GHz only. 5 GHz names will never connect. Pick the 2.4 GHz SSID."
        ),
        "action_id": "wifi_use_24ghz",
    },
    {
        "id": "firewall_8742",
        "match": lambda s: _ec(s, "firewall_8742"),
        "say": (
            "The Beacon is up but this computer cannot reach http://noic-beacon.local:8742/status. "
            "Same 2.4 GHz Wi-Fi, and allow TCP 8742/8743 on the firewall."
        ),
        "action_id": "check_firewall_8742",
    },
]


def offline_coach(snapshot: dict[str, Any], message: str = "") -> dict[str, Any]:
    clean = sanitize_snapshot(snapshot)
    note = sanitize_user_message(message).lower()
    if "2024" in note or "new spot" in note:
        mode = next(m for m in FAILURE_MODES if m["id"] == "wrong_spot")
        return _reply(mode, source="offline")
    if "5ghz" in note or "5 ghz" in note or "5 gHz" in note.replace("ghz", "ghz"):
        mode = next(m for m in FAILURE_MODES if m["id"] == "wifi_5ghz")
        return _reply(mode, source="offline")
    for mode in FAILURE_MODES:
        try:
            matched = bool(mode["match"](clean))
        except Exception:  # noqa: BLE001
            matched = False
        if matched:
            return _reply(mode, source="offline")
    return {
        "ok": True,
        "source": "offline",
        "mode_id": "generic",
        "say": (
            "You're doing fine. Confirm the bottom label says VN94DQ, use a Micro-USB data cable, "
            "and " + HOLD_BOOT_HINT.lower() + ". I will never run a terminal command for you."
        ),
        "action_id": "retry_probe" if clean.get("device_kind") in {"none", "charge_only", "adb"} else None,
        "actions": sorted(SAFE_ACTIONS),
    }


def _reply(mode: dict[str, Any], *, source: str) -> dict[str, Any]:
    return {
        "ok": True,
        "source": source,
        "mode_id": mode["id"],
        "say": mode["say"],
        "action_id": whitelist_action(mode.get("action_id")),
        "actions": sorted(SAFE_ACTIONS),
    }


def grok_coach(
    snapshot: dict[str, Any],
    message: str = "",
    *,
    api_key: str | None = None,
    endpoint: str | None = None,
    model: str | None = None,
    opener: Callable[..., Any] | None = None,
    extra_secrets: list[str] | tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Call xAI or a NOIC coach endpoint. Returns None on failure (caller falls back)."""
    clean = sanitize_snapshot(snapshot)
    user_text = sanitize_user_message(message, extra_secrets=extra_secrets)
    url = endpoint or os.environ.get("NOIC_COACH_URL") or XAI_CHAT_URL
    key = api_key or os.environ.get("NOIC_COACH_KEY") or os.environ.get("XAI_COACH_KEY") or ""
    body: dict[str, Any]
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if url.rstrip("/") == XAI_CHAT_URL.rstrip("/") or "api.x.ai" in url:
        if not key:
            return None
        headers["Authorization"] = "Bearer " + key
        body = {
            "model": model or DEFAULT_MODEL,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps({"snapshot": clean, "message": user_text}, separators=(",", ":")),
                },
            ],
        }
    else:
        body = {"snapshot": clean, "message": user_text}
        if key:
            headers["Authorization"] = "Bearer " + key
    raw_body = json.dumps(body).encode("utf-8")
    # Defense: the outbound JSON must not contain leftover secrets from the snapshot.
    assert_snapshot_safe(clean)
    if snapshot_leaks(json.loads(raw_body.decode("utf-8")).get("snapshot") or clean):
        raise SnapshotUnsafe("outbound coach body leaked")
    fetch = opener or urlopen
    request = Request(url, data=raw_body, headers=headers, method="POST")
    try:
        with fetch(request, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (URLError, OSError, TimeoutError, json.JSONDecodeError, SnapshotUnsafe):
        return None
    parsed = _parse_model_payload(payload)
    if parsed is None:
        return None
    say = redact_text(str(parsed.get("say") or "")).strip()
    if not say:
        return None
    # Drop anything that looks like a command.
    if re.search(r"\b(fastboot|adb|sudo|powershell|bash|curl|rm\s+-rf)\b", say, re.I):
        say = "I can only talk in plain English. Use the Auto-Fix button for the safe next step."
    action = whitelist_action(parsed.get("action_id"))
    if parsed.get("command") or parsed.get("shell") or parsed.get("cmd"):
        action = None
    return {
        "ok": True,
        "source": "grok",
        "mode_id": "live",
        "say": say[:400],
        "action_id": action,
        "actions": sorted(SAFE_ACTIONS),
    }


def _parse_model_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    if "say" in payload:
        return payload
    # xAI / OpenAI-style
    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        content = payload.get("reply") or payload.get("content") or ""
    if isinstance(content, list):
        content = "".join(str(part.get("text") or part) for part in content)
    text = str(content).strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {"say": text, "action_id": None} if text else None
    return parsed if isinstance(parsed, dict) else None


def coach_turn(
    snapshot: dict[str, Any],
    message: str = "",
    *,
    api_key: str | None = None,
    endpoint: str | None = None,
    opener: Callable[..., Any] | None = None,
    extra_secrets: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Public entry used by ``/api/coach``. Always returns a safe offline fallback."""
    clean = sanitize_snapshot(snapshot)
    live = None
    if api_key or endpoint or os.environ.get("NOIC_COACH_URL") or os.environ.get("NOIC_COACH_KEY"):
        live = grok_coach(
            clean,
            message,
            api_key=api_key,
            endpoint=endpoint,
            opener=opener,
            extra_secrets=extra_secrets,
        )
    if live:
        return live
    return offline_coach(clean, sanitize_user_message(message, extra_secrets=extra_secrets))


def failure_mode_ids() -> list[str]:
    return [str(item["id"]) for item in FAILURE_MODES]
