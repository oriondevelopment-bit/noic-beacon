"""Local SmartLife lights + Matter thermostat: engine, voice tools, REST, Spot UI."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.request import Request, urlopen

import pytest
import yaml

from grok_spot.bundle import export_bundle
from grok_spot.companion import CompanionHub, CompanionServer
from grok_spot.config import DEFAULTS, load_config
from grok_spot.settings_ui import draw_settings_page
from grok_spot.smart_home import LocalSmartHome, local_smart_home_from_mapping
from grok_spot.smart_lights import (
    COLOR_NAMES,
    LightConfig,
    MissingTinytuya,
    SmartLights,
    clamp_brightness,
    light_from_mapping,
    parse_color,
    parse_color_temp,
    persist_lights,
    redact_secrets,
    rgb_to_hsv_hex,
)
from grok_spot.spot_settings import (
    HOME_HITS,
    MORE_HITS,
    SettingsState,
    apply_action,
    hit_test,
    persist_settings,
)
from grok_spot.thermostat import (
    BRIDGE_MISSING_MSG,
    CLUSTER_THERMOSTAT,
    MatterServerBackend,
    MatterThermostat,
    READY_TO_PAIR_MSG,
    ThermostatConfig,
    c_to_f,
    clamp_temp_f,
    classify_matter_ws_message,
    commission_with_code_args,
    f_to_c,
    friendly_matter_error,
    matter_hundredths_c,
    normalize_mode,
    parse_commission_node_id,
    parse_temperature,
    persist_thermostat,
    start_matter_bridge,
    thermostat_from_mapping,
    validate_pairing_code,
)
from grok_spot.tools import ToolRegistry
from grok_spot.webui import WebUIContext, handle_api, static_bytes
from grok_spot.watcher import delete_json, get_json, post_json


class FakeTuya:
    def __init__(self) -> None:
        self.dps: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.scan_rows: list[dict] = [
            {"ip": "192.168.1.50", "device_id": "dev-living", "name": "Living Room Light", "version": "3.3"}
        ]

    def set_dps(self, light, dps):
        self.calls.append(("set", light.id, dict(dps)))
        bucket = self.dps.setdefault(light.id, {})
        bucket.update(dps)
        bucket.update({str(k): v for k, v in dps.items()})
        return {"ok": True, "dps": dps}

    def get_dps(self, light):
        return {"ok": True, "dps": self.dps.get(light.id, {1: False, 20: False})}

    def scan(self, timeout=8.0):
        return list(self.scan_rows)


class FakeMatter:
    def __init__(self) -> None:
        self.current_c = 21.5
        self.heat_c = 22.0
        self.cool_c = 24.0
        self.mode = "heat"
        self.humidity = 42.0
        self.commissioned_with = None
        self.writes: list[dict] = []

    def read_thermostat(self, node_id, endpoint_id):
        return {
            "ok": True,
            "current_c": self.current_c,
            "heat_c": self.heat_c,
            "cool_c": self.cool_c,
            "mode": self.mode,
            "humidity": self.humidity,
            "node_id": node_id,
        }

    def write_thermostat(self, node_id, endpoint_id, fields):
        self.writes.append(dict(fields))
        if fields.get("heat_c") is not None:
            self.heat_c = float(fields["heat_c"])
        if fields.get("cool_c") is not None:
            self.cool_c = float(fields["cool_c"])
        if fields.get("mode") is not None:
            self.mode = str(fields["mode"])
        return {"ok": True}

    def commission(self, pairing_code, node_id=None):
        self.commissioned_with = pairing_code
        return {"ok": True, "node_id": int(node_id or 1)}


class FakeCloud:
    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    def getdevices(self, verbose=False):
        return [
            {
                "id": "dev-den",
                "name": "Den Light",
                "key": "cloud-fetched-local-key",
                "ip": "192.168.1.80",
                "version": "3.3",
            }
        ]


def _sample_light(**kwargs) -> LightConfig:
    data = dict(
        id="living-room",
        name="Living Room Light",
        room="Living Room",
        ip="192.168.1.50",
        device_id="dev-living",
        local_key="placeholder-local-key",
        version="3.3",
    )
    data.update(kwargs)
    return LightConfig(**data)


def _lights(transport=None, **kwargs) -> SmartLights:
    return SmartLights([_sample_light(**kwargs)], transport=transport or FakeTuya())


def _thermo(backend=None, **kwargs) -> MatterThermostat:
    cfg = ThermostatConfig(
        enabled=True,
        name="Thermostat",
        node_id=1,
        endpoint_id=1,
        unit="F",
        min_temp_f=50,
        max_temp_f=85,
    )
    for key, value in kwargs.items():
        setattr(cfg, key, value)
    return MatterThermostat(cfg, backend=backend or FakeMatter())


def test_light_helpers_and_public_dict_hides_key() -> None:
    assert clamp_brightness(1) == 1
    assert clamp_brightness(100) == 100
    assert clamp_brightness("40%") == 40
    with pytest.raises(ValueError):
        clamp_brightness(0)
    assert parse_color("red") == (255, 0, 0)
    assert parse_color("warm white") == COLOR_NAMES["warm white"]
    assert parse_color("#00ff00") == (0, 255, 0)
    assert parse_color("rgb(0, 0, 255)") == (0, 0, 255)
    assert parse_color("nope") is None
    kelvin, tuya = parse_color_temp("warm")
    assert kelvin == 2700
    assert 0 <= tuya <= 1000
    cool_k, _ = parse_color_temp("cool")
    assert cool_k == 6500
    k2, _ = parse_color_temp("4000K")
    assert k2 == 4000
    k3, scaled = parse_color_temp("50%")
    assert 2000 <= k3 <= 6500
    assert scaled == 500
    blob = rgb_to_hsv_hex((255, 0, 0))
    assert len(blob) == 12
    pub = _sample_light().public_dict()
    assert "local_key" not in pub
    assert pub["local_key_present"] is True
    assert pub["ip"] == "192.168.1.50"


def test_lights_on_off_room_all_and_status() -> None:
    transport = FakeTuya()
    kitchen = _sample_light(id="kitchen", name="Kitchen Light", room="Kitchen", ip="192.168.1.51", device_id="dev-kitchen")
    ctrl = SmartLights([_sample_light(), kitchen], transport=transport)
    on = ctrl.turn_on("living room")
    assert on["ok"] is True
    assert "Living Room Light" in on["message"]
    off = ctrl.turn_off("Kitchen")
    assert off["ok"] is True
    all_on = ctrl.turn_on("all")
    assert all_on["count"] == 2
    bright = ctrl.set_brightness("living-room", 40)
    assert bright["ok"] is True
    assert bright["lights"][0]["brightness"] == 40
    color = ctrl.set_color("living-room", "blue")
    assert color["ok"] is True
    temp = ctrl.set_color_temp("living-room", "neutral")
    assert temp["ok"] is True
    status = ctrl.get_status("Living Room")
    assert status["ok"] is True
    missing = ctrl.turn_on("attic")
    assert missing["ok"] is False


def test_lights_scan_and_missing_tinytuya() -> None:
    transport = FakeTuya()
    ctrl = SmartLights([], transport=transport)
    scanned = ctrl.scan_lights()
    assert scanned["ok"] is True
    assert scanned["lights"][0]["ip"] == "192.168.1.50"
    assert "local_key" not in json.dumps(scanned)
    empty = SmartLights([], transport=MissingTinytuya())
    idle = empty.turn_on("all")
    assert idle["ok"] is False
    assert "configured" in idle["error"].lower()
    scan = empty.scan_lights()
    assert scan["ok"] is True
    assert scan["hint"]


def test_lights_reject_public_ip_and_add_remove(tmp_path: Path) -> None:
    ctrl = SmartLights([], transport=FakeTuya(), config_path=tmp_path / "config.yaml")
    blocked = ctrl.add_light({"name": "X", "ip": "8.8.8.8", "device_id": "d"})
    assert blocked["ok"] is False
    added = ctrl.add_light(
        {
            "name": "Living Room Light",
            "room": "Living Room",
            "ip": "192.168.1.50",
            "device_id": "dev-living",
            "local_key": "placeholder-local-key",
        }
    )
    assert added["ok"] is True
    assert "placeholder-local-key" not in json.dumps(added)
    removed = ctrl.remove_light("living-room-light")
    assert removed["ok"] is True
    assert ctrl.lights == []


def test_thermostat_conversion_and_safety_bounds() -> None:
    assert round(f_to_c(32), 5) == 0.0
    assert round(c_to_f(0), 5) == 32.0
    assert round(c_to_f(f_to_c(72)), 5) == 72.0
    assert matter_hundredths_c(21.5) == 2150
    clamped, flag = clamp_temp_f(90, 50, 85)
    assert clamped == 85
    assert flag is True
    lo, flag2 = clamp_temp_f(40, 50, 85)
    assert lo == 50
    assert flag2 is True
    with pytest.raises(ValueError):
        parse_temperature("hot")
    assert parse_temperature("72") == 72
    assert normalize_mode("auto") == "heat_cool"
    assert normalize_mode("cooling") == "cool"
    assert validate_pairing_code("34970112332") == "34970112332"
    assert validate_pairing_code("3497-011-2332") == "34970112332"
    assert validate_pairing_code("MT:ABCDEF123").startswith("MT:")
    with pytest.raises(ValueError):
        validate_pairing_code("12345")
    assert CLUSTER_THERMOSTAT == 0x0201


def test_thermostat_set_temp_mode_and_status() -> None:
    backend = FakeMatter()
    thermo = _thermo(backend)
    status = thermo.get_status()
    assert status["ok"] is True
    assert status["humidity"] == 42.0
    assert status["mode"] == "heat"
    assert "local_key" not in json.dumps(status)
    set_ok = thermo.set_temperature(72, unit="F")
    assert set_ok["ok"] is True
    assert set_ok["clamped"] is False
    assert backend.writes
    too_hot = thermo.set_temperature(99, unit="F")
    assert too_hot["ok"] is True
    assert too_hot["clamped"] is True
    assert too_hot["target_f"] == 85
    too_cold = thermo.set_temperature(10, unit="F")
    assert too_cold["clamped"] is True
    assert too_cold["target_f"] == 50
    celsius = thermo.set_temperature(22, unit="C")
    assert celsius["ok"] is True
    bad = thermo.set_temperature("nope")
    assert bad["ok"] is False
    heat = thermo.set_mode("heat")
    assert heat["mode"] == "heat"
    auto = thermo.set_mode("auto")
    assert auto["mode"] == "heat_cool"
    eco = thermo.set_mode("eco")
    assert eco["mode"] == "eco"
    unknown = thermo.set_mode("party")
    assert unknown["ok"] is False


def test_thermostat_not_configured_and_commission() -> None:
    thermo = MatterThermostat(ThermostatConfig(enabled=False), backend=FakeMatter())
    status = thermo.get_status()
    assert status["ok"] is False
    assert "not configured" in status["error"].lower() or "pair" in status["error"].lower()
    backend = FakeMatter()
    ready = MatterThermostat(ThermostatConfig(enabled=True), backend=backend)
    paired = ready.commission("34970112332")
    assert paired["ok"] is True
    assert paired["node_id"] == 1
    assert backend.commissioned_with == "34970112332"
    assert "34970112332" in json.dumps(paired) or paired["ok"]
    bad = ready.commission("12")
    assert bad["ok"] is False


def test_matter_server_backend_rpc_and_chip_tool(monkeypatch) -> None:
    calls: list[tuple] = []

    def rpc(command, args):
        calls.append((command, args))
        if command == "get_node":
            return {
                "ok": True,
                "result": {
                    "attributes": {
                        "1/513/0": 2150,
                        "1/513/18": 2200,
                        "1/513/17": 2400,
                        "1/513/28": 4,
                        "1/1029/0": 4000,
                    }
                },
            }
        return {"ok": True, "result": {"node_id": 1}}

    backend = MatterServerBackend("ws://127.0.0.1:5580/ws", rpc=rpc)
    status = backend.read_thermostat(1, 1)
    assert status["ok"] is True
    assert status["current_c"] == 21.5
    assert status["mode"] == "heat"
    assert status["humidity"] == 40.0
    wrote = backend.write_thermostat(1, 1, {"heat_c": 22.0, "mode": "cool"})
    assert wrote["ok"] is True
    paired = backend.commission("34970112332", node_id=1)
    assert paired["ok"] is True
    from grok_spot.thermostat import ChipToolBackend

    def run(argv, timeout=None):
        return {"ok": True, "stdout": "Data: 2100"}

    chip = ChipToolBackend("chip-tool", run=run)
    read = chip.read_thermostat(1, 1)
    assert read["ok"] is True


def test_voice_tools_registered(memory, tasks) -> None:
    home = LocalSmartHome(_lights(), _thermo())
    registry = ToolRegistry(memory, tasks, smart_home=home)
    assert "control_lights" in registry.names
    assert "control_thermostat" in registry.names
    on = registry.execute("control_lights", {"action": "on", "target": "Living Room"})
    assert on["ok"] is True
    dim = registry.execute("control_lights", {"action": "brightness", "target": "all", "value": "30"})
    assert dim["ok"] is True
    color = registry.execute("control_lights", {"action": "color", "target": "all", "value": "red"})
    assert color["ok"] is True
    status = registry.execute("control_thermostat", {"action": "status"})
    assert status["ok"] is True
    set_temp = registry.execute("control_thermostat", {"action": "set_temp", "temperature": 70})
    assert set_temp["ok"] is True
    mode = registry.execute("control_thermostat", {"action": "set_mode", "mode": "cool"})
    assert mode["mode"] == "cool"
    empty = LocalSmartHome(SmartLights([], transport=FakeTuya()), MatterThermostat(ThermostatConfig(), backend=FakeMatter()))
    registry2 = ToolRegistry(memory, tasks, smart_home=empty)
    idle = registry2.execute("control_lights", {"action": "on", "target": "all"})
    assert idle["ok"] is False
    assert "configured" in idle["error"].lower()


def test_phone_ui_html_and_api_smarthome_endpoints(tmp_path: Path) -> None:
    index = static_bytes("index.html")[0].decode("utf-8")
    js = static_bytes("ui/app.js")[0].decode("utf-8")
    assert "id=\"smarthome-card\"" in index
    assert "Add SmartLife Light" in index
    assert "Scan Wi-Fi" in index
    assert "no IP addresses needed" in index
    assert "Advanced: manual light entry" in index
    assert "<details" in index
    assert "Pair Thermostat" in index
    assert "Linked Matter apps" in index
    assert "Matter pairing code" in index
    assert "/api/smarthome/lights" in js
    assert "/api/smarthome/lights/import-json" in js
    assert "/api/smarthome/lights/cloud-import" in js
    assert "/api/smarthome/thermostat/pair" in js
    assert "/api/smarthome/thermostat/start-bridge" in js
    assert "placeholder-local-key" not in index
    assert "tinytuya wizard" not in index

    transport = FakeTuya()
    backend = FakeMatter()
    home = LocalSmartHome(
        SmartLights(
            [_sample_light()],
            config_path=tmp_path / "config.yaml",
            transport=transport,
            cloud_factory=lambda **k: FakeCloud(**k),
        ),
        MatterThermostat(
            ThermostatConfig(enabled=True, name="Thermostat", node_id=1, unit="F"),
            config_path=tmp_path / "config.yaml",
            backend=backend,
        ),
    )
    hub = CompanionHub()
    ctx = WebUIContext(
        extra=lambda: {"smart_home": home.summary(), "firewall": {"badge": "LOCAL ONLY", "local_only": True}},
        handle_smarthome=home.handle_api,
    )
    server = CompanionServer(hub, host="127.0.0.1", port=0, mdns=False, extra=ctx.extra, webui=ctx)
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}"
        page = urlopen(Request(url + "/", headers={"Accept": "text/html"}), timeout=5).read().decode("utf-8")
        assert "Smart Home" in page
        assert "placeholder-local-key" not in page
        status = get_json(f"{url}/api/smarthome/status")
        assert status["light_count"] == 1
        assert "placeholder-local-key" not in json.dumps(status)
        lights = get_json(f"{url}/api/smarthome/lights")
        assert lights["lights"][0]["name"] == "Living Room Light"
        assert "local_key" not in lights["lights"][0]
        assert lights["lights"][0]["local_key_present"] is True
        scanned = post_json(f"{url}/api/smarthome/lights/scan", {})
        assert scanned["lights"][0]["ip"] == "192.168.1.50"
        scanned_get = get_json(f"{url}/api/smarthome/lights/scan")
        assert scanned_get["ok"] is True
        assert scanned_get["lights"][0]["device_id"] == "dev-living"
        on = post_json(f"{url}/api/smarthome/lights/control", {"action": "on", "target": "all"})
        assert on["ok"] is True
        dim = post_json(f"{url}/api/smarthome/lights/control", {"action": "brightness", "target": "all", "value": 55})
        assert dim["ok"] is True
        imported = post_json(
            f"{url}/api/smarthome/lights/import-json",
            {
                "devices": [
                    {
                        "id": "dev-kitchen",
                        "name": "Kitchen Light",
                        "key": "secret-import-key",
                        "ip": "192.168.1.51",
                        "version": "3.3",
                    }
                ]
            },
        )
        assert imported["ok"] is True
        assert imported["imported"] == 1
        imported_blob = json.dumps(imported)
        assert "secret-import-key" not in imported_blob
        assert '"local_key":' not in imported_blob
        cloud = post_json(
            f"{url}/api/smarthome/lights/cloud-import",
            {"api_key": "cloud-access-id", "api_secret": "cloud-access-secret", "api_region": "us"},
        )
        blob = json.dumps(cloud)
        assert cloud["ok"] is True
        assert "cloud-access-secret" not in blob
        assert "cloud-access-id" not in blob
        assert "cloud-fetched-local-key" not in blob
        bridge = post_json(f"{url}/api/smarthome/thermostat/start-bridge", {})
        assert "ConnectionRefused" not in json.dumps(bridge)
        assert "ws://127.0.0.1:5580" not in json.dumps(bridge)
        on = post_json(f"{url}/api/smarthome/lights/control", {"action": "on", "target": "all"})
        assert on["ok"] is True
        dim = post_json(f"{url}/api/smarthome/lights/control", {"action": "brightness", "target": "all", "value": 55})
        assert dim["ok"] is True
        therm = get_json(f"{url}/api/smarthome/thermostat")
        assert therm["ok"] is True
        set_temp = post_json(f"{url}/api/smarthome/thermostat/control", {"action": "set_temp", "temperature": 71})
        assert set_temp["ok"] is True
        mode = post_json(f"{url}/api/smarthome/thermostat/control", {"action": "set_mode", "mode": "heat"})
        assert mode["ok"] is True
        paired = post_json(f"{url}/api/smarthome/thermostat/pair", {"pairing_code": "34970112332"})
        assert paired["ok"] is True
        added = post_json(
            f"{url}/api/smarthome/lights",
            {
                "name": "Kitchen Light",
                "room": "Kitchen",
                "ip": "192.168.1.51",
                "device_id": "dev-kitchen",
                "local_key": "placeholder-local-key",
            },
        )
        assert added["ok"] is True
        deleted = delete_json(f"{url}/api/smarthome/lights/kitchen-light")
        assert deleted["ok"] is True
        snap = get_json(f"{url}/api/status")
        assert "smart_home" in snap
        assert "placeholder-local-key" not in json.dumps(snap)
    finally:
        server.stop()


def test_handle_api_smarthome_without_wiring() -> None:
    ctx = WebUIContext()
    code, payload = handle_api("GET", "/api/smarthome/status", {}, ctx, lambda: {})
    assert code == 200
    code, payload = handle_api("POST", "/api/smarthome/lights/control", {"action": "on"}, ctx, lambda: {})
    assert code == 501


def test_echo_spot_more_home_layout_and_actions() -> None:
    assert hit_test("more", 240, 280) == "display"
    assert MORE_HITS["display"][2] <= 248
    assert hit_test("more", 270, 280) == "tv"
    assert hit_test("more", 330, 280) == "home"
    assert HOME_HITS["lights"] == (68, 118, 412, 172)
    assert HOME_HITS["temp_down"] == (68, 186, 166, 240)
    assert HOME_HITS["temp_up"] == (314, 186, 412, 240)
    assert hit_test("home", 240, 140) == "lights"
    assert hit_test("home", 100, 210) == "temp_down"
    assert hit_test("home", 360, 210) == "temp_up"
    assert hit_test("home", 90, 270) == "heat"
    assert hit_test("home", 190, 270) == "cool"
    assert hit_test("home", 270, 270) == "auto"
    assert hit_test("home", 360, 270) == "off"
    assert hit_test("home", 240, 400) == "back"
    assert hit_test("main", 100, 150) == "vol_down"

    state = SettingsState()
    apply_action(state, "more")
    assert apply_action(state, "home") == "Smart home"
    assert state.page == "home"
    assert apply_action(state, "lights") == "Lights on"
    assert apply_action(state, "temp_up").startswith("Set to")
    assert apply_action(state, "heat") == "Thermostat Heat"
    assert apply_action(state, "auto") == "Thermostat Auto"
    apply_action(state, "back")
    assert state.page == "more"


def test_echo_spot_home_page_draws_pills() -> None:
    import os

    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
    pygame = pytest.importorskip("pygame")
    pygame.init()
    pygame.font.init()
    surf = pygame.Surface((480, 480), pygame.SRCALPHA)
    fonts = (
        pygame.font.SysFont("dejavusans", 25, bold=True),
        pygame.font.SysFont("dejavusans", 19, bold=True),
        pygame.font.SysFont("dejavusans", 14),
    )
    state = SettingsState(page="home", home_label="Living Room  •  72°", home_target_f=72, home_mode="heat", home_lights_on=True)
    draw_settings_page(pygame, surf, fonts, state)
    assert surf.get_at((240, 140))[:3] != (0, 0, 0)


def test_persist_settings_keeps_local_key(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    persist_lights(path, [_sample_light()])
    persist_thermostat(path, ThermostatConfig(enabled=True, name="Thermostat", node_id=1))
    persist_settings(path, voice="Ara", brightness=180)
    assert (path.stat().st_mode & 0o777) == 0o600
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["smart_home"]["lights"][0]["local_key"] == "placeholder-local-key"
    assert data["smart_home"]["lights"][0]["ip"] == "192.168.1.50"
    bundle = export_bundle(data)
    blob = json.dumps(bundle)
    assert "placeholder-local-key" not in blob
    lights = (bundle.get("config", {}).get("smart_home") or {}).get("lights") or []
    assert lights
    assert "local_key" not in lights[0]


def test_config_defaults_and_from_mapping() -> None:
    section = DEFAULTS["smart_home"]
    assert section["lights"] == []
    assert section["thermostat"]["backend"] == "matter_server"
    assert section["thermostat"]["matter_server_url"] == "ws://127.0.0.1:5580/ws"
    cfg = load_config(path=None, load_env=False)
    assert cfg.section("smart_home")["thermostat"]["endpoint_id"] == 1
    light = light_from_mapping({"name": "Living Room Light", "ip": "192.168.1.50"})
    assert light.version == "3.3"
    thermo = thermostat_from_mapping({"enabled": True, "unit": "c"})
    assert thermo.unit_upper == "C"
    home = local_smart_home_from_mapping(
        {"lights": [], "thermostat": {"enabled": False}},
        lights_transport=FakeTuya(),
        thermostat_backend=FakeMatter(),
    )
    assert home.summary()["light_count"] == 0


def test_docs_exist_and_stay_generic() -> None:
    root = Path(__file__).resolve().parents[1]
    doc = (root / "docs" / "SMART_HOME.md").read_text(encoding="utf-8")
    assert "Linked Matter apps" in doc
    assert "SmartLife" in doc
    assert "tinytuya" in doc
    assert "0x0201" in doc
    assert "LOCAL ONLY" in doc
    assert "RFC-1918" in doc or "RFC1918" in doc or "192.168.0.0/16" in doc
    assert "Scan Wi-Fi" in doc
    assert "import-json" in doc
    assert "cloud-import" in doc
    assert "start-bridge" in doc
    assert "chmod 600" in doc
    assert "34970112332" not in doc
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "docs/SMART_HOME.md" in readme
    example = (root / "config.example.yaml").read_text(encoding="utf-8")
    assert "smart_home:" in example
    assert "local_key: \"\"" in example or "local_key:" in example
    assert "placeholder-local-key" not in example


def test_import_devices_json_matches_lan_ip_and_hides_key(tmp_path: Path) -> None:
    transport = FakeTuya()
    transport.scan_rows = [
        {"ip": "192.168.1.60", "device_id": "bf-lan-match", "name": "Hall Light", "version": "3.4"}
    ]
    ctrl = SmartLights([], transport=transport, config_path=tmp_path / "config.yaml")
    result = ctrl.import_devices_json(
        [
            {"id": "bf-lan-match", "name": "Hall Light", "key": "imported-secret-key", "version": "3.4"},
        ]
    )
    assert result["ok"] is True
    assert result["imported"] == 1
    blob = json.dumps(result)
    assert "imported-secret-key" not in blob
    assert '"local_key":' not in blob
    assert ctrl.lights[0].ip == "192.168.1.60"
    assert ctrl.lights[0].local_key == "imported-secret-key"
    saved = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    assert saved["smart_home"]["lights"][0]["local_key"] == "imported-secret-key"
    assert ((tmp_path / "config.yaml").stat().st_mode & 0o777) == 0o600
    wrapped = ctrl.import_devices_json({"devices": {"id": "nope"}})
    assert wrapped["ok"] is False
    single = ctrl.import_devices_json(
        {"id": "dev-office", "name": "Office", "key": "office-key", "ip": "10.0.0.40"}
    )
    assert single["ok"] is True
    blocked = ctrl.import_devices_json(
        {"id": "public", "name": "Nope", "key": "k", "ip": "8.8.8.8"}
    )
    assert blocked["ok"] is False or "Nope" not in json.dumps(ctrl.list_lights())


def test_cloud_import_mocked_never_persists_secret(tmp_path: Path) -> None:
    captured: dict = {}

    def factory(**kwargs):
        captured.update(kwargs)
        return FakeCloud(**kwargs)

    ctrl = SmartLights([], transport=FakeTuya(), config_path=tmp_path / "config.yaml", cloud_factory=factory)
    result = ctrl.cloud_import(
        {"api_key": "once-access-id", "api_secret": "once-access-secret", "api_region": "us"}
    )
    assert result["ok"] is True
    blob = json.dumps(result)
    assert "once-access-secret" not in blob
    assert "cloud-fetched-local-key" not in blob
    yaml_text = (tmp_path / "config.yaml").read_text(encoding="utf-8")
    assert "once-access-secret" not in yaml_text
    assert "once-access-id" not in yaml_text
    assert "cloud-fetched-local-key" in yaml_text
    assert captured["api_key"] == "once-access-id"
    missing = ctrl.cloud_import({"api_key": "", "api_secret": ""})
    assert missing["ok"] is False
    def boom(**kwargs):
        raise RuntimeError("once-access-secret boom")

    failed = SmartLights([], transport=FakeTuya(), cloud_factory=boom)
    err = failed.cloud_import({"api_key": "once-access-id", "api_secret": "once-access-secret"})
    assert err["ok"] is False
    assert "once-access-secret" not in json.dumps(err)
    assert redact_secrets("secret-abc leaked", "secret-abc") == "[redacted] leaked"


def test_thermostat_plain_english_status_and_loopback_bridge() -> None:
    raw = friendly_matter_error(ConnectionRefusedError("ws://127.0.0.1:5580/ws ConnectionRefusedError"))
    assert raw == BRIDGE_MISSING_MSG
    assert "ConnectionRefused" not in raw
    assert "ws://" not in raw
    assert friendly_matter_error("Ready to pair") == "Ready to pair"
    empty = MatterThermostat(ThermostatConfig(enabled=False), backend=FakeMatter())
    status = empty.get_status()
    assert status["ok"] is False
    assert "pair" in status["error"].lower()
    assert "ConnectionRefused" not in json.dumps(status)
    assert "ws://127.0.0.1:5580/ws ConnectionRefusedError" not in json.dumps(status)
    snap = empty.summary()
    assert snap["no_ip_needed"] is True
    assert "pair" in snap["status_message"].lower() or snap["status_message"] == BRIDGE_MISSING_MSG
    started = []

    def popen(argv, **kwargs):
        started.append(argv)
        return type("Proc", (), {"pid": 99})()

    result = start_matter_bridge(
        binary="matter-server",
        popen=popen,
        reachable=lambda: False,
        listen_address="127.0.0.1",
        port=5580,
    )
    assert result["ok"] is True
    assert started[0][0] == "matter-server"
    assert "--listen-address" in started[0]
    assert "127.0.0.1" in started[0]
    assert "0.0.0.0" not in started[0]
    assert "--port" in started[0] and "5580" in started[0]
    banned = start_matter_bridge(listen_address="0.0.0.0", popen=popen, reachable=lambda: False)
    assert banned["ok"] is False
    already = start_matter_bridge(reachable=lambda: True, popen=popen)
    assert already["ok"] is True
    assert already.get("already_running") is True
    thermo = MatterThermostat(ThermostatConfig(enabled=True), backend=FakeMatter())
    bridged = thermo.start_bridge(binary="matter-server", popen=popen, reachable=lambda: False)
    assert bridged["ok"] is True
    bluetooth = friendly_matter_error("Bluetooth commissioning is not available.")
    assert "Wi-Fi" in bluetooth
    assert "Bluetooth commissioning is not available" not in bluetooth


def test_matter_ws_skips_greeting_and_requires_message_id() -> None:
    mid = "abc123"
    assert classify_matter_ws_message(mid, None) == "skip"
    assert classify_matter_ws_message(mid, {"server_info": {"fabric_id": 1}}) == "skip"
    assert classify_matter_ws_message(mid, {"message_id": "", "result": True}) == "skip"
    assert classify_matter_ws_message(mid, {"message_id": None, "event": "node_added"}) == "skip"
    assert classify_matter_ws_message(mid, {"message_id": "other", "result": {"node_id": 1}}) == "skip"
    assert classify_matter_ws_message(mid, {"message_id": mid, "event": "node_added"}) == "skip"
    assert classify_matter_ws_message(mid, {"message_id": mid, "error_code": 1, "details": "nope"}) == "error"
    assert classify_matter_ws_message(mid, {"message_id": mid, "result": {"node_id": 7}}) == "result"


def test_commission_with_code_is_network_only_and_omits_node_id() -> None:
    args = commission_with_code_args("12345678901")
    assert args == {"code": "12345678901", "network_only": True}
    assert "node_id" not in args
    captured: list[tuple] = []

    def rpc(command, payload):
        captured.append((command, dict(payload)))
        return {"ok": True, "result": {"node_id": 42}}

    backend = MatterServerBackend("ws://127.0.0.1:5580/ws", rpc=rpc)
    result = backend.commission("12345678901", node_id=99)
    assert captured[0][0] == "commission_with_code"
    assert captured[0][1] == {"code": "12345678901", "network_only": True}
    assert "node_id" not in captured[0][1]
    assert result["ok"] is True
    assert result["node_id"] == 42
    assert parse_commission_node_id(True) is None
    assert parse_commission_node_id(False) is None
    assert parse_commission_node_id(1) == 1
    assert parse_commission_node_id({"node": {"node_id": "18"}}) == 18
    assert parse_commission_node_id({"result": True}) is None


def test_handle_api_import_and_start_bridge_routes(tmp_path: Path) -> None:
    home = LocalSmartHome(
        SmartLights([], transport=FakeTuya(), config_path=tmp_path / "config.yaml"),
        MatterThermostat(ThermostatConfig(enabled=False), backend=FakeMatter()),
    )
    scanned = home.handle_api("GET", "/api/smarthome/lights/scan", {})
    assert scanned["ok"] is True
    imported = home.handle_api(
        "POST",
        "/api/smarthome/lights/import-json",
        {"id": "dev-a", "name": "A", "key": "hidden-key", "ip": "192.168.1.70"},
    )
    assert imported["ok"] is True
    assert "hidden-key" not in json.dumps(imported)
    cloud = home.handle_api(
        "POST",
        "/api/smarthome/lights/cloud-import",
        {"api_key": "id", "api_secret": "secret-value"},
    )
    assert "secret-value" not in json.dumps(cloud)
    status = home.handle_api("GET", "/api/smarthome/status", {})
    assert "status_message" in status["thermostat"]
    assert "ws://127.0.0.1:5580/ws ConnectionRefusedError" not in json.dumps(status)
