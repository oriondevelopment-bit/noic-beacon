"""Local-LAN SmartLife / Tuya Wi-Fi bulb control.

Talks to bulbs on the home Wi-Fi with Tuya protocol v3.3 / v3.4 / v3.5. No
cloud hub is required at runtime. ``tinytuya`` is used when installed; a
transport abstraction keeps this module 100% unit-testable without hardware
and degrades cleanly when the extra is missing.

Local keys stay in ``config.yaml`` (gitignored). Public APIs never return them.
"""

from __future__ import annotations

import colorsys
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

import yaml

from grok_spot.tv_remote import is_lan_ip

logger = logging.getLogger("grok_spot.smart_lights")

DEFAULT_VERSION = "3.3"
BRIGHTNESS_MIN = 1
BRIGHTNESS_MAX = 100
TUYA_SCALE = 1000
SCAN_TIMEOUT = 8.0

# Tuya DPS: classic (1–5) and newer SmartLife (20–24). We write both.
DPS_SWITCH = (1, 20)
DPS_MODE = (2, 21)
DPS_BRIGHTNESS = (3, 22)
DPS_TEMP = (4, 23)
DPS_COLOR = (5, 24)

COLOR_NAMES: dict[str, tuple[int, int, int]] = {
    "white": (255, 255, 255),
    "warm white": (255, 214, 170),
    "warmwhite": (255, 214, 170),
    "red": (255, 0, 0),
    "green": (0, 255, 0),
    "blue": (0, 0, 255),
    "purple": (160, 32, 240),
    "orange": (255, 140, 0),
    "yellow": (255, 220, 0),
    "pink": (255, 105, 180),
    "cyan": (0, 255, 255),
}

TEMP_PRESETS_K: dict[str, int] = {
    "warm": 2700,
    "warm white": 2700,
    "warmwhite": 2700,
    "neutral": 4000,
    "daylight": 5000,
    "cool": 6500,
    "cool white": 6500,
    "coolwhite": 6500,
}

KELVIN_MIN = 2000
KELVIN_MAX = 6500

_HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")
_RGB_RE = re.compile(
    r"^rgb\s*\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)$",
    re.I,
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class LightTransport(Protocol):
    """Send / read Tuya DPS. Implementations must not require real hardware."""

    def set_dps(self, light: LightConfig, dps: dict[int, Any]) -> dict[str, Any]: ...
    def get_dps(self, light: LightConfig) -> dict[str, Any]: ...
    def scan(self, timeout: float = SCAN_TIMEOUT) -> list[dict[str, Any]]: ...


ScanFn = Callable[[float], list[dict[str, Any]]]
CloudFactory = Callable[..., Any]


def chmod_private(path: str | Path) -> None:
    """Restrict config.yaml (local keys live here) to owner read/write."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        logger.debug("could not chmod 600 %s", path)


def redact_secrets(text: str, *secrets: str) -> str:
    """Strip provided secrets from an error string. Never invent placeholders."""
    out = str(text or "")
    for secret in secrets:
        token = str(secret or "")
        if len(token) >= 4:
            out = out.replace(token, "[redacted]")
    return out


def _normalize_devices_json(payload: Any) -> list[dict[str, Any]]:
    """Accept a tinytuya devices.json array, ``{devices: [...]}``, or one object."""
    if payload is None:
        return []
    if isinstance(payload, str):
        return []
    if isinstance(payload, dict):
        if isinstance(payload.get("devices"), list):
            return [item for item in payload["devices"] if isinstance(item, dict)]
        if isinstance(payload.get("lights"), list):
            return [item for item in payload["lights"] if isinstance(item, dict)]
        # A single device object (has an id/key) — wrap it.
        if any(payload.get(key) for key in ("id", "gwId", "device_id", "key", "local_key", "localKey")):
            return [payload]
        return []
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    return []


def _light_payload_from_tuya_row(raw: dict[str, Any], lan_by_id: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Map a tinytuya wizard / Cloud row onto add_light fields. Keeps the local key for persist only."""
    device_id = str(
        raw.get("id") or raw.get("gwId") or raw.get("device_id") or raw.get("uuid") or ""
    ).strip()
    name = str(raw.get("name") or raw.get("product_name") or raw.get("product") or "SmartLife Light").strip()
    ip = str(raw.get("ip") or raw.get("address") or "").strip()
    version = str(raw.get("version") or raw.get("ver") or DEFAULT_VERSION).strip() or DEFAULT_VERSION
    local_key = str(raw.get("key") or raw.get("local_key") or raw.get("localKey") or "")
    room = str(raw.get("room") or "").strip()
    lan = (lan_by_id or {}).get(device_id) if device_id else None
    if lan and (not ip or not is_lan_ip(ip)):
        ip = str(lan.get("ip") or ip)
        if not raw.get("version") and lan.get("version"):
            version = str(lan.get("version") or version)
        if name in {"SmartLife Light", ""} and lan.get("name"):
            name = str(lan.get("name") or name)
    return {
        "name": name,
        "room": room,
        "ip": ip,
        "device_id": device_id,
        "local_key": local_key,
        "version": version,
        "supports_color": _truthy(raw.get("supports_color"), default=True),
        "supports_temp": _truthy(raw.get("supports_temp"), default=True),
    }


@dataclass
class LightConfig:
    id: str = ""
    name: str = ""
    room: str = ""
    ip: str = ""
    device_id: str = ""
    local_key: str = ""
    version: str = DEFAULT_VERSION
    supports_color: bool = True
    supports_temp: bool = True

    @property
    def slug(self) -> str:
        return slugify(self.id or self.name)

    @property
    def configured(self) -> bool:
        return bool(str(self.ip or "").strip() and str(self.device_id or "").strip())

    @property
    def key_present(self) -> bool:
        return bool(str(self.local_key or "").strip())

    def persist_dict(self) -> dict[str, Any]:
        return {
            "id": self.id or self.slug,
            "name": self.name or self.id,
            "room": self.room or "",
            "ip": self.ip or "",
            "device_id": self.device_id or "",
            "local_key": self.local_key or "",
            "version": self.version or DEFAULT_VERSION,
            "supports_color": bool(self.supports_color),
            "supports_temp": bool(self.supports_temp),
        }

    def public_dict(self) -> dict[str, Any]:
        """API / UI payload — never includes the Tuya local key value."""
        return {
            "id": self.id or self.slug,
            "name": self.name or self.id,
            "room": self.room or "",
            "ip": self.ip or "",
            "device_id": self.device_id or "",
            "version": self.version or DEFAULT_VERSION,
            "supports_color": bool(self.supports_color),
            "supports_temp": bool(self.supports_temp),
            "local_key_present": self.key_present,
            "configured": self.configured,
        }


@dataclass
class LightState:
    on: bool | None = None
    brightness: int | None = None
    temp_k: int | None = None
    color: str | None = None
    mode: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "on": self.on,
            "brightness": self.brightness,
            "temp_k": self.temp_k,
            "color": self.color,
            "mode": self.mode,
        }


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return slug or "light"


def light_from_mapping(raw: dict[str, Any] | None) -> LightConfig:
    data = raw if isinstance(raw, dict) else {}
    name = str(data.get("name") or data.get("id") or "Light").strip()
    ident = str(data.get("id") or slugify(name)).strip() or slugify(name)
    version = str(data.get("version") or DEFAULT_VERSION).strip() or DEFAULT_VERSION
    return LightConfig(
        id=ident,
        name=name,
        room=str(data.get("room") or "").strip(),
        ip=str(data.get("ip") or "").strip(),
        device_id=str(data.get("device_id") or data.get("dev_id") or "").strip(),
        local_key=str(data.get("local_key") or data.get("localKey") or ""),
        version=version,
        supports_color=_truthy(data.get("supports_color"), default=True),
        supports_temp=_truthy(data.get("supports_temp"), default=True),
    )


def lights_from_mapping(raw: Any) -> list[LightConfig]:
    if not isinstance(raw, list):
        return []
    lights: list[LightConfig] = []
    for item in raw:
        if isinstance(item, dict):
            lights.append(light_from_mapping(item))
    return lights


def persist_lights(path: str | Path, lights: list[LightConfig]) -> dict[str, Any]:
    """Write ``smart_home.lights`` including local keys. Other secrets untouched."""
    config_path = Path(path)
    data: dict[str, Any] = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    section = dict(data.get("smart_home") or {})
    section["lights"] = [item.persist_dict() for item in lights]
    data["smart_home"] = section
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    chmod_private(config_path)
    return data


def clamp_brightness(value: Any) -> int:
    try:
        number = float(str(value).strip().rstrip("%"))
    except (TypeError, ValueError):
        raise ValueError("brightness must be a number from 1 to 100") from None
    if number <= 0:
        raise ValueError("brightness must be between 1 and 100")
    return max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, int(round(number))))


def brightness_to_tuya(percent: int) -> int:
    pct = max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, int(percent)))
    return max(10, min(TUYA_SCALE, int(round(pct * 10))))


def tuya_to_brightness(raw: Any) -> int | None:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value <= BRIGHTNESS_MAX:
        return max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, value))
    return max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, int(round(value / 10))))


def parse_color(value: str) -> tuple[int, int, int] | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    key = raw.lower().replace("_", " ").replace("-", " ").strip()
    key_compact = key.replace(" ", "")
    if key in COLOR_NAMES:
        return COLOR_NAMES[key]
    if key_compact in COLOR_NAMES:
        return COLOR_NAMES[key_compact]
    match = _HEX_RE.match(raw)
    if match:
        blob = match.group(1)
        return int(blob[0:2], 16), int(blob[2:4], 16), int(blob[4:6], 16)
    rgb = _RGB_RE.match(raw)
    if rgb:
        r, g, b = (max(0, min(255, int(part))) for part in rgb.groups())
        return r, g, b
    return None


def rgb_to_hsv_hex(rgb: tuple[int, int, int]) -> str:
    r, g, b = (c / 255.0 for c in rgb)
    hue, sat, val = colorsys.rgb_to_hsv(r, g, b)
    h = int(round(hue * 360)) % 360
    s = int(round(sat * TUYA_SCALE))
    v = int(round(val * TUYA_SCALE))
    return f"{h:04x}{s:04x}{v:04x}"


def hsv_hex_to_rgb(blob: str) -> tuple[int, int, int] | None:
    text = str(blob or "").strip().lstrip("#")
    if len(text) < 12:
        return None
    try:
        h = int(text[0:4], 16)
        s = int(text[4:8], 16)
        v = int(text[8:12], 16)
    except ValueError:
        return None
    rgb = colorsys.hsv_to_rgb((h % 360) / 360.0, min(s, TUYA_SCALE) / TUYA_SCALE, min(v, TUYA_SCALE) / TUYA_SCALE)
    return tuple(max(0, min(255, int(round(c * 255)))) for c in rgb)  # type: ignore[return-value]


def parse_color_temp(value: Any) -> tuple[int, int]:
    """Return ``(kelvin, tuya_0_1000)`` from a name, Kelvin, or percent."""
    raw = str(value if value is not None else "").strip()
    if not raw:
        raise ValueError("color temperature is required")
    key = raw.lower().replace("_", " ").replace("-", " ").strip()
    if key in TEMP_PRESETS_K:
        kelvin = TEMP_PRESETS_K[key]
        return kelvin, kelvin_to_tuya(kelvin)
    is_percent = raw.endswith("%")
    is_kelvin = raw.lower().rstrip().endswith("k")
    compact = raw.lower().rstrip("kK% ").strip()
    try:
        number = float(compact)
    except ValueError as exc:
        raise ValueError(f"unknown color temperature '{value}'") from exc
    if is_percent or (not is_kelvin and 0 <= number <= 100):
        pct = max(0.0, min(100.0, number))
        kelvin = int(round(KELVIN_MIN + (KELVIN_MAX - KELVIN_MIN) * (pct / 100.0)))
        return kelvin, int(round(pct * 10))
    kelvin = int(round(number))
    if kelvin < KELVIN_MIN:
        raise ValueError(f"color temperature '{value}' is out of range")
    kelvin = max(KELVIN_MIN, min(KELVIN_MAX, kelvin))
    return kelvin, kelvin_to_tuya(kelvin)


def kelvin_to_tuya(kelvin: int) -> int:
    span = max(1, KELVIN_MAX - KELVIN_MIN)
    clamped = max(KELVIN_MIN, min(KELVIN_MAX, int(kelvin)))
    return int(round((clamped - KELVIN_MIN) * TUYA_SCALE / span))


def tuya_to_kelvin(raw: Any) -> int | None:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    if value > 1000:
        return max(KELVIN_MIN, min(KELVIN_MAX, value))
    span = KELVIN_MAX - KELVIN_MIN
    return int(round(KELVIN_MIN + value * span / TUYA_SCALE))


def _truthy(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _dps_map(*pairs: tuple[tuple[int, ...], Any]) -> dict[int, Any]:
    out: dict[int, Any] = {}
    for keys, value in pairs:
        for key in keys:
            out[int(key)] = value
    return out


def _first_dps(dps: dict[Any, Any], keys: tuple[int, ...]) -> Any:
    for key in keys:
        if key in dps:
            return dps[key]
        if str(key) in dps:
            return dps[str(key)]
    return None


class MissingTinytuya:
    """Transport used when tinytuya is not installed and no fake is injected."""

    def set_dps(self, light: LightConfig, dps: dict[int, Any]) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "tinytuya is not installed. Run: pip install 'grok-spot[iot]'",
        }

    def get_dps(self, light: LightConfig) -> dict[str, Any]:
        return self.set_dps(light, {})

    def scan(self, timeout: float = SCAN_TIMEOUT) -> list[dict[str, Any]]:
        return []


class TinytuyaTransport:
    """Live tinytuya wrapper. Import is deferred so tests never need the extra."""

    def __init__(self, *, device_factory: Callable[..., Any] | None = None, scanner: ScanFn | None = None):
        self._device_factory = device_factory
        self._scanner = scanner

    def _device(self, light: LightConfig) -> Any:
        if self._device_factory is not None:
            return self._device_factory(light)
        import tinytuya  # type: ignore[import-untyped]

        device = tinytuya.BulbDevice(light.device_id, light.ip, light.local_key)
        try:
            device.set_version(float(light.version or DEFAULT_VERSION))
        except Exception:  # noqa: BLE001
            device.set_version(3.3)
        device.set_socketTimeout(2.5)
        return device

    def set_dps(self, light: LightConfig, dps: dict[int, Any]) -> dict[str, Any]:
        try:
            device = self._device(light)
            payload = {str(key): value for key, value in dps.items()}
            result = device.set_multiple_values(payload, nowait=False)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "result": result, "dps": dps}

    def get_dps(self, light: LightConfig) -> dict[str, Any]:
        try:
            device = self._device(light)
            result = device.status()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        dps = result.get("dps") if isinstance(result, dict) else None
        if not isinstance(dps, dict):
            dps = result if isinstance(result, dict) else {}
        return {"ok": True, "dps": dps, "result": result}

    def scan(self, timeout: float = SCAN_TIMEOUT) -> list[dict[str, Any]]:
        if self._scanner is not None:
            return list(self._scanner(timeout) or [])
        try:
            import tinytuya  # type: ignore[import-untyped]
        except Exception:
            return []
        try:
            found = tinytuya.deviceScan(False, max(1, int(timeout)))
        except Exception as exc:  # noqa: BLE001
            logger.debug("tinytuya scan failed: %s", exc)
            return []
        devices: list[dict[str, Any]] = []
        if isinstance(found, dict):
            for ip, info in found.items():
                devices.append(_public_scan_row(ip, info if isinstance(info, dict) else {}))
        elif isinstance(found, list):
            for info in found:
                if isinstance(info, dict):
                    devices.append(_public_scan_row(str(info.get("ip") or ""), info))
        return devices


def _public_scan_row(ip: str, info: dict[str, Any]) -> dict[str, Any]:
    """Scan results never include local keys (the LAN probe does not have them)."""
    host = str(ip or info.get("ip") or "").strip()
    return {
        "ip": host,
        "device_id": str(info.get("gwId") or info.get("id") or info.get("device_id") or ""),
        "name": str(info.get("name") or info.get("product") or "SmartLife Light"),
        "version": str(info.get("version") or DEFAULT_VERSION),
        "product": str(info.get("productKey") or info.get("product") or ""),
    }


def default_transport() -> LightTransport:
    try:
        import tinytuya  # noqa: F401
    except Exception:
        return MissingTinytuya()
    return TinytuyaTransport()


class SmartLights:
    """Non-blocking Tuya LAN light controller. Timeouts stay ~2–3s per bulb."""

    def __init__(
        self,
        lights: list[LightConfig] | None = None,
        *,
        config_path: str | Path | None = None,
        transport: LightTransport | None = None,
        cloud_factory: CloudFactory | None = None,
    ):
        self.lights = list(lights or [])
        self.config_path = Path(config_path) if config_path else None
        self.transport = transport if transport is not None else default_transport()
        self._cloud_factory = cloud_factory
        self._last_states: dict[str, LightState] = {}

    def summary(self) -> dict[str, Any]:
        return {
            "count": len(self.lights),
            "lights": [item.public_dict() for item in self.lights],
            "transport": type(self.transport).__name__,
        }

    def list_lights(self) -> list[dict[str, Any]]:
        return [item.public_dict() for item in self.lights]

    def resolve(self, target: str | None) -> list[LightConfig]:
        raw = str(target or "").strip()
        if not raw or raw.lower() in {"all", "*", "house", "everything"}:
            return list(self.lights)
        key = raw.lower()
        slug = slugify(raw)
        matched = [
            item
            for item in self.lights
            if item.id.lower() == key
            or item.slug == slug
            or item.name.lower() == key
            or (item.room and item.room.lower() == key)
        ]
        if matched:
            return matched
        # Partial name / room match for voice ("living room light", "kitchen").
        partial = [
            item
            for item in self.lights
            if key in item.name.lower()
            or key in item.id.lower()
            or (item.room and key in item.room.lower())
            or slug in item.slug
        ]
        return partial

    def add_light(self, payload: dict[str, Any]) -> dict[str, Any]:
        light = light_from_mapping(payload)
        if not light.name:
            return {"ok": False, "error": "name is required"}
        if light.ip and not is_lan_ip(light.ip):
            return {"ok": False, "error": "light IP must be a local LAN address"}
        existing = next((item for item in self.lights if item.id == light.id or item.slug == light.slug), None)
        if existing is not None:
            for field_name in ("name", "room", "ip", "device_id", "version"):
                value = getattr(light, field_name)
                if value:
                    setattr(existing, field_name, value)
            if "local_key" in payload and payload.get("local_key") is not None:
                existing.local_key = str(payload.get("local_key") or "")
            if "supports_color" in payload:
                existing.supports_color = bool(payload["supports_color"])
            if "supports_temp" in payload:
                existing.supports_temp = bool(payload["supports_temp"])
            self._persist()
            return {"ok": True, "updated": True, "light": existing.public_dict()}
        self.lights.append(light)
        self._persist()
        return {"ok": True, "created": True, "light": light.public_dict()}

    def remove_light(self, light_id: str) -> dict[str, Any]:
        slug = slugify(light_id)
        before = len(self.lights)
        self.lights = [item for item in self.lights if item.id != light_id and item.slug != slug]
        if len(self.lights) == before:
            return {"ok": False, "error": f"no light '{light_id}'"}
        self._persist()
        return {"ok": True, "removed": light_id}

    def scan_lights(self, timeout: float = SCAN_TIMEOUT) -> dict[str, Any]:
        try:
            found = self.transport.scan(timeout=timeout)
        except TypeError:
            found = self.transport.scan(timeout)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "lights": []}
        rows = []
        for item in found or []:
            if not isinstance(item, dict):
                continue
            ip = str(item.get("ip") or "")
            if ip and not is_lan_ip(ip):
                continue
            # Never leak a key if a scanner accidentally included one.
            rows.append(
                {
                    "ip": ip,
                    "device_id": str(item.get("device_id") or item.get("gwId") or ""),
                    "name": str(item.get("name") or "SmartLife Light"),
                    "version": str(item.get("version") or DEFAULT_VERSION),
                    "product": str(item.get("product") or ""),
                }
            )
        hint = None
        if not rows and isinstance(self.transport, MissingTinytuya):
            hint = "SmartLife scanning is not installed on this Beacon yet. Lights extra: pip install 'grok-spot[iot]'."
        return {"ok": True, "lights": rows, "count": len(rows), "hint": hint}

    def import_devices_json(self, payload: Any, *, scan_match: bool = True) -> dict[str, Any]:
        """Save bulbs from a tinytuya ``devices.json`` (array, wrapper, or one object).

        Local keys are written to config.yaml (chmod 600) and never returned.
        Missing IPs are filled from a LAN scan when the device id matches.
        """
        devices = _normalize_devices_json(payload)
        if not devices:
            return {
                "ok": False,
                "error": "No bulbs found in that file. Drop a SmartLife devices.json export, or a single device object.",
                "imported": 0,
                "lights": [],
            }
        lan_by_id: dict[str, dict[str, Any]] = {}
        if scan_match:
            try:
                scanned = self.scan_lights()
            except Exception:  # noqa: BLE001
                scanned = {"lights": []}
            for row in scanned.get("lights") or []:
                did = str(row.get("device_id") or "")
                if did:
                    lan_by_id[did] = row
        imported: list[dict[str, Any]] = []
        skipped: list[str] = []
        for raw in devices:
            mapped = _light_payload_from_tuya_row(raw, lan_by_id)
            if not mapped.get("device_id") and not mapped.get("name"):
                skipped.append("unnamed")
                continue
            if mapped.get("ip") and not is_lan_ip(str(mapped["ip"])):
                skipped.append(str(mapped.get("name") or mapped.get("device_id") or "bulb"))
                continue
            result = self.add_light(mapped)
            if result.get("ok"):
                imported.append(result.get("light") or {})
            else:
                skipped.append(str(mapped.get("name") or mapped.get("device_id") or "bulb"))
        imported = [{k: v for k, v in (item or {}).items() if k != "local_key"} for item in imported]
        message = (
            f"Saved {len(imported)} SmartLife bulb(s) with local keys on this Beacon. "
            "Cloud login was not stored. Control is LOCAL ONLY from now on."
        )
        if not imported:
            message = "No bulbs could be saved. Check that the file is a SmartLife devices.json export."
        return {
            "ok": bool(imported),
            "imported": len(imported),
            "lights": imported,
            "skipped": skipped or None,
            "message": message,
        }

    def cloud_import(
        self,
        payload: dict[str, Any] | None,
        *,
        cloud_factory: CloudFactory | None = None,
    ) -> dict[str, Any]:
        """One-time Tuya Cloud fetch of local keys. Credentials are never written to disk."""
        data = payload if isinstance(payload, dict) else {}
        api_key = str(
            data.get("api_key") or data.get("access_id") or data.get("client_id") or data.get("AccessID") or ""
        ).strip()
        api_secret = str(
            data.get("api_secret")
            or data.get("access_secret")
            or data.get("client_secret")
            or data.get("AccessSecret")
            or ""
        ).strip()
        api_region = str(data.get("api_region") or data.get("region") or data.get("apiRegion") or "us").strip() or "us"
        api_device_id = str(
            data.get("api_device_id") or data.get("device_id") or data.get("apiDeviceID") or ""
        ).strip()
        if not api_key or not api_secret:
            return {
                "ok": False,
                "error": "Access ID and Access Secret are required. They are used once and never saved.",
            }
        factory = cloud_factory if cloud_factory is not None else self._cloud_factory
        client = None
        try:
            if factory is not None:
                client = factory(
                    api_region=api_region,
                    api_key=api_key,
                    api_secret=api_secret,
                    api_device_id=api_device_id,
                )
            else:
                try:
                    import tinytuya  # type: ignore[import-untyped]
                except Exception:
                    return {
                        "ok": False,
                        "error": "SmartLife support is not installed on this Beacon yet.",
                    }
                kwargs: dict[str, Any] = {
                    "apiRegion": api_region,
                    "apiKey": api_key,
                    "apiSecret": api_secret,
                }
                if api_device_id:
                    kwargs["apiDeviceID"] = api_device_id
                client = tinytuya.Cloud(**kwargs)
            devices = client.getdevices() if client is not None else []
        except Exception as exc:  # noqa: BLE001
            logger.warning("tinytuya cloud import failed: %s", redact_secrets(str(exc), api_key, api_secret))
            return {
                "ok": False,
                "error": "Could not fetch local keys. Check Access ID, Access Secret, and region. Nothing was saved.",
            }
        finally:
            # Drop credentials from this frame as soon as the call returns.
            api_secret = ""
            api_key = ""
        if isinstance(devices, dict):
            devices = devices.get("devices") or devices.get("result") or []
        if not isinstance(devices, list) or not devices:
            return {
                "ok": False,
                "error": "No bulbs came back from SmartLife. Confirm the project includes your lights, then try again.",
                "imported": 0,
                "lights": [],
            }
        result = self.import_devices_json(devices, scan_match=True)
        # Never echo cloud fields even if a caller stuffed them into devices.
        if isinstance(result, dict):
            result.pop("api_key", None)
            result.pop("api_secret", None)
            result.pop("api_key_present", None)
            if result.get("ok"):
                result["message"] = (
                    f"Saved {result.get('imported') or 0} SmartLife bulb(s) with local keys. "
                    "The one-time cloud login was discarded. Control is LOCAL ONLY from now on."
                )
        return result

    def get_status(self, target: str | None = "all") -> dict[str, Any]:
        chosen = self.resolve(target)
        if not self.lights:
            return {
                "ok": False,
                "error": "No SmartLife lights are configured yet. Add a bulb in the phone UI or under smart_home.lights in config.yaml.",
            }
        if not chosen:
            return {"ok": False, "error": f"No light matched '{target}'."}
        reports: list[dict[str, Any]] = []
        for light in chosen:
            reports.append(self._status_one(light))
        return {
            "ok": True,
            "lights": reports,
            "count": len(reports),
            "message": self._status_message(reports),
        }

    def turn_on(self, target: str | None = "all") -> dict[str, Any]:
        return self._switch(target, True)

    def turn_off(self, target: str | None = "all") -> dict[str, Any]:
        return self._switch(target, False)

    def set_brightness(self, target: str | None, value: Any) -> dict[str, Any]:
        try:
            percent = clamp_brightness(value)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        dps = _dps_map(
            (DPS_SWITCH, True),
            (DPS_MODE, "white"),
            (DPS_BRIGHTNESS, brightness_to_tuya(percent)),
        )
        return self._apply(target, dps, extra={"brightness": percent, "on": True})

    def set_color_temp(self, target: str | None, value: Any) -> dict[str, Any]:
        try:
            kelvin, tuya = parse_color_temp(value)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        dps = _dps_map(
            (DPS_SWITCH, True),
            (DPS_MODE, "white"),
            (DPS_TEMP, tuya),
        )
        return self._apply(target, dps, extra={"temp_k": kelvin, "on": True})

    def set_color(self, target: str | None, value: Any) -> dict[str, Any]:
        rgb = parse_color(str(value or ""))
        if rgb is None:
            return {"ok": False, "error": f"unknown color '{value}'"}
        hex_hsv = rgb_to_hsv_hex(rgb)
        hex_rgb = f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}"
        dps = _dps_map(
            (DPS_SWITCH, True),
            (DPS_MODE, "colour"),
            (DPS_COLOR, hex_hsv),
        )
        return self._apply(target, dps, extra={"color": hex_rgb, "on": True})

    def control(
        self,
        action: str,
        target: str | None = "all",
        value: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower().replace("-", "_")
        payload = value if value is not None else kwargs.get("brightness", kwargs.get("color", kwargs.get("temp")))
        if act in {"on", "turn_on"}:
            return self.turn_on(target)
        if act in {"off", "turn_off"}:
            return self.turn_off(target)
        if act in {"toggle"}:
            status = self.get_status(target)
            if not status.get("ok"):
                return status
            lights = status.get("lights") or []
            any_on = any(item.get("on") for item in lights)
            return self.turn_off(target) if any_on else self.turn_on(target)
        if act in {"brightness", "dim", "set_brightness"}:
            return self.set_brightness(target, payload if payload is not None else kwargs.get("brightness"))
        if act in {"color", "colour", "set_color"}:
            return self.set_color(target, payload if payload is not None else kwargs.get("color"))
        if act in {"temp", "temperature", "color_temp", "colourtemp", "kelvin"}:
            return self.set_color_temp(target, payload if payload is not None else kwargs.get("temp"))
        if act in {"status", "state", "get"}:
            return self.get_status(target)
        return {"ok": False, "error": f"unknown light action '{action}'"}

    def _switch(self, target: str | None, on: bool) -> dict[str, Any]:
        dps = _dps_map((DPS_SWITCH, on))
        return self._apply(target, dps, extra={"on": on})

    def _apply(self, target: str | None, dps: dict[int, Any], *, extra: dict[str, Any]) -> dict[str, Any]:
        chosen = self.resolve(target)
        if not self.lights:
            return {
                "ok": False,
                "error": "No SmartLife lights are configured yet. Add a bulb in the phone UI or under smart_home.lights in config.yaml.",
            }
        if not chosen:
            return {"ok": False, "error": f"No light matched '{target}'."}
        results: list[dict[str, Any]] = []
        errors: list[str] = []
        for light in chosen:
            check = self._require_ready(light)
            if check:
                errors.append(f"{light.name}: {check['error']}")
                results.append({"ok": False, "id": light.id, "name": light.name, "error": check["error"]})
                continue
            response = self.transport.set_dps(light, dps)
            ok = bool(response.get("ok", True)) if isinstance(response, dict) else True
            row = {"ok": ok, "id": light.id, "name": light.name, "room": light.room, **extra}
            if isinstance(response, dict) and response.get("error"):
                row["ok"] = False
                row["error"] = response["error"]
                errors.append(f"{light.name}: {response['error']}")
            results.append(row)
            if row["ok"]:
                state = self._last_states.get(light.id) or LightState()
                if "on" in extra:
                    state.on = bool(extra["on"])
                if "brightness" in extra:
                    state.brightness = int(extra["brightness"])
                if "temp_k" in extra:
                    state.temp_k = int(extra["temp_k"])
                if "color" in extra:
                    state.color = str(extra["color"])
                self._last_states[light.id] = state
        ok = bool(results) and all(item.get("ok") for item in results)
        names = ", ".join(item.get("name") or item.get("id") or "" for item in results)
        if extra.get("on") is True and "brightness" not in extra and "color" not in extra and "temp_k" not in extra:
            message = f"Turned on {names}." if ok else f"Could not turn on every light ({'; '.join(errors)})."
        elif extra.get("on") is False:
            message = f"Turned off {names}." if ok else f"Could not turn off every light ({'; '.join(errors)})."
        elif "brightness" in extra:
            message = f"Set {names} to {extra['brightness']}%." if ok else f"Brightness update failed ({'; '.join(errors)})."
        elif "color" in extra:
            message = f"Set {names} to {extra['color']}." if ok else f"Color update failed ({'; '.join(errors)})."
        elif "temp_k" in extra:
            message = f"Set {names} to {extra['temp_k']}K." if ok else f"Color temperature update failed ({'; '.join(errors)})."
        else:
            message = names
        return {
            "ok": ok,
            "lights": results,
            "count": len(results),
            "message": message,
            "errors": errors or None,
        }

    def _status_one(self, light: LightConfig) -> dict[str, Any]:
        pub = light.public_dict()
        check = self._require_ready(light)
        if check:
            cached = self._last_states.get(light.id)
            pub.update({"ok": False, "error": check["error"], **(cached.as_dict() if cached else {})})
            return pub
        response = self.transport.get_dps(light)
        if not isinstance(response, dict) or not response.get("ok", True):
            error = (response or {}).get("error") if isinstance(response, dict) else "status failed"
            cached = self._last_states.get(light.id)
            pub.update({"ok": False, "error": error, **(cached.as_dict() if cached else {})})
            return pub
        dps = response.get("dps") if isinstance(response.get("dps"), dict) else {}
        switch = _first_dps(dps, DPS_SWITCH)
        bright = tuya_to_brightness(_first_dps(dps, DPS_BRIGHTNESS))
        temp = tuya_to_kelvin(_first_dps(dps, DPS_TEMP))
        color_raw = _first_dps(dps, DPS_COLOR)
        rgb = hsv_hex_to_rgb(str(color_raw)) if color_raw else None
        mode = _first_dps(dps, DPS_MODE)
        on = None if switch is None else bool(switch)
        color = f"#{rgb[0]:02x}{rgb[1]:02x}{rgb[2]:02x}" if rgb else None
        state = LightState(on=on, brightness=bright, temp_k=temp, color=color, mode=str(mode) if mode else None, raw=dps)
        self._last_states[light.id] = state
        pub.update({"ok": True, **state.as_dict()})
        return pub

    def _status_message(self, reports: list[dict[str, Any]]) -> str:
        bits = []
        for item in reports:
            name = item.get("name") or item.get("id")
            if item.get("on") is True:
                extra = f" at {item['brightness']}%" if item.get("brightness") is not None else ""
                bits.append(f"{name} is on{extra}")
            elif item.get("on") is False:
                bits.append(f"{name} is off")
            else:
                bits.append(f"{name} status unknown")
        return "; ".join(bits) + "."

    def _require_ready(self, light: LightConfig) -> dict[str, Any] | None:
        if not light.ip:
            return {"ok": False, "error": f"{light.name} has no IP yet"}
        if not is_lan_ip(light.ip):
            return {"ok": False, "error": "light IP must be on the local LAN"}
        if not light.device_id:
            return {"ok": False, "error": f"{light.name} is missing device_id"}
        if not light.local_key:
            return {
                "ok": False,
                "error": (
                    f"{light.name} is missing a local key. Use Scan Wi-Fi then Import keys "
                    "(devices.json or one-time SmartLife login) — never type an IP address."
                ),
            }
        return None

    def _persist(self) -> None:
        if self.config_path is None:
            return
        try:
            persist_lights(self.config_path, self.lights)
        except Exception:
            logger.warning("could not persist lights to %s", self.config_path, exc_info=True)


