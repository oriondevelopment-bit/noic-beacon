"""Cross-platform USB / serial probe for the 1st-gen Echo Spot (VN94DQ).

Read-only. Never runs flash commands. Outputs are classified into a small set of
device kinds the GUI and coach can reason about.

VID/PID reference
-----------------
- MediaTek BootROM / preloader: ``0e8d:0003``, ``0e8d:2000``
- Amazon Lab126 (Fire OS / fastboot): ``1949:*``
- Google composite ADB/fastboot: ``18d1:*``
- TECHO5 Linux gadget serial: ``usbmodemtecho5*`` / ``ttyACM*``
"""

from __future__ import annotations

import glob as globmod
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from grok_spot.installer.plan import MODEL, detect_platform

MEDIATEK_VID = "0e8d"
MEDIATEK_BROM_PIDS = frozenset({"0003", "2000"})
AMAZON_VID = "1949"
GOOGLE_VID = "18d1"

HOLD_BOOT_HINT = "Hold Mute + Volume Down for 5 seconds until the screen goes black"

# Beginner-facing kinds. Keep this list stable — the GUI and coach key off it.
DEVICE_KINDS = (
    "none",
    "charge_only",
    "adb",
    "brom",
    "fastboot",
    "techo5",
    "unknown_usb",
)

_VID_PID_RE = re.compile(r"VID[_:]?\s*([0-9A-Fa-f]{4}).{0,8}PID[_:]?\s*([0-9A-Fa-f]{4})", re.I)
_LSUSB_RE = re.compile(r"ID\s+([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})\s*(.*)$")
_HEX4_RE = re.compile(r"0x([0-9A-Fa-f]{4})")


def _norm_id(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip().lower().replace("0x", "")
    text = "".join(ch for ch in text if ch in "0123456789abcdef")
    if len(text) < 4:
        return None
    return text[-4:]


@dataclass
class UsbDevice:
    vid: str | None = None
    pid: str | None = None
    product: str = ""
    vendor: str = ""
    serial: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProbeResult:
    kind: str = "none"
    vid: str | None = None
    pid: str | None = None
    serial: str | None = None
    serial_port: str | None = None
    product: str = ""
    boot_mode: bool = False
    label: str = "No device detected"
    hint: str = "Plug in a Micro-USB *data* cable (not charge-only)."
    devices: list[dict[str, Any]] = field(default_factory=list)
    serial_ports: list[str] = field(default_factory=list)
    platform: str = ""
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["hold_boot_hint"] = HOLD_BOOT_HINT
        payload["model"] = MODEL
        return payload


Runner = Callable[..., subprocess.CompletedProcess[str]]


class UsbProbe:
    """Probe USB devices and serial ports. All subprocess calls are injectable."""

    def __init__(
        self,
        *,
        platform: str | None = None,
        runner: Runner | None = None,
        glob_fn: Callable[[str], list[str]] | None = None,
        which: Callable[[str], str | None] | None = None,
        listdir: Callable[[str], list[str]] | None = None,
    ):
        self.platform = platform or detect_platform()
        self._runner = runner or subprocess.run
        self._glob = glob_fn or globmod.glob
        self._which = which or shutil.which
        self._listdir = listdir or (lambda p: os.listdir(p) if os.path.isdir(p) else [])

    def _run(self, command: list[str], timeout: float = 8.0) -> str:
        try:
            result = self._runner(command, capture_output=True, text=True, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            return f"# probe-error: {type(exc).__name__}"
        return (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")

    def list_usb(self) -> list[UsbDevice]:
        if self.platform == "macos":
            return self._macos_usb()
        if self.platform == "windows":
            return self._windows_usb()
        return self._linux_usb()

    def list_serial_ports(self) -> list[str]:
        if self.platform == "macos":
            ports = (
                self._glob("/dev/cu.usbmodem*")
                + self._glob("/dev/tty.usbmodem*")
                + self._glob("/dev/cu.usbserial*")
                + self._glob("/dev/cu.usbmodemtecho5*")
            )
            return sorted(set(ports))
        if self.platform == "windows":
            return self._windows_serial()
        ports = self._glob("/dev/ttyACM*") + self._glob("/dev/ttyUSB*")
        return sorted(set(ports))

    def probe(self, *, claimed_plugged_in: bool = False) -> ProbeResult:
        devices = self.list_usb()
        ports = self.list_serial_ports()
        result = classify_devices(devices, ports, claimed_plugged_in=claimed_plugged_in)
        result.platform = self.platform
        return result

    # ----- platform collectors -------------------------------------------------

    def _macos_usb(self) -> list[UsbDevice]:
        if self._which("system_profiler"):
            raw = self._run(["system_profiler", "SPUSBDataType", "-json"], timeout=20.0)
            parsed = parse_system_profiler_usb(raw)
            if parsed:
                return parsed
        if self._which("ioreg"):
            raw = self._run(["ioreg", "-p", "IOUSB", "-l", "-w", "0"])
            parsed = parse_ioreg_usb(raw)
            if parsed:
                return parsed
        return []

    def _windows_usb(self) -> list[UsbDevice]:
        ps = self._which("powershell") or self._which("pwsh")
        if not ps:
            return []
        script = (
            "Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue | "
            "Where-Object { $_.InstanceId -match 'USB\\\\VID_' } | "
            "Select-Object InstanceId, FriendlyName | ConvertTo-Json -Compress"
        )
        raw = self._run([ps, "-NoProfile", "-Command", script], timeout=20.0)
        return parse_windows_pnp(raw)

    def _linux_usb(self) -> list[UsbDevice]:
        if self._which("lsusb"):
            raw = self._run(["lsusb"])
            parsed = parse_lsusb(raw)
            if parsed:
                return parsed
        return _linux_sysfs_usb(self._listdir)

    def _windows_serial(self) -> list[str]:
        ps = self._which("powershell") or self._which("pwsh")
        if not ps:
            return []
        script = (
            "Get-CimInstance Win32_SerialPort -ErrorAction SilentlyContinue | "
            "Select-Object DeviceID, Name | ConvertTo-Json -Compress"
        )
        raw = self._run([ps, "-NoProfile", "-Command", script], timeout=15.0)
        return parse_windows_serial(raw)


def parse_lsusb(text: str) -> list[UsbDevice]:
    devices: list[UsbDevice] = []
    for line in (text or "").splitlines():
        match = _LSUSB_RE.search(line)
        if not match:
            continue
        vid, pid, rest = match.group(1), match.group(2), (match.group(3) or "").strip()
        devices.append(UsbDevice(vid=_norm_id(vid), pid=_norm_id(pid), product=rest, vendor=rest))
    return devices


def parse_system_profiler_usb(text: str) -> list[UsbDevice]:
    text = (text or "").strip()
    if not text or text.startswith("# probe-error"):
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return _vid_pid_scan(text)
    found: list[UsbDevice] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                walk(item)
            return
        if not isinstance(node, dict):
            return
        vid = _norm_id(str(node.get("vendor_id") or node.get("idVendor") or ""))
        pid = _norm_id(str(node.get("product_id") or node.get("idProduct") or ""))
        if not vid:
            hexes = _HEX4_RE.findall(str(node.get("vendor_id") or ""))
            if hexes:
                vid = _norm_id(hexes[0])
            hexes = _HEX4_RE.findall(str(node.get("product_id") or ""))
            if hexes:
                pid = _norm_id(hexes[0])
        name = str(node.get("_name") or node.get("product_id") or "")
        serial = node.get("serial_num") or node.get("kUSBSerialNumberString")
        if vid:
            found.append(
                UsbDevice(
                    vid=vid,
                    pid=pid,
                    product=name,
                    vendor=str(node.get("manufacturer") or ""),
                    serial=str(serial) if serial else None,
                )
            )
        for key in ("_items", "items", "SPUSBDataType"):
            if key in node:
                walk(node[key])

    walk(payload)
    return found or _vid_pid_scan(text)


def parse_ioreg_usb(text: str) -> list[UsbDevice]:
    devices: list[UsbDevice] = []
    current: dict[str, str] = {}

    def flush() -> None:
        vid = _norm_id(current.get("idVendor") or current.get("vendor-id") or "")
        pid = _norm_id(current.get("idProduct") or current.get("product-id") or "")
        if vid:
            devices.append(
                UsbDevice(
                    vid=vid,
                    pid=pid,
                    product=current.get("USB Product Name") or current.get("product") or "",
                    vendor=current.get("USB Vendor Name") or "",
                    serial=current.get("USB Serial Number") or None,
                )
            )

    for line in (text or "").splitlines():
        if "+-o " in line and current:
            flush()
            current = {}
        if "idVendor" in line or "idProduct" in line or "USB Product Name" in line or "USB Serial Number" in line or "USB Vendor Name" in line:
            if "=" in line:
                key, _, rest = line.partition("=")
                key = key.split('"')[-2] if '"' in key else key.strip()
                rest = rest.strip().strip('"')
                if rest.startswith("<") and rest.endswith(">"):
                    rest = rest.strip("<>").replace(" ", "")
                    if len(rest) >= 8:
                        # ioreg dumps 32-bit little-endian hex for ids
                        rest = rest[2:6] if rest.startswith("0000") else rest[-4:]
                current[key] = rest
    if current:
        flush()
    return devices or _vid_pid_scan(text)


def parse_windows_pnp(text: str) -> list[UsbDevice]:
    text = (text or "").strip()
    if not text or text.startswith("# probe-error"):
        return _vid_pid_scan(text)
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return _vid_pid_scan(text)
    if isinstance(payload, dict):
        payload = [payload]
    devices: list[UsbDevice] = []
    for item in payload or []:
        instance = str(item.get("InstanceId") or item.get("instanceId") or "")
        name = str(item.get("FriendlyName") or item.get("friendlyName") or "")
        match = re.search(r"VID_([0-9A-Fa-f]{4})&PID_([0-9A-Fa-f]{4})", instance, re.I)
        if match:
            devices.append(
                UsbDevice(vid=_norm_id(match.group(1)), pid=_norm_id(match.group(2)), product=name, vendor=name)
            )
    return devices or _vid_pid_scan(text)


def parse_windows_serial(text: str) -> list[str]:
    text = (text or "").strip()
    if not text or text.startswith("# probe-error"):
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return [line.strip() for line in text.splitlines() if line.strip().upper().startswith("COM")]
    if isinstance(payload, dict):
        payload = [payload]
    ports: list[str] = []
    for item in payload or []:
        ident = item.get("DeviceID") or item.get("Name") or ""
        if ident:
            ports.append(str(ident))
    return ports


def _linux_sysfs_usb(listdir: Callable[[str], list[str]]) -> list[UsbDevice]:
    devices: list[UsbDevice] = []
    root = "/sys/bus/usb/devices"
    try:
        names = listdir(root)
    except OSError:
        return devices
    for name in names:
        base = os.path.join(root, name)
        try:
            with open(os.path.join(base, "idVendor"), encoding="utf-8") as handle:
                vid = _norm_id(handle.read())
            with open(os.path.join(base, "idProduct"), encoding="utf-8") as handle:
                pid = _norm_id(handle.read())
        except OSError:
            continue
        product = ""
        try:
            with open(os.path.join(base, "product"), encoding="utf-8") as handle:
                product = handle.read().strip()
        except OSError:
            pass
        if vid:
            devices.append(UsbDevice(vid=vid, pid=pid, product=product))
    return devices


def _vid_pid_scan(text: str) -> list[UsbDevice]:
    devices: list[UsbDevice] = []
    for match in _VID_PID_RE.finditer(text or ""):
        devices.append(UsbDevice(vid=_norm_id(match.group(1)), pid=_norm_id(match.group(2))))
    if not devices:
        for match in re.finditer(r"\b([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})\b", text or ""):
            devices.append(UsbDevice(vid=_norm_id(match.group(1)), pid=_norm_id(match.group(2))))
    return devices


def _port_name(path: str) -> str:
    return os.path.basename(path).lower()


def classify_devices(
    usb: list[UsbDevice] | list[dict[str, Any]],
    serial_ports: list[str],
    *,
    claimed_plugged_in: bool = False,
) -> ProbeResult:
    """Pure classifier — used by the live probe and by unit tests."""
    devices = [_as_usb(item) for item in usb]
    ports = list(serial_ports or [])
    public_ports = [_public_port(p) for p in ports]

    techo5_port = next((p for p in ports if "techo5" in _port_name(p) or "usbmodemtecho5" in _port_name(p)), None)
    if techo5_port:
        return _result(
            "techo5",
            devices,
            public_ports,
            serial_port=_public_port(techo5_port),
            label="Already-flashed TECHO5 Linux serial",
            hint="This Spot already talks USB serial. You can skip unlock and just deploy / upgrade NOIC Beacon.",
            boot_mode=False,
        )

    brom = next((d for d in devices if d.vid == MEDIATEK_VID and d.pid in MEDIATEK_BROM_PIDS), None)
    if brom:
        return _result(
            "brom",
            devices,
            public_ports,
            vid=brom.vid,
            pid=brom.pid,
            serial=brom.serial,
            product=brom.product,
            boot_mode=True,
            label="MediaTek BootROM / preloader",
            hint="Boot mode detected. Keep holding until the wizard says it is safe to let go.",
        )

    fastboot = next(
        (
            d
            for d in devices
            if d.vid in {AMAZON_VID, GOOGLE_VID}
            and ("fastboot" in (d.product or "").lower() or d.vid == GOOGLE_VID and d.pid in {"4ee0", "d00d", "4ee2"})
        ),
        None,
    )
    if not fastboot:
        # Amazon VID while no serial and product mentions fastboot/bootloader
        fastboot = next(
            (d for d in devices if d.vid == AMAZON_VID and "boot" in (d.product or "").lower()),
            None,
        )
    # Bare Google VID is usually fastboot/adb gadget on this hardware path.
    if not fastboot:
        fastboot = next((d for d in devices if d.vid == GOOGLE_VID), None)
    if fastboot and (fastboot.vid == GOOGLE_VID or "fastboot" in (fastboot.product or "").lower() or "boot" in (fastboot.product or "").lower()):
        kind = "adb" if "adb" in (fastboot.product or "").lower() and "fastboot" not in (fastboot.product or "").lower() else "fastboot"
        if fastboot.vid == GOOGLE_VID and "adb" in (fastboot.product or "").lower():
            kind = "adb"
        if kind == "fastboot" or fastboot.vid == GOOGLE_VID and "adb" not in (fastboot.product or "").lower():
            return _result(
                "fastboot",
                devices,
                public_ports,
                vid=fastboot.vid,
                pid=fastboot.pid,
                serial=fastboot.serial,
                product=fastboot.product,
                boot_mode=True,
                label="Fastboot mode",
                hint="Fastboot is up. The wizard can run the backup + TECHO5 stage next.",
            )

    acm = next((p for p in ports if "ttyacm" in _port_name(p) or "usbmodem" in _port_name(p)), None)
    if acm:
        return _result(
            "techo5",
            devices,
            public_ports,
            serial_port=_public_port(acm),
            label="USB serial gadget (likely TECHO5)",
            hint="Linux userspace is already talking over USB serial. Safe to deploy / upgrade.",
            boot_mode=False,
        )

    amazon = next((d for d in devices if d.vid == AMAZON_VID), None)
    if amazon:
        return _result(
            "adb",
            devices,
            public_ports,
            vid=amazon.vid,
            pid=amazon.pid,
            serial=amazon.serial,
            product=amazon.product,
            label="Echo Spot in Fire OS / ADB mode",
            hint=HOLD_BOOT_HINT + ". Wait until this card turns green.",
            boot_mode=False,
        )

    if devices and not ports:
        first = devices[0]
        # A USB device with no serial, no Amazon/MTK/Google IDs is often a charge-only cable
        # enumerating a power-only endpoint, or an unrelated gadget.
        if first.vid not in {MEDIATEK_VID, AMAZON_VID, GOOGLE_VID}:
            return _result(
                "charge_only",
                devices,
                public_ports,
                vid=first.vid,
                pid=first.pid,
                product=first.product,
                label="USB device, but no data interface",
                hint="That cable is probably charge-only. Use a Micro-USB *data* cable and a rear USB port (not a hub).",
            )
        return _result(
            "unknown_usb",
            devices,
            public_ports,
            vid=first.vid,
            pid=first.pid,
            product=first.product,
            label="USB device found, not a known Spot mode",
            hint=HOLD_BOOT_HINT + ". If nothing changes, try a different data cable.",
        )

    if not devices:
        if claimed_plugged_in:
            return _result(
                "charge_only",
                devices,
                public_ports,
                label="Nothing on USB — likely a charge-only cable",
                hint="Swap to a Micro-USB data cable. Charge-only cables light the Spot but never show up as 0e8d / 1949.",
            )
        return _result(
            "none",
            devices,
            public_ports,
            label="No device detected",
            hint="Plug in the 1st-gen Echo Spot (VN94DQ) with a Micro-USB data cable, then " + HOLD_BOOT_HINT.lower() + ".",
        )

    first = devices[0]
    return _result(
        "unknown_usb",
        devices,
        public_ports,
        vid=first.vid,
        pid=first.pid,
        product=first.product,
        label="USB device found",
        hint=HOLD_BOOT_HINT,
    )


def _as_usb(item: UsbDevice | dict[str, Any]) -> UsbDevice:
    if isinstance(item, UsbDevice):
        return item
    return UsbDevice(
        vid=_norm_id(item.get("vid")),
        pid=_norm_id(item.get("pid")),
        product=str(item.get("product") or ""),
        vendor=str(item.get("vendor") or ""),
        serial=item.get("serial"),
    )


def _public_port(path: str) -> str:
    """Keep device node names; drop home-directory looking paths."""
    name = os.path.basename(path)
    if name.lower().startswith(("cu.", "tty.", "ttyacm", "ttyusb", "com")):
        return name
    if re.match(r"^COM\d+$", name, re.I):
        return name
    return name


def _result(
    kind: str,
    devices: list[UsbDevice],
    ports: list[str],
    *,
    vid: str | None = None,
    pid: str | None = None,
    serial: str | None = None,
    serial_port: str | None = None,
    product: str = "",
    boot_mode: bool = False,
    label: str,
    hint: str,
) -> ProbeResult:
    return ProbeResult(
        kind=kind,
        vid=vid,
        pid=pid,
        serial=serial,
        serial_port=serial_port,
        product=product,
        boot_mode=boot_mode,
        label=label,
        hint=hint,
        devices=[d.as_dict() for d in devices],
        serial_ports=ports,
    )
