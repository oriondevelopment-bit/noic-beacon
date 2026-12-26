from pathlib import Path

from grok_spot.companion import CompanionHub, CompanionServer
from grok_spot.hardware import (
    BRIGHTNESS_DEFAULT,
    BRIGHTNESS_MAX,
    BRIGHTNESS_MIN,
    apply_backlight,
    brightness_to_pct,
    clamp_brightness,
    parse_brightness_patch,
    pct_to_brightness,
)
from grok_spot.webui import WebUIContext
from grok_spot.watcher import get_json, post_json


def test_clamp_brightness_never_blacks_out() -> None:
    assert clamp_brightness(0) == BRIGHTNESS_MIN
    assert clamp_brightness(-12) == BRIGHTNESS_MIN
    assert clamp_brightness(999) == BRIGHTNESS_MAX
    assert clamp_brightness("nope") == BRIGHTNESS_DEFAULT
    assert clamp_brightness(BRIGHTNESS_DEFAULT) == BRIGHTNESS_DEFAULT
    assert brightness_to_pct(BRIGHTNESS_MIN) == 10
    assert brightness_to_pct(BRIGHTNESS_MAX) == 100
    assert brightness_to_pct(BRIGHTNESS_DEFAULT) == 78
    assert pct_to_brightness(10) == BRIGHTNESS_MIN
    assert pct_to_brightness(100) == BRIGHTNESS_MAX
    assert 10 <= brightness_to_pct(pct_to_brightness(78)) <= 100


def test_parse_brightness_patch_prefers_raw_then_pct() -> None:
    assert parse_brightness_patch({"brightness": 40}) == 40
    assert parse_brightness_patch({"brightness_pct": 10}) == BRIGHTNESS_MIN
    assert parse_brightness_patch({"brightness": 12, "brightness_pct": 100}) == BRIGHTNESS_MIN
    assert parse_brightness_patch({}, current=180) == 180


def test_apply_backlight_writes_clamped_sysfs(tmp_path: Path) -> None:
    path = tmp_path / "brightness"
    path.write_text("100\n", encoding="utf-8")
    assert apply_backlight(0, path=path) is True
    assert path.read_text(encoding="utf-8").strip() == str(BRIGHTNESS_MIN)
    assert apply_backlight(400, path=path) is True
    assert path.read_text(encoding="utf-8").strip() == str(BRIGHTNESS_MAX)
    assert apply_backlight(200, path=path) is True
    assert path.read_text(encoding="utf-8").strip() == "200"
    missing = tmp_path / "does-not-exist"
    assert apply_backlight(200, path=missing) is False
    assert not missing.exists()


def test_status_and_api_brightness_http() -> None:
    hub = CompanionHub()
    applied: list[dict] = []

    def on_settings(patch):
        applied.append(patch)
        value = parse_brightness_patch(patch, hub.brightness)
        hub.update_status(brightness=value)
        return {"ok": True, **hub.snapshot()}

    ctx = WebUIContext(on_settings=on_settings)
    server = CompanionServer(hub, host="127.0.0.1", port=0, mdns=False, webui=ctx)
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}"
        status = get_json(f"{url}/status")
        assert status["brightness"] == BRIGHTNESS_DEFAULT
        assert status["brightness_pct"] == 78
        posted = post_json(f"{url}/api/brightness", {"brightness_pct": 10})
        assert posted["ok"] is True
        assert posted["brightness"] == BRIGHTNESS_MIN
        assert posted["brightness_pct"] == 10
        assert applied[0]["brightness_pct"] == 10
        raw = post_json(f"{url}/api/brightness", {"brightness": 210})
        assert raw["brightness"] == 210
        assert get_json(f"{url}/api/status")["brightness"] == 210
        settings = get_json(f"{url}/api/settings")
        assert settings["brightness"] == 210
    finally:
        server.stop()
