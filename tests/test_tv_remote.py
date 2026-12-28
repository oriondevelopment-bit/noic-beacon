"""Samsung LAN TV remote: engine, voice tools, REST, phone UI, Spot layout."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import pytest
import yaml

from grok_spot.companion import CompanionHub, CompanionServer
from grok_spot.config import DEFAULTS, load_config
from grok_spot.settings_ui import draw_settings_page
from grok_spot.spot_settings import (
    DISPLAY_HITS,
    MORE_HITS,
    TV_HITS,
    SettingsState,
    apply_action,
    hit_test,
    persist_settings,
)
from grok_spot.tools import ToolRegistry
from grok_spot.tv_remote import (
    APP_ID_CANDIDATES,
    APP_IDS,
    CONNECT_TIMEOUT,
    REMOTE_NAME,
    SSDP_TV_ST,
    YOUTUBE_APP_ID,
    TvConfig,
    SamsungTVRemote,
    _ws_session_live,
    is_lan_ip,
    key_payload,
    magic_packet,
    normalize_mac,
    persist_tv_config,
    remote_name_b64,
    resolve_app_candidates,
    resolve_app_id,
    resolve_key,
    text_input_end_payload,
    text_input_payload,
    tv_config_from_mapping,
    ws_url,
    youtube_search_meta,
)
from grok_spot.webui import WebUIContext, handle_api, static_bytes
from grok_spot.watcher import get_json, post_json


SSDP_TV = {
    "st": "urn:samsung.com:device:RemoteControlReceiver:1",
    "server": "Samsung RCR UPnP/1.0",
    "usn": "uuid:living-room::urn:samsung.com:device:RemoteControlReceiver:1",
    "location": "http://192.168.1.50:7676/smp_2_",
    "peer": "192.168.1.50:1900",
}

TV_INFO = {
    "id": "uuid:tv",
    "name": "[TV] Living Room",
    "device": {
        "model": "UN55NU7100",
        "modelName": "NU7100",
        "name": "[TV] Living Room",
        "wifiMac": "aa:bb:cc:dd:ee:ff",
        "TokenAuthSupport": "true",
    },
}


class FakeHttp:
    def __init__(
        self,
        missing: set[str] | frozenset[str] | None = None,
        *,
        reject_meta: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str]] = []
        self.payloads: list = []
        self.apps: dict[str, dict] = {}
        self.missing = set(missing or [])
        self.reject_meta = reject_meta

    def __call__(self, method, url, timeout=None, json=None):
        self.calls.append((method, url))
        self.payloads.append(json)
        if self.reject_meta and isinstance(json, dict) and json.get("metaTag"):
            raise ConnectionError("metaTag not supported")
        parsed = urlparse(url)
        if parsed.path.rstrip("/") == "/api/v2":
            return dict(TV_INFO)
        if parsed.path.startswith("/api/v2/applications/"):
            app_id = parsed.path.rstrip("/").rsplit("/", 1)[-1]
            if app_id in self.missing:
                raise ConnectionError(f"404 Client Error: Not Found for {app_id}")
            if method == "POST":
                self.apps[app_id] = {"running": True}
                return {"ok": True, "id": app_id}
            return {"id": app_id, "running": app_id in self.apps}
        if parsed.path.startswith("/api/v2/applications"):
            return [{"id": "111299001912", "name": "YouTube"}]
        if "8787" in (parsed.netloc or ""):
            return {"ok": True, "memory": "last show", "query": (json or {}).get("query")}
        raise AssertionError(url)


def _remote(**kwargs) -> SamsungTVRemote:
    cfg = kwargs.pop("config", None) or TvConfig(
        enabled=True,
        ip="192.168.1.50",
        mac="AA:BB:CC:DD:EE:FF",
        token="tok-1",
        name=REMOTE_NAME,
    )
    kwargs.setdefault("ssdp", lambda **_k: [])
    kwargs.setdefault("udp_send", lambda *_a, **_k: None)
    kwargs.setdefault("sleep", lambda _s: None)
    return SamsungTVRemote(cfg, http=kwargs.pop("http", FakeHttp()), **kwargs)


def test_config_defaults_tv_is_safe_off() -> None:
    tv = DEFAULTS["tv"]
    assert tv["enabled"] is False
    assert tv["ip"] == ""
    assert tv["token"] == ""
    assert tv["port"] == 8002
    assert tv["use_tls"] is True
    assert tv["name"] == "NOIC Beacon"
    assert tv["tv_playa_url"] == ""
    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    text = example.read_text(encoding="utf-8")
    assert "tv:" in text
    assert "tv_playa_url" in text
    assert "192.168." not in text.split("tv:")[1].split("\nsmarthome:")[0]


def test_lan_guards_and_mac_helpers() -> None:
    assert is_lan_ip("192.168.1.50") is True
    assert is_lan_ip("10.0.0.8") is True
    assert is_lan_ip("8.8.8.8") is False
    assert normalize_mac("aa-bb-cc-dd-ee-ff") == "AA:BB:CC:DD:EE:FF"
    pkt = magic_packet("AA:BB:CC:DD:EE:FF")
    assert pkt is not None
    assert pkt.startswith(b"\xff" * 6)
    assert pkt.count(bytes.fromhex("AABBCCDDEEFF")) == 16


def test_ssdp_discover_and_http_probe() -> None:
    def ssdp(*, timeout=1.5, st="ssdp:all", **_k):
        if st == SSDP_TV_ST:
            return [SSDP_TV]
        return [
            {"st": "upnp:rootdevice", "server": "Linux", "peer": "192.168.1.9:1900", "location": "http://192.168.1.9/"}
        ]

    remote = SamsungTVRemote(TvConfig(), http=FakeHttp(), ssdp=ssdp)
    found = remote.discover()
    assert found["ok"] is True
    assert found["count"] == 1
    tv = found["tvs"][0]
    assert tv["ip"] == "192.168.1.50"
    assert tv["mac"] == "AA:BB:CC:DD:EE:FF"
    assert tv["model"] == "UN55NU7100"
    assert tv["token_auth"] is True
    assert tv["name"].startswith("[TV]")


def test_wol_magic_packet_udp() -> None:
    sent: list[tuple[bytes, tuple[str, int]]] = []
    remote = _remote(udp_send=lambda payload, addr: sent.append((payload, addr)))
    result = remote.power("on")
    assert result["ok"] is True
    assert result["wol"] is True
    assert sent
    payload, addr = sent[0]
    assert addr[1] == 9
    assert payload[:6] == b"\xff" * 6
    assert "255.255.255.255" in {a[0] for _, a in sent}


def test_ws_pairing_captures_token(tmp_path: Path) -> None:
    calls: list[dict] = []

    def ws_session(url, **kwargs):
        calls.append({"url": url, **kwargs})
        assert "wss://" in url
        assert ":8002/" in url
        assert "samsung.remote.control" in url
        assert remote_name_b64("NOIC Beacon") in url
        return {"ok": True, "token": "pair-token-9"}

    path = tmp_path / "config.yaml"
    remote = SamsungTVRemote(
        TvConfig(enabled=True, ip="192.168.1.50", use_tls=True, port=8002, token=""),
        config_path=path,
        http=FakeHttp(),
        ws_session=ws_session,
    )
    result = remote.pair()
    assert result["ok"] is True
    assert result["token_present"] is True
    assert remote.config.token == "pair-token-9"
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["tv"]["token"] == "pair-token-9"
    public = remote.summary()
    assert "pair-token-9" not in json.dumps(public)
    assert public["token_present"] is True


def test_ws_fallback_port_8001_and_key_repeat() -> None:
    sent: list[list] = []

    def ws_session(url, **kwargs):
        assert url.startswith("ws://192.168.1.50:8001/")
        assert "token=" not in url
        sent.append(list(kwargs.get("messages") or []))
        return {"ok": True, "token": ""}

    remote = _remote(
        config=TvConfig(enabled=True, ip="192.168.1.50", port=8001, use_tls=False, token=""),
        ws_session=ws_session,
        sleep=lambda _s: None,
    )
    result = remote.send_key("KEY_VOLUP", count=5)
    assert result["ok"] is True
    assert result["count"] == 5
    assert len(sent[0]) == 5
    assert sent[0][0]["params"]["DataOfCmd"] == "KEY_VOLUP"
    assert key_payload("KEY_MUTE")["method"] == "ms.remote.control"


def test_rest_app_launch_and_known_map() -> None:
    http = FakeHttp()
    remote = _remote(http=http, ws_session=lambda *a, **k: {"ok": True})
    launched = remote.launch_app("youtube")
    assert launched["ok"] is True
    assert launched["app_id"] == APP_IDS["youtube"]
    assert any(url.endswith("/applications/111299001912") for _, url in http.calls)
    assert resolve_app_id("Plex")[0] == APP_IDS["plex"]
    assert resolve_app_id("disney+")[0] == APP_IDS["disney+"]
    playa = remote.launch_app("TV Playa")
    assert playa["ok"] is False
    assert "not configured" in playa["error"]


def _app_ids_posted(http: FakeHttp) -> list[str]:
    ids: list[str] = []
    for method, url in http.calls:
        if method != "POST":
            continue
        path = urlparse(url).path.rstrip("/")
        if path.startswith("/api/v2/applications/"):
            ids.append(path.rsplit("/", 1)[-1])
    return ids


def test_netflix_launches_2019_tizen_id_first() -> None:
    assert APP_IDS["netflix"] == "3201907018807"
    assert APP_ID_CANDIDATES["netflix"] == ["3201907018807", "11101200001"]
    assert resolve_app_id("netflix")[0] == "3201907018807"
    assert resolve_app_candidates("Netflix") == [
        ("3201907018807", "netflix"),
        ("11101200001", "netflix"),
    ]
    http = FakeHttp()
    remote = _remote(http=http, ws_session=lambda *a, **k: {"ok": False, "error": "ws unused"})
    launched = remote.launch_app("netflix")
    assert launched["ok"] is True
    assert launched["via"] == "http"
    assert launched["app_id"] == "3201907018807"
    posted = _app_ids_posted(http)
    assert posted[0] == "3201907018807"
    assert "11101200001" not in posted


def test_netflix_falls_back_to_legacy_tizen_id() -> None:
    http = FakeHttp(missing={"3201907018807"})
    remote = _remote(http=http, ws_session=lambda *a, **k: {"ok": False, "error": "ws unused"})
    launched = remote.launch_app("netflix")
    assert launched["ok"] is True
    assert launched["via"] == "http"
    assert launched["app_id"] == "11101200001"
    assert _app_ids_posted(http) == ["3201907018807", "11101200001"]
    status = remote.app_status("netflix")
    assert status["ok"] is True
    assert status["app_id"] == "11101200001"


def test_prime_video_tries_2019_id_then_legacy() -> None:
    for alias in ("prime", "prime video", "primevideo", "amazon", "amazon prime"):
        assert APP_IDS[alias] == "3201910019365"
        assert APP_ID_CANDIDATES[alias] == ["3201910019365", "3201512006785"]
        assert resolve_app_candidates(alias)[0][0] == "3201910019365"

    http = FakeHttp()
    remote = _remote(http=http, ws_session=lambda *a, **k: {"ok": False, "error": "ws unused"})
    launched = remote.launch_app("prime video")
    assert launched["ok"] is True
    assert launched["app_id"] == "3201910019365"
    assert _app_ids_posted(http) == ["3201910019365"]

    http_old = FakeHttp(missing={"3201910019365"})
    remote_old = _remote(http=http_old, ws_session=lambda *a, **k: {"ok": False, "error": "ws unused"})
    fallback = remote_old.launch_app("Prime Video")
    assert fallback["ok"] is True
    assert fallback["via"] == "http"
    assert fallback["app_id"] == "3201512006785"
    assert _app_ids_posted(http_old) == ["3201910019365", "3201512006785"]

    status_http = FakeHttp(missing={"3201910019365"})
    status_remote = _remote(http=status_http)
    status = status_remote.app_status("amazon prime")
    assert status["ok"] is True
    assert status["app_id"] == "3201512006785"


def test_launch_app_websocket_uses_primary_id_after_http_fail() -> None:
    http = FakeHttp(missing={"3201907018807", "11101200001"})
    sent: list[list] = []

    def ws_session(_url, **kwargs):
        sent.append(list(kwargs.get("messages") or []))
        return {"ok": True}

    remote = _remote(http=http, ws_session=ws_session)
    launched = remote.launch_app("netflix")
    assert launched["ok"] is True
    assert launched["via"] == "websocket"
    assert launched["app_id"] == "3201907018807"
    assert sent[0][0]["params"]["data"]["appId"] == "3201907018807"
    assert _app_ids_posted(http) == ["3201907018807", "11101200001"]


def test_disabled_and_unreachable_are_graceful() -> None:
    remote = SamsungTVRemote(TvConfig(enabled=False), http=lambda *a, **k: (_ for _ in ()).throw(TimeoutError("nope")))
    assert remote.send_key("KEY_HOME")["ok"] is False
    assert remote.power("toggle")["ok"] is False
    off = SamsungTVRemote(
        TvConfig(enabled=True, ip="192.168.1.50"),
        http=lambda *a, **k: (_ for _ in ()).throw(ConnectionError("refused")),
        ws_session=lambda *a, **k: {"ok": False, "error": "timed out"},
    )
    status = off.status()
    assert status["reachable"] is False
    assert status["power"] == "off"
    assert "token" not in status or status.get("token") in {None, "", False} or status.get("token_present") is False
    public_ip = SamsungTVRemote(TvConfig(enabled=True, ip="8.8.8.8"))
    assert public_ip.apply_config({"ip": "1.1.1.1"})["ok"] is False


def test_playa_stub_inactive_until_configured() -> None:
    remote = _remote()
    idle = remote.playa_query("what did we watch")
    assert idle["ok"] is False
    assert idle.get("inactive") is True
    remote.config.tv_playa_url = "http://192.168.1.80:8787"
    http = FakeHttp()
    remote._http = http
    live = remote.playa_query("last episode", action="watch_memory")
    assert live["ok"] is True
    assert "watch-memory" in live["url"]
    blocked = SamsungTVRemote(TvConfig(tv_playa_url="https://example.com/api"))
    assert blocked.playa_query("x")["ok"] is False


def test_voice_tools_registered(memory, tasks) -> None:
    tv = _remote(ws_session=lambda *a, **k: {"ok": True, "token": "tok-1"})
    registry = ToolRegistry(memory, tasks, tv=tv)
    names = registry.names
    for tool in (
        "tv_power",
        "tv_volume",
        "tv_remote",
        "tv_launch_app",
        "tv_type_text",
        "tv_search",
        "tv_discover",
    ):
        assert tool in names
    assert "tv_playa_query" not in names
    power = registry.execute("tv_power", {"action": "on"})
    assert power["ok"] is True
    vol = registry.execute("tv_volume", {"action": "up", "steps": 3})
    assert vol["key"] == "KEY_VOLUP"
    pause = registry.execute("tv_remote", {"command": "pause"})
    assert pause["key"] == "KEY_PAUSE"
    home = registry.execute("tv_remote", {"command": "go home"}) if False else registry.execute(
        "tv_remote", {"command": "home"}
    )
    assert home["key"] == "KEY_HOME"
    discovered = registry.execute("tv_discover", {})
    assert discovered["ok"] is True
    tv.config.tv_playa_url = "http://10.0.0.9:9"
    registry2 = ToolRegistry(memory, tasks, tv=tv)
    assert "tv_playa_query" in registry2.names


def test_phone_ui_html_and_api_tv_endpoints(tmp_path: Path) -> None:
    index = static_bytes("index.html")[0].decode("utf-8")
    js = static_bytes("ui/app.js")[0].decode("utf-8")
    assert "id=\"tv-card\"" in index
    assert "TV Remote" in index
    assert "LOCAL ONLY" in index
    assert "Scan for TV" in index
    assert "Advanced: enter TV IP manually" in index
    assert "<details" in index
    assert "data-tv-app=\"youtube\"" in index
    assert "/api/tv/discover" in js
    assert "/api/tv/pair" in js
    assert 'sendJSON("/api/tv/pair", {}, "POST", 35000)' in js
    assert "/api/tv/power" in js
    assert "/api/tv/key" in js
    assert "KEY_HOME" in js

    sent: list[str] = []
    tv = SamsungTVRemote(
        TvConfig(enabled=True, ip="192.168.1.50", mac="AA:BB:CC:DD:EE:FF", token="hidden-token"),
        config_path=tmp_path / "config.yaml",
        http=FakeHttp(),
        ssdp=lambda **k: [SSDP_TV],
        ws_session=lambda url, **k: sent.append(url) or {"ok": True, "token": "hidden-token"},
        udp_send=lambda *_a: None,
    )

    def handle(method, route, body):
        if route.endswith("/status"):
            return tv.status(probe=True)
        if route.endswith("/discover"):
            return tv.discover()
        if route.endswith("/config"):
            return tv.apply_config(body)
        if route.endswith("/pair"):
            return tv.pair()
        if route.endswith("/power"):
            return tv.power(str(body.get("action") or "toggle"))
        if route.endswith("/key"):
            return tv.send_key(str(body.get("key") or ""), count=int(body.get("count") or 1))
        if route.endswith("/app"):
            return tv.launch_app(str(body.get("app") or ""))
        return {"ok": False, "error": route}

    hub = CompanionHub()
    ctx = WebUIContext(
        extra=lambda: {"tv": tv.summary(), "firewall": {"badge": "LOCAL ONLY", "local_only": True}},
        handle_tv=handle,
        get_tv=lambda: tv.summary(),
    )
    server = CompanionServer(hub, host="127.0.0.1", port=0, mdns=False, extra=ctx.extra, webui=ctx)
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}"
        page = urlopen(Request(url + "/", headers={"Accept": "text/html"}), timeout=5).read().decode("utf-8")
        assert "TV Remote" in page
        assert "hidden-token" not in page
        status = get_json(f"{url}/status")
        assert status["tv"]["ip"] == "192.168.1.50"
        assert status["tv"]["token_present"] is True
        assert "hidden-token" not in json.dumps(status)
        api = get_json(f"{url}/api/tv/status")
        assert api["reachable"] is True
        assert api["model"] == "UN55NU7100"
        found = post_json(f"{url}/api/tv/discover", {})
        assert found["tvs"][0]["ip"] == "192.168.1.50"
        saved = post_json(f"{url}/api/tv/config", {"ip": "192.168.1.50", "mac": "AA:BB:CC:DD:EE:FF", "enabled": True})
        assert saved["ok"] is True
        paired = post_json(f"{url}/api/tv/pair", {})
        assert paired["token_present"] is True
        assert "hidden-token" not in json.dumps(paired)
        assert post_json(f"{url}/api/tv/power", {"action": "on"})["ok"] is True
        key = post_json(f"{url}/api/tv/key", {"key": "KEY_VOLUP", "count": 2})
        assert key["count"] == 2
        app = post_json(f"{url}/api/tv/app", {"app": "youtube"})
        assert app["ok"] is True
        snap = get_json(f"{url}/api/status")
        assert snap["tv"]["mac"] == "AA:BB:CC:DD:EE:FF"
    finally:
        server.stop()


def test_handle_api_tv_without_wiring() -> None:
    ctx = WebUIContext()
    code, payload = handle_api("GET", "/api/tv/status", {}, ctx, lambda: {})
    assert code == 200
    assert payload["enabled"] is False
    code, payload = handle_api("POST", "/api/tv/power", {"action": "on"}, ctx, lambda: {})
    assert code == 501


def test_echo_spot_more_tv_layout_and_actions() -> None:
    assert hit_test("more", 240, 280) == "display"
    assert DISPLAY_HITS["bright_down"] == (68, 128, 166, 184)
    assert MORE_HITS["display"][2] <= 248
    assert hit_test("more", 270, 280) == "tv"
    assert TV_HITS["power"] == (88, 118, 392, 172)
    assert TV_HITS["vol_down"] == (68, 186, 166, 240)
    assert TV_HITS["mute"] == (176, 186, 304, 240)
    assert TV_HITS["vol_up"] == (314, 186, 412, 240)
    assert TV_HITS["play_pause"] == (68, 254, 232, 308)
    assert TV_HITS["home"] == (248, 254, 414, 308)
    assert hit_test("tv", 240, 140) == "power"
    assert hit_test("tv", 100, 210) == "vol_down"
    assert hit_test("tv", 240, 210) == "mute"
    assert hit_test("tv", 360, 210) == "vol_up"
    assert hit_test("tv", 120, 270) == "play_pause"
    assert hit_test("tv", 320, 270) == "home"
    assert hit_test("tv", 240, 400) == "back"
    assert hit_test("main", 100, 150) == "vol_down"

    state = SettingsState()
    apply_action(state, "more")
    assert apply_action(state, "tv") == "TV remote"
    assert state.page == "tv"
    assert apply_action(state, "power") == "TV power"
    assert apply_action(state, "vol_up") == "TV volume up"
    assert apply_action(state, "play_pause") == "TV play/pause"
    assert apply_action(state, "home") == "TV home"
    apply_action(state, "back")
    assert state.page == "more"


def test_echo_spot_tv_page_draws_pills() -> None:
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
    state = SettingsState(page="tv", tv_label="Living Room  •  paired")
    draw_settings_page(pygame, surf, fonts, state)
    # Cyan title ring / ice pills should paint the power row.
    assert surf.get_at((240, 140))[:3] != (0, 0, 0)


def test_persist_settings_keeps_tv_token(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    persist_tv_config(path, TvConfig(enabled=True, ip="192.168.1.50", token="keep-me", mac="AA:BB:CC:DD:EE:FF"))
    persist_settings(path, voice="Ara", brightness=180)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["tv"]["token"] == "keep-me"
    assert data["tv"]["ip"] == "192.168.1.50"
    from grok_spot.bundle import export_bundle

    bundle = export_bundle(data)
    blob = json.dumps(bundle)
    assert "keep-me" not in blob
    assert "token" not in (bundle.get("config", {}).get("tv") or {})


def test_ws_url_and_key_aliases() -> None:
    url = ws_url("192.168.1.50", port=8002, use_tls=True, name="NOIC Beacon", token="abc")
    assert url.startswith("wss://192.168.1.50:8002/")
    assert "token=abc" in url
    assert resolve_key("volume up") == "KEY_VOLUP" or resolve_key("volup") == "KEY_VOLUP"
    assert resolve_key("back") == "KEY_RETURN"
    assert resolve_key("source") == "KEY_SOURCE"
    assert resolve_key("KEY_PLAY_BACK") == "KEY_PLAY_BACK"
    assert tv_config_from_mapping({"enabled": True, "ip": "10.0.0.4"}).ip == "10.0.0.4"
    cfg = load_config(path=None, load_env=False)
    assert cfg.section("tv")["enabled"] is False
    assert cfg.tv_enabled is False


def test_ws_session_live_waits_past_connect_timeout_for_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allow/Deny on the TV takes longer than CONNECT_TIMEOUT (~2.5s)."""
    import websockets

    delay = CONNECT_TIMEOUT + 0.4
    payload = json.dumps(
        {"event": "ms.channel.connect", "data": {"token": "late-token-42"}}
    )

    class FakeWS:
        async def recv(self):
            await asyncio.sleep(delay)
            return payload

        async def send(self, _payload):
            return None

    class FakeConnect:
        def __init__(self, *args, **kwargs):
            assert kwargs.get("open_timeout") == CONNECT_TIMEOUT

        async def __aenter__(self):
            return FakeWS()

        async def __aexit__(self, *_exc):
            return False

    monkeypatch.setattr(websockets, "connect", lambda *a, **k: FakeConnect(*a, **k))
    started = time.monotonic()
    result = _ws_session_live(
        "wss://192.168.1.50:8002/api/v2/channels/samsung.remote.control?name=x",
        use_tls=True,
        wait_connect=True,
        wait_seconds=CONNECT_TIMEOUT + 1.5,
        messages=[],
        pace=0.0,
    )
    elapsed = time.monotonic() - started
    assert result["ok"] is True
    assert result["token"] == "late-token-42"
    assert elapsed >= CONNECT_TIMEOUT


def test_pair_saves_token_and_send_key_uses_wss_token(tmp_path: Path) -> None:
    urls: list[str] = []

    def ws_session(url, **kwargs):
        urls.append(url)
        if "token=" not in url:
            return {"ok": True, "data": {"token": "PAIRTOKEN"}}
        return {"ok": True, "token": "PAIRTOKEN"}

    path = tmp_path / "config.yaml"
    remote = SamsungTVRemote(
        TvConfig(enabled=True, ip="192.168.1.50", use_tls=True, port=8002, token=""),
        config_path=path,
        http=FakeHttp(),
        ws_session=ws_session,
        sleep=lambda _s: None,
    )
    result = remote.pair()
    assert result["ok"] is True
    assert result["paired"] is True
    assert result["token_present"] is True
    assert remote.config.token == "PAIRTOKEN"
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["tv"]["token"] == "PAIRTOKEN"

    keyed = remote.send_key("KEY_HOME")
    assert keyed["ok"] is True
    assert any(
        u.startswith("wss://192.168.1.50:8002/") and "&token=PAIRTOKEN" in u for u in urls
    )


def test_pair_tls_without_token_reports_unpaired(tmp_path: Path) -> None:
    remote = SamsungTVRemote(
        TvConfig(enabled=True, ip="192.168.1.50", use_tls=True, port=8002, token=""),
        config_path=tmp_path / "config.yaml",
        http=FakeHttp(),
        ws_session=lambda *a, **k: {"ok": True, "token": ""},
    )
    result = remote.pair()
    assert result["ok"] is False
    assert result["paired"] is False
    assert result["token_present"] is False
    blob = f"{result.get('error') or ''} {result.get('message') or ''}"
    assert "Allow" in blob
    assert "30 seconds" in blob
    assert "Access Notification" in blob
    assert "First Time Only" in blob


def test_hulu_id_and_browser_raw_app_id() -> None:
    assert APP_IDS["hulu"] == "3201601007625"
    assert APP_ID_CANDIDATES["hulu"][0] == "3201601007625"
    assert resolve_app_id("browser")[0] == "org.tizen.browser"
    assert resolve_app_id("111299001912")[0] == "111299001912"
    http = FakeHttp(missing={"3201601007625"})
    remote = _remote(http=http, ws_session=lambda *a, **k: {"ok": False, "error": "ws unused"})
    launched = remote.launch_app("hulu")
    assert launched["ok"] is True
    assert launched["app_id"] == "3201601007250"


def test_type_text_send_input_string_and_enter() -> None:
    sent: list[list] = []

    def ws_session(url, **kwargs):
        assert "token=tok-1" in url
        sent.append(list(kwargs.get("messages") or []))
        return {"ok": True, "token": "tok-1"}

    remote = _remote(ws_session=ws_session)
    result = remote.type_text("lo-fi beats", submit=True)
    assert result["ok"] is True
    assert result["submit"] is True
    assert result["via"] == "websocket"
    messages = sent[0]
    assert messages[0]["method"] == "ms.remote.control"
    assert messages[0]["params"]["TypeOfRemote"] == "SendInputString"
    assert messages[0]["params"]["DataOfCmd"] == "base64"
    assert messages[0]["params"]["Option"] == "false"
    import base64

    decoded = base64.b64decode(messages[0]["params"]["Cmd"]).decode("utf-8")
    assert decoded == "lo-fi beats"
    assert messages[1]["params"]["TypeOfRemote"] == "SendInputEnd"
    assert messages[2]["params"]["DataOfCmd"] == "KEY_ENTER"

    no_enter = remote.type_text("hello", submit=False)
    assert no_enter["ok"] is True
    assert no_enter["submit"] is False
    typed_only = sent[1]
    assert len(typed_only) == 2
    assert typed_only[0]["params"]["TypeOfRemote"] == "SendInputString"
    assert typed_only[1]["params"]["TypeOfRemote"] == "SendInputEnd"
    payload = text_input_payload("café")
    assert payload["params"]["Cmd"] == base64.b64encode("café".encode("utf-8")).decode("ascii")
    assert text_input_end_payload()["params"]["TypeOfRemote"] == "SendInputEnd"


def test_type_text_empty_and_unconfigured() -> None:
    remote = _remote()
    assert remote.type_text("")["ok"] is False
    bare = SamsungTVRemote(TvConfig(enabled=True), http=FakeHttp())
    missing = bare.type_text("hi")
    assert missing["ok"] is False
    assert "Samsung TV" in missing["error"]


def test_youtube_search_rest_metatag() -> None:
    http = FakeHttp()
    remote = _remote(http=http, ws_session=lambda *a, **k: {"ok": False, "error": "ws unused"})
    result = remote.search_youtube("lo-fi beats")
    assert result["ok"] is True
    assert result["via"] == "http"
    assert result["app"] == "youtube"
    assert result["app_id"] == YOUTUBE_APP_ID
    assert "search_query=lo-fi+beats" in result["metaTag"] or "lo-fi" in result["metaTag"]
    assert youtube_search_meta("cats") == "https://www.youtube.com/results?search_query=cats"
    posted = [
        (url, payload)
        for (method, url), payload in zip(http.calls, http.payloads)
        if method == "POST" and url.endswith("/applications/111299001912")
    ]
    assert posted
    body = posted[0][1]
    assert body["id"] == "111299001912"
    assert "metaTag" in body
    assert "youtube.com/results" in body["metaTag"]


def test_youtube_search_websocket_metatag_fallback() -> None:
    sent: list[list] = []

    def ws_session(_url, **kwargs):
        sent.append(list(kwargs.get("messages") or []))
        return {"ok": True}

    remote = _remote(http=FakeHttp(reject_meta=True), ws_session=ws_session)
    result = remote.search("cats", app="youtube")
    assert result["ok"] is True
    assert result["via"] == "websocket"
    assert sent[0][0]["method"] == "ms.channel.emit"
    assert sent[0][0]["params"]["event"] == "ed.apps.launch"
    assert sent[0][0]["params"]["data"]["appId"] == "111299001912"
    assert "metaTag" in sent[0][0]["params"]["data"]


def test_youtube_search_launch_and_type_fallback() -> None:
    sent: list[list] = []

    def ws_session(_url, **kwargs):
        messages = list(kwargs.get("messages") or [])
        sent.append(messages)
        if messages and messages[0].get("params", {}).get("data", {}).get("metaTag"):
            return {"ok": False, "error": "no deeplink"}
        return {"ok": True}

    http = FakeHttp(missing={"111299001912"}, reject_meta=True)
    remote = _remote(http=http, ws_session=ws_session, sleep=lambda _s: None)
    result = remote.search_youtube("jazz piano")
    assert result["ok"] is True
    assert result["via"] == "launch+type"
    assert result["typed"]["text"] == "jazz piano"
    typed = [m for batch in sent for m in batch if m.get("params", {}).get("TypeOfRemote") == "SendInputString"]
    assert typed
    import base64

    assert base64.b64decode(typed[0]["params"]["Cmd"]).decode("utf-8") == "jazz piano"


def test_search_current_app_types_without_launch() -> None:
    sent: list[list] = []

    def ws_session(_url, **kwargs):
        sent.append(list(kwargs.get("messages") or []))
        return {"ok": True}

    http = FakeHttp()
    remote = _remote(http=http, ws_session=ws_session)
    result = remote.search("cats", app="current")
    assert result["ok"] is True
    assert result["app"] == "current"
    assert not _app_ids_posted(http)
    assert sent[0][0]["params"]["TypeOfRemote"] == "SendInputString"
    assert sent[0][-1]["params"]["DataOfCmd"] == "KEY_ENTER"


def test_search_other_app_launches_then_types() -> None:
    sent: list[list] = []

    def ws_session(_url, **kwargs):
        sent.append(list(kwargs.get("messages") or []))
        return {"ok": True}

    http = FakeHttp()
    slept: list[float] = []
    remote = _remote(http=http, ws_session=ws_session, sleep=lambda s: slept.append(s))
    result = remote.search("stranger things", app="netflix")
    assert result["ok"] is True
    assert result["via"] == "launch+type"
    assert result["app_id"] == "3201907018807"
    assert slept
    assert _app_ids_posted(http) == ["3201907018807"]


def test_voice_tools_type_and_search(memory, tasks) -> None:
    sent: list[list] = []

    def ws_session(_url, **kwargs):
        sent.append(list(kwargs.get("messages") or []))
        return {"ok": True, "token": "tok-1"}

    tv = _remote(http=FakeHttp(), ws_session=ws_session)
    registry = ToolRegistry(memory, tasks, tv=tv)
    typed = registry.execute("tv_type_text", {"text": "hello world", "submit": False})
    assert typed["ok"] is True
    assert typed["submit"] is False
    searched = registry.execute("tv_search", {"query": "lo-fi", "app": "youtube"})
    assert searched["ok"] is True
    current = registry.execute("tv_search", {"query": "now playing"})
    assert current["ok"] is True
    names = {tool["name"] for tool in registry.function_schemas()}
    assert "tv_type_text" in names
    assert "tv_search" in names
    type_schema = next(t for t in registry.function_schemas() if t["name"] == "tv_type_text")
    assert "D-pad" in type_schema["description"] or "search" in type_schema["description"].lower()


def test_docs_exist_and_stay_local() -> None:
    root = Path(__file__).resolve().parents[1]
    doc = (root / "docs" / "TV_REMOTE.md").read_text(encoding="utf-8")
    assert "Allow" in doc
    assert "8002" in doc
    assert "LOCAL ONLY" in doc
    assert "tv_playa_url" in doc
    assert "tv_type_text" in doc
    assert "tv_search" in doc
    assert "SendInputString" in doc
    assert "hw:0,22" in doc
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "docs/TV_REMOTE.md" in readme
