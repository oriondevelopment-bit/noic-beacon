"""Unified local-LAN smart home: SmartLife lights + Matter thermostat.

Home Assistant / MQTT stay in ``smarthome.py``. This module is the no-hub
Starlink Wi-Fi path used by Grok Voice tools, the :8742 phone UI, and the
Echo Spot More → HOME page.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from grok_spot.smart_lights import SmartLights, lights_from_mapping
from grok_spot.thermostat import MatterThermostat, thermostat_from_mapping


class LocalSmartHome:
    def __init__(
        self,
        lights: SmartLights | None = None,
        thermostat: MatterThermostat | None = None,
        *,
        config_path: str | Path | None = None,
    ):
        path = Path(config_path) if config_path else None
        self.lights = lights or SmartLights(config_path=path)
        self.thermostat = thermostat or MatterThermostat(config_path=path)
        self.config_path = path

    def summary(self) -> dict[str, Any]:
        lights = self.lights.summary()
        thermo = self.thermostat.summary()
        return {
            "lights": lights,
            "thermostat": thermo,
            "light_count": lights.get("count") or 0,
            "thermostat_configured": bool(thermo.get("configured")),
        }

    def control_lights(
        self,
        action: str,
        target: str | None = "all",
        value: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self.lights.control(action, target, value, **kwargs)

    def control_thermostat(
        self,
        action: str,
        *,
        temperature: Any = None,
        mode: str | None = None,
        unit: str | None = None,
    ) -> dict[str, Any]:
        return self.thermostat.control(action, temperature=temperature, mode=mode, unit=unit)

    def handle_api(self, method: str, route: str, body: dict[str, Any]) -> dict[str, Any]:
        """Companion REST dispatcher for ``/api/smarthome/*``."""
        path = route.rstrip("/") or "/"
        if path in {"/api/smarthome", "/api/smarthome/status"} and method == "GET":
            return {"ok": True, **self.summary()}
        if path == "/api/smarthome/lights":
            if method == "GET":
                return {"ok": True, "lights": self.lights.list_lights()}
            if method == "POST":
                return self.lights.add_light(body)
        if path.startswith("/api/smarthome/lights/") and method == "DELETE":
            light_id = path.rsplit("/", 1)[-1]
            reserved = {"scan", "control", "import-json", "cloud-import"}
            if light_id and light_id not in reserved:
                return self.lights.remove_light(light_id)
        if path == "/api/smarthome/lights/scan" and method in {"GET", "POST"}:
            timeout = body.get("timeout")
            try:
                seconds = float(timeout) if timeout not in (None, "") else 8.0
            except (TypeError, ValueError):
                seconds = 8.0
            return self.lights.scan_lights(timeout=seconds)
        if path == "/api/smarthome/lights/import-json" and method == "POST":
            payload = body.get("devices") if isinstance(body.get("devices"), (list, dict)) else body
            if isinstance(body.get("json"), (list, dict)):
                payload = body.get("json")
            return self.lights.import_devices_json(payload)
        if path == "/api/smarthome/lights/cloud-import" and method == "POST":
            return self.lights.cloud_import(body)
        if path == "/api/smarthome/lights/control" and method == "POST":
            return self.lights.control(
                str(body.get("action") or ""),
                str(body.get("target") or body.get("id") or body.get("name") or "all"),
                body.get("value", body.get("brightness", body.get("color", body.get("temp")))),
                brightness=body.get("brightness"),
                color=body.get("color"),
                temp=body.get("temp") or body.get("temperature"),
            )
        if path == "/api/smarthome/thermostat" and method == "GET":
            return self.thermostat.get_status()
        if path == "/api/smarthome/thermostat/config" and method == "POST":
            return self.thermostat.apply_config(body)
        if path == "/api/smarthome/thermostat/pair" and method == "POST":
            return self.thermostat.commission(str(body.get("pairing_code") or body.get("code") or ""))
        if path == "/api/smarthome/thermostat/start-bridge" and method == "POST":
            return self.thermostat.start_bridge()
        if path == "/api/smarthome/thermostat/control" and method == "POST":
            return self.thermostat.control(
                str(body.get("action") or "status"),
                temperature=body.get("temperature") if body.get("temperature") is not None else body.get("temp"),
                mode=body.get("mode"),
                unit=body.get("unit"),
            )
        return {"ok": False, "error": f"unknown smart home route {route}"}


def local_smart_home_from_mapping(
    raw: dict[str, Any] | None,
    *,
    config_path: str | Path | None = None,
    lights_transport: Any = None,
    thermostat_backend: Any = None,
) -> LocalSmartHome:
    data = raw if isinstance(raw, dict) else {}
    lights_raw = data.get("lights")
    thermo_raw = data.get("thermostat") if isinstance(data.get("thermostat"), dict) else {}
    lights = SmartLights(
        lights_from_mapping(lights_raw),
        config_path=config_path,
        transport=lights_transport,
    )
    thermo = MatterThermostat(
        thermostat_from_mapping(thermo_raw),
        config_path=config_path,
        backend=thermostat_backend,
    )
    return LocalSmartHome(lights, thermo, config_path=config_path)
