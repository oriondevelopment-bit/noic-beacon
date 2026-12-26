from __future__ import annotations

from pathlib import Path

import pytest

from grok_spot.installer.device import DeviceAdapter
from grok_spot.installer.engine import (
    FLASH_STAGES,
    PRESERVE_ON_REFLASH,
    SAFE_ACTIONS,
    WAIVER_LABEL,
    InstallerEngine,
    WaiverRequired,
)
from grok_spot.installer.pairing import DEVICE_CODE_ALPHABET, generate_device_code
from grok_spot.installer.plan import FORBIDDEN_FLASH, MODEL
from grok_spot.installer.probe import (
    HOLD_BOOT_HINT,
    UsbDevice,
    classify_devices,
    parse_lsusb,
    parse_system_profiler_usb,
    parse_windows_pnp,
)


def test_classify_brom_fastboot_techo5_charge_only() -> None:
    brom = classify_devices([UsbDevice(vid="0e8d", pid="0003", product="MT65xx Preloader")], [])
    assert brom.kind == "brom" and brom.boot_mode is True
    fb = classify_devices([UsbDevice(vid="18d1", pid="4ee0", product="fastboot")], [])
    assert fb.kind == "fastboot" and fb.boot_mode is True
    amazon = classify_devices([UsbDevice(vid="1949", pid="0239", product="Echo Spot")], [])
    assert amazon.kind == "adb" and amazon.boot_mode is False
    techo = classify_devices([], ["/dev/cu.usbmodemtecho51"])
    assert techo.kind == "techo5"
    acm = classify_devices([], ["/dev/ttyACM0"])
    assert acm.kind == "techo5"
    none = classify_devices([], [])
    assert none.kind == "none"
    charge = classify_devices([], [], claimed_plugged_in=True)
    assert charge.kind == "charge_only"
    apple = classify_devices([UsbDevice(vid="05ac", pid="12a8", product="charging")], [])
    assert apple.kind == "charge_only"


def test_platform_usb_parsers() -> None:
    linux = parse_lsusb("Bus 001 Device 003: ID 0e8d:0003 MediaTek Inc. MT65xx Preloader\n")
    assert linux[0].vid == "0e8d" and linux[0].pid == "0003"
    mac = parse_system_profiler_usb(
        '{"SPUSBDataType":[{"_items":[{"_name":"MT65xx","vendor_id":"0x0e8d","product_id":"0x2000"}]}]}'
    )
    assert mac[0].vid == "0e8d" and mac[0].pid == "2000"
    win = parse_windows_pnp(
        '[{"InstanceId":"USB\\\\VID_1949&PID_0239\\\\6","FriendlyName":"Echo Spot"}]'
    )
    assert win[0].vid == "1949" and win[0].pid == "0239"


def test_waiver_gate_blocks_flash_unlock_restore(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path, repo_root=Path(__file__).resolve().parents[1])
    assert engine.waiver_accepted is False
    snap = engine.snapshot()
    assert snap["buttons_enabled"]["flash"] is False
    assert snap["buttons_enabled"]["unlock"] is False
    assert snap["buttons_enabled"]["rescue_restore"] is False
    assert snap["waiver_text"] == WAIVER_LABEL
    with pytest.raises(WaiverRequired):
        engine.run_stage("backup")
    with pytest.raises(WaiverRequired):
        engine.run_pipeline()
    with pytest.raises(WaiverRequired):
        engine.rescue("restore")
    with pytest.raises(WaiverRequired):
        engine.set_step("flash")
    with pytest.raises(WaiverRequired):
        engine.run_action("restore_backup")
    # Probe is read-only and does not need the waiver.
    probed = engine.probe_usb()
    assert probed["ok"] is True


def test_waiver_accept_enables_pipeline(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path, repo_root=Path(__file__).resolve().parents[1])
    engine.accept_waiver(True, label=WAIVER_LABEL)
    assert engine.waiver_accepted is True
    assert engine.step == 1
    engine.simulate_device("brom")
    result = engine.run_pipeline()
    assert result["ok"] is True
    assert all(engine.stage_status[name] == "done" for name in FLASH_STAGES)
    backup = next(tmp_path.glob("backups/*/manifest.json"))
    assert backup.is_file()
    assert "Mute + Volume Down" in HOLD_BOOT_HINT


def test_wrong_waiver_text_rejected(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path)
    snap = engine.accept_waiver(True, label="I agree to something else")
    assert snap["waiver_accepted"] is False
    assert snap["error_code"] == "waiver_text_mismatch"


def test_deploy_preserves_env_config_and_db(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path, repo_root=Path(__file__).resolve().parents[1])
    engine.accept_waiver(True)
    dest = tmp_path / "device-root" / "data" / "grok-spot"
    dest.mkdir(parents=True)
    (dest / ".env").write_text("XAI_API_KEY=keep-me-secret\n", encoding="utf-8")
    (dest / "config.yaml").write_text("voice:\n  name: Ara\n", encoding="utf-8")
    (dest / "grok-spot.db").write_bytes(b"sqlite-bytes")
    out = engine.run_stage("deploy")
    assert out["ok"] is True
    assert set(out["preserved"]) == set(PRESERVE_ON_REFLASH)
    assert (dest / ".env").read_text(encoding="utf-8") == "XAI_API_KEY=keep-me-secret\n"
    assert "Ara" in (dest / "config.yaml").read_text(encoding="utf-8")
    assert (dest / "grok-spot.db").read_bytes() == b"sqlite-bytes"


def test_secrets_never_appear_in_snapshots(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path)
    engine.set_secrets(wifi_ssid="HomeNet", wifi_psk="hunter2-wifi", api_key="xai-super-secret-key-value")
    blob = str(engine.snapshot()) + str(engine.coach_snapshot()) + repr(engine.secrets)
    assert "hunter2-wifi" not in blob
    assert "xai-super-secret-key-value" not in blob
    pub = engine.secrets.public()
    assert pub["wifi_psk_set"] is True
    assert pub["api_key_set"] is True
    engine.accept_waiver(True)
    wifi = engine.run_stage("wifi_key")
    assert wifi["ok"] is True
    assert "hunter2" not in str(wifi)
    assert "xai-super" not in str(wifi)
    env = (tmp_path / "device-root" / "data" / "grok-spot" / ".env").read_text(encoding="utf-8")
    assert "xai-super-secret-key-value" in env


def test_unknown_and_non_whitelisted_actions(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path)
    engine.accept_waiver(True)
    denied = engine.run_action("rm -rf /")
    assert denied["ok"] is False
    assert denied["error_code"] == "action_not_whitelisted"
    assert "retry_probe" in SAFE_ACTIONS
    allowed = engine.run_action("hold_boot_buttons")
    assert allowed["ok"] is True
    assert allowed["check"] == "boot_hint"


def test_forbidden_partitions_still_blocked(tmp_path: Path) -> None:
    adapter = DeviceAdapter(dry_run=True)
    for name in ("preloader", "lk", "tz"):
        assert name in FORBIDDEN_FLASH
        flashed = adapter.flash(name, tmp_path / "x.img")
        assert flashed["ok"] is False


def test_device_code_is_six_unambiguous_chars(tmp_path: Path) -> None:
    code = generate_device_code()
    assert len(code) == 6
    assert all(ch in DEVICE_CODE_ALPHABET for ch in code)
    for banned in "01IOL":
        assert banned not in DEVICE_CODE_ALPHABET
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path)
    payload = engine.device_code()
    assert payload["stub"] is True
    assert payload["upgrade"]["price"] == "$19.99/yr"
    assert "noic-core" in payload["upgrade"]["product"]
    assert MODEL == "VN94DQ"


def test_simulate_bootrom_is_dry_run_only(tmp_path: Path) -> None:
    live = InstallerEngine(dry_run=False, work_dir=tmp_path)
    assert live.simulate_device("brom")["ok"] is False
    dry = InstallerEngine(dry_run=True, work_dir=tmp_path)
    dry.accept_waiver(True)
    snap = dry.simulate_device("brom")
    assert snap["device_kind"] == "brom"
    assert snap["boot_mode"] is True
