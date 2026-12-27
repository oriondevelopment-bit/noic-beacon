"""NOIC Survival mobile contract: schema, HTTP endpoints, command router."""

from __future__ import annotations

import json
from pathlib import Path

from grok_spot.companion import CompanionHub, CompanionServer
from grok_spot.firewall import FirewallPolicy
from grok_spot.mobile_api import (
    CAMERA_PHASE2_NOTE,
    HARDWARE_ECHO_SPOT,
    HTTP_PORT,
    MODULES,
    RELAY_HOST,
    SCHEMA_VERSION,
    WS_PORT,
    AcceptAllVerifier,
    MobileRuntime,
    ModuleHooks,
    OwnerPairing,
    RejectAllVerifier,
    canonical_command_bytes,
    generate_pair_token,
    is_command_frame,
    load_schema,
    now_ms,
    schema_path,
)
from grok_spot.webui import WebUIContext
from grok_spot.watcher import get_json

REPO = Path(__file__).resolve().parents[1]
REQUIRED_DEFS = {
    "PairingPayload",
    "PairHandshake",
    "PairingRules",
    "E2EEnvelope",
    "CapabilitiesResponse",
    "ModulesObject",
    "PrivacyState",
    "MeshSidecarStatus",
    "CommandRequest",
    "CommandResponse",
    "StateEvent",
    "WebRtcSignal",
    "IceCandidate",
    "IntercomModule",
    "LiveListenModule",
    "CameraModule",
    "MeshModule",
    "PeopleVoicesModule",
    "SamsungTvModule",
    "SmartlifeLightsModule",
    "MatterNestModule",
    "DisplayModule",
    "OtaModule",
    "RemindersModule",
    "FindDeviceModule",
    "CheckinModule",
}

PLACEHOLDER_SIG = (
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=="
)
PLACEHOLDER_PUB = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _paired(**kwargs) -> MobileRuntime:
    pairing = OwnerPairing(beacon_id="beacon-demo-0001", pair_token="AB3DEFGH", lan_host="noic-beacon.local")
    pairing.begin_pair("AB3DEFGH", b"owner-public-key-bytes-32b!!!!"[:32].ljust(32, b"."), "ed25519")
    assert pairing.confirm_on_device()["ok"] is True
    hooks = kwargs.pop("hooks", None) or ModuleHooks(
        echo_spot=True,
        dispatch=lambda module, action, params: {"ok": True, "module": module, "action": action, "params": params},
    )
    verifier = kwargs.pop("verifier", AcceptAllVerifier())
    return MobileRuntime(
        pairing=pairing,
        hooks=hooks,
        verifier=verifier,
        hostname="noic-beacon",
        **kwargs,
    )


def _cmd(module: str, action: str, params: dict | None = None, **extra) -> dict:
    frame = {
        "id": extra.get("id", "cmd-0001"),
        "module": module,
        "action": action,
        "params": params if params is not None else {},
        "ts": extra.get("ts", now_ms()),
        "sig": extra.get("sig", PLACEHOLDER_SIG),
    }
    return frame


def test_schema_parses_and_lists_required_definitions() -> None:
    path = schema_path()
    assert path.is_file()
    assert path.name == "beacon-mobile-v1.json"
    schema = load_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    defs = schema["$defs"]
    missing = REQUIRED_DEFS - set(defs)
    assert not missing, f"schema missing $defs: {sorted(missing)}"
    for name in MODULES:
        assert name in defs["ModulesObject"]["properties"]
        assert name in defs["ModuleName"]["enum"]
    pairing_req = set(defs["PairingPayload"]["required"])
    assert pairing_req == {"beaconId", "pubKey", "keyType", "lanHost", "httpPort", "wsPort", "pairToken"}
    assert defs["KeyType"]["enum"] == ["x25519", "ed25519"]
    assert defs["HttpPort"]["const"] == HTTP_PORT
    assert defs["WsPort"]["const"] == WS_PORT
    assert defs["RelayHost"]["const"] == RELAY_HOST
    assert defs["SchemaVersion"]["const"] == SCHEMA_VERSION
    assert set(defs["PrivacyBanner"]["enum"]) == {None, "REMOTE VIEW", "LIVE LISTEN", "INTERCOM"}
    rules = defs["PairingRules"]["properties"]
    for key in (
        "ownerKeyPinning",
        "physicalConfirmRequired",
        "revokeRequiresPhysicalConfirm",
        "repairRequiresPhysicalConfirm",
        "rejectNonOwnerKeys",
    ):
        assert rules[key]["const"] is True
    cmd_req = set(defs["CommandRequest"]["required"])
    assert cmd_req == {"id", "module", "action", "params", "ts", "sig"}
    resp_req = set(defs["CommandResponse"]["required"])
    assert resp_req == {"id", "ok", "state", "error"}
    event_req = set(defs["StateEvent"]["required"])
    assert event_req == {"type", "topic", "payload", "ts"}
    mesh_req = set(defs["MeshSidecarStatus"]["required"])
    assert mesh_req == {
        "nodeId",
        "peerCount",
        "radio",
        "transports",
        "uptimeSeconds",
        "relayMode",
        "sidecarConnected",
    }
    caps_req = set(defs["CapabilitiesResponse"]["required"])
    assert caps_req == {"schemaVersion", "firmwareVersion", "hardwareModel", "modules", "privacyState"}
    aead = defs["AeadName"]["enum"]
    assert "ChaCha20-Poly1305" in aead and "AES-256-GCM" in aead
    assert defs["KemName"]["enum"] == ["X25519"]
    webrtc_media = defs["WebRtcMedia"]["enum"]
    assert set(webrtc_media) == {"intercom", "live_listen", "camera"}
    text = path.read_text(encoding="utf-8")
    assert "noic-core" in text.lower() or "sidecar" in text.lower()
    # Public MIT repo: no obvious real secrets in the contract file.
    assert "sk-" not in text
    assert "@gmail." not in text


def test_schema_example_pairing_payload_has_required_keys() -> None:
    schema = load_schema()
    example = schema["$defs"]["PairingPayload"]["examples"][0]
    for key in schema["$defs"]["PairingPayload"]["required"]:
        assert key in example
    assert example["httpPort"] == 8742
    assert example["wsPort"] == 8743
    assert len(example["pairToken"]) == 8
    assert example["keyType"] in {"x25519", "ed25519"}


def test_pair_token_alphabet_and_length() -> None:
    token = generate_pair_token()
    assert len(token) == 8
    assert all(ch in "ABCDEFGHJKMNPQRSTUVWXYZ23456789" for ch in token)


def test_pairing_requires_physical_confirm_and_rotates_token() -> None:
    pairing = OwnerPairing(beacon_id="beacon-demo-0001", pair_token="AB3DEFGH")
    payload = pairing.pairing_payload()
    assert payload["httpPort"] == 8742
    assert payload["rules"]["physicalConfirmRequired"] is True
    first = pairing.begin_pair("AB3DEFGH", b"A" * 32)
    assert first["ok"] is True
    assert first["awaitingPhysicalConfirm"] is True
    assert pairing.paired is False
    assert pairing.confirm_on_device()["ownerPaired"] is True
    assert pairing.paired is True
    assert pairing.pair_token != "AB3DEFGH"
    # Re-pair with a different key is refused until physical revoke/repair.
    other = pairing.begin_pair(pairing.pair_token, b"B" * 32)
    assert other["ok"] is False
    assert "physical" in (other["error"] or "").lower()
    revoke = pairing.begin_revoke()
    assert revoke["awaitingPhysicalConfirm"] is True
    assert pairing.paired is True
    pairing.confirm_on_device()
    assert pairing.paired is False


def test_capabilities_echo_spot_techo5_v1() -> None:
    runtime = _paired(
        hooks=ModuleHooks(
            echo_spot=True,
            camera_available=False,
            intercom_enabled=True,
            people_count=2,
            speaker_id=True,
            light_count=1,
            tv_configured=True,
            tv_token_present=True,
            thermostat_configured=True,
            thermostat_enabled=True,
            mesh_enabled=False,
            display_brightness=200,
        )
    )
    caps = runtime.capabilities()
    assert caps["schemaVersion"] == "1.0"
    assert HARDWARE_ECHO_SPOT in caps["hardwareModel"]
    assert "TECHO5" in caps["firmwareVersion"]
    modules = caps["modules"]
    assert set(modules) == set(MODULES)
    assert modules["live_listen"]["enabled"] is True
    assert modules["intercom"]["enabled"] is True
    assert modules["camera"]["enabled"] is False
    assert modules["camera"]["available"] is False
    assert modules["camera"]["phase"] == "phase2_isp"
    assert "Phase 2" in modules["camera"]["notes"]
    assert modules["display"]["width"] == 480
    assert modules["people_voices"]["onDeviceOnly"] is True
    assert modules["samsung_tv"]["lanOnly"] is True
    assert modules["smartlife_lights"]["lightCount"] == 1
    assert modules["matter_nest"]["cluster"] == "0x0201"
    assert modules["ota"]["pullOnly"] is True
    assert modules["ota"]["inboundPorts"] is False
    assert modules["ota"]["signed"] is True
    assert modules["reminders"]["localPersistence"] is True
    assert modules["reminders"]["hardwareRefresh"] is True
    assert modules["find_device"]["noApplePassword"] is True
    assert modules["find_device"]["methods"] == ["webhook", "ntfy", "pushover", "ring_webhook"]
    assert modules["checkin"]["callerVideo"] is True
    assert modules["checkin"]["beaconCameraAvailable"] is False
    assert modules["checkin"]["twoWayAudio"] is True
    privacy = caps["privacyState"]
    assert privacy["banner"] is None
    assert privacy["activeSessions"] == []
    assert privacy["ownerPaired"] is True
    assert caps["relayHost"] == RELAY_HOST


def test_mesh_status_shape_without_sidecar() -> None:
    runtime = _paired()
    status = runtime.mesh_status()
    assert status["nodeId"] == "beacon-demo-0001"
    assert status["peerCount"] == 0
    assert status["radio"] == "wifi"
    assert status["transports"] == ["wifi"]
    assert status["uptimeSeconds"] >= 0
    assert status["relayMode"] in {"lan", "relay", "offline"}
    assert status["sidecarConnected"] is False


def test_http_capabilities_and_mesh_status() -> None:
    runtime = _paired(hooks=ModuleHooks(echo_spot=True, camera_available=False, intercom_enabled=True))
    hub = CompanionHub(hostname="noic-beacon")
    ctx = WebUIContext(mobile=runtime)
    server = CompanionServer(hub, host="127.0.0.1", port=0, mdns=False, webui=ctx)
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}"
        caps = get_json(f"{url}/api/capabilities")
        assert caps["schemaVersion"] == "1.0"
        assert caps["modules"]["live_listen"]["enabled"] is True
        assert caps["modules"]["camera"]["enabled"] is False
        assert caps["privacyState"]["ownerPaired"] is True
        mesh = get_json(f"{url}/api/mesh/status")
        assert mesh["sidecarConnected"] is False
        assert "nodeId" in mesh and "peerCount" in mesh
        pair = get_json(f"{url}/api/pair")
        assert pair["pairToken"]
        assert pair["httpPort"] == 8742
        assert pair["wsPort"] == 8743
    finally:
        server.stop()


def test_router_rejects_unpaired_and_bad_frames() -> None:
    unpaired = MobileRuntime(
        pairing=OwnerPairing(beacon_id="beacon-demo-0001", pair_token="AB3DEFGH"),
        hooks=ModuleHooks(dispatch=lambda *a, **k: {"ok": True}),
        verifier=AcceptAllVerifier(),
        hostname="noic-beacon",
    )
    denied = unpaired.router.dispatch(_cmd("display", "get"))
    assert denied["ok"] is False
    assert "not paired" in (denied["error"] or "")

    runtime = _paired()
    missing = runtime.router.dispatch({"id": "x", "module": "display"})
    assert missing["ok"] is False
    assert "missing fields" in (missing["error"] or "")

    unknown = runtime.router.dispatch(_cmd("not_a_module", "get"))  # type: ignore[arg-type]
    assert unknown["ok"] is False
    assert "unknown module" in (unknown["error"] or "")

    stale = runtime.router.dispatch(_cmd("display", "get", ts=now_ms() - 200_000))
    assert stale["ok"] is False
    assert "expired" in (stale["error"] or "")

    no_sig = _cmd("display", "get")
    no_sig.pop("sig")
    unsigned = runtime.router.dispatch(no_sig)
    assert unsigned["ok"] is False
    assert "signature required" in (unsigned["error"] or "")


def test_router_rejects_non_owner_key() -> None:
    runtime = _paired(verifier=RejectAllVerifier())
    reply = runtime.router.dispatch(_cmd("display", "get"))
    assert reply["ok"] is False
    assert "non-owner" in (reply["error"] or "")


def test_router_dispatches_display_and_passthrough_modules() -> None:
    seen: list[tuple[str, str, dict]] = []

    def dispatch(module, action, params):
        seen.append((module, action, params))
        return {"ok": True, "echo": f"{module}.{action}", "params": params}

    runtime = _paired(hooks=ModuleHooks(echo_spot=True, dispatch=dispatch))
    for module, action, params in (
        ("display", "get", {}),
        ("samsung_tv", "status", {}),
        ("smartlife_lights", "on", {"target": "Living Room Light"}),
        ("matter_nest", "set_temperature", {"temperature": 72, "unit": "F"}),
        ("people_voices", "list", {}),
        ("mesh", "query", {"text": "status"}),
    ):
        reply = runtime.router.dispatch(_cmd(module, action, params, id=f"id-{module}"))
        assert reply["ok"] is True, reply
        assert reply["error"] is None
        assert reply["state"]["echo"] == f"{module}.{action}"
    assert [item[0] for item in seen] == [
        "display",
        "samsung_tv",
        "smartlife_lights",
        "matter_nest",
        "people_voices",
        "mesh",
    ]


def test_mesh_status_command_uses_runtime_snapshot() -> None:
    runtime = _paired()
    reply = runtime.router.dispatch(_cmd("mesh", "status", id="mesh-1"))
    assert reply["ok"] is True
    assert reply["state"]["sidecarConnected"] is False
    assert reply["state"]["nodeId"] == "beacon-demo-0001"


def test_intercom_and_live_listen_set_privacy_banner() -> None:
    runtime = _paired()
    intercom = runtime.router.dispatch(_cmd("intercom", "start", {"sessionId": "sess-1"}, id="ic1"))
    assert intercom["ok"] is True
    assert intercom["state"]["banner"] == "INTERCOM"
    assert runtime.privacy.banner == "INTERCOM"
    assert runtime.capabilities()["privacyState"]["banner"] == "INTERCOM"

    listen = runtime.router.dispatch(_cmd("live_listen", "start", {"sessionId": "listen-1"}, id="ll1"))
    assert listen["ok"] is True
    assert listen["state"]["banner"] == "LIVE LISTEN"
    # REMOTE VIEW > LIVE LISTEN > INTERCOM precedence: live listen wins over intercom.
    assert runtime.privacy.banner == "LIVE LISTEN"

    runtime.router.dispatch(_cmd("live_listen", "stop", {"sessionId": "listen-1"}, id="ll2"))
    runtime.router.dispatch(_cmd("intercom", "hangup", {"sessionId": "sess-1"}, id="ic2"))
    assert runtime.privacy.banner is None


def test_camera_rejected_until_phase2() -> None:
    runtime = _paired(hooks=ModuleHooks(echo_spot=True, camera_available=False, dispatch=lambda *a, **k: {"ok": True}))
    reply = runtime.router.dispatch(_cmd("camera", "start", {"sessionId": "view-1"}, id="cam1"))
    assert reply["ok"] is False
    assert reply["state"]["available"] is False
    assert "Phase 2" in (reply["error"] or "")
    assert CAMERA_PHASE2_NOTE in (reply["error"] or "")
    assert runtime.privacy.banner is None


def test_webrtc_offer_requires_sdp_and_sets_banner() -> None:
    runtime = _paired()
    bad = runtime.router.dispatch(
        _cmd("intercom", "offer", {"sessionId": "s1", "kind": "offer", "sdp": ""}, id="rtc-bad")
    )
    assert bad["ok"] is False
    good = runtime.router.dispatch(
        _cmd(
            "intercom",
            "offer",
            {
                "sessionId": "s1",
                "signal": {
                    "sessionId": "s1",
                    "media": "intercom",
                    "kind": "offer",
                    "sdpType": "offer",
                    "sdp": "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\n",
                },
            },
            id="rtc-ok",
        )
    )
    assert good["ok"] is True
    assert good["state"]["banner"] == "INTERCOM"
    assert good["state"]["signal"]["sdp"].startswith("v=0")


def test_canonical_command_bytes_exclude_signature() -> None:
    frame = _cmd("display", "get", {"x": 1})
    raw = canonical_command_bytes(frame)
    parsed = json.loads(raw.decode("utf-8"))
    assert "sig" not in parsed
    assert list(parsed.keys()) == ["action", "id", "module", "params", "ts"]
    assert is_command_frame(frame) is True
    assert is_command_frame({"type": "pair", "id": "1", "module": "display", "action": "get"}) is False


def test_relay_host_is_on_the_local_only_allowlist() -> None:
    policy = FirewallPolicy.from_config({"enabled": True, "mode": "dry-run"})
    assert policy.classify_host(RELAY_HOST) == "allow"


def test_docs_exist_and_cover_every_module() -> None:
    doc = (REPO / "docs" / "MOBILE_APP_SCHEMA.md").read_text(encoding="utf-8")
    for name in MODULES:
        assert f"`{name}`" in doc or f"### `{name}`" in doc
    assert "VN94DQ" in doc
    assert "TECHO5" in doc
    assert "nooneiscoming.us" in doc
    assert "REMOTE VIEW" in doc
    assert PLACEHOLDER_PUB in doc
    assert "sk-" not in doc
