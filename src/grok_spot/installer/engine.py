"""Deterministic installer state machine.

The GUI and the AI coach may *request* a stage or a whitelisted auto-fix. They
never supply shell commands. Stage handlers below are the only flash path, and
they refuse protected partitions even when ``dry_run`` is False.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import URLError
from urllib.request import urlopen

from grok_spot.installer.device import DeviceAdapter, DeviceInfo
from grok_spot.installer.pairing import PairingState, apply_status, new_pairing
from grok_spot.installer.plan import (
    AMONET_THREAD,
    BACKUP_PARTITIONS,
    FORBIDDEN_FLASH,
    MODEL,
    TECHO5_REPO,
    InstallAnswers,
    default_work_dir,
    detect_platform,
    simulate_backup,
    which_tools,
    write_backup_manifest,
)
from grok_spot.installer.probe import HOLD_BOOT_HINT, ProbeResult, UsbProbe, classify_devices
from grok_spot.installer.rescue import run_rescue

TERMS_URL = "https://noicsurvival.com/terms"
WAIVER_LABEL = (
    "I have read and accept the NOIC-Survival LLC DIY, Open-Source, and "
    "Hardware Projects Assumption of Risk & Liability Waiver "
    "(https://noicsurvival.com/terms)"
)

STEP_WAIVER = 0
STEP_DETECT = 1
STEP_FLASH = 2
STEP_PAIRING = 3
STEP_NAMES = ("waiver", "detect", "flash", "pairing")

FLASH_STAGES = ("backup", "unlock", "deploy", "wifi_key", "verify")
PRESERVE_ON_REFLASH = (".env", "config.yaml", "grok-spot.db")
VERIFY_URLS = (
    "http://noic-beacon.local:8742/status",
    "http://grok-spot.local:8742/status",
)
DEVICE_ROOT_REL = Path("device-root") / "data" / "grok-spot"

# Auto-fix IDs the coach may suggest. Engine.run_action is the only executor.
SAFE_ACTIONS = frozenset(
    {
        "retry_probe",
        "rescan_usb",
        "check_cable",
        "check_windows_driver",
        "check_serial_lock",
        "restore_backup",
        "retry_stage",
        "check_firewall_8742",
        "simulate_bootrom",
        "hold_boot_buttons",
        "use_usb2_port",
        "unplug_hub",
        "confirm_vn94dq",
        "wifi_use_24ghz",
        "open_terms",
    }
)

# Restore + flash + unlock require the clickwrap. Probe / detect do not.
WAIVER_LOCKED_ACTIONS = frozenset({"restore_backup", "retry_stage", "simulate_bootrom"})


class WaiverRequired(PermissionError):
    """Raised when a flash/unlock/restore is attempted before the DIY waiver."""


@dataclass
class SecretBox:
    """In-memory secrets. Never included in snapshots, logs, or coach payloads."""

    wifi_ssid: str = ""
    _wifi_psk: str = field(default="", repr=False)
    _api_key: str = field(default="", repr=False)
    _coach_key: str = field(default="", repr=False)

    def set(
        self,
        *,
        wifi_ssid: str | None = None,
        wifi_psk: str | None = None,
        api_key: str | None = None,
        coach_key: str | None = None,
    ) -> None:
        if wifi_ssid is not None and wifi_ssid != "":
            self.wifi_ssid = wifi_ssid
        if wifi_psk is not None and wifi_psk != "":
            self._wifi_psk = wifi_psk
        if api_key is not None and api_key != "":
            self._api_key = api_key
        if coach_key is not None and coach_key != "":
            self._coach_key = coach_key

    def public(self) -> dict[str, bool | str]:
        return {
            "wifi_ssid_set": bool(self.wifi_ssid),
            "wifi_psk_set": bool(self._wifi_psk),
            "api_key_set": bool(self._api_key),
            "coach_key_set": bool(self._coach_key),
            "wifi_ssid_present": bool(self.wifi_ssid),
        }

    def psk(self) -> str:
        return self._wifi_psk

    def api_key(self) -> str:
        return self._api_key

    def coach_key(self) -> str:
        return self._coach_key

    def __repr__(self) -> str:  # pragma: no cover - safety net
        return "SecretBox(redacted)"


class InstallerEngine:
    """Single owner of wizard state. Safe to drive from the local HTTP GUI."""

    def __init__(
        self,
        *,
        dry_run: bool = True,
        work_dir: Path | None = None,
        probe: UsbProbe | None = None,
        adapter: DeviceAdapter | None = None,
        repo_root: Path | None = None,
        urlopen_fn: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        self.dry_run = bool(dry_run)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        root = Path(work_dir) if work_dir else default_work_dir() / "gui" / stamp
        self.work_dir = root
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.probe = probe or UsbProbe()
        self.adapter = adapter or DeviceAdapter(dry_run=self.dry_run)
        self.repo_root = Path(repo_root) if repo_root else _guess_repo_root()
        self._urlopen = urlopen_fn or urlopen
        self._clock = clock or time.time
        self.platform = detect_platform()
        self.step = STEP_WAIVER
        self.flash_stage: str | None = None
        self.waiver_accepted = False
        self.waiver_accepted_at: float | None = None
        self.device = ProbeResult(platform=self.platform)
        self.error_code: str | None = None
        self.last_error: str | None = None
        self.retry_count = 0
        self.secrets = SecretBox()
        self.pairing: PairingState = new_pairing()
        self.events: list[dict[str, Any]] = []
        self.stage_status: dict[str, str] = {name: "idle" for name in FLASH_STAGES}
        self._simulated_kind: str | None = None
        self.claimed_plugged_in = False
        self.wrong_model_flag = False
        self.serial_busy = False
        self.driver_ok = True
        self.last_action: str | None = None
        self.verify_detail: dict[str, Any] = {}

    # ----- public snapshots (no secrets, no home paths) ------------------------

    def snapshot(self) -> dict[str, Any]:
        flash_enabled = self.waiver_accepted
        return {
            "ok": True,
            "os": self.platform,
            "platform": self.platform,
            "step": self.step,
            "step_name": STEP_NAMES[self.step],
            "flash_stage": self.flash_stage,
            "flash_stages": [
                {"id": name, "title": _stage_title(name), "status": self.stage_status[name]}
                for name in FLASH_STAGES
            ],
            "waiver_accepted": self.waiver_accepted,
            "waiver_text": WAIVER_LABEL,
            "terms_url": TERMS_URL,
            "dry_run": self.dry_run,
            "model": MODEL,
            "not_model": "2024 Echo Spot",
            "hold_boot_hint": HOLD_BOOT_HINT,
            "device_kind": self.device.kind,
            "vid": self.device.vid,
            "pid": self.device.pid,
            "boot_mode": self.device.boot_mode,
            "device": {
                k: v
                for k, v in self.device.as_dict().items()
                if k != "devices"  # keep the summary; raw list is in /api/probe
            },
            "error_code": self.error_code,
            "last_error": self.last_error,
            "retry_count": self.retry_count,
            "buttons_enabled": {
                "flash": flash_enabled,
                "unlock": flash_enabled,
                "rescue_restore": flash_enabled,
            },
            "secrets": self.secrets.public(),
            "pairing": self.pairing.as_dict(),
            "verify_url": VERIFY_URLS[0],
            "pipeline": [
                {"id": name, "title": _stage_title(name), "status": self.stage_status[name]}
                for name in FLASH_STAGES
            ],
            "last_action": self.last_action,
            "driver_ok": self.driver_ok,
            "serial_busy": self.serial_busy,
            "amonet_thread": AMONET_THREAD,
            "techo5_repo": TECHO5_REPO,
            "preserve_on_reflash": list(PRESERVE_ON_REFLASH),
            "forbidden_flash": sorted(FORBIDDEN_FLASH),
            "supported_model": MODEL,
            "events": self.events[-12:],
            "verify": self.verify_detail,
        }

    def coach_snapshot(self) -> dict[str, Any]:
        """Strict diagnostic view for the AI coach — no secrets, no paths."""
        return {
            "os": self.platform,
            "platform": self.platform,
            "step": self.step,
            "step_name": STEP_NAMES[self.step],
            "flash_stage": self.flash_stage,
            "device_kind": self.device.kind,
            "vid": self.device.vid,
            "pid": self.device.pid,
            "boot_mode": self.device.boot_mode,
            "error_code": self.error_code,
            "retry_count": self.retry_count,
            "waiver_accepted": self.waiver_accepted,
            "dry_run": self.dry_run,
            "driver_ok": self.driver_ok,
            "serial_busy": self.serial_busy,
            "last_action": self.last_action,
            "stage_status": dict(self.stage_status),
        }

    # ----- waiver / navigation -------------------------------------------------

    def accept_waiver(self, checked: bool, *, label: str | None = None) -> dict[str, Any]:
        if not checked:
            self.waiver_accepted = False
            self.waiver_accepted_at = None
            self._note("waiver_cleared", "DIY waiver unchecked. Flash stays locked.")
            return self.snapshot()
        if label and label.strip() and label.strip() != WAIVER_LABEL:
            self.error_code = "waiver_text_mismatch"
            self.last_error = "Waiver text did not match the required clickwrap."
            self.waiver_accepted = False
            return self.snapshot()
        self.waiver_accepted = True
        self.waiver_accepted_at = self._clock()
        self.error_code = None
        self.last_error = None
        self._note("waiver_accepted", "DIY waiver accepted.")
        if self.step == STEP_WAIVER:
            self.step = STEP_DETECT
        return self.snapshot()

    def set_step(self, step: int | str) -> dict[str, Any]:
        index = _coerce_step(step)
        if index == STEP_FLASH and not self.waiver_accepted:
            raise WaiverRequired("Flash and unlock stay disabled until you accept the DIY waiver.")
        self.step = index
        return self.snapshot()

    def require_waiver(self) -> None:
        if not self.waiver_accepted:
            self.error_code = "waiver_required"
            self.last_error = "Accept the DIY waiver to enable flash, unlock, and restore."
            raise WaiverRequired(self.last_error)

    # ----- detect --------------------------------------------------------------

    def probe_usb(self, *, claimed_plugged_in: bool | None = None) -> dict[str, Any]:
        if claimed_plugged_in is not None:
            self.claimed_plugged_in = bool(claimed_plugged_in)
        if self._simulated_kind and self.dry_run:
            self.device = _simulate_kind(self._simulated_kind, self.platform)
        else:
            self.device = self.probe.probe(claimed_plugged_in=self.claimed_plugged_in)
        if self.device.boot_mode:
            self.error_code = None
            self.last_error = None
            self._note("boot_mode", f"{self.device.kind} {self.device.vid}:{self.device.pid}")
        elif self.device.kind == "charge_only":
            self.error_code = "charge_only"
            self.last_error = "No data interface. Try a Micro-USB data cable."
        elif self.device.kind == "none":
            self.error_code = "no_device"
            self.last_error = "No Spot on USB yet."
        else:
            self.error_code = None
            self.last_error = None
        payload = self.snapshot()
        payload["probe"] = self.device.as_dict()
        return payload

    def simulate_device(self, kind: str) -> dict[str, Any]:
        """Dry-run only. Lets QA / the GUI light up boot-mode without hardware."""
        if not self.dry_run:
            return {"ok": False, "error_code": "simulate_dry_run_only"}
        if kind not in {"none", "charge_only", "adb", "brom", "fastboot", "techo5", "unknown_usb"}:
            return {"ok": False, "error_code": "unknown_device_kind"}
        self._simulated_kind = kind
        self.device = _simulate_kind(kind, self.platform)
        self.step = max(self.step, STEP_DETECT)
        self._note("simulate", f"dry-run device kind={kind}")
        return self.snapshot()

    # ----- secrets (local only) ------------------------------------------------

    def set_secrets(
        self,
        *,
        wifi_ssid: str = "",
        wifi_psk: str = "",
        api_key: str = "",
        coach_key: str = "",
    ) -> dict[str, Any]:
        self.secrets.set(wifi_ssid=wifi_ssid, wifi_psk=wifi_psk, api_key=api_key, coach_key=coach_key)
        self._note("secrets_updated", "Wi-Fi / API key stored locally (values not logged).")
        return {"ok": True, **self.secrets.public()}

    # ----- flash pipeline (hardcoded handlers) ---------------------------------

    def run_stage(self, stage: str | None = None) -> dict[str, Any]:
        self.require_waiver()
        name = stage or self._next_idle_stage()
        if name not in FLASH_STAGES:
            self.error_code = "unknown_stage"
            self.last_error = f"Unknown stage '{name}'."
            return {"ok": False, "error_code": self.error_code, "stage": name}
        self.step = STEP_FLASH
        self.flash_stage = name
        self.stage_status[name] = "running"
        self._note("stage_start", name)
        handlers: dict[str, Callable[[], dict[str, Any]]] = {
            "backup": self._stage_backup,
            "unlock": self._stage_unlock,
            "deploy": self._stage_deploy,
            "wifi_key": self._stage_wifi_key,
            "verify": self._stage_verify,
        }
        try:
            result = handlers[name]()
        except WaiverRequired:
            raise
        except Exception as exc:  # noqa: BLE001
            self.stage_status[name] = "error"
            self.error_code = "stage_failed"
            self.last_error = type(exc).__name__
            self.retry_count += 1
            return {"ok": False, "error_code": self.error_code, "stage": name, "dry_run": self.dry_run}
        ok = bool(result.get("ok", True))
        self.stage_status[name] = "done" if ok else "error"
        if not ok:
            self.error_code = str(result.get("error_code") or "stage_failed")
            self.last_error = str(result.get("error") or self.error_code)
            self.retry_count += 1
        else:
            self.error_code = None
            self.last_error = None
        result.setdefault("stage", name)
        result.setdefault("dry_run", self.dry_run)
        result["state"] = self.snapshot()
        return result

    def run_pipeline(self) -> dict[str, Any]:
        self.require_waiver()
        results = []
        for name in FLASH_STAGES:
            item = self.run_stage(name)
            results.append({k: v for k, v in item.items() if k != "state"})
            if not item.get("ok", True):
                return {"ok": False, "results": results, "state": self.snapshot()}
        self.step = STEP_PAIRING
        return {"ok": True, "results": results, "state": self.snapshot()}

    def _next_idle_stage(self) -> str:
        for name in FLASH_STAGES:
            if self.stage_status[name] in {"idle", "error"}:
                return name
        return FLASH_STAGES[-1]

    def _stage_backup(self) -> dict[str, Any]:
        serial = (self.device.serial or "dry-run" if self.dry_run else self.device.serial) or "unknown"
        serial = "".join(ch for ch in serial if ch.isalnum() or ch in "-_") or "unknown"
        dest = self.work_dir / "backups" / serial
        dest.mkdir(parents=True, exist_ok=True)
        if self.dry_run or not self.device.boot_mode:
            manifest = simulate_backup(dest, serial=serial)
            return {"ok": True, "backup_dir": "backups/" + serial, "manifest": manifest.name, "placeholder": True}
        info = DeviceInfo(
            present=True,
            serial=self.device.serial,
            mode="fastboot" if self.device.kind == "fastboot" else "adb",
            model=MODEL,
        )
        manifest = self.adapter.backup(dest, info)
        # adapter.backup may simulate if the device isn't actually present
        return {"ok": True, "backup_dir": "backups/" + serial, "manifest": Path(manifest).name}

    def _stage_unlock(self) -> dict[str, Any]:
        """Hardcoded unlock / TECHO5 stage. Never vendors or execs amonet-rook."""
        if self.device.kind == "techo5":
            return {
                "ok": True,
                "skipped": True,
                "reason": "already_techo5",
                "detail": "TECHO5 serial already present. Unlock is not needed.",
            }
        if self.dry_run:
            return {
                "ok": True,
                "simulated": True,
                "thread": AMONET_THREAD,
                "techo5": TECHO5_REPO,
                "forbidden": sorted(FORBIDDEN_FLASH),
                "detail": "Dry-run: would walk amonet-rook then TECHO5. Exploit is not vendored.",
            }
        if not self.device.boot_mode:
            return {
                "ok": False,
                "error_code": "not_boot_mode",
                "error": HOLD_BOOT_HINT,
            }
        # Live path still refuses to invent flash commands. Confirm boot mode and stop.
        return {
            "ok": True,
            "awaiting_operator": True,
            "thread": AMONET_THREAD,
            "techo5": TECHO5_REPO,
            "forbidden": sorted(FORBIDDEN_FLASH),
            "detail": "Boot mode confirmed. Follow amonet-rook on your machine; this installer will not flash preloader/LK/TZ.",
        }

    def _stage_deploy(self) -> dict[str, Any]:
        dest = self.work_dir / DEVICE_ROOT_REL
        dest.mkdir(parents=True, exist_ok=True)
        preserved: dict[str, bytes] = {}
        for name in PRESERVE_ON_REFLASH:
            path = dest / name
            if path.is_file():
                preserved[name] = path.read_bytes()
        copied: list[str] = []
        src_hw = self.repo_root / "hardware" / "echo-spot"
        if src_hw.is_dir():
            for item in src_hw.iterdir():
                if item.name in PRESERVE_ON_REFLASH:
                    continue
                target = dest / item.name
                if item.is_file():
                    shutil.copy2(item, target)
                    copied.append(item.name)
        marker = dest / "NOIC_BEACON_DEPLOYED"
        marker.write_text(
            json.dumps(
                {
                    "model": MODEL,
                    "dry_run": self.dry_run,
                    "preserved": sorted(preserved),
                    "ts": datetime.now(timezone.utc).isoformat(),
                }
            )
            + "\n",
            encoding="utf-8",
        )
        for name, data in preserved.items():
            (dest / name).write_bytes(data)
        return {
            "ok": True,
            "preserved": sorted(preserved),
            "copied": copied,
            "dry_run": self.dry_run,
        }

    def _stage_wifi_key(self) -> dict[str, Any]:
        dest = self.work_dir / DEVICE_ROOT_REL
        dest.mkdir(parents=True, exist_ok=True)
        env_path = dest / ".env"
        existing = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
        key = self.secrets.api_key()
        ssid = self.secrets.wifi_ssid
        psk = self.secrets.psk()
        if not key and "XAI_API_KEY=" in existing:
            # Keep the preserved key. Do not parse it into memory if we can avoid it —
            # we only need to know it exists.
            pass
        elif not key and not self.dry_run:
            return {"ok": False, "error_code": "api_key_required", "error": "Paste an xAI API key to continue."}
        if key:
            _write_env(env_path, key)
        elif not env_path.is_file() and self.dry_run:
            _write_env(env_path, "")
        if ssid:
            wifi_path = dest / "wpa_supplicant.conf"
            _write_wpa(wifi_path, ssid, psk)
        config_path = dest / "config.yaml"
        if not config_path.is_file():
            config_path.write_text(
                "hardware:\n  echo_spot: true\nspot:\n  hostname: grok-spot\ncompanion:\n  enabled: true\n  port: 8742\n",
                encoding="utf-8",
            )
        return {
            "ok": True,
            "env_written": env_path.is_file(),
            "wifi_written": bool(ssid),
            "api_key_set": bool(key) or "XAI_API_KEY=" in existing,
            "preserved_env": bool(existing) and not key,
        }

    def _stage_verify(self) -> dict[str, Any]:
        checks = {"status_http": "skipped", "audio": "skipped", "mic": "skipped", "url": VERIFY_URLS[0]}
        if self.dry_run:
            checks.update({"status_http": "simulated", "audio": "simulated", "mic": "simulated"})
            self.verify_detail = checks
            return {"ok": True, "verify": checks}
        ok = False
        body = ""
        for url in VERIFY_URLS:
            try:
                with self._urlopen(url, timeout=3) as resp:
                    body = resp.read(4096).decode("utf-8", errors="replace")
                    checks["url"] = url
                    checks["status_http"] = "ok"
                    ok = True
                    break
            except (URLError, OSError, TimeoutError):
                checks["status_http"] = "unreachable"
        if "muted" in body.lower() or "volume" in body.lower() or "hostname" in body.lower():
            checks["audio"] = "companion_reported"
            checks["mic"] = "companion_reported"
        else:
            checks["audio"] = "unknown"
            checks["mic"] = "unknown"
        self.verify_detail = checks
        if not ok:
            self.error_code = "firewall_8742"
            return {"ok": False, "error_code": "firewall_8742", "error": "Companion http://noic-beacon.local:8742/status did not answer.", "verify": checks}
        return {"ok": True, "verify": checks}

    # ----- pairing / rescue / actions ------------------------------------------

    def device_code(self, *, refresh: bool = False, status: str | None = None) -> dict[str, Any]:
        if refresh:
            self.pairing = new_pairing()
        if status:
            apply_status(self.pairing, status)
        return self.pairing.as_dict()

    def rescue(self, check: str) -> dict[str, Any]:
        if check == "restore":
            self.require_waiver()
        report = run_rescue(check, self)
        if report.error_code:
            self.error_code = report.error_code
            self.last_error = report.detail
        self._note("rescue_" + check, report.detail)
        return report.as_dict()

    def run_action(self, action_id: str) -> dict[str, Any]:
        if action_id not in SAFE_ACTIONS:
            return {"ok": False, "error_code": "action_not_whitelisted", "action_id": action_id}
        if action_id in WAIVER_LOCKED_ACTIONS:
            self.require_waiver()
        self.last_action = action_id
        self.retry_count += 1
        if action_id in {"retry_probe", "rescan_usb"}:
            return {"ok": True, "action_id": action_id, "state": self.probe_usb()}
        if action_id == "simulate_bootrom":
            return {"ok": True, "action_id": action_id, "state": self.simulate_device("brom")}
        if action_id == "retry_stage":
            return {"ok": True, "action_id": action_id, **self.run_stage()}
        if action_id == "restore_backup":
            return {"ok": True, "action_id": action_id, **self.rescue("restore")}
        mapping = {
            "check_cable": "cable",
            "check_windows_driver": "driver",
            "check_serial_lock": "serial",
            "check_firewall_8742": "firewall",
            "unplug_hub": "hub",
            "use_usb2_port": "usb2",
            "hold_boot_buttons": "boot_hint",
            "confirm_vn94dq": "model",
            "wifi_use_24ghz": "wifi24",
            "open_terms": "terms",
        }
        check = mapping.get(action_id)
        if check:
            rescue = self.rescue(check)
            return {
                "ok": True,
                "action_id": action_id,
                "check": rescue.get("check"),
                "title": rescue.get("title"),
                "detail": rescue.get("detail"),
                "error_code": rescue.get("error_code"),
                "rescue_ok": rescue.get("ok"),
                "state": self.snapshot(),
            }
        return {"ok": False, "error_code": "action_not_whitelisted", "action_id": action_id}

    def answers_for_plan(self) -> InstallAnswers:
        return InstallAnswers(
            wifi_ssid=self.secrets.wifi_ssid,
            wifi_psk=self.secrets.psk(),
            api_key=self.secrets.api_key(),
        )

    def tools(self) -> dict[str, str | None]:
        return which_tools()

    def _note(self, code: str, detail: str) -> None:
        self.events.append({"ts": self._clock(), "code": code, "detail": detail})
        self.events = self.events[-40:]


def _stage_title(name: str) -> str:
    return {
        "backup": "Automatic backup",
        "unlock": "Bootloader unlock / TECHO5 Linux",
        "deploy": "NOIC Beacon software deploy",
        "wifi_key": "Wi-Fi + xAI API key",
        "verify": "Live verification",
    }.get(name, name)


def _coerce_step(step: int | str) -> int:
    if isinstance(step, int):
        if 0 <= step <= 3:
            return step
        raise ValueError("step must be 0..3")
    text = str(step).strip().lower()
    if text.isdigit():
        return _coerce_step(int(text))
    if text in STEP_NAMES:
        return STEP_NAMES.index(text)
    raise ValueError(f"Unknown step '{step}'")


def _simulate_kind(kind: str, platform: str) -> ProbeResult:
    samples = {
        "none": [],
        "charge_only": [{"vid": "05ac", "pid": "12a8", "product": "USB charging port"}],
        "adb": [{"vid": AMAZON, "pid": "0239", "product": "Echo Spot", "serial": "G070XX"}],
        "brom": [{"vid": "0e8d", "pid": "0003", "product": "MT65xx Preloader"}],
        "fastboot": [{"vid": "18d1", "pid": "4ee0", "product": "fastboot", "serial": "G070XX"}],
        "techo5": [],
        "unknown_usb": [{"vid": "1d6b", "pid": "0002", "product": "USB hub"}],
    }
    ports = ["cu.usbmodemtecho51"] if kind == "techo5" else []
    result = classify_devices(samples.get(kind, []), ports, claimed_plugged_in=(kind == "charge_only"))
    result.platform = platform
    if kind == "brom":
        result.kind = "brom"
        result.boot_mode = True
        result.vid, result.pid = "0e8d", "0003"
        result.label = "MediaTek BootROM / preloader"
    return result


AMAZON = "1949"


def _guess_repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "installer" / "gui" / "index.html").is_file():
            return parent
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "grok_spot").is_dir():
            return parent
    return Path.cwd()


def _write_env(path: Path, api_key: str) -> None:
    body = "# Device secrets. Never commit.\n"
    if api_key:
        body += f"XAI_API_KEY={api_key}\n"
    else:
        body += "XAI_API_KEY=\n"
    path.write_text(body, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _write_wpa(path: Path, ssid: str, psk: str) -> None:
    body = (
        "ctrl_interface=/var/run/wpa_supplicant\n"
        "update_config=1\n"
        "network={\n"
        f'    ssid="{ssid}"\n'
        f'    psk="{psk}"\n'
        "    key_mgmt=WPA-PSK\n"
        "}\n"
    )
    path.write_text(body, encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
