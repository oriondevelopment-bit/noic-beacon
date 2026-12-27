"""Find My iPhone / iPad via webhook, ntfy, Pushover, ring — no Apple passwords."""

from __future__ import annotations

import stat
from pathlib import Path

import yaml

from grok_spot.find_device import (
    SETUP_GUIDE,
    FindDeviceHub,
    FindableDevice,
    device_from_mapping,
    persist_find_device,
)
from grok_spot.memory import MemoryStore
from grok_spot.tasks import TaskEngine
from grok_spot.tools import ToolRegistry


class FakeHttp:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if not str(url).startswith("https://"):
            return {"ok": False, "error": "find-device URLs must be HTTPS"}
        return {"ok": True, "status_code": 200}


def test_setup_guide_is_two_steps_and_generic() -> None:
    assert len(SETUP_GUIDE) == 2
    blob = str(SETUP_GUIDE).lower()
    assert "iphone" in blob and "ipad" in blob
    assert "mom" not in blob
    assert "password" not in blob
    assert "apple id" not in blob


def test_webhook_ntfy_pushover_ring(tmp_path: Path) -> None:
    http = FakeHttp()
    hub = FindDeviceHub(
        [
            FindableDevice(id="phone", name="Phone", kind="iphone", method="webhook", url="https://example.com/hook"),
            FindableDevice(id="tablet", name="Tablet", kind="ipad", method="ntfy", topic="family-find-demo"),
            FindableDevice(
                id="loud",
                name="Loud Phone",
                kind="iphone",
                method="pushover",
                user_key="u" * 16,
                app_token="a" * 16,
                priority="emergency",
            ),
            FindableDevice(id="ring", name="Ring Phone", kind="iphone", method="ring_webhook", url="https://example.com/ring"),
        ],
        http=http,
        config_path=tmp_path / "config.yaml",
    )
    ping = hub.ping("phone")
    assert ping["ok"] is True
    assert ping["method"] == "webhook"
    assert http.calls[0]["url"] == "https://example.com/hook"
    ntfy = hub.ping("ipad")
    assert ntfy["ok"] is True
    assert "ntfy.sh/family-find-demo" in http.calls[-1]["url"]
    assert http.calls[-1]["headers"]["Priority"] in {"4", "5"}
    push = hub.ping("loud")
    assert push["ok"] is True
    form = http.calls[-1]["data"]
    assert form["priority"] == "2"
    assert form["retry"] == "30"
    ring = hub.ping("ring")
    assert ring["ok"] is True
    public = hub.summary()
    dumped = str(public)
    assert "u" * 16 not in dumped
    assert "a" * 16 not in dumped
    assert public["devices"][2]["pushover_configured"] is True


def test_http_urls_rejected_and_voice_tool(tmp_path: Path) -> None:
    http = FakeHttp()
    hub = FindDeviceHub(
        [FindableDevice(id="phone", name="Phone", method="webhook", url="http://example.com/insecure")],
        http=http,
    )
    result = hub.ping("phone")
    assert result["ok"] is False
    assert "https" in result["error"].lower()
    tools = ToolRegistry(MemoryStore(tmp_path / "db.sqlite"), TaskEngine(tmp_path / "db.sqlite"), find_device=hub)
    names = {item["name"] for item in tools.function_schemas()}
    assert "find_device" in names
    spoken = tools.execute("find_device", {"device": "phone"})
    assert spoken["ok"] is False


def test_api_persist_chmod_and_no_personal_names(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    hub = FindDeviceHub(config_path=config, http=FakeHttp())
    code, created = hub.handle_api(
        "POST",
        "/api/find-device",
        {"name": "Phone", "kind": "iphone", "method": "webhook", "url": "https://example.com/shortcut"},
    )
    assert code == 200
    ident = created["device"]["id"]
    code, ping = hub.handle_api("POST", f"/api/find-device/{ident}/ping", {})
    assert code == 200
    assert ping["ok"] is True
    assert config.is_file()
    assert stat.S_IMODE(config.stat().st_mode) == 0o600
    persist_find_device(config, hub.devices)
    raw = config.read_text(encoding="utf-8").lower()
    assert "mom" not in raw
    assert "craig" not in raw
    device = device_from_mapping({"name": "Tablet", "kind": "ipad", "method": "ntfy", "topic": "demo"})
    assert device.kind == "ipad"
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["find_device"]["devices"]
