"""Local-LAN Samsung Tizen Smart TV remote (2018+).

Discovery, pairing, Wake-on-LAN, key commands, and app launch all stay on the
home Wi-Fi. No hub, no cloud, no commercial video streaming on NOIC Beacon.
Optional ``tv.tv_playa_url`` is a pass-through to a future local TV Playa REST
backend (Watch Memory / profiles / Anti-Flip Rescue) so Grok is not billed twice.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import os
import ssl
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus, urljoin, urlparse

import yaml

from grok_spot.lan_discovery import ssdp_search

logger = logging.getLogger("grok_spot.tv_remote")

SSDP_TV_ST = "urn:samsung.com:device:RemoteControlReceiver:1"
SSDP_ALL_ST = "ssdp:all"
REMOTE_NAME = "NOIC Beacon"
CONNECT_TIMEOUT = 2.5
SEND_TIMEOUT = 2.5
PAIR_WAIT_SECONDS = 30.0
KEY_PACE_SECONDS = 0.18
APP_LAUNCH_SETTLE_SECONDS = 1.5
MAX_KEY_REPEAT = 15
YOUTUBE_APP_ID = "111299001912"
WOL_PORT = 9
HTTP_PORT = 8001
TLS_PORT = 8002

SAMSUNG_KEYS = frozenset(
    {
        "KEY_POWER",
        "KEY_VOLUP",
        "KEY_VOLDOWN",
        "KEY_MUTE",
        "KEY_PLAY",
        "KEY_PAUSE",
        "KEY_PLAYPAUSE",
        "KEY_PLAY_BACK",
        "KEY_STOP",
        "KEY_REWIND",
        "KEY_FF",
        "KEY_UP",
        "KEY_DOWN",
        "KEY_LEFT",
        "KEY_RIGHT",
        "KEY_ENTER",
        "KEY_RETURN",
        "KEY_HOME",
        "KEY_MENU",
        "KEY_EXIT",
        "KEY_CHUP",
        "KEY_CHDOWN",
        "KEY_SOURCE",
    }
)

KEY_ALIASES = {
    "power": "KEY_POWER",
    "on": "KEY_POWER",
    "off": "KEY_POWER",
    "volumeup": "KEY_VOLUP",
    "volup": "KEY_VOLUP",
    "volume_up": "KEY_VOLUP",
    "up volume": "KEY_VOLUP",
    "volumedown": "KEY_VOLDOWN",
    "voldown": "KEY_VOLDOWN",
    "volume_down": "KEY_VOLDOWN",
    "mute": "KEY_MUTE",
    "play": "KEY_PLAY",
    "pause": "KEY_PAUSE",
    "playpause": "KEY_PLAYPAUSE",
    "play_pause": "KEY_PLAYPAUSE",
    "playback": "KEY_PLAY_BACK",
    "play_back": "KEY_PLAY_BACK",
    "previous": "KEY_PLAY_BACK",
    "stop": "KEY_STOP",
    "rewind": "KEY_REWIND",
    "rw": "KEY_REWIND",
    "ff": "KEY_FF",
    "fastforward": "KEY_FF",
    "fast_forward": "KEY_FF",
    "up": "KEY_UP",
    "down": "KEY_DOWN",
    "left": "KEY_LEFT",
    "right": "KEY_RIGHT",
    "enter": "KEY_ENTER",
    "ok": "KEY_ENTER",
    "select": "KEY_ENTER",
    "back": "KEY_RETURN",
    "return": "KEY_RETURN",
    "home": "KEY_HOME",
    "menu": "KEY_MENU",
    "exit": "KEY_EXIT",
    "chup": "KEY_CHUP",
    "channelup": "KEY_CHUP",
    "channel_up": "KEY_CHUP",
    "chdown": "KEY_CHDOWN",
    "channeldown": "KEY_CHDOWN",
    "channel_down": "KEY_CHDOWN",
    "source": "KEY_SOURCE",
    "input": "KEY_SOURCE",
    "hdmi": "KEY_SOURCE",
}

# Well-known Samsung Tizen app ids. Values are 2019+ Tizen IDs where Samsung
# renamed them; 2016–2018 IDs stay in APP_ID_CANDIDATES as fallbacks.
# TV Playa is local REST, not an app id.
APP_IDS = {
    "youtube": YOUTUBE_APP_ID,
    "netflix": "3201907018807",
    "prime": "3201910019365",
    "prime video": "3201910019365",
    "primevideo": "3201910019365",
    "amazon": "3201910019365",
    "amazon prime": "3201910019365",
    "apple tv": "3201807016597",
    "appletv": "3201807016597",
    "hulu": "3201601007625",
    "disney": "3201901017640",
    "disney+": "3201901017640",
    "disney plus": "3201901017640",
    "plex": "3201512006963",
    "spotify": "3201606009684",
    "browser": "org.tizen.browser",
    "internet": "org.tizen.browser",
}

# Candidate app IDs in launch/status priority order (2019+ Tizen first, then
# 2016–2018). Apps Samsung did not rename have a single ID.
_NETFLIX_IDS = ["3201907018807", "11101200001"]
_PRIME_IDS = ["3201910019365", "3201512006785"]
_HULU_IDS = ["3201601007625", "3201601007250"]
APP_ID_CANDIDATES: dict[str, list[str]] = {
    name: [app_id] for name, app_id in APP_IDS.items()
} | {
    "netflix": _NETFLIX_IDS,
    "prime": _PRIME_IDS,
    "prime video": _PRIME_IDS,
    "primevideo": _PRIME_IDS,
    "amazon": _PRIME_IDS,
    "amazon prime": _PRIME_IDS,
    "hulu": _HULU_IDS,
}

PLAYA_PATHS = {
    "watch_memory": "/watch-memory",
    "watch memory": "/watch-memory",
    "profiles": "/profiles",
    "anti_flip": "/anti-flip",
    "anti-flip": "/anti-flip",
    "anti flip": "/anti-flip",
    "anti_flip_rescue": "/anti-flip",
}

HttpFn = Callable[..., Any]
SsdpFn = Callable[..., list[dict[str, str]]]
UdpFn = Callable[[bytes, tuple[str, int]], None]
WsSessionFn = Callable[..., Any]


@dataclass
class TvConfig:
    enabled: bool = False
    ip: str = ""
    mac: str = ""
    port: int = TLS_PORT
    use_tls: bool = True
    token: str = ""
    name: str = REMOTE_NAME
    tv_playa_url: str = ""
    device_name: str = ""
    model: str = ""

    @property
    def playa_configured(self) -> bool:
        return bool(str(self.tv_playa_url or "").strip())

    @property
    def configured(self) -> bool:
        return bool(str(self.ip or "").strip())

    def public_dict(self) -> dict[str, Any]:
        """Config for APIs/UI — never includes the pairing token value."""
        return {
            "enabled": bool(self.enabled),
            "ip": self.ip or "",
            "mac": self.mac or "",
            "port": int(self.port or TLS_PORT),
            "use_tls": bool(self.use_tls),
            "name": self.name or REMOTE_NAME,
            "tv_playa_url": self.tv_playa_url or "",
            "device_name": self.device_name or "",
            "model": self.model or "",
            "token_present": bool(str(self.token or "").strip()),
            "playa_configured": self.playa_configured,
        }


@dataclass
class DiscoveredTV:
    ip: str
    name: str = ""
    model: str = ""
    mac: str = ""
    token_auth: bool | None = None
    location: str = ""
    usn: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def tv_config_from_mapping(raw: dict[str, Any] | None) -> TvConfig:
    data = raw if isinstance(raw, dict) else {}
    port = data.get("port", TLS_PORT)
    try:
        port_i = int(port if port not in (None, "") else TLS_PORT)
    except (TypeError, ValueError):
        port_i = TLS_PORT
    return TvConfig(
        enabled=bool(data.get("enabled", False)),
        ip=str(data.get("ip") or "").strip(),
        mac=normalize_mac(str(data.get("mac") or "")),
        port=port_i,
        use_tls=bool(data.get("use_tls", True)),
        token=str(data.get("token") or ""),
        name=str(data.get("name") or REMOTE_NAME),
        tv_playa_url=str(data.get("tv_playa_url") or "").strip(),
        device_name=str(data.get("device_name") or data.get("tv_name") or ""),
        model=str(data.get("model") or ""),
    )


def normalize_mac(value: str) -> str:
    hex_chars = "".join(ch for ch in (value or "") if ch.isalnum())
    if len(hex_chars) != 12:
        return (value or "").strip().upper()
    parts = [hex_chars[i : i + 2] for i in range(0, 12, 2)]
    return ":".join(p.upper() for p in parts)


def mac_bytes(value: str) -> bytes | None:
    normalized = normalize_mac(value)
    hex_chars = normalized.replace(":", "")
    if len(hex_chars) != 12:
        return None
    try:
        return bytes.fromhex(hex_chars)
    except ValueError:
        return None


def magic_packet(mac: str) -> bytes | None:
    raw = mac_bytes(mac)
    if raw is None:
        return None
    return b"\xff" * 6 + raw * 16


def is_lan_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return False
    return bool(addr.is_private or addr.is_loopback or addr.is_link_local)


def is_lan_url(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if not host:
        return False
    if host.endswith(".local") or host in {"localhost"}:
        return True
    return is_lan_ip(host)


def resolve_key(name: str) -> str | None:
    raw = str(name or "").strip()
    if not raw:
        return None
    upper = raw.upper().replace(" ", "_")
    if not upper.startswith("KEY_"):
        upper = f"KEY_{upper}"
    if upper in SAMSUNG_KEYS:
        return upper
    alias = KEY_ALIASES.get(raw.lower().replace("-", "_").replace(" ", "_"))
    if alias:
        return alias
    alias = KEY_ALIASES.get(raw.lower().strip())
    return alias if alias in SAMSUNG_KEYS else None


def resolve_app_candidates(name: str) -> list[tuple[str, str]]:
    """Return ``[(app_id, friendly_name), ...]`` in priority order (2019+ first).

    TV Playa is not a Tizen app id and yields an empty list.
    """
    raw = str(name or "").strip()
    if not raw:
        return []
    key = raw.lower()
    if key in {"tv playa", "tvplaya", "tv_playa", "playa"}:
        return []
    ids = APP_ID_CANDIDATES.get(key)
    if ids:
        return [(app_id, key) for app_id in ids]
    app_id = APP_IDS.get(key)
    if app_id:
        return [(app_id, key)]
    if raw in APP_IDS.values() or raw[:1].isdigit() or "." in raw:
        return [(raw, raw)]
    return []


def resolve_app_id(name: str) -> tuple[str | None, str]:
    """Return the primary (app_id, friendly_name). TV Playa is not a Tizen app id."""
    raw = str(name or "").strip()
    if not raw:
        return None, ""
    key = raw.lower()
    if key in {"tv playa", "tvplaya", "tv_playa", "playa"}:
        return None, "TV Playa"
    candidates = resolve_app_candidates(raw)
    if candidates:
        return candidates[0]
    return None, raw


def remote_name_b64(name: str = REMOTE_NAME) -> str:
    return base64.b64encode((name or REMOTE_NAME).encode("utf-8")).decode("ascii")


def ws_url(ip: str, *, port: int, use_tls: bool, name: str, token: str = "") -> str:
    scheme = "wss" if use_tls else "ws"
    url = (
        f"{scheme}://{ip}:{int(port)}/api/v2/channels/samsung.remote.control"
        f"?name={remote_name_b64(name)}"
    )
    if token:
        url += f"&token={token}"
    return url


def key_payload(key: str) -> dict[str, Any]:
    return {
        "method": "ms.remote.control",
        "params": {
            "Cmd": "Click",
            "DataOfCmd": key,
            "Option": "false",
            "TypeOfRemote": "SendRemoteKey",
        },
    }


def app_launch_payload(app_id: str, meta_tag: str | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {"appId": app_id, "action_type": "DEEP_LINK"}
    if meta_tag:
        data["metaTag"] = meta_tag
    return {
        "method": "ms.channel.emit",
        "params": {
            "event": "ed.apps.launch",
            "to": "host",
            "data": data,
        },
    }


def text_input_payload(text: str) -> dict[str, Any]:
    """Samsung Tizen ``SendInputString`` — UTF-8 text as standard base64 in ``Cmd``."""
    encoded = base64.b64encode(str(text).encode("utf-8")).decode("ascii")
    return {
        "method": "ms.remote.control",
        "params": {
            "Cmd": encoded,
            "DataOfCmd": "base64",
            "Option": "false",
            "TypeOfRemote": "SendInputString",
        },
    }


def text_input_end_payload() -> dict[str, Any]:
    return {
        "method": "ms.remote.control",
        "params": {
            "Cmd": "",
            "DataOfCmd": "base64",
            "Option": "false",
            "TypeOfRemote": "SendInputEnd",
        },
    }


def youtube_search_meta(query: str) -> str:
    return f"https://www.youtube.com/results?search_query={quote_plus(str(query or '').strip())}"


def _is_current_search_target(app: str | None) -> bool:
    key = str(app or "").strip().lower()
    return key in {"", "current", "here", "open", "tv", "search", "this", "app"}


def _is_youtube_target(app: str | None) -> bool:
    key = str(app or "").strip().lower().replace("_", " ")
    return key in {"youtube", "yt", "you tube", "you-tube"}


def relaxed_ssl_context() -> ssl.SSLContext:
    """2018 Samsung Tizen TVs present a self-signed LAN certificate."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _peer_ip(headers: dict[str, str]) -> str:
    location = headers.get("location") or ""
    if location:
        host = urlparse(location).hostname
        if host:
            return host
    peer = headers.get("peer") or ""
    if ":" in peer:
        return peer.rsplit(":", 1)[0]
    return peer


def _looks_like_samsung(headers: dict[str, str]) -> bool:
    blob = " ".join(
        str(headers.get(key) or "")
        for key in ("st", "server", "usn", "location", "nt")
    ).lower()
    return "samsung" in blob or "remotecontrolreceiver" in blob


def persist_tv_config(path: str | Path, cfg: TvConfig) -> dict[str, Any]:
    """Write the ``tv:`` section, including the local pairing token.

    Other secrets (API keys, HA tokens, Wi-Fi passwords) are not touched.
    """
    config_path = Path(path)
    data: dict[str, Any] = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    tv = dict(data.get("tv") or {})
    tv.update(
        {
            "enabled": bool(cfg.enabled),
            "ip": cfg.ip or "",
            "mac": cfg.mac or "",
            "port": int(cfg.port or TLS_PORT),
            "use_tls": bool(cfg.use_tls),
            "token": cfg.token or "",
            "name": cfg.name or REMOTE_NAME,
            "tv_playa_url": cfg.tv_playa_url or "",
        }
    )
    if cfg.device_name:
        tv["device_name"] = cfg.device_name
    if cfg.model:
        tv["model"] = cfg.model
    data["tv"] = tv
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        logger.debug("could not chmod 600 %s", config_path)
    return data


class SamsungTVRemote:
    """Non-blocking Samsung Tizen LAN remote. Timeouts stay ~2–3s except pairing."""

    def __init__(
        self,
        config: TvConfig | None = None,
        *,
        config_path: str | Path | None = None,
        http: HttpFn | None = None,
        ssdp: SsdpFn | None = None,
        udp_send: UdpFn | None = None,
        ws_session: WsSessionFn | None = None,
        sleep: Callable[[float], None] | None = None,
        on_token: Callable[[str], None] | None = None,
    ):
        self.config = config or TvConfig()
        self.config_path = Path(config_path) if config_path else None
        self._http = http
        self._ssdp = ssdp
        self._udp_send = udp_send
        self._ws_session = ws_session
        self._sleep = sleep or time.sleep
        self._on_token = on_token
        self._lock = threading.Lock()
        self._last_reachable: bool | None = None
        self._last_error: str | None = None

    # ------------------------------------------------------------------ status
    def summary(self) -> dict[str, Any]:
        pub = self.config.public_dict()
        pub.update(
            {
                "reachable": self._last_reachable,
                "paired": pub["token_present"] or not self.config.use_tls,
                "error": self._last_error,
            }
        )
        return pub

    def status(self, *, probe: bool = True) -> dict[str, Any]:
        """Configured IP/MAC, pairing, reachability. Never returns the token."""
        snap = self.summary()
        if not self.config.configured:
            snap.update({"ok": True, "reachable": False, "power": "unknown"})
            return snap
        if not is_lan_ip(self.config.ip):
            snap.update(
                {
                    "ok": False,
                    "error": "TV IP must be on the local LAN",
                    "reachable": False,
                    "power": "unknown",
                }
            )
            return snap
        if not probe:
            snap["ok"] = True
            return snap
        info = self.probe(self.config.ip)
        reachable = bool(info.get("ok"))
        self._last_reachable = reachable
        if reachable:
            self._last_error = None
            device = info.get("device") if isinstance(info.get("device"), dict) else {}
            name = str(info.get("name") or device.get("name") or "")
            model = str(device.get("model") or device.get("modelName") or "")
            mac = normalize_mac(str(device.get("wifiMac") or device.get("wifi_mac") or self.config.mac))
            if name:
                self.config.device_name = name
            if model:
                self.config.model = model
            if mac and len(mac.replace(":", "")) == 12:
                self.config.mac = mac
            token_auth = device.get("TokenAuthSupport")
            snap.update(
                {
                    "ok": True,
                    "reachable": True,
                    "power": "on",
                    "device_name": self.config.device_name,
                    "model": self.config.model,
                    "mac": self.config.mac,
                    "token_auth": _truthy(token_auth),
                }
            )
            return snap
        self._last_error = str(info.get("error") or "TV is not reachable")
        snap.update(
            {
                "ok": True,
                "reachable": False,
                "power": "off",
                "error": self._last_error,
            }
        )
        return snap

    # -------------------------------------------------------------- discovery
    def discover(self, *, timeout: float = 1.5) -> dict[str, Any]:
        """SSDP + HTTP probe. Never scans the public internet."""
        responses: list[dict[str, str]] = []
        search = self._ssdp or ssdp_search
        try:
            responses.extend(search(timeout=timeout, st=SSDP_TV_ST) or [])
        except Exception as exc:  # noqa: BLE001
            logger.debug("SSDP TV search failed: %s", exc)
        try:
            responses.extend(search(timeout=min(timeout, 1.2), st=SSDP_ALL_ST) or [])
        except Exception as exc:  # noqa: BLE001
            logger.debug("SSDP all search failed: %s", exc)

        found: dict[str, DiscoveredTV] = {}
        for headers in responses:
            if not _looks_like_samsung(headers):
                continue
            ip = _peer_ip(headers)
            if not ip or not is_lan_ip(ip) or ip in found:
                continue
            found[ip] = DiscoveredTV(
                ip=ip,
                location=str(headers.get("location") or ""),
                usn=str(headers.get("usn") or ""),
                name=str(headers.get("server") or "Samsung TV"),
            )

        tvs: list[dict[str, Any]] = []
        for item in found.values():
            probed = self.probe(item.ip)
            if probed.get("ok"):
                device = probed.get("device") if isinstance(probed.get("device"), dict) else {}
                item.name = str(probed.get("name") or device.get("name") or item.name)
                item.model = str(device.get("model") or device.get("modelName") or "")
                item.mac = normalize_mac(str(device.get("wifiMac") or device.get("wifi_mac") or ""))
                item.token_auth = _truthy(device.get("TokenAuthSupport"))
            tvs.append(item.as_dict())
        return {"ok": True, "tvs": tvs, "count": len(tvs)}

    def probe(self, ip: str) -> dict[str, Any]:
        if not is_lan_ip(ip):
            return {"ok": False, "error": "IP is not on the local LAN"}
        url = f"http://{ip}:{HTTP_PORT}/api/v2/"
        try:
            payload = self._http_json("GET", url, timeout=CONNECT_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "ip": ip}
        if not isinstance(payload, dict):
            return {"ok": False, "error": "unexpected TV info payload", "ip": ip}
        device = payload.get("device") if isinstance(payload.get("device"), dict) else {}
        return {
            "ok": True,
            "ip": ip,
            "name": payload.get("name") or device.get("name"),
            "device": device,
            "id": payload.get("id"),
            "version": payload.get("version"),
        }

    # ---------------------------------------------------------------- pairing
    def pair(self) -> dict[str, Any]:
        """Open the remote channel so the TV shows Allow; persist the token."""
        check = self._require_ip()
        if check:
            return check
        result = self._run_ws(
            wait_connect=True,
            wait_seconds=PAIR_WAIT_SECONDS,
            messages=None,
        )
        if not result.get("ok"):
            return result
        token = _token_from_payload(result)
        if token:
            self._store_token(token)
            self._persist()
        self.config.enabled = True
        self._persist()
        token_present = bool(str(self.config.token or "").strip())
        if self.config.use_tls and not token_present:
            message = (
                "No pairing token received. Press Allow on the TV within 30 seconds. "
                "Check Samsung TV Settings → General → External Device Manager → "
                "Device Connect Manager → Access Notification → First Time Only."
            )
            return {
                "ok": False,
                "paired": False,
                "token_present": False,
                "ip": self.config.ip,
                "error": message,
                "message": message,
            }
        return {
            "ok": True,
            "paired": token_present or not self.config.use_tls,
            "token_present": token_present,
            "ip": self.config.ip,
            "message": "Click Allow on the TV if prompted. Token is saved locally.",
        }

    def apply_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Save IP/MAC/port/enabled. Rejects non-LAN addresses."""
        if "ip" in patch:
            ip = str(patch.get("ip") or "").strip()
            if ip and not is_lan_ip(ip):
                return {"ok": False, "error": "TV IP must be a local LAN address"}
            self.config.ip = ip
        if "mac" in patch:
            self.config.mac = normalize_mac(str(patch.get("mac") or ""))
        if "port" in patch and patch["port"] not in (None, ""):
            try:
                self.config.port = int(patch["port"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "port must be an integer"}
        if "use_tls" in patch:
            self.config.use_tls = bool(patch["use_tls"])
        if "enabled" in patch:
            self.config.enabled = bool(patch["enabled"])
        if "name" in patch and patch["name"]:
            self.config.name = str(patch["name"])
        if "tv_playa_url" in patch:
            url = str(patch.get("tv_playa_url") or "").strip()
            if url and not is_lan_url(url):
                return {"ok": False, "error": "tv_playa_url must be a local LAN URL"}
            self.config.tv_playa_url = url
        if "token" in patch and patch["token"] is not None:
            self.config.token = str(patch.get("token") or "")
        if "device_name" in patch:
            self.config.device_name = str(patch.get("device_name") or "")
        if "model" in patch:
            self.config.model = str(patch.get("model") or "")
        if self.config.ip and "enabled" not in patch:
            self.config.enabled = True
        self._persist()
        return {"ok": True, **self.summary()}

    def apply_discovered(self, tv: dict[str, Any]) -> dict[str, Any]:
        ip = str(tv.get("ip") or "").strip()
        if not ip:
            return {"ok": False, "error": "discovered TV is missing an IP"}
        token_auth = tv.get("token_auth")
        use_tls = True if token_auth is None else bool(token_auth)
        return self.apply_config(
            {
                "ip": ip,
                "mac": tv.get("mac") or "",
                "enabled": True,
                "use_tls": use_tls,
                "port": TLS_PORT if use_tls else HTTP_PORT,
                "device_name": tv.get("name") or "",
                "model": tv.get("model") or "",
            }
        )

    # ----------------------------------------------------------------- power
    def power(self, action: str = "toggle") -> dict[str, Any]:
        act = str(action or "toggle").strip().lower()
        if act in {"on", "wake"}:
            return self.wake()
        if act in {"off"}:
            reachable = self.probe(self.config.ip).get("ok") if self.config.ip else False
            if not reachable:
                return {"ok": True, "action": "off", "power": "off", "message": "TV already off or unreachable"}
            result = self.send_key("KEY_POWER")
            result["action"] = "off"
            return result
        if act in {"toggle"}:
            return self.send_key("KEY_POWER")
        return {"ok": False, "error": f"unknown power action '{action}'"}

    def wake(self) -> dict[str, Any]:
        if not self.config.mac:
            return {"ok": False, "error": "TV MAC address is not set (needed for Wake-on-LAN)"}
        packet = magic_packet(self.config.mac)
        if packet is None:
            return {"ok": False, "error": f"invalid MAC address '{self.config.mac}'"}
        targets: list[tuple[str, int]] = [("255.255.255.255", WOL_PORT)]
        if self.config.ip and is_lan_ip(self.config.ip):
            targets.append((self.config.ip, WOL_PORT))
            try:
                net = ipaddress.ip_interface(f"{self.config.ip}/24").network
                targets.append((str(net.broadcast_address), WOL_PORT))
            except ValueError:
                pass
        sent = 0
        errors: list[str] = []
        for addr in dict.fromkeys(targets):
            try:
                self._send_udp(packet, addr)
                sent += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{addr[0]}:{addr[1]} {exc}")
        if sent == 0:
            return {"ok": False, "error": errors[0] if errors else "Wake-on-LAN send failed"}
        return {
            "ok": True,
            "action": "on",
            "wol": True,
            "mac": self.config.mac,
            "sent": sent,
        }

    # ------------------------------------------------------------------- keys
    def send_key(self, key: str, count: int = 1) -> dict[str, Any]:
        resolved = resolve_key(key)
        if resolved is None:
            return {"ok": False, "error": f"unknown TV key '{key}'"}
        check = self._require_ready()
        if check:
            return check
        try:
            repeats = max(1, min(MAX_KEY_REPEAT, int(count)))
        except (TypeError, ValueError):
            repeats = 1
        messages = [key_payload(resolved) for _ in range(repeats)]
        result = self._run_ws(
            wait_connect=True,
            wait_seconds=SEND_TIMEOUT,
            messages=messages,
            pace=KEY_PACE_SECONDS if repeats > 1 else 0.0,
        )
        if not result.get("ok"):
            return result
        token = str(result.get("token") or "")
        if token and token != self.config.token:
            self._store_token(token)
            self._persist()
        return {"ok": True, "key": resolved, "count": repeats}

    def volume(self, action: str, steps: int = 1) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if act in {"mute", "unmute", "toggle_mute"}:
            return self.send_key("KEY_MUTE")
        if act in {"up", "raise", "louder", "increase"}:
            return self.send_key("KEY_VOLUP", count=steps)
        if act in {"down", "lower", "quieter", "decrease"}:
            return self.send_key("KEY_VOLDOWN", count=steps)
        return {"ok": False, "error": f"unknown volume action '{action}'"}

    # -------------------------------------------------------------------- apps
    def launch_app(self, app: str, *, meta_tag: str | None = None) -> dict[str, Any]:
        friendly = str(app or "").strip()
        if not friendly:
            return {"ok": False, "error": "app name is required"}
        key = friendly.lower()
        if key in {"tv playa", "tvplaya", "tv_playa", "playa"}:
            if not self.config.playa_configured:
                return {
                    "ok": False,
                    "error": "TV Playa is not configured. Set tv.tv_playa_url to a local REST backend.",
                }
            return self.playa_query("", action="launch")
        check = self._require_ready()
        if check:
            return check
        candidates = resolve_app_candidates(friendly)
        if not candidates:
            return {"ok": False, "error": f"unknown TV app '{friendly}'"}
        last_error: Exception | None = None
        tag = str(meta_tag).strip() if meta_tag else ""
        for app_id, label in candidates:
            url = f"http://{self.config.ip}:{HTTP_PORT}/api/v2/applications/{app_id}"
            body: dict[str, Any] = {}
            if tag:
                body = {"id": app_id, "metaTag": tag}
            try:
                payload = self._http_json("POST", url, timeout=CONNECT_TIMEOUT, json_body=body)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue
            result = {"ok": True, "app": label, "app_id": app_id, "result": payload, "via": "http"}
            if tag:
                result["metaTag"] = tag
            return result
        # All HTTP candidate IDs failed (404 / HTTP error). WebSocket fallback
        # uses the primary 2019+ Tizen ID (ms.channel.emit ed.apps.launch).
        primary_id, label = candidates[0]
        result = self._run_ws(
            wait_connect=True,
            wait_seconds=SEND_TIMEOUT,
            messages=[app_launch_payload(primary_id, meta_tag=tag or None)],
        )
        if not result.get("ok"):
            error = str(last_error) if last_error else result.get("error")
            return {"ok": False, "error": error, "app": label, "app_id": primary_id}
        launched = {"ok": True, "app": label, "app_id": primary_id, "via": "websocket"}
        if tag:
            launched["metaTag"] = tag
        return launched

    def type_text(self, text: str, *, submit: bool = True) -> dict[str, Any]:
        """Type UTF-8 text via the paired WebSocket (SendInputString + SendInputEnd)."""
        value = str(text or "")
        if not value:
            return {"ok": False, "error": "text is required"}
        check = self._require_ready()
        if check:
            return check
        messages = [text_input_payload(value), text_input_end_payload()]
        if submit:
            messages.append(key_payload("KEY_ENTER"))
        result = self._run_ws(
            wait_connect=True,
            wait_seconds=SEND_TIMEOUT,
            messages=messages,
            pace=KEY_PACE_SECONDS,
        )
        if not result.get("ok"):
            return result
        token = str(result.get("token") or "")
        if token and token != self.config.token:
            self._store_token(token)
            self._persist()
        return {"ok": True, "text": value, "submit": bool(submit), "via": "websocket"}

    def search_youtube(self, query: str, *, submit: bool = True) -> dict[str, Any]:
        """Search YouTube on the TV: REST/WS metaTag deep-link, else launch + type."""
        return self.search(query, app="youtube", submit=submit)

    def search(self, query: str, *, app: str | None = None, submit: bool = True) -> dict[str, Any]:
        """Search YouTube or type a query into the currently open TV search box."""
        q = str(query or "").strip()
        if not q:
            return {"ok": False, "error": "search query is required"}
        if _is_current_search_target(app):
            typed = self.type_text(q, submit=submit)
            if typed.get("ok"):
                typed.update({"app": "current", "query": q, "action": "search"})
            return typed
        if _is_youtube_target(app):
            return self._search_youtube(q, submit=submit)
        launched = self.launch_app(str(app))
        if not launched.get("ok"):
            return launched
        self._sleep(APP_LAUNCH_SETTLE_SECONDS)
        typed = self.type_text(q, submit=submit)
        out: dict[str, Any] = {
            "ok": bool(typed.get("ok")),
            "app": launched.get("app") or str(app),
            "app_id": launched.get("app_id"),
            "query": q,
            "launch": launched,
            "typed": typed,
            "via": "launch+type",
            "action": "search",
            "submit": bool(submit),
        }
        if not typed.get("ok"):
            out["error"] = typed.get("error")
        return out

    def _search_youtube(self, query: str, *, submit: bool) -> dict[str, Any]:
        check = self._require_ready()
        if check:
            return check
        app_id = APP_IDS.get("youtube") or YOUTUBE_APP_ID
        meta = youtube_search_meta(query)
        url = f"http://{self.config.ip}:{HTTP_PORT}/api/v2/applications/{app_id}"
        last_error: Exception | None = None
        try:
            payload = self._http_json(
                "POST",
                url,
                timeout=CONNECT_TIMEOUT,
                json_body={"id": app_id, "metaTag": meta},
            )
            return {
                "ok": True,
                "app": "youtube",
                "app_id": app_id,
                "query": query,
                "metaTag": meta,
                "result": payload,
                "via": "http",
                "action": "search",
            }
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        ws_result = self._run_ws(
            wait_connect=True,
            wait_seconds=SEND_TIMEOUT,
            messages=[app_launch_payload(app_id, meta_tag=meta)],
        )
        if ws_result.get("ok"):
            token = str(ws_result.get("token") or "")
            if token and token != self.config.token:
                self._store_token(token)
                self._persist()
            return {
                "ok": True,
                "app": "youtube",
                "app_id": app_id,
                "query": query,
                "metaTag": meta,
                "via": "websocket",
                "action": "search",
            }
        launched = self.launch_app("youtube")
        if not launched.get("ok"):
            return {
                "ok": False,
                "app": "youtube",
                "app_id": app_id,
                "query": query,
                "error": str(last_error or launched.get("error") or ws_result.get("error")),
            }
        self._sleep(APP_LAUNCH_SETTLE_SECONDS)
        typed = self.type_text(query, submit=submit)
        out: dict[str, Any] = {
            "ok": bool(typed.get("ok")),
            "app": "youtube",
            "app_id": app_id,
            "query": query,
            "launch": launched,
            "typed": typed,
            "via": "launch+type",
            "action": "search",
            "submit": bool(submit),
        }
        if not typed.get("ok"):
            out["error"] = typed.get("error")
        return out

    def list_apps(self) -> dict[str, Any]:
        check = self._require_ip()
        if check:
            return check
        url = f"http://{self.config.ip}:{HTTP_PORT}/api/v2/applications/"
        try:
            payload = self._http_json("GET", url, timeout=CONNECT_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": True,
                "apps": [{"name": name, "app_id": app_id} for name, app_id in _unique_apps()],
                "error": str(exc),
                "known_only": True,
            }
        return {"ok": True, "apps": payload, "known": _unique_apps()}

    def app_status(self, app: str) -> dict[str, Any]:
        candidates = resolve_app_candidates(app)
        if not candidates:
            return {"ok": False, "error": f"unknown TV app '{app}'"}
        check = self._require_ip()
        if check:
            return check
        last_error: Exception | None = None
        for app_id, label in candidates:
            url = f"http://{self.config.ip}:{HTTP_PORT}/api/v2/applications/{app_id}"
            try:
                payload = self._http_json("GET", url, timeout=CONNECT_TIMEOUT)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                continue
            return {"ok": True, "app": label, "app_id": app_id, "status": payload}
        primary_id, label = candidates[0]
        error = str(last_error) if last_error else "app not found"
        return {"ok": False, "error": error, "app": label, "app_id": primary_id}

    # --------------------------------------------------------------- TV Playa
    def playa_query(
        self,
        query: str = "",
        *,
        action: str = "watch_memory",
        path: str | None = None,
    ) -> dict[str, Any]:
        """Local REST hook only. Does not call Grok / xAI (no double AI billing)."""
        base = str(self.config.tv_playa_url or "").strip().rstrip("/")
        if not base:
            return {
                "ok": False,
                "inactive": True,
                "error": "TV Playa is not configured (tv.tv_playa_url is empty)",
            }
        if not is_lan_url(base):
            return {"ok": False, "error": "tv_playa_url must be a local LAN URL"}
        rel = path or PLAYA_PATHS.get(str(action or "").strip().lower(), "/watch-memory")
        url = urljoin(base + "/", rel.lstrip("/"))
        body = {"query": query, "action": action, "source": "noic-beacon"}
        try:
            payload = self._http_json("POST", url, timeout=CONNECT_TIMEOUT, json_body=body)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "url": url}
        return {"ok": True, "url": url, "result": payload}

    # -------------------------------------------------------------- internals
    def _require_ip(self) -> dict[str, Any] | None:
        if not self.config.configured:
            return {
                "ok": False,
                "error": "No Samsung TV is configured. Say 'find my Samsung TV' or tap Scan for TV on the phone UI.",
            }
        if not is_lan_ip(self.config.ip):
            return {"ok": False, "error": "TV IP must be on the local LAN"}
        return None

    def _require_ready(self) -> dict[str, Any] | None:
        missing = self._require_ip()
        if missing:
            return missing
        if not self.config.enabled:
            return {
                "ok": False,
                "error": "TV remote is disabled. Enable it in the phone UI or pair the TV.",
            }
        return None

    def _store_token(self, token: str) -> None:
        self.config.token = token
        if self._on_token:
            try:
                self._on_token(token)
            except Exception:
                logger.debug("on_token callback failed", exc_info=True)

    def _persist(self) -> None:
        if self.config_path is None:
            return
        try:
            persist_tv_config(self.config_path, self.config)
        except Exception:
            logger.warning("could not persist TV config to %s", self.config_path, exc_info=True)

    def _http_json(
        self,
        method: str,
        url: str,
        *,
        timeout: float = CONNECT_TIMEOUT,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        if self._http is not None:
            return self._http(method, url, timeout=timeout, json=json_body)
        import httpx

        with httpx.Client(timeout=timeout) as client:
            response = client.request(method, url, json=json_body)
            response.raise_for_status()
            if not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                return {"raw": response.text}

    def _send_udp(self, payload: bytes, addr: tuple[str, int]) -> None:
        if self._udp_send is not None:
            self._udp_send(payload, addr)
            return
        import socket as sockmod

        sock = sockmod.socket(sockmod.AF_INET, sockmod.SOCK_DGRAM)
        try:
            sock.setsockopt(sockmod.SOL_SOCKET, sockmod.SO_BROADCAST, 1)
            sock.settimeout(1.0)
            sock.sendto(payload, addr)
        finally:
            sock.close()

    def _run_ws(
        self,
        *,
        wait_connect: bool,
        wait_seconds: float,
        messages: list[dict[str, Any]] | None,
        pace: float = 0.0,
    ) -> dict[str, Any]:
        ip = self.config.ip
        url = ws_url(
            ip,
            port=self.config.port,
            use_tls=self.config.use_tls,
            name=self.config.name,
            token=self.config.token,
        )
        with self._lock:
            try:
                if self._ws_session is not None:
                    result = self._ws_session(
                        url,
                        wait_connect=wait_connect,
                        wait_seconds=wait_seconds,
                        messages=messages or [],
                        pace=pace,
                        use_tls=self.config.use_tls,
                    )
                    if isinstance(result, dict):
                        return result if "ok" in result else {"ok": True, **result}
                    return {"ok": True, "token": result}
                return _ws_session_live(
                    url,
                    use_tls=self.config.use_tls,
                    wait_connect=wait_connect,
                    wait_seconds=wait_seconds,
                    messages=messages or [],
                    pace=pace,
                )
            except Exception as exc:  # noqa: BLE001
                logger.info("Samsung TV websocket failed: %s", exc)
                return {"ok": False, "error": str(exc)}


def _ws_session_live(
    url: str,
    *,
    use_tls: bool,
    wait_connect: bool,
    wait_seconds: float,
    messages: list[dict[str, Any]],
    pace: float,
) -> dict[str, Any]:
    timeout = min(max(wait_seconds, 0.5), PAIR_WAIT_SECONDS)

    async def session() -> dict[str, Any]:
        import websockets

        kwargs: dict[str, Any] = {
            "open_timeout": CONNECT_TIMEOUT,
            "close_timeout": 1.0,
            "max_size": 2 * 1024 * 1024,
        }
        if use_tls:
            kwargs["ssl"] = relaxed_ssl_context()
        token = ""
        async with websockets.connect(url, **kwargs) as ws:
            if wait_connect:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    remaining = max(0.05, deadline - time.monotonic())
                    try:
                        # Pairing must wait the full remaining deadline (up to
                        # PAIR_WAIT_SECONDS). CONNECT_TIMEOUT is only for TCP/TLS
                        # open_timeout; capping recv here aborted Allow/Deny popups.
                        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break
                    except Exception:
                        break
                    try:
                        msg = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else {}
                    except json.JSONDecodeError:
                        msg = {}
                    if not isinstance(msg, dict):
                        continue
                    event = str(msg.get("event") or "")
                    extracted = _token_from_payload(msg)
                    if extracted:
                        token = extracted
                    if event in {"ms.channel.unauthorized", "ms.error"}:
                        raise RuntimeError("TV rejected the remote session (re-pair?)")
                    if event == "ms.channel.connect":
                        break
            for index, payload in enumerate(messages):
                await ws.send(json.dumps(payload))
                if pace and index < len(messages) - 1:
                    await asyncio.sleep(pace)
        return {"ok": True, "token": token}

    return _run_coro(session, timeout=timeout + CONNECT_TIMEOUT + 0.5)


def _run_coro(factory: Callable[[], Any], *, timeout: float) -> dict[str, Any]:
    """Run a coroutine with a hard timeout without blocking the audio loop forever."""
    box: dict[str, Any] = {}

    def worker() -> None:
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            box["value"] = loop.run_until_complete(asyncio.wait_for(factory(), timeout=timeout))
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc
        finally:
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:
                pass
            loop.close()

    thread = threading.Thread(target=worker, name="samsung-tv-ws", daemon=True)
    thread.start()
    thread.join(timeout + 0.6)
    if thread.is_alive():
        return {"ok": False, "error": "TV connection timed out"}
    if "error" in box:
        exc = box["error"]
        if isinstance(exc, asyncio.TimeoutError):
            return {"ok": False, "error": "TV connection timed out"}
        return {"ok": False, "error": str(exc)}
    value = box.get("value")
    if isinstance(value, dict):
        return value
    return {"ok": True, "value": value}


def _token_from_payload(payload: Any) -> str:
    """Pull a pairing token from ``data.token`` or a top-level ``token`` field."""
    if not isinstance(payload, dict):
        return ""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    return str(data.get("token") or payload.get("token") or "").strip()


def _truthy(value: Any) -> bool:
    if value is True:
        return True
    if value is False or value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _unique_apps() -> list[dict[str, str]]:
    seen: dict[str, str] = {}
    for name, app_id in APP_IDS.items():
        if app_id not in seen:
            seen[app_id] = name
    return [{"name": name, "app_id": app_id} for app_id, name in seen.items()]
