"""Local phone-browser Settings & Memory UI served from the Companion HTTP server.

Zero build step: static HTML/CSS/vanilla JS next to this module. The handler
in ``companion.py`` mounts these files at ``/`` and ``/ui/``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

WEBUI_DIR = Path(__file__).resolve().parent / "webui"
MIME = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


@dataclass
class WebUIContext:
    extra: Callable[[], dict[str, Any]] | None = None
    on_settings: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    get_memory: Callable[[], str] | None = None
    put_memory: Callable[[str, bool], dict[str, Any]] | None = None
    export_bundle: Callable[[], dict[str, Any]] | None = None
    import_bundle: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    get_firewall: Callable[[], dict[str, Any]] | None = None
    get_intercom: Callable[[], dict[str, Any]] | None = None
    drop_in: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    get_tv: Callable[[], dict[str, Any]] | None = None
    handle_tv: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None
    handle_smarthome: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None
    people_dispatch: Callable[[str, str, dict[str, Any]], tuple[int, dict[str, Any]]] | None = None
    handle_ota: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None
    handle_reminders: Callable[[str, str, dict[str, Any]], tuple[int, dict[str, Any]]] | None = None
    handle_find_device: Callable[[str, str, dict[str, Any]], tuple[int, dict[str, Any]]] | None = None
    handle_checkin: Callable[[str, str, dict[str, Any]], tuple[int, dict[str, Any]]] | None = None
    handle_checkin_ws: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    mobile: Any | None = None


def static_bytes(rel: str) -> tuple[bytes, str] | None:
    name = rel.lstrip("/")
    if not name or name == "ui":
        name = "index.html"
    if name.startswith("ui/"):
        name = name[3:]
    path = (WEBUI_DIR / name).resolve()
    try:
        path.relative_to(WEBUI_DIR)
    except ValueError:
        return None
    if not path.is_file():
        return None
    return path.read_bytes(), MIME.get(path.suffix.lower(), "application/octet-stream")


def is_ui_path(path: str) -> bool:
    parsed = urlparse(path).path
    if parsed in {"/", "/ui", "/ui/"}:
        return True
    if parsed.startswith("/ui/"):
        return True
    return parsed in {"/index.html", "/styles.css", "/app.js"}


def handle_api(
    method: str,
    path: str,
    body: dict[str, Any],
    ctx: WebUIContext,
    snapshot: Callable[[], dict[str, Any]],
) -> tuple[int, dict[str, Any]] | None:
    route = urlparse(path).path.rstrip("/") or "/"
    if ctx.mobile is not None:
        mobile_hit = ctx.mobile.handle_http(method, route, body)
        if mobile_hit is not None:
            return mobile_hit
    if route in {"/api/status", "/api"}:
        snap = snapshot()
        if ctx.extra:
            snap.update(ctx.extra())
        return 200, snap
    if route == "/api/settings":
        if method == "GET":
            snap = snapshot()
            if ctx.extra:
                snap.update(ctx.extra())
            return 200, {
                "voice": snap.get("voice"),
                "persona": snap.get("persona"),
                "language": snap.get("language"),
                "muted": snap.get("muted"),
                "volume_pct": snap.get("volume_pct"),
                "brightness": snap.get("brightness"),
                "brightness_pct": snap.get("brightness_pct"),
                "mesh_mode": snap.get("mesh_mode"),
                "offline": snap.get("offline"),
                "wifi": snap.get("wifi"),
            }
        if method == "POST":
            if not ctx.on_settings:
                return 501, {"ok": False, "error": "settings apply is not wired"}
            return 200, ctx.on_settings(body)
    if route == "/api/brightness":
        if method == "GET":
            snap = snapshot()
            if ctx.extra:
                snap.update(ctx.extra())
            return 200, {
                "ok": True,
                "brightness": snap.get("brightness"),
                "brightness_pct": snap.get("brightness_pct"),
            }
        if method == "POST":
            if not ctx.on_settings:
                return 501, {"ok": False, "error": "brightness apply is not wired"}
            return 200, ctx.on_settings(body)
    if route == "/api/memory":
        if method == "GET":
            if not ctx.get_memory:
                return 501, {"ok": False, "error": "memory is not wired"}
            text = ctx.get_memory()
            return 200, {"ok": True, "markdown": text}
        if method in {"POST", "PUT"}:
            if not ctx.put_memory:
                return 501, {"ok": False, "error": "memory is not wired"}
            markdown = str(body.get("markdown") or body.get("text") or "")
            replace = bool(body.get("replace", False))
            return 200, ctx.put_memory(markdown, replace)
    if route == "/api/config/export":
        if not ctx.export_bundle:
            return 501, {"ok": False, "error": "export is not wired"}
        return 200, ctx.export_bundle()
    if route == "/api/config/import":
        if not ctx.import_bundle:
            return 501, {"ok": False, "error": "import is not wired"}
        return 200, ctx.import_bundle(body)
    if route == "/api/firewall":
        if not ctx.get_firewall:
            return 200, {"ok": True, "amazon_blocked": False, "local_only": False, "badge": None}
        return 200, ctx.get_firewall()
    if route == "/api/intercom":
        if method == "GET":
            if not ctx.get_intercom:
                return 200, {"enabled": False, "peers": []}
            return 200, ctx.get_intercom()
        if method == "POST":
            if not ctx.drop_in:
                return 501, {"ok": False, "error": "intercom is not wired"}
            return 200, ctx.drop_in(body)
    if route == "/api/usage":
        extra = ctx.extra() if ctx.extra else {}
        return 200, extra.get("usage") or {}
    if route == "/api/tv" or route.startswith("/api/tv/"):
        if ctx.handle_tv:
            try:
                return 200, ctx.handle_tv(method, route, body)
            except Exception as exc:  # noqa: BLE001
                return 200, {"ok": False, "error": str(exc)}
        if route in {"/api/tv", "/api/tv/status"} and method == "GET":
            if ctx.get_tv:
                return 200, ctx.get_tv()
            extra = ctx.extra() if ctx.extra else {}
            return 200, extra.get("tv") or {"enabled": False, "token_present": False}
        return 501, {"ok": False, "error": "TV remote is not wired"}
    if route == "/api/smarthome" or route.startswith("/api/smarthome/"):
        if ctx.handle_smarthome:
            try:
                return 200, ctx.handle_smarthome(method, route, body)
            except Exception as exc:  # noqa: BLE001
                from grok_spot.thermostat import friendly_matter_error

                return 200, {"ok": False, "error": friendly_matter_error(exc)}
        extra = ctx.extra() if ctx.extra else {}
        if route in {"/api/smarthome", "/api/smarthome/status"} and method == "GET":
            return 200, extra.get("smart_home") or {"lights": {"count": 0, "lights": []}, "thermostat": {"enabled": False}}
        return 501, {"ok": False, "error": "smart home is not wired"}
    if route == "/api/people" or route.startswith("/api/people/"):
        if not ctx.people_dispatch:
            return 501, {"ok": False, "error": "people folders are not wired"}
        return ctx.people_dispatch(method, route, body)
    if route == "/api/ota" or route.startswith("/api/ota/"):
        if not ctx.handle_ota:
            return 501, {"ok": False, "error": "OTA is not wired"}
        try:
            return 200, ctx.handle_ota(method, route, body)
        except Exception as exc:  # noqa: BLE001
            return 200, {"ok": False, "error": str(exc)}
    if route == "/api/reminders" or route.startswith("/api/reminders/"):
        if not ctx.handle_reminders:
            return 501, {"ok": False, "error": "reminders are not wired"}
        return ctx.handle_reminders(method, route, body)
    if route in {"/api/find-device", "/api/find_device"} or route.startswith("/api/find-device/") or route.startswith("/api/find_device/"):
        if not ctx.handle_find_device:
            return 501, {"ok": False, "error": "Find My Devices is not wired"}
        return ctx.handle_find_device(method, route, body)
    if route == "/api/checkin" or route.startswith("/api/checkin/"):
        if not ctx.handle_checkin:
            return 501, {"ok": False, "error": "Family Check-In is not wired"}
        return ctx.handle_checkin(method, route, body)
    return None
