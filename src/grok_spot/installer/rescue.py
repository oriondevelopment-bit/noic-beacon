"""Safe deterministic Rescue & Restore diagnostics.

Every check is a hardcoded handler. The coach may request one by id; it cannot
invent a new diagnostic or a shell one-liner.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from grok_spot.installer.plan import MODEL
from grok_spot.installer.probe import HOLD_BOOT_HINT

if TYPE_CHECKING:
    from grok_spot.installer.engine import InstallerEngine

TERMS_URL = "https://noicsurvival.com/terms"


@dataclass
class RescueReport:
    check: str
    ok: bool
    title: str
    detail: str
    error_code: str | None = None
    action_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def run_rescue(check: str, engine: InstallerEngine) -> RescueReport:
    handlers = {
        "cable": _cable,
        "usb": _usb,
        "driver": _driver,
        "serial": _serial,
        "restore": _restore,
        "firewall": _firewall,
        "hub": _hub,
        "usb2": _usb2,
        "boot_hint": _boot_hint,
        "model": _model,
        "wifi24": _wifi24,
        "terms": _terms,
    }
    fn = handlers.get(check)
    if fn is None:
        return RescueReport(
            check=check,
            ok=False,
            title="Unknown rescue check",
            detail="That diagnostic is not on the safe list.",
            error_code="unknown_rescue",
        )
    return fn(engine)


def _cable(engine: InstallerEngine) -> RescueReport:
    kind = engine.device.kind
    if kind in {"brom", "fastboot", "techo5", "adb"}:
        return RescueReport(
            check="cable",
            ok=True,
            title="Data cable looks good",
            detail=f"USB data is working ({kind}, vid={engine.device.vid} pid={engine.device.pid}).",
            action_id="retry_probe",
        )
    return RescueReport(
        check="cable",
        ok=False,
        title="Likely charge-only cable",
        detail=(
            "The Spot is not showing a data interface. Swap to a Micro-USB *data* cable "
            "(the kind that can copy files, not the short charging brick cable), plug into "
            "a rear USB port, and avoid hubs."
        ),
        error_code="charge_only",
        action_id="retry_probe",
    )


def _usb(engine: InstallerEngine) -> RescueReport:
    vid, pid = engine.device.vid, engine.device.pid
    if vid == "0e8d" and pid in {"0003", "2000"}:
        return RescueReport(
            check="usb",
            ok=True,
            title="MediaTek BootROM VID/PID",
            detail=f"Saw {vid}:{pid}. That is the 2017 Spot BootROM. Keep the cable still.",
        )
    if vid in {"1949", "18d1"}:
        return RescueReport(
            check="usb",
            ok=True,
            title="Amazon / fastboot VID/PID",
            detail=f"Saw {vid}:{pid}. Hold Mute + Volume Down if this card is not green yet.",
            action_id="hold_boot_buttons",
        )
    return RescueReport(
        check="usb",
        ok=False,
        title="No Spot VID/PID yet",
        detail="Looking for 0e8d:0003 / 0e8d:2000 (BootROM), 1949:* (Amazon), or 18d1:* (fastboot).",
        error_code="no_device",
        action_id="retry_probe",
    )


def _driver(engine: InstallerEngine) -> RescueReport:
    if engine.platform != "windows":
        engine.driver_ok = True
        return RescueReport(
            check="driver",
            ok=True,
            title="Windows MediaTek driver not needed",
            detail=f"This computer is {engine.platform}. MediaTek VCOM is a Windows-only step.",
        )
    if engine.device.kind in {"brom", "fastboot", "techo5"}:
        engine.driver_ok = True
        return RescueReport(
            check="driver",
            ok=True,
            title="Windows already sees the gadget",
            detail="USB enumerated. No extra MediaTek driver step required right now.",
        )
    engine.driver_ok = False
    return RescueReport(
        check="driver",
        ok=False,
        title="Windows may need the MediaTek Preloader driver",
        detail=(
            "On Windows, BootROM often shows as an unknown USB device until the MediaTek "
            "Preloader / VCOM driver (WinUSB / libusbK) is installed. Device Manager → "
            "Universal Serial Bus devices. Then replug and hold Mute + Volume Down."
        ),
        error_code="windows_driver",
        action_id="retry_probe",
    )


def _serial(engine: InstallerEngine) -> RescueReport:
    if engine.device.kind == "techo5" and not engine.serial_busy:
        return RescueReport(
            check="serial",
            ok=True,
            title="TECHO5 serial is free",
            detail=f"Port {engine.device.serial_port or 'ACM'} is visible and not marked busy.",
        )
    if engine.serial_busy:
        return RescueReport(
            check="serial",
            ok=False,
            title="Serial port is locked",
            detail=(
                "Another app (serial monitor, Arduino IDE, putty) has the Spot's port. "
                "Close it, unplug, wait 3 seconds, replug."
            ),
            error_code="serial_busy",
            action_id="retry_probe",
        )
    return RescueReport(
        check="serial",
        ok=True,
        title="No serial lock detected",
        detail="Nothing is holding a TECHO5 ACM / usbmodem port.",
    )


def _restore(engine: InstallerEngine) -> RescueReport:
    backups = engine.work_dir / "backups"
    if not backups.is_dir():
        return RescueReport(
            check="restore",
            ok=False,
            title="No automatic backup yet",
            detail="Run Step 2 backup first. Restore needs backups/<serial>/manifest.json.",
            error_code="backup_missing",
        )
    manifests = list(backups.glob("*/manifest.json"))
    if not manifests:
        return RescueReport(
            check="restore",
            ok=False,
            title="Backup folder is empty",
            detail="No manifest.json under backups/. Run the backup stage before restore.",
            error_code="backup_missing",
        )
    latest = max(manifests, key=lambda p: p.stat().st_mtime)
    serial = latest.parent.name
    if engine.dry_run:
        return RescueReport(
            check="restore",
            ok=True,
            title="Dry-run restore",
            detail=f"Would restore placeholder images for serial {serial}. No USB writes in dry-run.",
        )
    return RescueReport(
        check="restore",
        ok=True,
        title="Restore queued from automatic backup",
        detail=f"Using backups/{serial}/manifest.json. Forbidden partitions stay untouched.",
    )


def _firewall(engine: InstallerEngine) -> RescueReport:
    status = (engine.verify_detail or {}).get("status_http")
    ok = status in {"ok", "simulated"}
    return RescueReport(
        check="firewall",
        ok=ok,
        title="Companion port 8742",
        detail=(
            "After install, this computer must reach http://noic-beacon.local:8742/status "
            "on the same 2.4 GHz Wi-Fi. Allow TCP 8742/8743 on the Spot and this PC's firewall."
        ),
        error_code=None if ok else "firewall_8742",
        action_id="retry_stage",
    )


def _hub(engine: InstallerEngine) -> RescueReport:
    return RescueReport(
        check="hub",
        ok=False,
        title="Skip USB hubs and docks",
        detail="Plug the Spot straight into the computer. BootROM is picky about hubs, KVMs, and docks.",
        error_code="usb_hub",
        action_id="retry_probe",
    )


def _usb2(engine: InstallerEngine) -> RescueReport:
    return RescueReport(
        check="usb2",
        ok=False,
        title="Use a USB 2.0 port for BootROM",
        detail="Blue USB 3 ports flake out on MediaTek 0e8d:0003. Use a USB 2 port or a USB 2 cable adapter.",
        error_code="usb3_brom",
        action_id="retry_probe",
    )


def _boot_hint(engine: InstallerEngine) -> RescueReport:
    return RescueReport(
        check="boot_hint",
        ok=engine.device.boot_mode,
        title="Enter boot mode",
        detail=HOLD_BOOT_HINT + ". The card turns green the instant BootROM or fastboot shows up.",
        action_id="retry_probe",
    )


def _model(engine: InstallerEngine) -> RescueReport:
    return RescueReport(
        check="model",
        ok=not engine.wrong_model_flag,
        title="Confirm 1st-gen VN94DQ",
        detail=(
            f"Flip the Spot over. The model on the bottom label must be {MODEL}. "
            "The 2024 Echo Spot is a different device and this installer will not flash it."
        ),
        error_code="wrong_model_2024_spot" if engine.wrong_model_flag else None,
    )


def _wifi24(engine: InstallerEngine) -> RescueReport:
    return RescueReport(
        check="wifi24",
        ok=False,
        title="Use 2.4 GHz Wi-Fi",
        detail=(
            "The 2017 Spot radio is 2.4 GHz only. 5 GHz / 6 GHz names will sit there forever. "
            "Pick the 2.4 GHz SSID (often named HOME-2G) and a WPA2 password."
        ),
        error_code="wifi_5ghz",
    )


def _terms(engine: InstallerEngine) -> RescueReport:
    _ = engine
    return RescueReport(
        check="terms",
        ok=True,
        title="DIY waiver",
        detail=f"Read {TERMS_URL} then tick the checkbox on Step 0. Flash stays locked until you do.",
        action_id="open_terms",
    )
