"""Local web GUI wizard on http://127.0.0.1:8760/ (stdlib only, loopback only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from grok_spot.installer.engine import (
    TERMS_URL,
    WAIVER_LABEL,
    InstallerEngine,
    WaiverRequired,
)
from grok_spot.installer_coach import coach_turn, sanitize_snapshot

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8760
MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


def gui_static_dir() -> Path:
    env = os.environ.get("NOIC_INSTALLER_GUI")
    if env and (Path(env) / "index.html").is_file():
        return Path(env)
    here = Path(__file__).resolve()
    candidates = [
        here.parents[3] / "installer" / "gui",
        Path.cwd() / "installer" / "gui",
        here.parent / "gui_static",
    ]
    for path in candidates:
        if (path / "index.html").is_file():
            return path
    raise FileNotFoundError("installer/gui/index.html is missing")


def _loopback_only(host: str) -> bool:
    return host in {"127.0.0.1", "localhost", "::1"}


class InstallerApp:
    def __init__(
        self,
        *,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        dry_run: bool = True,
        open_browser: bool = True,
        work_dir: Path | None = None,
        engine: InstallerEngine | None = None,
    ):
        if not _loopback_only(host):
            raise ValueError("Installer GUI binds to loopback only (127.0.0.1).")
        self.host = host
        self.port = int(port)
        self.open_browser = open_browser
        self.engine = engine or InstallerEngine(dry_run=dry_run, work_dir=work_dir)
        self.httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.static_dir = gui_static_dir()

    def start(self) -> "InstallerApp":
        handler = _make_handler(self)
        last_error: OSError | None = None
        httpd = None
        for port in range(self.port, self.port + 10):
            try:
                httpd = ThreadingHTTPServer((self.host, port), handler)
                break
            except OSError as exc:
                last_error = exc
                httpd = None
        if httpd is None:
            raise last_error or OSError("could not bind installer GUI port")
        self.httpd = httpd
        self.port = int(httpd.server_address[1])
        self._thread = threading.Thread(target=httpd.serve_forever, name="noic-installer-http", daemon=True)
        self._thread.start()
        url = f"http://{self.host}:{self.port}/"
        if self.open_browser:
            try:
                webbrowser.open(url)
            except Exception:  # noqa: BLE001
                pass
        return self

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    def url(self) -> str:
        return f"http://{self.host}:{self.port}/"


def _make_handler(app: InstallerApp) -> type[BaseHTTPRequestHandler]:
    engine = app.engine
    static_dir = app.static_dir

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            sys.stderr.write("[installer] " + (fmt % args) + "\n")

        def _send(self, code: int, payload: dict[str, Any] | bytes, *, content_type: str | None = None) -> None:
            if isinstance(payload, bytes):
                body, ctype = payload, content_type or "application/octet-stream"
            else:
                body = json.dumps(payload).encode("utf-8")
                ctype = "application/json; charset=utf-8"
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > 200_000:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                return {}
            return data if isinstance(data, dict) else {}

        def _static(self, rel: str) -> None:
            name = rel.lstrip("/") or "index.html"
            path = (static_dir / name).resolve()
            try:
                path.relative_to(static_dir.resolve())
            except ValueError:
                self._send(404, {"ok": False, "error": "not found"})
                return
            if not path.is_file():
                self._send(404, {"ok": False, "error": "not found"})
                return
            self._send(200, path.read_bytes(), content_type=MIME.get(path.suffix.lower(), "application/octet-stream"))

        def do_GET(self) -> None:  # noqa: N802
            route = urlparse(self.path).path
            if route in {"/", "/index.html"}:
                self._static("index.html")
                return
            if route in {"/styles.css", "/app.js"}:
                self._static(route.lstrip("/"))
                return
            if route in {"/api/state", "/api/status"}:
                self._send(200, engine.snapshot())
                return
            if route in {"/api/probe", "/api/detect"}:
                self._send(200, engine.probe_usb())
                return
            if route == "/api/health":
                self._send(200, {"ok": True, "service": "noic-beacon-installer", "dry_run": engine.dry_run, "port": app.port})
                return
            if route == "/api/beacon/device-code":
                self._send(200, engine.device_code())
                return
            if route == "/api/coach":
                self._coach({})
                return
            self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            route = urlparse(self.path).path
            body = self._read_json()
            try:
                self._post(route, body)
            except WaiverRequired as exc:
                self._send(
                    403,
                    {
                        "ok": False,
                        "error_code": "waiver_required",
                        "error": str(exc),
                        "waiver_text": WAIVER_LABEL,
                        "terms_url": TERMS_URL,
                    },
                )

        def _post(self, route: str, body: dict[str, Any]) -> None:
            if route == "/api/waiver":
                checked = bool(body.get("accepted") or body.get("checked"))
                self._send(200, engine.accept_waiver(checked, label=body.get("text") or body.get("label")))
                return
            if route == "/api/step":
                self._send(200, engine.set_step(body.get("step", engine.step)))
                return
            if route in {"/api/probe", "/api/detect"}:
                claimed = body.get("claimed_plugged_in")
                self._send(200, engine.probe_usb(claimed_plugged_in=claimed if claimed is not None else None))
                return
            if route == "/api/simulate":
                self._send(200, engine.simulate_device(str(body.get("kind") or "brom")))
                return
            if route in {"/api/flash", "/api/stage"}:
                stage = body.get("stage")
                if body.get("pipeline"):
                    self._send(200, engine.run_pipeline())
                else:
                    self._send(200, engine.run_stage(str(stage) if stage else None))
                return
            if route == "/api/secrets":
                # Values are written locally and never echoed.
                result = engine.set_secrets(
                    wifi_ssid=str(body.get("wifi_ssid") or ""),
                    wifi_psk=str(body.get("wifi_psk") or body.get("wifi_password") or ""),
                    api_key=str(body.get("api_key") or body.get("xai_api_key") or ""),
                    coach_key=str(body.get("coach_key") or ""),
                )
                self._send(200, result)
                return
            if route == "/api/coach":
                self._coach(body)
                return
            if route in {"/api/coach/action", "/api/action"}:
                action_id = str(body.get("action_id") or "")
                self._send(200, engine.run_action(action_id))
                return
            if route == "/api/rescue":
                check = str(body.get("check") or body.get("action") or "cable")
                self._send(200, engine.rescue(check))
                return
            if route == "/api/beacon/device-code":
                self._send(
                    200,
                    engine.device_code(refresh=bool(body.get("refresh")), status=body.get("status")),
                )
                return
            self._send(404, {"ok": False, "error": "not found"})

        def _coach(self, body: dict[str, Any]) -> None:
            if body.get("coach_key"):
                engine.set_secrets(coach_key=str(body.get("coach_key") or ""))
            snap = sanitize_snapshot(engine.coach_snapshot())
            extras = [engine.secrets.psk(), engine.secrets.api_key(), engine.secrets.coach_key()]
            reply = coach_turn(
                snap,
                message=str(body.get("message") or ""),
                api_key=engine.secrets.coach_key() or None,
                endpoint=str(body["endpoint"]) if body.get("endpoint") else None,
                extra_secrets=extras,
            )
            # Extra belt-and-suspenders: never return the inbound snapshot.
            reply = {k: v for k, v in reply.items() if k != "snapshot"}
            self._send(200, reply)

        def do_HEAD(self) -> None:  # noqa: N802
            if urlparse(self.path).path in {"/", "/index.html", "/api/health"}:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                return
            self.send_response(404)
            self.end_headers()

    return Handler


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="noic-beacon-installer",
        description="NOIC Beacon local web installer (loopback only, dry-run by default).",
    )
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--no-dry-run", action="store_true", help="Allow live USB backup (still no invented flash commands)")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--work-dir", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not _loopback_only(args.host):
        print("Refusing to bind off-loopback. Secrets stay on this computer.", file=sys.stderr)
        return 2
    dry_run = not args.no_dry_run
    try:
        app = InstallerApp(
            host=args.host,
            port=args.port,
            dry_run=dry_run,
            open_browser=not args.no_browser,
            work_dir=args.work_dir,
        )
        app.start()
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"NOIC Beacon installer → {app.url()}")
    print("Dry-run:" , "yes" if app.engine.dry_run else "NO — live USB backup enabled")
    print("Press Ctrl+C to stop.")
    try:
        if app._thread:
            app._thread.join()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        app.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
