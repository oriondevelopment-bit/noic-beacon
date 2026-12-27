"""Local Matter thermostat control (cluster 0x0201).

Talks to a Matter-enabled thermostat on the home LAN — including a Google Nest
``Thermostat-1.4`` commissioned with the pairing code from Google Home → Device
settings → Linked Matter apps & services. No hub and no paid Google SDM
developer fee.

Backends:
- ``matter_server`` — WebSocket to a local ``python-matter-server``
  (default ``ws://127.0.0.1:5580/ws``)
- ``chip_tool`` — optional fallback when a ``chip-tool`` binary is configured

A backend protocol keeps this 100% unit-testable without hardware.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlparse

import yaml

from grok_spot.tv_remote import is_lan_url

logger = logging.getLogger("grok_spot.thermostat")

DEFAULT_MATTER_URL = "ws://127.0.0.1:5580/ws"
DEFAULT_ENDPOINT = 1
DEFAULT_MIN_F = 50.0
DEFAULT_MAX_F = 85.0
CONNECT_TIMEOUT = 3.0
RPC_TIMEOUT = 8.0
COMMISSION_TIMEOUT = 45.0
MATTER_LISTEN_HOST = "127.0.0.1"
MATTER_LISTEN_PORT = 5580

READY_TO_PAIR_MSG = (
    "Ready to pair. Paste the 11-digit code from Google Home — no IP address needed."
)
BRIDGE_MISSING_MSG = (
    "Local Matter bridge not installed yet — tap Start local Matter bridge, or follow one-click setup."
)
PAIRED_MSG = "Thermostat paired. Temperature stays on your home Wi-Fi."
PAIRING_STEPS = (
    "Open the Google Home app → tap your Thermostat → Settings (gear) → "
    "Linked Matter apps & services → Link apps & services.",
    "Copy the 11-digit pairing code.",
    "Paste it below and tap Pair Thermostat.",
)

CLUSTER_THERMOSTAT = 0x0201  # 513
CLUSTER_HUMIDITY = 0x0405  # 1029
ATTR_LOCAL_TEMP = 0x0000
ATTR_OCCUPIED_COOLING = 0x0011  # 17
ATTR_OCCUPIED_HEATING = 0x0012  # 18
ATTR_SYSTEM_MODE = 0x001C  # 28
ATTR_HUMIDITY = 0x0000

# Matter Thermostat SystemMode enum (cluster 0x0201).
SYSTEM_MODE_TO_INT = {
    "off": 0,
    "heat_cool": 1,
    "auto": 1,
    "cool": 3,
    "heat": 4,
    "eco": 9,  # Sleep — closest portable eco mapping without vendor extensions
    "sleep": 9,
}
INT_TO_SYSTEM_MODE = {
    0: "off",
    1: "heat_cool",
    3: "cool",
    4: "heat",
    5: "heat",
    7: "fan",
    8: "dry",
    9: "eco",
}

PAIRING_DIGITS = re.compile(r"[^\dA-Z:.+-]", re.I)
ELEVEN_DIGITS = re.compile(r"^\d{11}$")
RpcFn = Callable[[str, dict[str, Any]], dict[str, Any]]
RunFn = Callable[..., Any]


class MatterBackend(Protocol):
    def read_thermostat(self, node_id: int, endpoint_id: int) -> dict[str, Any]: ...
    def write_thermostat(self, node_id: int, endpoint_id: int, fields: dict[str, Any]) -> dict[str, Any]: ...
    def commission(self, pairing_code: str, node_id: int | None = None) -> dict[str, Any]: ...


@dataclass
class ThermostatConfig:
    enabled: bool = False
    name: str = "Thermostat"
    backend: str = "matter_server"
    matter_server_url: str = DEFAULT_MATTER_URL
    node_id: int | None = None
    endpoint_id: int = DEFAULT_ENDPOINT
    unit: str = "F"
    min_temp_f: float = DEFAULT_MIN_F
    max_temp_f: float = DEFAULT_MAX_F
    chip_tool: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.enabled and self.node_id is not None)

    @property
    def unit_upper(self) -> str:
        return "C" if str(self.unit or "F").strip().upper().startswith("C") else "F"

    def persist_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "name": self.name or "Thermostat",
            "backend": self.backend or "matter_server",
            "matter_server_url": self.matter_server_url or DEFAULT_MATTER_URL,
            "node_id": self.node_id,
            "endpoint_id": int(self.endpoint_id or DEFAULT_ENDPOINT),
            "unit": self.unit_upper,
            "min_temp_f": float(self.min_temp_f),
            "max_temp_f": float(self.max_temp_f),
            "chip_tool": self.chip_tool or "",
        }

    def public_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "name": self.name or "Thermostat",
            "backend": self.backend or "matter_server",
            "matter_server_url": self.matter_server_url or DEFAULT_MATTER_URL,
            "node_id": self.node_id,
            "endpoint_id": int(self.endpoint_id or DEFAULT_ENDPOINT),
            "unit": self.unit_upper,
            "min_temp_f": float(self.min_temp_f),
            "max_temp_f": float(self.max_temp_f),
            "chip_tool_configured": bool(str(self.chip_tool or "").strip()),
            "configured": self.configured,
            "no_ip_needed": True,
            "pairing_steps": list(PAIRING_STEPS),
        }


def thermostat_from_mapping(raw: dict[str, Any] | None) -> ThermostatConfig:
    data = raw if isinstance(raw, dict) else {}
    node = data.get("node_id")
    try:
        node_id = int(node) if node not in (None, "") else None
    except (TypeError, ValueError):
        node_id = None
    try:
        endpoint = int(data.get("endpoint_id") if data.get("endpoint_id") not in (None, "") else DEFAULT_ENDPOINT)
    except (TypeError, ValueError):
        endpoint = DEFAULT_ENDPOINT
    try:
        min_f = float(data.get("min_temp_f") if data.get("min_temp_f") not in (None, "") else DEFAULT_MIN_F)
    except (TypeError, ValueError):
        min_f = DEFAULT_MIN_F
    try:
        max_f = float(data.get("max_temp_f") if data.get("max_temp_f") not in (None, "") else DEFAULT_MAX_F)
    except (TypeError, ValueError):
        max_f = DEFAULT_MAX_F
    if min_f > max_f:
        min_f, max_f = max_f, min_f
    url = str(data.get("matter_server_url") or DEFAULT_MATTER_URL).strip() or DEFAULT_MATTER_URL
    return ThermostatConfig(
        enabled=bool(data.get("enabled", False)),
        name=str(data.get("name") or "Thermostat").strip() or "Thermostat",
        backend=str(data.get("backend") or "matter_server").strip() or "matter_server",
        matter_server_url=url,
        node_id=node_id,
        endpoint_id=endpoint,
        unit=str(data.get("unit") or "F"),
        min_temp_f=min_f,
        max_temp_f=max_f,
        chip_tool=str(data.get("chip_tool") or data.get("chip_tool_path") or "").strip(),
    )


def persist_thermostat(path: str | Path, cfg: ThermostatConfig) -> dict[str, Any]:
    config_path = Path(path)
    data: dict[str, Any] = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    section = dict(data.get("smart_home") or {})
    section["thermostat"] = cfg.persist_dict()
    data["smart_home"] = section
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        logger.debug("could not chmod 600 %s", config_path)
    return data


def f_to_c(temp_f: float) -> float:
    return (float(temp_f) - 32.0) * 5.0 / 9.0


def c_to_f(temp_c: float) -> float:
    return float(temp_c) * 9.0 / 5.0 + 32.0


def to_fahrenheit(temp: float, unit: str | None) -> float:
    if str(unit or "F").strip().upper().startswith("C"):
        return c_to_f(temp)
    return float(temp)


def to_celsius(temp: float, unit: str | None) -> float:
    if str(unit or "F").strip().upper().startswith("C"):
        return float(temp)
    return f_to_c(temp)


def matter_hundredths_c(temp_c: float) -> int:
    return int(round(float(temp_c) * 100.0))


def from_matter_hundredths_c(raw: Any) -> float | None:
    if raw in (None, "", 0x8000, -32768):
        return None
    try:
        return int(raw) / 100.0
    except (TypeError, ValueError):
        return None


def parse_temperature(value: Any) -> float:
    if value is None or value == "":
        raise ValueError("temperature is required")
    text = str(value).strip().rstrip("°FfCc ")
    try:
        return float(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid temperature '{value}'") from exc


def normalize_mode(mode: str | None) -> str | None:
    raw = str(mode or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "off": "off",
        "heat": "heat",
        "heating": "heat",
        "cool": "cool",
        "cooling": "cool",
        "ac": "cool",
        "auto": "heat_cool",
        "heat_cool": "heat_cool",
        "heatcool": "heat_cool",
        "eco": "eco",
        "away": "eco",
        "sleep": "eco",
    }
    return aliases.get(raw)


def normalize_pairing_code(value: str) -> str:
    raw = str(value or "").strip()
    if raw.upper().startswith("MT:"):
        return raw.replace(" ", "")
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11:
        return digits
    cleaned = PAIRING_DIGITS.sub("", raw).strip()
    return cleaned or raw


def friendly_matter_error(exc: BaseException | str | None) -> str:
    """Map raw websocket / OS errors to a homeowner-readable sentence.

    Never returns ``ws://127.0.0.1:5580/ws`` or ``ConnectionRefusedError``.
    """
    if exc is None:
        return BRIDGE_MISSING_MSG
    text = str(exc)
    lowered = text.lower()
    fingerprints = (
        "connection refused",
        "connectionrefused",
        "errno 111",
        "[errno 111]",
        "connect call failed",
        "timed out",
        "timeout",
        "127.0.0.1:5580",
        "localhost:5580",
        "ws://127.0.0.1",
        "wss://127.0.0.1",
        "name or service not known",
        "filenotfound",
        "no such file",
        "matter-server",
        "python-matter-server",
        "websockets.exceptions",
        "failed to open a connection",
        "multiple exceptions",
    )
    if any(token in lowered for token in fingerprints):
        return BRIDGE_MISSING_MSG
    if "bluetooth commissioning is not available" in lowered or "bluetooth_enabled" in lowered:
        return (
            "This Beacon pairs thermostats over Wi-Fi only. Use the 11-digit Matter code "
            "from Google Home — no Bluetooth and no IP address needed."
        )
    if "pairing" in lowered and "fail" in lowered:
        return (
            "Matter pairing did not finish. Get a fresh 11-digit code from Google Home "
            "→ Thermostat → Settings → Linked Matter apps & services, then try again. "
            "No IP address is needed."
        )
    if "127.0.0.1" in text or "ws://" in lowered or "wss://" in lowered:
        return BRIDGE_MISSING_MSG
    cleaned = text.strip() or BRIDGE_MISSING_MSG
    if len(cleaned) > 240:
        cleaned = cleaned[:240].rstrip() + "…"
    return cleaned


def matter_bridge_reachable(
    url: str = DEFAULT_MATTER_URL,
    *,
    probe: Callable[[str, int], bool] | None = None,
) -> bool:
    parsed = urlparse(url or DEFAULT_MATTER_URL)
    host = parsed.hostname or MATTER_LISTEN_HOST
    port = parsed.port or MATTER_LISTEN_PORT
    if probe is not None:
        try:
            return bool(probe(host, int(port)))
        except Exception:  # noqa: BLE001
            return False
    try:
        with socket.create_connection((host, int(port)), timeout=0.4):
            return True
    except OSError:
        return False


def find_matter_server_binary() -> str | None:
    for name in ("matter-server", "python-matter-server"):
        found = shutil.which(name)
        if found:
            return found
    return None


def start_matter_bridge(
    *,
    listen_address: str = MATTER_LISTEN_HOST,
    port: int = MATTER_LISTEN_PORT,
    storage_path: str | Path | None = None,
    binary: str | None = None,
    popen: Callable[..., Any] | None = None,
    reachable: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Start python-matter-server bound strictly to loopback. Never 0.0.0.0."""
    host = (listen_address or MATTER_LISTEN_HOST).strip() or MATTER_LISTEN_HOST
    if host not in {"127.0.0.1", "localhost", "::1"}:
        return {
            "ok": False,
            "error": "The local Matter bridge must listen on 127.0.0.1 only — never on the LAN or internet.",
        }
    try:
        port_i = int(port or MATTER_LISTEN_PORT)
    except (TypeError, ValueError):
        port_i = MATTER_LISTEN_PORT
    if port_i != MATTER_LISTEN_PORT:
        # Keep the documented loopback port unless tests inject a fake.
        pass
    check = reachable or (lambda: matter_bridge_reachable())
    if check():
        return {
            "ok": True,
            "already_running": True,
            "listen_address": host,
            "port": port_i,
            "message": READY_TO_PAIR_MSG,
        }
    exe = binary or find_matter_server_binary()
    argv: list[str]
    if exe:
        argv = [exe, "--listen-address", host, "--port", str(port_i)]
    else:
        try:
            import matter_server.server  # noqa: F401
        except Exception:
            return {
                "ok": False,
                "error": BRIDGE_MISSING_MSG,
                "listen_address": host,
                "port": port_i,
            }
        argv = [
            "python3",
            "-m",
            "matter_server.server",
            "--listen-address",
            host,
            "--port",
            str(port_i),
        ]
    if storage_path:
        argv.extend(["--storage-path", str(storage_path)])
    spawn = popen or subprocess.Popen
    try:
        proc = spawn(
            argv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError:
        return {"ok": False, "error": BRIDGE_MISSING_MSG, "listen_address": host, "port": port_i}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": friendly_matter_error(exc), "listen_address": host, "port": port_i}
    pid = getattr(proc, "pid", None)
    return {
        "ok": True,
        "started": True,
        "pid": pid,
        "listen_address": host,
        "port": port_i,
        "message": "Started the local Matter bridge on this Beacon. Paste the 11-digit Google Home code next.",
    }


def validate_pairing_code(value: str) -> str:
    code = normalize_pairing_code(value)
    if not code:
        raise ValueError("pairing code is required")
    if code.upper().startswith("MT:"):
        return code
    if ELEVEN_DIGITS.match(code):
        return code
    raise ValueError("pairing code must be the 11-digit Matter setup code or an MT: QR payload")


def attribute_path(endpoint_id: int, cluster: int, attr: int) -> str:
    return f"{int(endpoint_id)}/{int(cluster)}/{int(attr)}"


class MatterServerBackend:
    """WebSocket client for python-matter-server. ``rpc`` is injectable for tests."""

    def __init__(self, url: str = DEFAULT_MATTER_URL, *, rpc: RpcFn | None = None):
        self.url = url or DEFAULT_MATTER_URL
        self._rpc = rpc

    def read_thermostat(self, node_id: int, endpoint_id: int) -> dict[str, Any]:
        node = self._call("get_node", {"node_id": int(node_id)})
        if not node.get("ok"):
            return node
        attrs = _flatten_node_attributes(node.get("result"))
        local_c = from_matter_hundredths_c(attrs.get(attribute_path(endpoint_id, CLUSTER_THERMOSTAT, ATTR_LOCAL_TEMP)))
        heat_c = from_matter_hundredths_c(
            attrs.get(attribute_path(endpoint_id, CLUSTER_THERMOSTAT, ATTR_OCCUPIED_HEATING))
        )
        cool_c = from_matter_hundredths_c(
            attrs.get(attribute_path(endpoint_id, CLUSTER_THERMOSTAT, ATTR_OCCUPIED_COOLING))
        )
        mode_raw = attrs.get(attribute_path(endpoint_id, CLUSTER_THERMOSTAT, ATTR_SYSTEM_MODE))
        humidity_raw = attrs.get(attribute_path(endpoint_id, CLUSTER_HUMIDITY, ATTR_HUMIDITY))
        humidity = None
        if humidity_raw not in (None, "", 0xFFFF):
            try:
                humidity = round(int(humidity_raw) / 100.0, 1)
            except (TypeError, ValueError):
                humidity = None
        try:
            mode_i = int(mode_raw)
        except (TypeError, ValueError):
            mode_i = None
        return {
            "ok": True,
            "current_c": local_c,
            "heat_c": heat_c,
            "cool_c": cool_c,
            "mode": INT_TO_SYSTEM_MODE.get(mode_i, "unknown") if mode_i is not None else None,
            "humidity": humidity,
            "node_id": int(node_id),
        }

    def write_thermostat(self, node_id: int, endpoint_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        writes: list[tuple[str, Any]] = []
        if "heat_c" in fields and fields["heat_c"] is not None:
            writes.append(
                (
                    attribute_path(endpoint_id, CLUSTER_THERMOSTAT, ATTR_OCCUPIED_HEATING),
                    matter_hundredths_c(float(fields["heat_c"])),
                )
            )
        if "cool_c" in fields and fields["cool_c"] is not None:
            writes.append(
                (
                    attribute_path(endpoint_id, CLUSTER_THERMOSTAT, ATTR_OCCUPIED_COOLING),
                    matter_hundredths_c(float(fields["cool_c"])),
                )
            )
        if "mode" in fields and fields["mode"] is not None:
            mode = normalize_mode(str(fields["mode"])) or str(fields["mode"])
            mode_i = SYSTEM_MODE_TO_INT.get(mode)
            if mode_i is None:
                return {"ok": False, "error": f"unsupported thermostat mode '{fields['mode']}'"}
            writes.append((attribute_path(endpoint_id, CLUSTER_THERMOSTAT, ATTR_SYSTEM_MODE), mode_i))
        last: dict[str, Any] = {"ok": True}
        for path, value in writes:
            last = self._write_attr(int(node_id), path, value)
            if not last.get("ok"):
                return last
        return last if writes else {"ok": True}

    def commission(self, pairing_code: str, node_id: int | None = None) -> dict[str, Any]:
        # python-matter-server 8.x (bluetooth_enabled: false on Echo Spot) requires
        # network_only=true. It does not accept a node_id argument.
        _ = node_id
        result = self._call("commission_with_code", commission_with_code_args(pairing_code))
        if result.get("ok"):
            found = parse_commission_node_id(result.get("result"))
            if found is not None:
                result["node_id"] = found
        return result

    def _write_attr(self, node_id: int, path: str, value: Any) -> dict[str, Any]:
        # python-matter-server has used both command names across releases.
        first = self._call(
            "set_node_attribute",
            {"node_id": node_id, "attribute_path": path, "value": value},
        )
        if first.get("ok") or "unknown command" not in str(first.get("error") or "").lower():
            return first
        return self._call(
            "write_attribute",
            {"node_id": node_id, "attribute_path": path, "value": value},
        )

    def _call(self, command: str, args: dict[str, Any]) -> dict[str, Any]:
        if self._rpc is not None:
            try:
                result = self._rpc(command, args)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": str(exc)}
            if isinstance(result, dict):
                return result if "ok" in result else {"ok": True, **result}
            return {"ok": True, "result": result}
        return _ws_rpc(self.url, command, args)


class ChipToolBackend:
    """Optional ``chip-tool`` CLI fallback. ``run`` is injectable for tests."""

    def __init__(self, binary: str = "chip-tool", *, run: RunFn | None = None):
        self.binary = binary or "chip-tool"
        self._run = run

    def read_thermostat(self, node_id: int, endpoint_id: int) -> dict[str, Any]:
        local = self._read_attr("local-temperature", node_id, endpoint_id)
        heat = self._read_attr("occupied-heating-setpoint", node_id, endpoint_id)
        cool = self._read_attr("occupied-cooling-setpoint", node_id, endpoint_id)
        mode = self._read_attr("system-mode", node_id, endpoint_id)
        if not local.get("ok") and not heat.get("ok"):
            return {"ok": False, "error": local.get("error") or heat.get("error") or "chip-tool read failed"}
        mode_i = _extract_int(mode.get("stdout"))
        return {
            "ok": True,
            "current_c": from_matter_hundredths_c(_extract_int(local.get("stdout"))),
            "heat_c": from_matter_hundredths_c(_extract_int(heat.get("stdout"))),
            "cool_c": from_matter_hundredths_c(_extract_int(cool.get("stdout"))),
            "mode": INT_TO_SYSTEM_MODE.get(mode_i, "unknown") if mode_i is not None else None,
            "humidity": None,
            "node_id": int(node_id),
        }

    def write_thermostat(self, node_id: int, endpoint_id: int, fields: dict[str, Any]) -> dict[str, Any]:
        last: dict[str, Any] = {"ok": True}
        if fields.get("heat_c") is not None:
            last = self._write_attr(
                "occupied-heating-setpoint",
                matter_hundredths_c(float(fields["heat_c"])),
                node_id,
                endpoint_id,
            )
            if not last.get("ok"):
                return last
        if fields.get("cool_c") is not None:
            last = self._write_attr(
                "occupied-cooling-setpoint",
                matter_hundredths_c(float(fields["cool_c"])),
                node_id,
                endpoint_id,
            )
            if not last.get("ok"):
                return last
        if fields.get("mode") is not None:
            mode = normalize_mode(str(fields["mode"])) or str(fields["mode"])
            mode_i = SYSTEM_MODE_TO_INT.get(mode)
            if mode_i is None:
                return {"ok": False, "error": f"unsupported thermostat mode '{fields['mode']}'"}
            last = self._write_attr("system-mode", mode_i, node_id, endpoint_id)
        return last

    def commission(self, pairing_code: str, node_id: int | None = None) -> dict[str, Any]:
        nid = int(node_id or 1)
        result = self._exec(["pairing", "code", str(nid), pairing_code], timeout=COMMISSION_TIMEOUT)
        if result.get("ok"):
            result["node_id"] = nid
        return result

    def _read_attr(self, name: str, node_id: int, endpoint_id: int) -> dict[str, Any]:
        return self._exec(["thermostat", "read", name, str(int(node_id)), str(int(endpoint_id))])

    def _write_attr(self, name: str, value: Any, node_id: int, endpoint_id: int) -> dict[str, Any]:
        return self._exec(["thermostat", "write", name, str(value), str(int(node_id)), str(int(endpoint_id))])

    def _exec(self, args: list[str], timeout: float = RPC_TIMEOUT) -> dict[str, Any]:
        argv = [self.binary, *args]
        if self._run is not None:
            try:
                result = self._run(argv, timeout=timeout)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": str(exc)}
            if isinstance(result, dict):
                return result if "ok" in result else {"ok": True, **result}
            return {"ok": True, "stdout": str(result)}
        try:
            completed = subprocess.run(  # noqa: S603
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            return {"ok": False, "error": f"chip-tool binary not found: {self.binary}"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        if completed.returncode != 0:
            err = (completed.stderr or completed.stdout or "chip-tool failed").strip()
            return {"ok": False, "error": err[:300], "stdout": completed.stdout}
        return {"ok": True, "stdout": completed.stdout}


class MatterThermostat:
    """LAN Matter thermostat. Safety clamps every setpoint to min/max °F."""

    def __init__(
        self,
        config: ThermostatConfig | None = None,
        *,
        config_path: str | Path | None = None,
        backend: MatterBackend | None = None,
    ):
        self.config = config or ThermostatConfig()
        self.config_path = Path(config_path) if config_path else None
        self._backend = backend
        self._last: dict[str, Any] = {}

    @property
    def backend(self) -> MatterBackend:
        if self._backend is not None:
            return self._backend
        name = str(self.config.backend or "matter_server").strip().lower()
        if name in {"chip_tool", "chiptool", "chip-tool"}:
            self._backend = ChipToolBackend(self.config.chip_tool or "chip-tool")
        else:
            self._backend = MatterServerBackend(self.config.matter_server_url or DEFAULT_MATTER_URL)
        return self._backend

    def summary(self) -> dict[str, Any]:
        snap = self.config.public_dict()
        if self._last:
            snap.update({k: self._last[k] for k in ("current", "target", "mode", "humidity") if k in self._last})
        snap["status_message"] = self.plain_status_message()
        snap["ready_to_pair"] = self.config.node_id is None
        snap["bridge_ok"] = self._bridge_looks_ready()
        return snap

    def plain_status_message(self) -> str:
        if self.config.node_id is not None and self.config.enabled:
            if self._last.get("message"):
                return str(self._last["message"])
            return PAIRED_MSG
        if self._bridge_looks_ready():
            return READY_TO_PAIR_MSG
        return BRIDGE_MISSING_MSG

    def _bridge_looks_ready(self) -> bool:
        if self._backend is not None:
            # Injected fakes (unit tests / voice tools) mean the bridge is "there".
            return True
        name = str(self.config.backend or "matter_server").strip().lower()
        if name in {"chip_tool", "chiptool", "chip-tool"}:
            return bool(str(self.config.chip_tool or "").strip() or shutil.which("chip-tool"))
        return matter_bridge_reachable(self.config.matter_server_url or DEFAULT_MATTER_URL)

    def start_bridge(self, **kwargs: Any) -> dict[str, Any]:
        result = start_matter_bridge(**kwargs)
        if result.get("ok"):
            result.setdefault("status_message", READY_TO_PAIR_MSG)
        else:
            result["error"] = friendly_matter_error(result.get("error"))
        return result

    def apply_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "enabled" in patch:
            self.config.enabled = bool(patch["enabled"])
        if "name" in patch and patch["name"]:
            self.config.name = str(patch["name"]).strip()
        if "backend" in patch and patch["backend"]:
            self.config.backend = str(patch["backend"]).strip()
            self._backend = None
        if "matter_server_url" in patch:
            url = str(patch.get("matter_server_url") or "").strip() or DEFAULT_MATTER_URL
            if url and not is_lan_url(url) and not _is_loopback_ws(url):
                return {"ok": False, "error": "matter_server_url must be a local LAN WebSocket URL"}
            self.config.matter_server_url = url
            self._backend = None
        if "node_id" in patch:
            node = patch.get("node_id")
            try:
                self.config.node_id = int(node) if node not in (None, "") else None
            except (TypeError, ValueError):
                return {"ok": False, "error": "node_id must be an integer"}
        if "endpoint_id" in patch and patch["endpoint_id"] not in (None, ""):
            try:
                self.config.endpoint_id = int(patch["endpoint_id"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "endpoint_id must be an integer"}
        if "unit" in patch and patch["unit"]:
            self.config.unit = "C" if str(patch["unit"]).strip().upper().startswith("C") else "F"
        if "min_temp_f" in patch and patch["min_temp_f"] not in (None, ""):
            try:
                self.config.min_temp_f = float(patch["min_temp_f"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "min_temp_f must be a number"}
        if "max_temp_f" in patch and patch["max_temp_f"] not in (None, ""):
            try:
                self.config.max_temp_f = float(patch["max_temp_f"])
            except (TypeError, ValueError):
                return {"ok": False, "error": "max_temp_f must be a number"}
        if "chip_tool" in patch:
            self.config.chip_tool = str(patch.get("chip_tool") or "").strip()
            self._backend = None
        if self.config.min_temp_f > self.config.max_temp_f:
            self.config.min_temp_f, self.config.max_temp_f = self.config.max_temp_f, self.config.min_temp_f
        self._persist()
        return {"ok": True, **self.summary()}

    def get_status(self) -> dict[str, Any]:
        missing = self._require_ready(need_node=True)
        if missing:
            return missing
        try:
            raw = self.backend.read_thermostat(int(self.config.node_id), int(self.config.endpoint_id))
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "error": friendly_matter_error(exc),
                "status_message": friendly_matter_error(exc),
                **self.config.public_dict(),
            }
        if not raw.get("ok"):
            return {
                "ok": False,
                "error": friendly_matter_error(raw.get("error") or "thermostat status failed"),
                "status_message": friendly_matter_error(raw.get("error")),
                **self.config.public_dict(),
            }
        unit = self.config.unit_upper
        current_c = raw.get("current_c")
        heat_c = raw.get("heat_c")
        cool_c = raw.get("cool_c")
        mode = raw.get("mode") or "unknown"
        current = _present(current_c, unit)
        heat = _present(heat_c, unit)
        cool = _present(cool_c, unit)
        target = heat if mode in {"heat", "eco"} else cool if mode == "cool" else heat or cool
        payload = {
            "ok": True,
            **self.config.public_dict(),
            "current": current,
            "current_c": current_c,
            "target": target,
            "heat": heat,
            "cool": cool,
            "mode": mode,
            "humidity": raw.get("humidity"),
            "unit": unit,
            "message": _status_message(self.config.name, current, target, mode, unit, raw.get("humidity")),
        }
        self._last = payload
        return payload

    def set_temperature(self, temp: Any, unit: str | None = None) -> dict[str, Any]:
        missing = self._require_ready(need_node=True)
        if missing:
            return missing
        try:
            number = parse_temperature(temp)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        display_unit = (unit or self.config.unit_upper).strip().upper()
        display_unit = "C" if display_unit.startswith("C") else "F"
        temp_f = to_fahrenheit(number, display_unit)
        clamped_f, clamped = clamp_temp_f(temp_f, self.config.min_temp_f, self.config.max_temp_f)
        temp_c = f_to_c(clamped_f)
        mode = None
        if self._last.get("mode"):
            mode = normalize_mode(str(self._last.get("mode")))
        fields: dict[str, Any] = {}
        if mode in {"cool"}:
            fields["cool_c"] = temp_c
        elif mode in {"heat_cool", "auto"}:
            fields["heat_c"] = temp_c
            fields["cool_c"] = temp_c
        else:
            fields["heat_c"] = temp_c
            if mode is None:
                fields["cool_c"] = temp_c
        try:
            result = self.backend.write_thermostat(int(self.config.node_id), int(self.config.endpoint_id), fields)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error") or "set temperature failed"}
        shown = round(c_to_f(temp_c) if self.config.unit_upper == "F" else temp_c, 1)
        message = f"Set {self.config.name} to {shown:g}°{self.config.unit_upper}."
        if clamped:
            message = (
                f"Temperature was limited to {shown:g}°{self.config.unit_upper} "
                f"({self.config.min_temp_f:g}–{self.config.max_temp_f:g}°F safety range)."
            )
        payload = {
            "ok": True,
            "target": shown,
            "target_f": round(clamped_f, 1),
            "target_c": round(temp_c, 2),
            "clamped": clamped,
            "unit": self.config.unit_upper,
            "min_temp_f": self.config.min_temp_f,
            "max_temp_f": self.config.max_temp_f,
            "message": message,
        }
        self._last.update({"target": shown, "ok": True})
        return payload

    def set_mode(self, mode: str) -> dict[str, Any]:
        missing = self._require_ready(need_node=True)
        if missing:
            return missing
        resolved = normalize_mode(mode)
        if resolved is None:
            return {
                "ok": False,
                "error": f"unknown thermostat mode '{mode}'. Use off, heat, cool, heat_cool, or eco.",
            }
        try:
            result = self.backend.write_thermostat(
                int(self.config.node_id),
                int(self.config.endpoint_id),
                {"mode": resolved},
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        if not result.get("ok"):
            return {"ok": False, "error": result.get("error") or "set mode failed"}
        label = {"heat_cool": "auto (heat/cool)", "eco": "eco"}.get(resolved, resolved)
        self._last["mode"] = resolved
        return {
            "ok": True,
            "mode": resolved,
            "message": f"{self.config.name} is now {label}.",
        }

    def commission(self, pairing_code: str) -> dict[str, Any]:
        try:
            code = validate_pairing_code(pairing_code)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        if not self.config.enabled:
            self.config.enabled = True
        try:
            result = self.backend.commission(code, node_id=self.config.node_id)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": friendly_matter_error(exc)}
        if not result.get("ok"):
            return {
                "ok": False,
                "error": friendly_matter_error(
                    result.get("error")
                    or "Matter pairing did not finish. Get a fresh 11-digit code from Google Home and try again."
                ),
            }
        node_id = result.get("node_id")
        if node_id is None:
            node_id = parse_commission_node_id(result.get("result"))
        if node_id is not None:
            try:
                self.config.node_id = int(node_id)
            except (TypeError, ValueError):
                node_id = None
        if self.config.node_id is None:
            return {
                "ok": False,
                "error": friendly_matter_error(
                    "Matter pairing finished but the bridge did not return a node id. "
                    "Get a fresh 11-digit code from Google Home and try again."
                ),
            }
        self.config.enabled = True
        self._persist()
        return {
            "ok": True,
            "paired": True,
            "node_id": self.config.node_id,
            "endpoint_id": self.config.endpoint_id,
            "message": (
                f"Paired {self.config.name} over Matter (node {self.config.node_id}). "
                "No Google SDM developer fee is used — this stays on your LAN."
            ),
        }

    def control(
        self,
        action: str,
        *,
        temperature: Any = None,
        mode: str | None = None,
        unit: str | None = None,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower().replace("-", "_")
        if act in {"status", "state", "get"}:
            return self.get_status()
        if act in {"set_temp", "set_temperature", "temperature", "temp"}:
            return self.set_temperature(temperature, unit=unit)
        if act in {"set_mode", "mode", "hvac"}:
            return self.set_mode(str(mode or ""))
        if act in {"pair", "commission"}:
            return {"ok": False, "error": "use the pair endpoint with a Matter pairing code"}
        return {"ok": False, "error": f"unknown thermostat action '{action}'"}

    def _require_ready(self, *, need_node: bool) -> dict[str, Any] | None:
        if not self.config.enabled and self.config.node_id is None:
            return {
                "ok": False,
                "error": READY_TO_PAIR_MSG,
                "status_message": self.plain_status_message(),
                "ready_to_pair": True,
                **self.config.public_dict(),
            }
        if not self.config.enabled:
            return {
                "ok": False,
                "error": "Thermostat control is paused. Turn it on in the phone UI.",
                "status_message": "Thermostat control is paused. Turn it on in the phone UI.",
                **self.config.public_dict(),
            }
        backend_name = str(self.config.backend or "matter_server").lower()
        if backend_name not in {"chip_tool", "chiptool", "chip-tool"}:
            url = self.config.matter_server_url or DEFAULT_MATTER_URL
            if not _is_loopback_ws(url) and not is_lan_url(url):
                return {"ok": False, "error": "matter_server_url must be a local LAN WebSocket URL"}
        if need_node and self.config.node_id is None:
            return {
                "ok": False,
                "error": READY_TO_PAIR_MSG,
                "status_message": self.plain_status_message(),
                "ready_to_pair": True,
                **self.config.public_dict(),
            }
        return None

    def _persist(self) -> None:
        if self.config_path is None:
            return
        try:
            persist_thermostat(self.config_path, self.config)
        except Exception:
            logger.warning("could not persist thermostat config to %s", self.config_path, exc_info=True)


def clamp_temp_f(temp_f: float, min_f: float, max_f: float) -> tuple[float, bool]:
    lo, hi = (min_f, max_f) if min_f <= max_f else (max_f, min_f)
    clamped = max(lo, min(hi, float(temp_f)))
    return clamped, clamped != float(temp_f)


def _present(temp_c: float | None, unit: str) -> float | None:
    if temp_c is None:
        return None
    if unit == "C":
        return round(float(temp_c), 1)
    return round(c_to_f(float(temp_c)), 1)


def _status_message(
    name: str,
    current: float | None,
    target: float | None,
    mode: str | None,
    unit: str,
    humidity: float | None,
) -> str:
    bits = [name]
    if current is not None:
        bits.append(f"is {current:g}°{unit}")
    if target is not None:
        bits.append(f"set to {target:g}°{unit}")
    if mode:
        bits.append(f"({mode})")
    if humidity is not None:
        bits.append(f"{humidity:g}% humidity")
    return " ".join(bits) + "."


def _is_loopback_ws(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme in {"ws", "wss"} and host in {"127.0.0.1", "localhost", "::1"}


def _flatten_node_attributes(node: Any) -> dict[str, Any]:
    """Walk python-matter-server node JSON into ``endpoint/cluster/attr`` keys."""
    flat: dict[str, Any] = {}
    if not isinstance(node, dict):
        return flat
    # Already-flat map.
    attributes = node.get("attributes")
    if isinstance(attributes, dict):
        for key, value in attributes.items():
            if isinstance(value, dict) and "value" in value:
                flat[str(key)] = value.get("value")
            else:
                flat[str(key)] = value
        if flat:
            return flat
    endpoints = node.get("endpoints") or node.get("attributes") or {}
    if isinstance(endpoints, dict):
        for ep_id, clusters in endpoints.items():
            if not isinstance(clusters, dict):
                continue
            cluster_map = clusters.get("clusters") if isinstance(clusters.get("clusters"), dict) else clusters
            for cluster_id, attrs in cluster_map.items():
                if not isinstance(attrs, dict):
                    continue
                attr_map = attrs.get("attributes") if isinstance(attrs.get("attributes"), dict) else attrs
                for attr_id, value in attr_map.items():
                    try:
                        path = attribute_path(int(ep_id), int(cluster_id), int(attr_id))
                    except (TypeError, ValueError):
                        continue
                    if isinstance(value, dict) and "value" in value:
                        flat[path] = value.get("value")
                    else:
                        flat[path] = value
    return flat


def _extract_int(text: Any) -> int | None:
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return int(text)
    match = re.search(r"(-?\d+)", str(text))
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def commission_with_code_args(pairing_code: str) -> dict[str, Any]:
    """Args for python-matter-server 8.x ``commission_with_code``.

    Echo Spot runs the bridge with ``bluetooth_enabled: false``, so Wi-Fi
    commissioning must pass ``network_only: true``. ``node_id`` is not a
    supported argument and must not be sent.
    """
    return {"code": pairing_code, "network_only": True}


def parse_commission_node_id(result: Any) -> int | None:
    """Pull a Matter node id out of python-matter-server's commission result."""
    if result is None:
        return None
    if isinstance(result, bool):
        return None
    if isinstance(result, int):
        return int(result)
    if isinstance(result, str) and result.strip().isdigit():
        return int(result.strip())
    if not isinstance(result, dict):
        return None
    for key in ("node_id", "nodeId"):
        value = result.get(key)
        if value in (None, "", False):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    node = result.get("node") or result.get("matter_node") or result.get("data")
    if node is not None and node is not result:
        found = parse_commission_node_id(node)
        if found is not None:
            return found
    return None


def classify_matter_ws_message(message_id: str, msg: dict[str, Any] | None) -> str:
    """Classify one python-matter-server WebSocket frame.

    Returns ``skip`` for greetings/events (empty or missing ``message_id``,
    ``event`` / ``server_info`` frames), ``error`` for a matching error
    reply, and ``result`` for the matching RPC response. Never treat a
    greeting as the reply to ``commission_with_code``.
    """
    if not isinstance(msg, dict):
        return "skip"
    got = msg.get("message_id")
    if got in (None, ""):
        return "skip"
    if str(got) != str(message_id):
        return "skip"
    event = msg.get("event")
    if event and "result" not in msg and msg.get("error_code") in (None, 0) and "error" not in msg:
        return "skip"
    if msg.get("error_code") not in (None, 0):
        return "error"
    if "error" in msg and msg.get("result") is None and msg.get("error_code"):
        return "error"
    return "result"


def matter_rpc_error_text(msg: dict[str, Any]) -> str:
    return str(msg.get("details") or msg.get("error") or msg.get("error_code") or "matter-server error")


def _ws_rpc(url: str, command: str, args: dict[str, Any]) -> dict[str, Any]:
    """Blocking helper around python-matter-server's JSON WebSocket protocol."""
    timeout = COMMISSION_TIMEOUT if "commission" in command else RPC_TIMEOUT
    try:
        import asyncio
        import uuid

        import websockets
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}

    async def session() -> dict[str, Any]:
        message_id = uuid.uuid4().hex[:12]
        payload = {"message_id": message_id, "command": command, "args": args or {}}
        async with websockets.connect(url, open_timeout=CONNECT_TIMEOUT, close_timeout=1.0) as ws:
            await ws.send(json.dumps(payload))
            deadline = asyncio.get_event_loop().time() + timeout
            while True:
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    return {"ok": False, "error": "matter-server timed out"}
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                try:
                    msg = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else {}
                except json.JSONDecodeError:
                    continue
                kind = classify_matter_ws_message(message_id, msg if isinstance(msg, dict) else None)
                if kind == "skip":
                    continue
                if kind == "error":
                    return {"ok": False, "error": matter_rpc_error_text(msg)}
                return {"ok": True, "result": msg.get("result", msg)}

    try:
        return asyncio.run(asyncio.wait_for(session(), timeout=timeout + CONNECT_TIMEOUT + 0.5))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": friendly_matter_error(exc)}
