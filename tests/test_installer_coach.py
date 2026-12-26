from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from urllib.request import Request

from grok_spot.installer.engine import SAFE_ACTIONS, InstallerEngine
from grok_spot.installer_coach import (
    FAILURE_MODES,
    SnapshotUnsafe,
    assert_snapshot_safe,
    coach_turn,
    failure_mode_ids,
    grok_coach,
    offline_coach,
    sanitize_snapshot,
    snapshot_leaks,
    whitelist_action,
)


SECRET_SNAPSHOT = {
    "os": "macos",
    "platform": "macos",
    "step": 2,
    "step_name": "flash",
    "flash_stage": "wifi_key",
    "device_kind": "brom",
    "vid": "0e8d",
    "pid": "0003",
    "boot_mode": True,
    "error_code": None,
    "retry_count": 1,
    "waiver_accepted": True,
    "dry_run": True,
    "driver_ok": True,
    "serial_busy": False,
    "last_action": "retry_probe",
    "stage_status": {"backup": "done"},
    # Attacks the sanitizer must drop:
    "wifi_psk": "hunter2-wifi-password",
    "api_key": "xai-super-secret-key-value",
    "xai_api_key": "xai-super-secret-key-value",
    "work_dir": "/Users/craig/Library/Application Support/secret-path",
    "home": "/home/alice/.env",
    "last_error": "failed writing /Users/craig/.env XAI_API_KEY=xai-super-secret-key-value psk=hunter2-wifi-password",
}


def test_sanitizer_strips_passwords_keys_and_home_paths() -> None:
    clean = sanitize_snapshot(SECRET_SNAPSHOT)
    blob = json.dumps(clean)
    assert "hunter2" not in blob
    assert "xai-super-secret" not in blob
    assert "/Users/craig" not in blob
    assert "/home/alice" not in blob
    assert "wifi_psk" not in clean
    assert "api_key" not in clean
    assert clean["os"] == "macos"
    assert clean["device_kind"] == "brom"
    assert clean["vid"] == "0e8d"
    assert snapshot_leaks(clean) == []
    assert_snapshot_safe(clean)


def test_engine_coach_snapshot_has_no_secret_surface(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path)
    engine.set_secrets(wifi_ssid="HomeNet", wifi_psk="hunter2-wifi-password", api_key="xai-super-secret-key-value")
    engine.accept_waiver(True)
    clean = sanitize_snapshot(engine.coach_snapshot())
    blob = json.dumps(clean) + json.dumps(engine.coach_snapshot())
    assert "hunter2" not in blob
    assert "xai-super-secret" not in blob
    assert str(tmp_path) not in json.dumps(engine.coach_snapshot())


def test_offline_coach_covers_fifteen_failure_modes() -> None:
    ids = failure_mode_ids()
    assert len(ids) == 15
    assert len(FAILURE_MODES) == 15
    fixtures = {
        "waiver_blocked": {"os": "linux", "step": 2, "waiver_accepted": False, "device_kind": "brom"},
        "wrong_spot": {"os": "linux", "step": 0, "error_code": "wrong_model_2024_spot", "device_kind": "none"},
        "charge_only": {"os": "linux", "step": 1, "device_kind": "charge_only", "error_code": "charge_only"},
        "windows_driver": {"os": "windows", "step": 1, "driver_ok": False, "device_kind": "none"},
        "serial_busy": {"os": "linux", "step": 1, "serial_busy": True, "device_kind": "techo5"},
        "usb_hub": {"os": "linux", "step": 1, "error_code": "usb_hub", "device_kind": "none"},
        "usb3_brom": {"os": "linux", "step": 1, "error_code": "usb3_brom", "device_kind": "none"},
        "not_boot_mode": {"os": "linux", "step": 1, "device_kind": "adb", "error_code": "not_boot_mode"},
        "already_techo5": {"os": "linux", "step": 2, "device_kind": "techo5", "waiver_accepted": True},
        "tools_missing": {"os": "linux", "step": 1, "error_code": "tools_missing", "device_kind": "brom"},
        "backup_missing": {"os": "linux", "step": 2, "error_code": "backup_missing", "waiver_accepted": True, "device_kind": "fastboot"},
        "adb_unauthorized": {"os": "linux", "step": 1, "error_code": "adb_unauthorized", "device_kind": "adb"},
        "disconnected": {"os": "linux", "step": 2, "error_code": "disconnected", "retry_count": 2, "waiver_accepted": True, "device_kind": "none"},
        "wifi_5ghz": {"os": "linux", "step": 2, "error_code": "wifi_5ghz", "waiver_accepted": True, "device_kind": "techo5"},
        "firewall_8742": {"os": "linux", "step": 2, "error_code": "firewall_8742", "waiver_accepted": True, "device_kind": "techo5"},
    }
    seen = []
    for mode_id, snap in fixtures.items():
        reply = offline_coach(snap)
        assert reply["ok"] is True
        assert reply["source"] == "offline"
        assert reply["mode_id"] == mode_id
        if reply["action_id"]:
            assert reply["action_id"] in SAFE_ACTIONS
        seen.append(mode_id)
    assert seen == ids


def test_offline_coach_user_message_2024_and_5ghz() -> None:
    generic = {"os": "linux", "step": 0, "device_kind": "none", "waiver_accepted": False}
    assert offline_coach(generic, "I bought the 2024 Echo Spot")["mode_id"] == "wrong_spot"
    assert offline_coach(generic, "it only sees 5GHz")["mode_id"] == "wifi_5ghz"


def test_whitelist_rejects_shell() -> None:
    assert whitelist_action("retry_probe") == "retry_probe"
    assert whitelist_action("fastboot flash preloader") is None
    assert whitelist_action("sudo rm -rf /") is None
    assert whitelist_action(None) is None


def test_live_grok_uses_sanitized_body_and_whitelisted_action() -> None:
    captured: dict = {}

    class _Resp(BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def opener(request: Request, timeout: float = 0):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["auth"] = request.headers.get("Authorization")
        payload = {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                "say": "Hold Mute and Volume Down. I will not run fastboot.",
                                "action_id": "hold_boot_buttons",
                                "command": "fastboot oem unlock",
                            }
                        )
                    }
                }
            ]
        }
        return _Resp(json.dumps(payload).encode("utf-8"))

    dirty = dict(SECRET_SNAPSHOT)
    reply = grok_coach(
        dirty,
        "my wifi is hunter2-wifi-password key xai-super-secret-key-value",
        api_key="coach-key-not-spot",
        opener=opener,
        extra_secrets=["hunter2-wifi-password", "xai-super-secret-key-value"],
    )
    assert reply is not None
    assert reply["source"] == "grok"
    assert reply["action_id"] == "hold_boot_buttons" or reply["action_id"] is None
    # command field from the model must not be executed — whitelist drops unknown, and command key nulls action
    assert reply["action_id"] is None  # command/shell present in model JSON
    outbound = json.dumps(captured["body"])
    assert "hunter2" not in outbound
    assert "xai-super-secret" not in outbound
    assert "/Users/craig" not in outbound
    assert captured["auth"].startswith("Bearer ")
    assert "coach-key-not-spot" in captured["auth"]
    # The Spot key must not be the Authorization value from the snapshot.
    assert "xai-super-secret-key-value" not in captured["auth"]


def test_live_grok_falls_back_offline_when_no_key() -> None:
    reply = coach_turn({"os": "linux", "step": 1, "device_kind": "charge_only", "error_code": "charge_only"})
    assert reply["source"] == "offline"
    assert reply["mode_id"] == "charge_only"
    assert reply["action_id"] == "check_cable"


def test_unsafe_unknown_keys_are_dropped_not_forwarded() -> None:
    clean = sanitize_snapshot({"os": "linux", "password": "nope", "shell": "rm -rf", "step": 0})
    assert "password" not in clean
    assert "shell" not in clean
    try:
        assert_snapshot_safe({"os": "linux", "wifi_psk": "x"})
    except SnapshotUnsafe:
        pass
    else:
        raise AssertionError("expected SnapshotUnsafe")
