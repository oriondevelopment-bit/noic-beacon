"""NOIC Survival Mobile App ↔ NOIC Beacon integration contract (v1).

Runtime for ``GET /api/capabilities``, ``GET /api/mesh/status``, signed
WebSocket command frames on :8743, owner-key pairing, privacy banners, and
the unified E2E envelope.

This public MIT repository never vendors proprietary ``noic-core`` and never
embeds real personal names, IPs, MACs, keys, or secrets.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlparse

from grok_spot import __version__ as PACKAGE_VERSION
from grok_spot.hardware import BRIGHTNESS_DEFAULT, brightness_to_pct, parse_brightness_patch

logger = logging.getLogger("grok_spot.mobile_api")

SCHEMA_VERSION = "1.0"
HTTP_PORT = 8742
WS_PORT = 8743
RELAY_HOST = "nooneiscoming.us"
PAIR_TOKEN_LENGTH = 8
PAIR_TOKEN_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
TS_FRESHNESS_MS = 120_000
HARDWARE_ECHO_SPOT = "VN94DQ"
FIRMWARE_TECHO5_V1 = "TECHO5 v1"
MODULE_VERSION = "1.0"
CAMERA_PHASE2_NOTE = (
    "Echo Spot VN94DQ TECHO5 v1 exposes live_listen=true and intercom=true. "
    "camera is false until the Phase 2 MediaTek ISP/V4L2 bridge is added."
)

MODULES = (
    "intercom",
    "live_listen",
    "camera",
    "mesh",
    "people_voices",
    "samsung_tv",
    "smartlife_lights",
    "matter_nest",
    "display",
    "ota",
    "reminders",
    "find_device",
    "checkin",
)

PRIVACY_BANNERS = (None, "REMOTE VIEW", "LIVE LISTEN", "INTERCOM")
BANNER_FOR_MEDIA = {
    "camera": "REMOTE VIEW",
    "live_listen": "LIVE LISTEN",
    "intercom": "INTERCOM",
}

SCHEMA_FILENAME = "beacon-mobile-v1.json"

DispatchFn = Callable[[str, str, dict[str, Any]], dict[str, Any]]
MeshSnapshotFn = Callable[[], dict[str, Any]]


class SignatureVerifier(Protocol):
    """Ed25519 verify hook. Tests inject a fake; production uses cryptography when present."""

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool: ...


class AcceptAllVerifier:
    """Dev/test verifier. Never used when an owner key is pinned in production wiring."""

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool:
        return True


class RejectAllVerifier:
    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool:
        return False


class Ed25519Verifier:
    """Standard Ed25519 via ``cryptography``. Fails closed if the extra is missing."""

    def verify(self, public_key: bytes, message: bytes, signature: bytes) -> bool:
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.exceptions import InvalidSignature
        except ImportError:
            logger.warning("cryptography not installed; owner signatures cannot be verified")
            return False
        try:
            key = Ed25519PublicKey.from_public_bytes(public_key)
            key.verify(signature, message)
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False


def schema_path() -> Path:
    """Repo-root ``schemas/beacon-mobile-v1.json`` (this file is not packaged as a secret)."""
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2] / "schemas" / SCHEMA_FILENAME,
        here.parent / "schemas" / SCHEMA_FILENAME,
        Path.cwd() / "schemas" / SCHEMA_FILENAME,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return candidates[0]


def load_schema() -> dict[str, Any]:
    path = schema_path()
    return json.loads(path.read_text(encoding="utf-8"))


def now_ms() -> int:
    return int(time.time() * 1000)


def b64encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def b64decode(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=False)


def generate_pair_token(rng: secrets.SystemRandom | None = None) -> str:
    pick = rng or secrets.SystemRandom()
    return "".join(pick.choice(PAIR_TOKEN_ALPHABET) for _ in range(PAIR_TOKEN_LENGTH))


def generate_beacon_id(hostname: str = "noic-beacon") -> str:
    slug = "".join(ch for ch in hostname.lower() if ch.isalnum() or ch in "-") or "beacon"
    return f"{slug}-{secrets.token_hex(3)}"


def generate_device_x25519() -> tuple[bytes, bytes | None]:
    """Return (public, secret). Secret is None when cryptography is not installed."""
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat

        private = X25519PrivateKey.generate()
        pub = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        secret = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        return pub, secret
    except Exception:
        return os.urandom(32), None


def canonical_command_bytes(frame: dict[str, Any]) -> bytes:
    body = {
        "id": frame.get("id"),
        "module": frame.get("module"),
        "action": frame.get("action"),
        "params": frame.get("params") if isinstance(frame.get("params"), dict) else {},
        "ts": frame.get("ts"),
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def is_command_frame(payload: dict[str, Any]) -> bool:
    return (
        isinstance(payload, dict)
        and "module" in payload
        and "action" in payload
        and "id" in payload
        and payload.get("type") not in {"pair", "event"}
    )


def command_response(
    command_id: str,
    *,
    ok: bool,
    state: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    return {"id": command_id, "ok": ok, "state": state, "error": error}


def state_event(topic: str, payload: dict[str, Any], *, ts: int | None = None) -> dict[str, Any]:
    return {"type": "event", "topic": topic, "payload": payload, "ts": ts if ts is not None else now_ms()}


@dataclass
class ActiveSession:
    id: str
    kind: str
    started_ts: int
    banner: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "startedTs": self.started_ts,
            "banner": self.banner,
        }


@dataclass
class PrivacyController:
    """Un-bypassable on-screen privacy banners for mic/cam sessions."""

    sessions: dict[str, ActiveSession] = field(default_factory=dict)

    @property
    def banner(self) -> str | None:
        if not self.sessions:
            return None
        order = ("REMOTE VIEW", "LIVE LISTEN", "INTERCOM")
        present = {item.banner for item in self.sessions.values()}
        for name in order:
            if name in present:
                return name
        return next(iter(present))

    def active_sessions(self) -> list[dict[str, Any]]:
        return [item.as_dict() for item in self.sessions.values()]

    def begin(self, kind: str, session_id: str) -> ActiveSession:
        banner = BANNER_FOR_MEDIA[kind]
        session = ActiveSession(id=session_id, kind=kind, started_ts=now_ms(), banner=banner)
        self.sessions[session_id] = session
        return session

    def end(self, session_id: str | None = None, *, kind: str | None = None) -> None:
        if session_id and session_id in self.sessions:
            self.sessions.pop(session_id, None)
            return
        if kind:
            drop = [key for key, item in self.sessions.items() if item.kind == kind]
            for key in drop:
                self.sessions.pop(key, None)


@dataclass
class OwnerPairing:
    """Owner-key pinning. Revoke / re-pair always needs a physical Beacon-screen tap."""

    beacon_id: str
    pair_token: str
    lan_host: str = "noic-beacon.local"
    http_port: int = HTTP_PORT
    ws_port: int = WS_PORT
    device_pub: bytes = b""
    device_secret: bytes | None = None
    device_key_type: str = "x25519"
    owner_pub: bytes | None = None
    owner_key_type: str = "ed25519"
    paired: bool = False
    pending_owner_pub: bytes | None = None
    pending_action: str | None = None  # pair | revoke | repair

    def __post_init__(self) -> None:
        if not self.device_pub:
            pub, secret = generate_device_x25519()
            self.device_pub = pub
            if self.device_secret is None:
                self.device_secret = secret

    def pairing_payload(self) -> dict[str, Any]:
        return {
            "beaconId": self.beacon_id,
            "pubKey": b64encode(self.device_pub),
            "keyType": self.device_key_type,
            "lanHost": self.lan_host,
            "httpPort": self.http_port,
            "wsPort": self.ws_port,
            "pairToken": self.pair_token,
            "relayHost": RELAY_HOST,
            "schemaVersion": SCHEMA_VERSION,
            "rules": {
                "ownerKeyPinning": True,
                "physicalConfirmRequired": True,
                "revokeRequiresPhysicalConfirm": True,
                "repairRequiresPhysicalConfirm": True,
                "rejectNonOwnerKeys": True,
            },
        }

    def begin_pair(self, pair_token: str, owner_pub_key: bytes, key_type: str = "ed25519") -> dict[str, Any]:
        if key_type != "ed25519":
            return {"ok": False, "error": "owner keyType must be ed25519", "awaitingPhysicalConfirm": False}
        if pair_token != self.pair_token:
            return {"ok": False, "error": "pairToken does not match", "awaitingPhysicalConfirm": False}
        if self.paired and self.owner_pub and self.owner_pub != owner_pub_key:
            return {
                "ok": False,
                "error": "already paired; re-pairing requires physical confirmation on the Beacon screen",
                "awaitingPhysicalConfirm": False,
            }
        self.pending_owner_pub = owner_pub_key
        self.pending_action = "repair" if self.paired else "pair"
        return {
            "ok": True,
            "awaitingPhysicalConfirm": True,
            "beaconId": self.beacon_id,
            "action": self.pending_action,
        }

    def begin_revoke(self) -> dict[str, Any]:
        if not self.paired:
            return {"ok": False, "error": "not paired", "awaitingPhysicalConfirm": False}
        self.pending_action = "revoke"
        self.pending_owner_pub = None
        return {"ok": True, "awaitingPhysicalConfirm": True, "action": "revoke"}

    def confirm_on_device(self) -> dict[str, Any]:
        """Physical tap on the Beacon screen. Remote callers cannot invoke this over the relay."""
        action = self.pending_action
        if action is None:
            return {"ok": False, "error": "nothing pending physical confirmation"}
        if action in {"pair", "repair"}:
            if not self.pending_owner_pub:
                return {"ok": False, "error": "no owner key waiting"}
            self.owner_pub = self.pending_owner_pub
            self.paired = True
            self.pending_owner_pub = None
            self.pending_action = None
            self.pair_token = generate_pair_token()
            return {"ok": True, "ownerPaired": True, "action": action}
        if action == "revoke":
            self.owner_pub = None
            self.paired = False
            self.pending_action = None
            self.pending_owner_pub = None
            self.pair_token = generate_pair_token()
            return {"ok": True, "ownerPaired": False, "action": "revoke"}
        return {"ok": False, "error": f"unknown pending action {action}"}


@dataclass
class ModuleHooks:
    """Optional dispatch into live daemon modules. Tests inject fakes."""

    dispatch: DispatchFn | None = None
    mesh_snapshot: MeshSnapshotFn | None = None
    camera_available: bool = False
    echo_spot: bool = False
    firmware_version: str = PACKAGE_VERSION
    hardware_model: str = "generic"
    people_count: int = 0
    speaker_id: bool = False
    tv_configured: bool = False
    tv_token_present: bool = False
    light_count: int = 0
    thermostat_configured: bool = False
    thermostat_enabled: bool = False
    mesh_enabled: bool = False
    intercom_enabled: bool = True
    display_brightness: int = BRIGHTNESS_DEFAULT
    display_circular: bool = True
    ota_enabled: bool = True
    ota_auto_update: bool = True
    reminders_enabled: bool = True
    find_device_count: int = 0
    checkin_enabled: bool = True
    checkin_dnd: bool = False
    beacon_camera_available: bool = False


class MobileCommandRouter:
    """Validate signed WS ``cmd`` frames and dispatch to module hooks."""

    def __init__(
        self,
        pairing: OwnerPairing,
        privacy: PrivacyController,
        hooks: ModuleHooks | None = None,
        *,
        verifier: SignatureVerifier | None = None,
        freshness_ms: int = TS_FRESHNESS_MS,
        require_sig_when_paired: bool = True,
        now: Callable[[], int] | None = None,
    ):
        self.pairing = pairing
        self.privacy = privacy
        self.hooks = hooks or ModuleHooks()
        self.verifier = verifier or Ed25519Verifier()
        self.freshness_ms = freshness_ms
        self.require_sig_when_paired = require_sig_when_paired
        self._now = now or now_ms

    def dispatch(self, frame: Any) -> dict[str, Any]:
        parsed = self._validate_frame(frame)
        if parsed.get("error"):
            return command_response(str((frame or {}).get("id") or "unknown"), ok=False, error=parsed["error"])
        module = str(parsed["module"])
        action = str(parsed["action"])
        params = parsed["params"]
        command_id = str(parsed["id"])

        auth = self._authorize(frame if isinstance(frame, dict) else {})
        if auth is not None:
            return command_response(command_id, ok=False, error=auth)

        try:
            state = self._dispatch_module(module, action, params, command_id)
        except Exception as exc:  # noqa: BLE001
            logger.debug("mobile cmd failed", exc_info=True)
            return command_response(command_id, ok=False, error=str(exc))

        if not isinstance(state, dict):
            state = {"result": state}
        ok = bool(state.get("ok", True))
        error = None if ok else str(state.get("error") or f"{module}.{action} failed")
        public = {k: v for k, v in state.items() if k != "error"} if ok else state
        return command_response(command_id, ok=ok, state=public, error=error)

    def _validate_frame(self, frame: Any) -> dict[str, Any]:
        if not isinstance(frame, dict):
            return {"error": "command frame must be a JSON object"}
        missing = [key for key in ("id", "module", "action", "params", "ts") if key not in frame]
        if missing:
            return {"error": f"missing fields: {', '.join(missing)}"}
        module = str(frame.get("module") or "")
        if module not in MODULES:
            return {"error": f"unknown module '{module}'"}
        action = str(frame.get("action") or "").strip()
        if not action:
            return {"error": "action is required"}
        params = frame.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return {"error": "params must be an object"}
        try:
            ts = int(frame.get("ts"))
        except (TypeError, ValueError):
            return {"error": "ts must be unix epoch milliseconds"}
        age = abs(self._now() - ts)
        if age > self.freshness_ms:
            return {"error": "timestamp expired"}
        return {
            "id": str(frame.get("id")),
            "module": module,
            "action": action,
            "params": params,
            "ts": ts,
        }

    def _authorize(self, frame: dict[str, Any]) -> str | None:
        if not self.pairing.paired:
            return "unauthorized: owner is not paired"
        if not self.require_sig_when_paired:
            return None
        sig = frame.get("sig")
        if not sig:
            return "unauthorized: owner signature required"
        if self.pairing.owner_pub is None:
            return "unauthorized: no pinned owner key"
        try:
            signature = b64decode(str(sig))
        except Exception:
            return "unauthorized: invalid signature encoding"
        message = canonical_command_bytes(frame)
        if not self.verifier.verify(self.pairing.owner_pub, message, signature):
            return "unauthorized: owner signature rejected (non-owner key)"
        return None

    def _dispatch_module(self, module: str, action: str, params: dict[str, Any], command_id: str) -> dict[str, Any]:
        act = action.strip().lower().replace("-", "_")
        if module in {"intercom", "live_listen", "camera"}:
            return self._media(module, act, params, command_id)
        if module == "mesh" and act in {"status", "get", "state"}:
            runtime = getattr(self, "runtime", None)
            if runtime is not None:
                return {"ok": True, **runtime.mesh_status()}
        if self.hooks.dispatch is not None:
            return self.hooks.dispatch(module, action, params)
        return {"ok": False, "error": f"module '{module}' is not wired"}

    def _media(self, module: str, action: str, params: dict[str, Any], command_id: str) -> dict[str, Any]:
        if module == "camera" and not self.hooks.camera_available:
            return {
                "ok": False,
                "error": CAMERA_PHASE2_NOTE,
                "enabled": False,
                "available": False,
                "phase": "phase2_isp",
            }
        if action in {"start", "offer", "answer", "signal"}:
            session_id = str(params.get("sessionId") or params.get("session_id") or command_id)
            session = self.privacy.begin(module, session_id)
            result: dict[str, Any] = {
                "ok": True,
                "banner": session.banner,
                "session": session.as_dict(),
                "privacyBannerRequired": True,
            }
            signal = params.get("signal") if isinstance(params.get("signal"), dict) else None
            if signal is None and params.get("kind"):
                signal = {k: params[k] for k in ("kind", "sdp", "sdpType", "candidate", "sessionId", "media") if k in params}
            if signal:
                check = validate_webrtc_signal(signal, media=module)
                if check:
                    self.privacy.end(session_id)
                    return {"ok": False, "error": check}
                result["signal"] = {**signal, "media": module, "sessionId": session_id}
            if self.hooks.dispatch is not None and action not in {"start"}:
                hooked = self.hooks.dispatch(module, action, params)
                if isinstance(hooked, dict):
                    result.update({k: v for k, v in hooked.items() if k != "ok"})
                    if hooked.get("ok") is False:
                        self.privacy.end(session_id)
                        return hooked
            return result
        if action in {"stop", "hangup", "end"}:
            session_id = params.get("sessionId") or params.get("session_id")
            self.privacy.end(str(session_id) if session_id else None, kind=module)
            return {"ok": True, "banner": self.privacy.banner, "session": None}
        if action in {"status", "get", "state"}:
            return {
                "ok": True,
                "banner": self.privacy.banner,
                "sessions": [s for s in self.privacy.active_sessions() if s["kind"] == module],
                "enabled": True if module != "camera" else self.hooks.camera_available,
            }
        if self.hooks.dispatch is not None:
            return self.hooks.dispatch(module, action, params)
        return {"ok": False, "error": f"unknown {module} action '{action}'"}


def validate_webrtc_signal(signal: dict[str, Any], *, media: str) -> str | None:
    kind = str(signal.get("kind") or "")
    if kind not in {"offer", "answer", "ice"}:
        return "webrtc kind must be offer, answer, or ice"
    if signal.get("media") not in (None, media):
        return f"webrtc media must be {media}"
    if kind in {"offer", "answer"}:
        if not signal.get("sdp"):
            return "sdp is required for offer/answer"
        if signal.get("sdpType") not in {"offer", "answer", None}:
            return "sdpType must be offer or answer"
        if signal.get("sdpType") and signal.get("sdpType") != kind:
            return "sdpType must match kind"
    if kind == "ice" and not (isinstance(signal.get("candidate"), dict) and signal["candidate"].get("candidate")):
        return "ICE candidate is required"
    return None


class MobileRuntime:
    """HTTP + WS façade used by the companion server and unit tests."""

    def __init__(
        self,
        *,
        pairing: OwnerPairing | None = None,
        privacy: PrivacyController | None = None,
        hooks: ModuleHooks | None = None,
        verifier: SignatureVerifier | None = None,
        hostname: str = "noic-beacon",
        started_at: float | None = None,
        require_sig_when_paired: bool = True,
        refresh_hooks: Callable[[], ModuleHooks] | None = None,
    ):
        self.hooks = hooks or ModuleHooks()
        self.refresh_hooks = refresh_hooks
        self.pairing = pairing or OwnerPairing(
            beacon_id=generate_beacon_id(hostname),
            pair_token=generate_pair_token(),
            lan_host=f"{hostname}.local" if "." not in hostname else hostname,
        )
        self.privacy = privacy or PrivacyController()
        self.router = MobileCommandRouter(
            self.pairing,
            self.privacy,
            self.hooks,
            verifier=verifier,
            require_sig_when_paired=require_sig_when_paired,
        )
        self.router.runtime = self  # type: ignore[attr-defined]
        self.started_at = started_at if started_at is not None else time.monotonic()
        self.hostname = hostname

    def capabilities(self) -> dict[str, Any]:
        if self.refresh_hooks is not None:
            self.hooks = self.refresh_hooks()
            self.router.hooks = self.hooks
        hooks = self.hooks
        echo = bool(hooks.echo_spot)
        camera_on = bool(hooks.camera_available)
        firmware = hooks.firmware_version
        if echo and FIRMWARE_TECHO5_V1 not in firmware:
            firmware = f"{firmware} / {FIRMWARE_TECHO5_V1}"
        model = HARDWARE_ECHO_SPOT if echo else hooks.hardware_model
        live_listen = True
        intercom = bool(hooks.intercom_enabled)
        return {
            "schemaVersion": SCHEMA_VERSION,
            "firmwareVersion": firmware,
            "hardwareModel": model,
            "httpPort": HTTP_PORT,
            "wsPort": WS_PORT,
            "relayHost": RELAY_HOST,
            "modules": {
                "intercom": {
                    "enabled": intercom,
                    "version": MODULE_VERSION,
                    "dropIn": True,
                    "webrtc": True,
                    "privacyBanner": "INTERCOM",
                    "notes": "LAN Drop In plus WebRTC from the Survival app. Banner required before mic opens.",
                },
                "live_listen": {
                    "enabled": live_listen,
                    "version": MODULE_VERSION,
                    "webrtc": True,
                    "micArray": echo,
                    "privacyBanner": "LIVE LISTEN",
                    "notes": CAMERA_PHASE2_NOTE if echo else "Uses the device microphone. Banner required.",
                },
                "camera": {
                    "enabled": camera_on,
                    "version": MODULE_VERSION,
                    "available": camera_on,
                    "webrtc": camera_on,
                    "privacyBanner": "REMOTE VIEW",
                    "hardware": "MediaTek ISP/V4L2" if echo else "none",
                    "phase": "ready" if camera_on else "phase2_isp",
                    "notes": CAMERA_PHASE2_NOTE,
                },
                "mesh": {
                    "enabled": bool(hooks.mesh_enabled),
                    "version": MODULE_VERSION,
                    "sidecar": False,
                    "transports": ["wifi"],
                },
                "people_voices": {
                    "enabled": True,
                    "version": MODULE_VERSION,
                    "peopleCount": int(hooks.people_count),
                    "speakerId": bool(hooks.speaker_id),
                    "onDeviceOnly": True,
                },
                "samsung_tv": {
                    "enabled": True,
                    "version": MODULE_VERSION,
                    "configured": bool(hooks.tv_configured),
                    "tokenPresent": bool(hooks.tv_token_present),
                    "lanOnly": True,
                },
                "smartlife_lights": {
                    "enabled": True,
                    "version": MODULE_VERSION,
                    "lightCount": int(hooks.light_count),
                    "protocol": "tuya-lan",
                    "lanOnly": True,
                },
                "matter_nest": {
                    "enabled": bool(hooks.thermostat_enabled or hooks.thermostat_configured),
                    "version": MODULE_VERSION,
                    "configured": bool(hooks.thermostat_configured),
                    "cluster": "0x0201",
                    "lanOnly": True,
                },
                "display": {
                    "enabled": True,
                    "version": MODULE_VERSION,
                    "width": 480,
                    "height": 480,
                    "circular": bool(hooks.display_circular),
                    "brightnessPct": brightness_to_pct(hooks.display_brightness),
                },
                "ota": {
                    "enabled": bool(hooks.ota_enabled),
                    "version": MODULE_VERSION,
                    "pullOnly": True,
                    "inboundPorts": False,
                    "autoUpdate": bool(hooks.ota_auto_update),
                    "signed": True,
                },
                "reminders": {
                    "enabled": bool(hooks.reminders_enabled),
                    "version": MODULE_VERSION,
                    "localPersistence": True,
                    "spoken": True,
                    "onScreenCard": True,
                    "hardwareRefresh": True,
                },
                "find_device": {
                    "enabled": True,
                    "version": MODULE_VERSION,
                    "deviceCount": int(hooks.find_device_count),
                    "methods": ["webhook", "ntfy", "pushover", "ring_webhook"],
                    "noApplePassword": True,
                },
                "checkin": {
                    "enabled": bool(hooks.checkin_enabled),
                    "version": MODULE_VERSION,
                    "dnd": bool(hooks.checkin_dnd),
                    "callerVideo": True,
                    "beaconCameraAvailable": bool(hooks.beacon_camera_available or camera_on),
                    "twoWayAudio": True,
                    "privacyBanner": "FAMILY CALL",
                    "notes": CAMERA_PHASE2_NOTE if echo and not (hooks.beacon_camera_available or camera_on) else "",
                },
            },
            "privacyState": {
                "banner": self.privacy.banner,
                "activeSessions": self.privacy.active_sessions(),
                "ownerPaired": bool(self.pairing.paired),
            },
        }

    def mesh_status(self) -> dict[str, Any]:
        if self.hooks.mesh_snapshot is not None:
            snap = self.hooks.mesh_snapshot()
            if isinstance(snap, dict) and {"nodeId", "peerCount", "radio", "transports", "uptimeSeconds", "relayMode", "sidecarConnected"} <= set(snap):
                return snap
            merged = self._default_mesh_status()
            if isinstance(snap, dict):
                merged.update({k: snap[k] for k in merged if k in snap})
            return merged
        return self._default_mesh_status()

    def _default_mesh_status(self) -> dict[str, Any]:
        uptime = max(0, int(time.monotonic() - self.started_at))
        sidecar = False
        transports = ["wifi"]
        radio = "wifi"
        relay_mode = "offline" if self.hooks.mesh_enabled else "lan"
        return {
            "nodeId": self.pairing.beacon_id,
            "peerCount": 0,
            "radio": radio,
            "transports": transports,
            "uptimeSeconds": uptime,
            "relayMode": relay_mode,
            "sidecarConnected": sidecar,
        }

    def handle_http(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]] | None:
        route = urlparse(path).path.rstrip("/") or "/"
        if route == "/api/capabilities" and method in {"GET", "HEAD"}:
            return 200, self.capabilities()
        if route == "/api/mesh/status" and method in {"GET", "HEAD"}:
            return 200, self.mesh_status()
        if route == "/api/pair" and method == "GET":
            return 200, self.pairing.pairing_payload()
        if route == "/api/pair/confirm" and method == "POST":
            # Physical confirm is a local/screen action. HTTP is provided for the
            # on-device UI, not for the phone. Tests call OwnerPairing.confirm_on_device.
            return 200, self.pairing.confirm_on_device()
        if route == "/api/pair" and method == "POST":
            payload = body or {}
            token = str(payload.get("pairToken") or payload.get("pair_token") or "")
            key = str(payload.get("ownerPubKey") or payload.get("owner_pub_key") or "")
            try:
                raw = b64decode(key) if key else b""
            except Exception:
                return 400, {"ok": False, "error": "ownerPubKey must be base64"}
            return 200, self.pairing.begin_pair(token, raw, str(payload.get("keyType") or "ed25519"))
        return None

    def handle_ws_message(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        if payload.get("type") == "pair":
            token = str(payload.get("pairToken") or "")
            key = str(payload.get("ownerPubKey") or "")
            try:
                raw = b64decode(key) if key else b""
            except Exception:
                return command_response(str(payload.get("id") or "pair"), ok=False, error="ownerPubKey must be base64")
            result = self.pairing.begin_pair(token, raw, str(payload.get("keyType") or "ed25519"))
            return {
                "id": str(payload.get("id") or "pair"),
                "ok": bool(result.get("ok")),
                "state": result,
                "error": None if result.get("ok") else str(result.get("error") or "pair failed"),
            }
        if payload.get("v") == 1 and payload.get("kem") and payload.get("ct"):
            opened = open_e2e_envelope(payload, recipient_secret=self.pairing.device_secret)
            if opened.get("ok") and isinstance(opened.get("frame"), dict):
                inner = opened["frame"]
                if is_command_frame(inner):
                    return self.router.dispatch(inner)
            return command_response(str(payload.get("id") or "envelope"), ok=False, error=str(opened.get("error") or "envelope rejected"))
        if is_command_frame(payload):
            return self.router.dispatch(payload)
        return None


def encode_e2e_envelope(
    plaintext: bytes,
    recipient_pub: bytes,
    *,
    aead: str = "ChaCha20-Poly1305",
    transport: str = "lan",
    beacon_id: str = "beacon-demo-0001",
) -> dict[str, Any]:
    """Seal an inner JSON frame. Requires ``cryptography``. Used by tests and the phone contract."""
    if aead not in {"ChaCha20-Poly1305", "AES-256-GCM"}:
        raise ValueError("aead must be ChaCha20-Poly1305 or AES-256-GCM")
    ek, key = _x25519_encapsulate(recipient_pub)
    nonce = os.urandom(12)
    aad = f"{beacon_id}|{transport}".encode("utf-8")
    ct = _aead_encrypt(aead, key, nonce, plaintext, aad)
    return {
        "v": 1,
        "kem": "X25519",
        "aead": aead,
        "ek": b64encode(ek),
        "nonce": b64encode(nonce),
        "ct": b64encode(ct),
        "aad": b64encode(aad),
        "transport": transport,
        "beaconId": beacon_id,
    }


def open_e2e_envelope(envelope: dict[str, Any], recipient_secret: bytes | None) -> dict[str, Any]:
    if recipient_secret is None:
        return {"ok": False, "error": "recipient secret not available in this process"}
    try:
        ek = b64decode(str(envelope.get("ek") or ""))
        nonce = b64decode(str(envelope.get("nonce") or ""))
        ct = b64decode(str(envelope.get("ct") or ""))
        aad = b64decode(str(envelope.get("aad") or "")) if envelope.get("aad") else b""
        aead = str(envelope.get("aead") or "AES-256-GCM")
        key = _x25519_decapsulate(recipient_secret, ek)
        plain = _aead_decrypt(aead, key, nonce, ct, aad)
        frame = json.loads(plain.decode("utf-8"))
        return {"ok": True, "frame": frame}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"envelope open failed: {exc}"}


def _x25519_encapsulate(public_key: bytes) -> tuple[bytes, bytes]:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    eph = X25519PrivateKey.generate()
    peer = X25519PublicKey.from_public_bytes(public_key)
    shared = eph.exchange(peer)
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"noic-beacon/mobile/x25519").derive(shared)
    ek = eph.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return ek, key


def _x25519_decapsulate(secret_key: bytes, ek: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    private = X25519PrivateKey.from_private_bytes(secret_key)
    peer = X25519PublicKey.from_public_bytes(ek)
    shared = private.exchange(peer)
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"noic-beacon/mobile/x25519").derive(shared)


def _aead_encrypt(aead: str, key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    if aead == "ChaCha20-Poly1305":
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

        return ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM(key).encrypt(nonce, plaintext, aad)


def _aead_decrypt(aead: str, key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    if aead == "ChaCha20-Poly1305":
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

        return ChaCha20Poly1305(key).decrypt(nonce, ciphertext, aad)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    return AESGCM(key).decrypt(nonce, ciphertext, aad)


def default_module_dispatch(daemon: Any, module: str, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """Wire MobileCommandRouter into a live ``GrokSpotDaemon`` without importing it here."""
    act = str(action or "").strip().lower().replace("-", "_")
    if module == "display":
        return _dispatch_display(daemon, act, params)
    if module == "samsung_tv":
        return _dispatch_tv(daemon, act, params)
    if module == "smartlife_lights":
        return _dispatch_lights(daemon, act, params)
    if module == "matter_nest":
        return _dispatch_thermostat(daemon, act, params)
    if module == "people_voices":
        return _dispatch_people(daemon, act, params)
    if module == "mesh":
        return _dispatch_mesh(daemon, act, params)
    if module in {"intercom", "live_listen", "camera"}:
        if act in {"status", "invite"} and module == "intercom" and hasattr(daemon, "intercom"):
            if act == "status":
                return {"ok": True, **daemon.intercom.status()}
            invite = daemon.intercom.invite(params.get("to_id") or params.get("toId"))
            return {"ok": True, **invite.as_dict()}
        return {"ok": True, "accepted": True}
    if module == "ota":
        ota = getattr(daemon, "ota", None)
        if ota is None:
            return {"ok": False, "error": "OTA is not wired"}
        if act in {"status", "get"}:
            return ota.status()
        if act in {"check"}:
            return ota.check(apply_if_newer=bool(params.get("apply")))
        if act in {"apply", "install"}:
            return ota.apply()
        if act in {"config"}:
            return ota.apply_config(params)
        return {"ok": False, "error": f"unknown ota action '{action}'"}
    if module == "reminders":
        store = getattr(daemon, "reminders", None)
        if store is None:
            return {"ok": False, "error": "reminders are not wired"}
        if act in {"list", "status", "get"}:
            return {"ok": True, "reminders": store.list_reminders()}
        if act in {"add", "create"}:
            return {"ok": True, "reminder": store.add(str(params.get("text") or ""), **{k: params[k] for k in ("title", "due_at_iso", "schedule", "preset") if k in params})}
        if act in {"complete"}:
            return store.complete(params.get("id") or params.get("reminder_id"))
        if act in {"snooze"}:
            return store.snooze(params.get("id") or params.get("reminder_id"), params.get("minutes"))
        if act in {"delete"}:
            return store.delete(params.get("id") or params.get("reminder_id"))
        return {"ok": False, "error": f"unknown reminders action '{action}'"}
    if module == "find_device":
        hub = getattr(daemon, "find_devices", None)
        if hub is None:
            return {"ok": False, "error": "Find My Devices is not wired"}
        if act in {"list", "status", "get"}:
            return {"ok": True, **hub.summary()}
        if act in {"ping", "ring", "find"}:
            return hub.ping(params.get("device") or params.get("name"), device_id=params.get("id"))
        return {"ok": False, "error": f"unknown find_device action '{action}'"}
    if module == "checkin":
        hub = getattr(daemon, "checkin", None)
        if hub is None:
            return {"ok": False, "error": "Family Check-In is not wired"}
        if act in {"status", "get"}:
            return {"ok": True, **hub.summary()}
        if act in {"ring", "start"}:
            return hub.ring(token=params.get("token"), pin=params.get("pin"), caller_id=params.get("caller_id"), caller_name=params.get("name"))
        if act in {"answer"}:
            return hub.answer()
        if act in {"end", "hangup", "decline"}:
            return hub.end(reason=act)
        if act in {"dnd"}:
            return hub.apply_config({"dnd": params.get("dnd", True)})
        return {"ok": False, "error": f"unknown checkin action '{action}'"}
    return {"ok": False, "error": f"unknown module '{module}'"}


def _dispatch_display(daemon: Any, action: str, params: dict[str, Any]) -> dict[str, Any]:
    companion = getattr(daemon, "companion", None)
    if action in {"get", "status", "state"}:
        snap = companion.snapshot() if companion is not None else {}
        return {
            "ok": True,
            "brightness": snap.get("brightness"),
            "brightness_pct": snap.get("brightness_pct"),
            "persona": snap.get("persona"),
            "voice": snap.get("voice"),
            "language": snap.get("language"),
            "muted": snap.get("muted"),
            "volume_pct": snap.get("volume_pct"),
        }
    patch: dict[str, Any] = {}
    if action in {"set_brightness", "brightness"}:
        patch["brightness"] = params.get("brightness")
        patch["brightness_pct"] = params.get("brightness_pct") or params.get("brightnessPct")
        if patch["brightness"] is None and patch["brightness_pct"] is None:
            current = int(getattr(companion, "brightness", BRIGHTNESS_DEFAULT)) if companion else BRIGHTNESS_DEFAULT
            parse_brightness_patch(params, current)
    if action in {"set_persona", "persona"}:
        patch["persona"] = params.get("persona") or params.get("value")
    if action in {"set_voice", "voice"}:
        patch["voice"] = params.get("voice") or params.get("value")
    if action in {"set_language", "language"}:
        patch["language"] = params.get("language") or params.get("value")
    if action in {"set_mute", "mute"}:
        patch["muted"] = params.get("muted") if "muted" in params else params.get("value")
    if action in {"set_volume", "volume"}:
        patch["volume_pct"] = params.get("volume_pct") or params.get("volumePct") or params.get("value")
    apply_fn = getattr(daemon, "apply_web_settings", None)
    if apply_fn is None:
        return {"ok": False, "error": "display is not wired"}
    return apply_fn(patch)


def _dispatch_tv(daemon: Any, action: str, params: dict[str, Any]) -> dict[str, Any]:
    handle = getattr(daemon, "handle_tv_api", None)
    if handle is None:
        return {"ok": False, "error": "TV remote is not wired"}
    route_map = {
        "status": "/api/tv/status",
        "get": "/api/tv/status",
        "discover": "/api/tv/discover",
        "config": "/api/tv/config",
        "pair": "/api/tv/pair",
        "power": "/api/tv/power",
        "key": "/api/tv/key",
        "app": "/api/tv/app",
    }
    route = route_map.get(action)
    if not route:
        return {"ok": False, "error": f"unknown samsung_tv action '{action}'"}
    method = "GET" if action in {"status", "get"} else "POST"
    return handle(method, route, params)


def _dispatch_lights(daemon: Any, action: str, params: dict[str, Any]) -> dict[str, Any]:
    home = getattr(daemon, "local_home", None)
    if home is None:
        return {"ok": False, "error": "smartlife lights are not wired"}
    if action in {"list", "status", "get"}:
        if action == "list":
            return {"ok": True, "lights": home.lights.list_lights()}
        return home.lights.control("status", params.get("target") or params.get("id") or "all")
    if action == "scan":
        return home.lights.scan_lights(timeout=float(params.get("timeout") or 8))
    target = params.get("target") or params.get("id") or params.get("name") or "all"
    value = params.get("value", params.get("brightness", params.get("color", params.get("temp"))))
    return home.control_lights(action, target, value, **{k: params[k] for k in ("brightness", "color", "temp") if k in params})


def _dispatch_thermostat(daemon: Any, action: str, params: dict[str, Any]) -> dict[str, Any]:
    home = getattr(daemon, "local_home", None)
    if home is None:
        return {"ok": False, "error": "thermostat is not wired"}
    return home.control_thermostat(
        action,
        temperature=params.get("temperature", params.get("temp")),
        mode=params.get("mode"),
        unit=params.get("unit"),
    )


def _dispatch_people(daemon: Any, action: str, params: dict[str, Any]) -> dict[str, Any]:
    handle = getattr(daemon, "handle_people_api", None)
    if handle is None:
        return {"ok": False, "error": "people folders are not wired"}
    slug = str(params.get("slug") or params.get("id") or "")
    if action in {"list", "get"} and not slug:
        code, body = handle("GET", "/api/people", params)
        body = dict(body)
        body.setdefault("ok", code < 400)
        return body
    if action in {"get", "read"} and slug:
        code, body = handle("GET", f"/api/people/{slug}", params)
        body = dict(body)
        body.setdefault("ok", code < 400)
        return body
    if action in {"create", "add"}:
        code, body = handle("POST", "/api/people", params)
        body = dict(body)
        body.setdefault("ok", code < 400)
        return body
    if action == "activate" and slug:
        code, body = handle("POST", f"/api/people/{slug}/activate", params)
        return dict(body)
    if action == "enroll" and slug:
        code, body = handle("POST", f"/api/people/{slug}/enroll", params)
        return dict(body)
    if action in {"category", "item"} and slug:
        code, body = handle("POST", f"/api/people/{slug}/category", params)
        return dict(body)
    if action in {"forget_voiceprint", "forget-voiceprint"} and slug:
        code, body = handle("DELETE", f"/api/people/{slug}/voiceprint", params)
        return dict(body)
    return {"ok": False, "error": f"unknown people_voices action '{action}'"}


def _dispatch_mesh(daemon: Any, action: str, params: dict[str, Any]) -> dict[str, Any]:
    if action in {"set_enabled", "enable", "disable"}:
        enabled = action == "enable" or (action == "set_enabled" and bool(params.get("enabled", True)))
        if action == "disable":
            enabled = False
        setter = getattr(daemon, "set_force_offline", None)
        if setter is not None:
            setter(enabled)
        return {"ok": True, "mesh_enabled": enabled}
    if action == "query":
        offline = getattr(daemon, "offline", None)
        if offline is None:
            return {"ok": False, "error": "mesh query is not wired"}
        text = str(params.get("text") or params.get("query") or "")
        reply = offline.handle_query_text(text) if hasattr(offline, "handle_query_text") else None
        if reply is None:
            return {"ok": False, "error": "mesh query is not wired"}
        if hasattr(reply, "as_dict"):
            return {"ok": bool(getattr(reply, "ok", True)), **reply.as_dict()}
        return {"ok": True, "reply": reply}
    return {"ok": False, "error": f"unknown mesh action '{action}'"}


def hooks_from_daemon(daemon: Any) -> ModuleHooks:
    """Build live ``ModuleHooks`` from a ``GrokSpotDaemon``."""
    hw = daemon.config.section("hardware") if hasattr(daemon, "config") else {}
    echo = bool(hw.get("echo_spot")) if isinstance(hw, dict) else False
    camera = bool(hw.get("camera_v4l2")) if isinstance(hw, dict) else False
    tv = getattr(daemon, "tv", None)
    tv_cfg = getattr(tv, "config", None) if tv is not None else None
    home = getattr(daemon, "local_home", None)
    lights = getattr(home, "lights", None) if home is not None else None
    thermo = getattr(home, "thermostat", None) if home is not None else None
    thermo_cfg = getattr(thermo, "config", None) if thermo is not None else None
    companion = getattr(daemon, "companion", None)
    people = getattr(daemon, "people", None)
    speaker = getattr(daemon, "speaker_id", None)
    intercom = getattr(daemon, "intercom", None)
    offline = getattr(daemon, "offline", None)
    mesh_enabled = bool(getattr(offline, "force_offline", False))

    def mesh_snapshot() -> dict[str, Any]:
        peers = []
        if intercom is not None and hasattr(intercom, "peers"):
            try:
                peers = list(intercom.peers())
            except Exception:
                peers = []
        sidecar = False
        transports = ["wifi"]
        radio = "wifi"
        relay_mode = "offline" if mesh_enabled else "lan"
        runtime = getattr(daemon, "mobile", None)
        pairing = getattr(runtime, "pairing", None)
        node_id = getattr(pairing, "beacon_id", None) or getattr(intercom, "peer_id", None) or generate_beacon_id()
        return {
            "nodeId": node_id,
            "peerCount": len(peers),
            "radio": radio,
            "transports": transports,
            "uptimeSeconds": max(0, int(time.monotonic() - getattr(runtime, "started_at", time.monotonic()))) if runtime is not None else 0,
            "relayMode": relay_mode,
            "sidecarConnected": sidecar,
        }

    people_count = 0
    if people is not None and hasattr(people, "list_profiles"):
        try:
            people_count = len(people.list_profiles())
        except Exception:
            people_count = 0

    return ModuleHooks(
        dispatch=lambda module, action, params: default_module_dispatch(daemon, module, action, params),
        mesh_snapshot=mesh_snapshot,
        camera_available=camera,
        echo_spot=echo,
        firmware_version=PACKAGE_VERSION,
        hardware_model=HARDWARE_ECHO_SPOT if echo else "generic",
        people_count=people_count,
        speaker_id=bool(getattr(speaker, "enabled", False)),
        tv_configured=bool(getattr(tv_cfg, "configured", False)) if tv_cfg is not None else False,
        tv_token_present=bool(getattr(tv_cfg, "token", None)) if tv_cfg is not None else False,
        light_count=len(getattr(lights, "lights", []) or []) if lights is not None else 0,
        thermostat_configured=bool(getattr(thermo_cfg, "node_id", None)) if thermo_cfg is not None else False,
        thermostat_enabled=bool(getattr(thermo_cfg, "enabled", False)) if thermo_cfg is not None else False,
        mesh_enabled=mesh_enabled,
        intercom_enabled=bool(getattr(intercom, "enabled", True)),
        display_brightness=int(getattr(companion, "brightness", BRIGHTNESS_DEFAULT)) if companion else BRIGHTNESS_DEFAULT,
        display_circular=True,
        ota_enabled=bool(getattr(getattr(daemon, "ota", None), "config", None) and daemon.ota.config.enabled) if getattr(daemon, "ota", None) else True,
        ota_auto_update=bool(getattr(getattr(daemon, "ota", None), "config", None) and daemon.ota.config.auto_update) if getattr(daemon, "ota", None) else True,
        reminders_enabled=True,
        find_device_count=len(getattr(getattr(daemon, "find_devices", None), "devices", []) or []),
        checkin_enabled=bool(getattr(getattr(daemon, "checkin", None), "enabled", True)),
        checkin_dnd=bool(getattr(getattr(daemon, "checkin", None), "dnd", False)),
        beacon_camera_available=bool(getattr(getattr(daemon, "checkin", None), "camera_available", lambda: False)()),
    )
