from __future__ import annotations

import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from grok_spot.installer.engine import SAFE_ACTIONS, WAIVER_LABEL, InstallerEngine
from grok_spot.installer.gui import InstallerApp, build_parser, gui_static_dir
from grok_spot.installer.plan import MODEL


REPO = Path(__file__).resolve().parents[1]


def _json(url: str, payload: dict | None = None, method: str | None = None) -> tuple[int, dict]:
    data = None
    hdrs = {"Accept": "application/json"}
    verb = method
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
        verb = verb or "POST"
    req = Request(url, data=data, headers=hdrs, method=verb)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = {"error": body}
        return exc.code, parsed


def test_gui_static_is_vanilla_beginner_wizard() -> None:
    root = gui_static_dir()
    html = (root / "index.html").read_text(encoding="utf-8")
    css = (root / "styles.css").read_text(encoding="utf-8")
    js = (root / "app.js").read_text(encoding="utf-8")
    assert "webpack" not in html and "webpack" not in js
    assert "npm" not in html
    assert "VN94DQ" in html
    assert "2024 Echo Spot" in html
    assert WAIVER_LABEL.split("(")[0].strip() in html.replace("\n", " ").replace("  ", " ") or "Assumption of Risk" in html
    assert "https://noicsurvival.com/terms" in html
    assert "Mute + Volume Down" in html
    assert "noic-core" in html
    assert "$19.99" in html
    assert "console.log" not in js
    assert "#14dcff" in css


def test_gui_http_waiver_flash_coach_and_pairing(tmp_path: Path) -> None:
    engine = InstallerEngine(dry_run=True, work_dir=tmp_path, repo_root=REPO)
    app = InstallerApp(port=0, dry_run=True, open_browser=False, work_dir=tmp_path, engine=engine)
    app.start()
    try:
        base = app.url().rstrip("/")
        code, health = _json(base + "/api/health")
        assert code == 200 and health["ok"] is True
        assert health["service"] == "noic-beacon-installer"

        with urlopen(base + "/", timeout=5) as resp:
            page = resp.read().decode("utf-8")
        assert "NOIC Beacon" in page
        assert MODEL in page

        code, state = _json(base + "/api/state")
        assert code == 200
        assert state["waiver_accepted"] is False
        assert state["buttons_enabled"]["flash"] is False

        code, denied = _json(base + "/api/flash", {"stage": "backup"})
        assert code == 403
        assert denied["error_code"] == "waiver_required"

        code, after = _json(base + "/api/waiver", {"accepted": True, "text": WAIVER_LABEL})
        assert code == 200
        assert after["waiver_accepted"] is True
        assert after["buttons_enabled"]["flash"] is True

        code, secrets = _json(
            base + "/api/secrets",
            {
                "wifi_ssid": "HomeNet",
                "wifi_psk": "hunter2-wifi-password",
                "api_key": "xai-super-secret-key-value",
            },
        )
        assert code == 200
        blob = json.dumps(secrets)
        assert "hunter2" not in blob
        assert "xai-super-secret" not in blob
        assert secrets["api_key_set"] is True

        code, coach = _json(
            base + "/api/coach",
            {"message": "wifi hunter2-wifi-password key xai-super-secret-key-value"},
        )
        assert code == 200
        coach_blob = json.dumps(coach)
        assert "hunter2" not in coach_blob
        assert "xai-super-secret" not in coach_blob
        if coach.get("action_id"):
            assert coach["action_id"] in SAFE_ACTIONS
        say = (coach.get("say") or "").lower()
        assert "fastboot flash" not in say
        assert "adb shell" not in say
        assert "$(" not in say

        code, sim = _json(base + "/api/simulate", {"kind": "brom"})
        assert code == 200
        assert sim["device_kind"] == "brom"
        assert sim["boot_mode"] is True

        code, pipe = _json(base + "/api/flash", {"pipeline": True})
        assert code == 200
        assert pipe["ok"] is True

        code, pairing = _json(base + "/api/beacon/device-code")
        assert code == 200
        assert len(pairing["code"]) == 6
        assert pairing["stub"] is True
        assert pairing["upgrade"]["price"] == "$19.99/yr"

        code, rescue = _json(base + "/api/rescue", {"check": "cable"})
        assert code == 200
        assert "title" in rescue

        code, action = _json(base + "/api/coach/action", {"action_id": "hold_boot_buttons"})
        assert code == 200
        assert action["ok"] is True

        code, bad = _json(base + "/api/coach/action", {"action_id": "fastboot oem unlock"})
        assert code == 200
        assert bad["ok"] is False
        assert bad["error_code"] == "action_not_whitelisted"
    finally:
        app.stop()


def test_gui_refuses_off_loopback_bind() -> None:
    try:
        InstallerApp(host="0.0.0.0", port=0, open_browser=False)
    except ValueError as exc:
        assert "loopback" in str(exc).lower()
    else:
        raise AssertionError("expected loopback refusal")
    parser = build_parser()
    assert parser.parse_args(["--no-browser"]).no_browser
