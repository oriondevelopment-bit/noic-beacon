from pathlib import Path

from grok_spot.spot_settings import (
    DISPLAY_HITS,
    MAIN_HITS,
    apply_action,
    hit_test,
    persist_settings,
    settings_from_config,
    voice_for_gender,
)


def test_live_main_hitboxes_locked() -> None:
    assert MAIN_HITS["vol_down"] == (68, 128, 166, 184)
    assert MAIN_HITS["vol_up"] == (314, 128, 412, 184)
    assert MAIN_HITS["mute"] == (66, 196, 232, 250)
    assert MAIN_HITS["persona"] == (246, 196, 414, 250)
    assert MAIN_HITS["voice"] == (66, 262, 232, 316)
    assert MAIN_HITS["language"] == (246, 262, 414, 316)
    assert MAIN_HITS["back"] == (0, 336, 479, 479)
    assert hit_test("main", 100, 150) == "vol_down"
    assert hit_test("main", 360, 150) == "vol_up"
    assert hit_test("main", 100, 220) == "mute"
    assert hit_test("main", 300, 220) == "persona"
    assert hit_test("main", 100, 280) == "voice"
    assert hit_test("main", 300, 280) == "language"
    assert hit_test("main", 240, 400) == "back"
    assert hit_test("main", 240, 40) == "more"


def test_more_page_toggles_and_gender() -> None:
    from grok_spot.spot_settings import SettingsState

    state = SettingsState()
    apply_action(state, "more")
    assert state.page == "more"
    apply_action(state, "ha")
    assert state.smarthome_enabled is False
    apply_action(state, "voice_m")
    assert state.voice == "Rex"
    assert voice_for_gender("F") == "Ara"
    assert voice_for_gender("N") == "Sal"


def test_persist_settings_strips_secrets(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("api_key: should-go\nvoice:\n  name: Ara\n", encoding="utf-8")
    persist_settings(path, voice="Leo", persona="jarvis", language="French")
    text = path.read_text(encoding="utf-8")
    assert "Leo" in text
    assert "jarvis" in text
    assert "French" in text
    assert "should-go" not in text
    assert "XAI" not in text.upper()
    loaded = settings_from_config(
        __import__("yaml").safe_load(text),
        wifi_label="192.168.1.8",
    )
    assert loaded.voice == "Leo"
    assert loaded.language == "French"


def test_display_brightness_hitboxes_and_actions(tmp_path: Path) -> None:
    from grok_spot.hardware import BRIGHTNESS_DEFAULT, BRIGHTNESS_MIN
    from grok_spot.spot_settings import SettingsState

    assert DISPLAY_HITS["bright_down"] == (68, 128, 166, 184)
    assert DISPLAY_HITS["bright_up"] == (314, 128, 412, 184)
    assert hit_test("more", 240, 280) == "display"
    assert hit_test("display", 100, 150) == "bright_down"
    assert hit_test("display", 360, 150) == "bright_up"
    assert hit_test("display", 240, 400) == "back"
    # Main volume hitboxes stay locked.
    assert hit_test("main", 100, 150) == "vol_down"

    state = SettingsState()
    assert state.brightness == BRIGHTNESS_DEFAULT
    apply_action(state, "more")
    apply_action(state, "display")
    assert state.page == "display"
    apply_action(state, "bright_down")
    assert state.brightness < BRIGHTNESS_DEFAULT
    assert "Brightness" in (apply_action(state, "bright_up") or "")
    state.brightness = 30
    apply_action(state, "bright_down")
    assert state.brightness == BRIGHTNESS_MIN
    apply_action(state, "back")
    assert state.page == "more"

    path = tmp_path / "config.yaml"
    persist_settings(path, brightness=40)
    text = path.read_text(encoding="utf-8")
    assert "brightness: 40" in text
    loaded = settings_from_config(__import__("yaml").safe_load(text))
    assert loaded.brightness == 40
