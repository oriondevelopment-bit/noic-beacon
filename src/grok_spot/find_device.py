"""Find My iPhone / iPad helpers for NOIC Beacon.

No Apple password scraping. Each device is a named entry in config.yaml with
one of four user-friendly trigger methods:

- ``webhook`` — POST/GET an iOS Shortcut, Pushcut, Home Assistant, ntfy, or
  Pushover HTTPS URL (works on iPhone and iPad with a loud critical alert).
- ``ntfy`` — built-in helper for ntfy.sh or a self-hosted ntfy server.
- ``pushover`` — Pushover API with optional emergency / loud priority.
- ``ring_webhook`` — optional voice-call / ring URL (Twilio or any HTTPS URL).

Secrets stay in config.yaml (chmod 600). This public repo never ships real
tokens, names, or URLs.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import urlparse

import yaml

logger = logging.getLogger("grok_spot.find_device")

METHODS = ("webhook", "ntfy", "pushover", "ring_webhook")
DEFAULT_NTFY_BASE = "https://ntfy.sh"
KIND_ALIASES = {
    "phone": "iphone",
    "iphone": "iphone",
    "iphones": "iphone",
    "cell": "iphone",
    "mobile": "iphone",
    "ipad": "ipad",
    "ipads": "ipad",
    "tablet": "ipad",
    "tablets": "ipad",
}

HttpFn = Callable[..., dict[str, Any]]


class FindDeviceError(RuntimeError):
    pass


def _is_https(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return parsed.scheme == "https" and bool(parsed.netloc)


def _slug(value: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower())
    return text.strip("-") or "device"


def normalize_kind(value: str | None) -> str:
    raw = str(value or "iphone").strip().lower()
    return KIND_ALIASES.get(raw, raw if raw in {"iphone", "ipad"} else "iphone")


def normalize_method(value: str | None) -> str:
    raw = str(value or "webhook").strip().lower().replace("-", "_")
    aliases = {
        "url": "webhook",
        "shortcut": "webhook",
        "shortcuts": "webhook",
        "pushcut": "webhook",
        "ha": "webhook",
        "homeassistant": "webhook",
        "home_assistant": "webhook",
        "ntfy.sh": "ntfy",
        "push": "pushover",
        "pushover_api": "pushover",
        "ring": "ring_webhook",
        "call": "ring_webhook",
        "twilio": "ring_webhook",
    }
    raw = aliases.get(raw, raw)
    if raw not in METHODS:
        raise FindDeviceError(f"unknown find-device method '{value}'. Use webhook, ntfy, pushover, or ring_webhook.")
    return raw


@dataclass
class FindableDevice:
    id: str
    name: str
    kind: str = "iphone"
    method: str = "webhook"
    url: str = ""
    topic: str = ""
    ntfy_base: str = DEFAULT_NTFY_BASE
    token: str = ""
    user_key: str = ""
    app_token: str = ""
    priority: str = "high"
    sound: str = ""
    http_method: str = "POST"
    enabled: bool = True

    @property
    def configured(self) -> bool:
        if not self.enabled:
            return False
        if self.method == "ntfy":
            return bool(self.topic)
        if self.method == "pushover":
            return bool(self.app_token and self.user_key)
        return bool(self.url)

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "method": self.method,
            "enabled": bool(self.enabled),
            "configured": self.configured,
            "url_configured": bool(self.url),
            "topic_configured": bool(self.topic),
            "pushover_configured": bool(self.app_token and self.user_key),
            "priority": self.priority,
            "sound": self.sound,
            "http_method": self.http_method,
            "ntfy_base": self.ntfy_base if self.method == "ntfy" else "",
        }

    def persist_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "method": self.method,
            "url": self.url,
            "topic": self.topic,
            "ntfy_base": self.ntfy_base,
            "token": self.token,
            "user_key": self.user_key,
            "app_token": self.app_token,
            "priority": self.priority,
            "sound": self.sound,
            "http_method": self.http_method,
            "enabled": bool(self.enabled),
        }


def device_from_mapping(raw: dict[str, Any] | None) -> FindableDevice:
    data = raw if isinstance(raw, dict) else {}
    name = str(data.get("name") or data.get("label") or "Phone").strip() or "Phone"
    ident = str(data.get("id") or _slug(name)).strip() or _slug(name)
    method = str(data.get("method") or "webhook")
    try:
        method = normalize_method(method)
    except FindDeviceError:
        method = "webhook"
    return FindableDevice(
        id=ident,
        name=name,
        kind=normalize_kind(str(data.get("kind") or data.get("type") or "iphone")),
        method=method,
        url=str(data.get("url") or data.get("webhook") or data.get("ring_url") or "").strip(),
        topic=str(data.get("topic") or data.get("ntfy_topic") or "").strip(),
        ntfy_base=str(data.get("ntfy_base") or data.get("ntfy_url") or DEFAULT_NTFY_BASE).strip() or DEFAULT_NTFY_BASE,
        token=str(data.get("token") or data.get("ntfy_token") or "").strip(),
        user_key=str(data.get("user_key") or data.get("user") or data.get("pushover_user") or "").strip(),
        app_token=str(data.get("app_token") or data.get("api_token") or data.get("pushover_token") or "").strip(),
        priority=str(data.get("priority") or "high").strip() or "high",
        sound=str(data.get("sound") or "").strip(),
        http_method=str(data.get("http_method") or data.get("verb") or "POST").strip().upper() or "POST",
        enabled=bool(data.get("enabled", True)),
    )


def persist_find_device(path: str | os.PathLike[str], devices: list[FindableDevice], *, enabled: bool = True) -> dict[str, Any]:
    config_path = __import__("pathlib").Path(path)
    data: dict[str, Any] = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    section = dict(data.get("find_device") or {})
    section["enabled"] = bool(enabled)
    section["devices"] = [item.persist_dict() for item in devices]
    data["find_device"] = section
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        logger.debug("could not chmod 600 %s", config_path)
    return data


def default_http(method: str, url: str, *, headers: dict[str, str] | None = None, data: Any = None, json_body: Any = None, timeout: float = 12.0) -> dict[str, Any]:
    if not _is_https(url):
        return {"ok": False, "error": "find-device URLs must be HTTPS"}
    try:
        import httpx
    except ImportError as exc:
        return {"ok": False, "error": f"httpx is required to ping devices: {exc}"}
    verb = method.upper()
    try:
        if verb == "GET":
            response = httpx.get(url, headers=headers, timeout=timeout, follow_redirects=True)
        else:
            response = httpx.request(
                verb,
                url,
                headers=headers,
                data=data,
                json=json_body,
                timeout=timeout,
                follow_redirects=True,
            )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    ok = 200 <= int(response.status_code) < 300
    return {
        "ok": ok,
        "status_code": int(response.status_code),
        "error": None if ok else f"remote returned HTTP {response.status_code}",
    }


SETUP_GUIDE = (
    {
        "title": "iPhone",
        "steps": [
            "On the iPhone, open Shortcuts and create a shortcut that plays an alarm or critical alert (or opens Find My).",
            "Add an Automation → a personal URL / Pushcut / ntfy / Pushover trigger that runs that shortcut, then paste the HTTPS URL or topic into this card and tap Save.",
        ],
    },
    {
        "title": "iPad",
        "steps": [
            "Same two steps on the iPad: a Shortcut that makes a loud alert, then a webhook / ntfy / Pushover / Pushcut trigger pointed at this Beacon.",
            "Tap Ring / Ping Now here to test. The iPad should make a sound even if it is on silent, if you used a critical alert.",
        ],
    },
)


class FindDeviceHub:
    def __init__(
        self,
        devices: list[FindableDevice] | None = None,
        *,
        enabled: bool = True,
        config_path: str | os.PathLike[str] | None = None,
        http: HttpFn | None = None,
    ):
        self.devices: list[FindableDevice] = list(devices or [])
        self.enabled = bool(enabled)
        self.config_path = str(config_path) if config_path else None
        self.http = http or default_http
        self.last: dict[str, Any] = {}

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None, *, config_path: str | os.PathLike[str] | None = None, http: HttpFn | None = None) -> "FindDeviceHub":
        data = raw if isinstance(raw, dict) else {}
        rows = data.get("devices") if isinstance(data.get("devices"), list) else []
        devices = [device_from_mapping(row) for row in rows if isinstance(row, dict)]
        return cls(devices, enabled=bool(data.get("enabled", True)), config_path=config_path, http=http)

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "count": len(self.devices),
            "configured_count": sum(1 for item in self.devices if item.configured),
            "devices": [item.public_dict() for item in self.devices],
            "setup": list(SETUP_GUIDE),
            "last": self.last,
        }

    def list_devices(self) -> list[dict[str, Any]]:
        return [item.public_dict() for item in self.devices]

    def resolve(self, query: str | None) -> FindableDevice | None:
        text = str(query or "").strip().lower()
        if not text:
            if len(self.devices) == 1:
                return self.devices[0]
            phones = [item for item in self.devices if item.kind == "iphone"]
            if len(phones) == 1:
                return phones[0]
            return None
        kind = KIND_ALIASES.get(text)
        for item in self.devices:
            if item.id.lower() == text or item.name.lower() == text:
                return item
        if kind:
            matches = [item for item in self.devices if item.kind == kind]
            if len(matches) == 1:
                return matches[0]
            if matches:
                return matches[0]
        for item in self.devices:
            if text in item.name.lower() or text in item.id.lower() or text in item.kind:
                return item
        return None

    def ping(self, query: str | None = None, *, device_id: str | None = None) -> dict[str, Any]:
        if not self.enabled:
            return {"ok": False, "error": "Find My Devices is turned off in Settings."}
        target = None
        if device_id:
            target = next((item for item in self.devices if item.id == device_id), None)
        if target is None:
            target = self.resolve(query or device_id)
        if target is None:
            if not self.devices:
                return {
                    "ok": False,
                    "error": "No devices are set up yet. Add a Phone or Tablet on the companion page — two short steps.",
                }
            names = ", ".join(item.name for item in self.devices)
            return {"ok": False, "error": f"Which device? I know: {names}."}
        if not target.enabled:
            return {"ok": False, "error": f"{target.name} is turned off."}
        if not target.configured:
            return {
                "ok": False,
                "error": f"{target.name} is not fully set up yet. Add the webhook, ntfy topic, or Pushover keys on the companion page.",
            }
        result = self._trigger(target)
        spoken = (
            f"Ringing {target.name}."
            if result.get("ok")
            else f"I could not reach {target.name}."
        )
        payload = {
            "ok": bool(result.get("ok")),
            "device": target.public_dict(),
            "method": target.method,
            "message": spoken if result.get("ok") else str(result.get("error") or spoken),
            "error": None if result.get("ok") else result.get("error"),
        }
        self.last = {k: payload[k] for k in ("ok", "message", "method") if k in payload}
        self.last["device_id"] = target.id
        return payload

    def _trigger(self, device: FindableDevice) -> dict[str, Any]:
        title = f"Find {device.name}"
        body = f"NOIC Beacon is looking for this {device.kind}. Please make a sound."
        if device.method == "ntfy":
            return self._ntfy(device, title, body)
        if device.method == "pushover":
            return self._pushover(device, title, body)
        if device.method in {"webhook", "ring_webhook"}:
            return self._webhook(device, title, body)
        return {"ok": False, "error": f"unsupported method '{device.method}'"}

    def _webhook(self, device: FindableDevice, title: str, body: str) -> dict[str, Any]:
        url = device.url
        if not _is_https(url):
            return {"ok": False, "error": "the webhook URL must start with https://"}
        verb = device.http_method if device.http_method in {"GET", "POST", "PUT"} else "POST"
        if verb == "GET":
            return self.http("GET", url)
        return self.http(
            verb,
            url,
            json_body={"title": title, "message": body, "device": device.id, "kind": device.kind, "source": "noic-beacon"},
            headers={"Content-Type": "application/json", "User-Agent": "NOIC-Beacon"},
        )

    def _ntfy(self, device: FindableDevice, title: str, body: str) -> dict[str, Any]:
        base = (device.ntfy_base or DEFAULT_NTFY_BASE).rstrip("/")
        topic = device.topic.strip().lstrip("/")
        if not topic:
            return {"ok": False, "error": "ntfy topic is missing"}
        url = f"{base}/{topic}"
        if not _is_https(url):
            return {"ok": False, "error": "ntfy URL must be HTTPS"}
        priority = device.priority or "high"
        priority_map = {"max": "5", "urgent": "5", "high": "4", "default": "3", "low": "2", "min": "1"}
        headers = {
            "Title": title,
            "Priority": priority_map.get(priority.lower(), "4"),
            "Tags": "loudspeaker,bell",
        }
        if device.sound:
            headers["X-Actions"] = device.sound
        if device.token:
            headers["Authorization"] = f"Bearer {device.token}"
        return self.http("POST", url, data=body.encode("utf-8"), headers=headers)

    def _pushover(self, device: FindableDevice, title: str, body: str) -> dict[str, Any]:
        if not _is_https("https://api.pushover.net/1/messages.json"):
            return {"ok": False, "error": "Pushover URL must be HTTPS"}
        priority = device.priority.lower()
        priority_i = {"lowest": -2, "low": -1, "normal": 0, "high": 1, "emergency": 2, "loud": 2}.get(priority, 1)
        form = {
            "token": device.app_token,
            "user": device.user_key,
            "title": title,
            "message": body,
            "priority": str(priority_i),
            "sound": device.sound or ("persistent" if priority_i >= 1 else "pushover"),
        }
        if priority_i >= 2:
            form["retry"] = "30"
            form["expire"] = "120"
        return self.http("POST", "https://api.pushover.net/1/messages.json", data=form)

    def upsert(self, payload: dict[str, Any]) -> dict[str, Any]:
        device = device_from_mapping(payload)
        existing = next((item for item in self.devices if item.id == device.id), None)
        if existing:
            for field_name in (
                "name",
                "kind",
                "method",
                "url",
                "topic",
                "ntfy_base",
                "token",
                "user_key",
                "app_token",
                "priority",
                "sound",
                "http_method",
                "enabled",
            ):
                incoming = getattr(device, field_name)
                if field_name in payload or incoming:
                    setattr(existing, field_name, incoming if field_name != "enabled" else device.enabled)
            saved = existing
        else:
            self.devices.append(device)
            saved = device
        self._persist()
        return {"ok": True, "device": saved.public_dict()}

    def remove(self, device_id: str) -> dict[str, Any]:
        before = len(self.devices)
        self.devices = [item for item in self.devices if item.id != device_id]
        if len(self.devices) == before:
            return {"ok": False, "error": "device not found"}
        self._persist()
        return {"ok": True, "deleted": device_id}

    def apply_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "enabled" in patch:
            self.enabled = bool(patch["enabled"])
        if isinstance(patch.get("devices"), list):
            self.devices = [device_from_mapping(row) for row in patch["devices"] if isinstance(row, dict)]
        self._persist()
        return {"ok": True, **self.summary()}

    def _persist(self) -> None:
        if not self.config_path:
            return
        try:
            persist_find_device(self.config_path, self.devices, enabled=self.enabled)
        except Exception:
            logger.warning("could not persist find_device config", exc_info=True)

    def handle_api(self, method: str, route: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        path = route.rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]
        rest = parts[2:] if len(parts) >= 2 else []
        if method in {"GET", "HEAD"} and not rest:
            return 200, {"ok": True, **self.summary()}
        if method == "POST" and not rest:
            return 200, self.upsert(body)
        if method in {"POST", "PUT"} and rest == ["config"]:
            return 200, self.apply_config(body)
        if not rest:
            return 405, {"ok": False, "error": "method not allowed"}
        ident = rest[0]
        action = rest[1] if len(rest) > 1 else None
        if method == "POST" and action in {"ping", "ring", None} and ident in {"ping", "ring"}:
            result = self.ping(body.get("device") or body.get("query") or body.get("name"))
            return (200 if result.get("ok") else 400), result
        if method == "POST" and action in {"ping", "ring"}:
            result = self.ping(device_id=ident, query=body.get("device") or ident)
            return (200 if result.get("ok") else 400), result
        if method in {"GET", "HEAD"} and action is None:
            item = next((d for d in self.devices if d.id == ident), None)
            if item is None:
                return 404, {"ok": False, "error": "device not found"}
            return 200, {"ok": True, "device": item.public_dict()}
        if method == "DELETE" and action is None:
            result = self.remove(ident)
            return (200 if result.get("ok") else 404), result
        return 404, {"ok": False, "error": "not found"}
