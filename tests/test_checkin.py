"""Family Check-In: honest camera probe, privacy, caller video on 480×480."""

from __future__ import annotations

import stat
from pathlib import Path

from grok_spot.checkin import (
    CAMERA_UNAVAILABLE_NOTE,
    CARD_SIZE,
    CheckInHub,
    ApprovedCaller,
    beacon_camera_available,
    checkin_hit_test,
    compose_call_bgra,
    probe_v4l2_cameras,
    tokens_match,
)


def test_v4l2_probe_empty_and_present(tmp_path: Path) -> None:
    empty = tmp_path / "empty-dev"
    empty.mkdir()
    assert probe_v4l2_cameras(dev_dir=empty) == []
    assert beacon_camera_available(dev_dir=empty) is False
    present = tmp_path / "with-cam"
    present.mkdir()
    (present / "video0").write_bytes(b"")
    assert probe_v4l2_cameras(dev_dir=present) == [str(present / "video0")]
    assert beacon_camera_available(dev_dir=present) is True
    assert beacon_camera_available(dev_dir=empty, extra_flag=True) is True


def test_compose_call_bgra_is_480_circle_card() -> None:
    frame = compose_call_bgra(None, caller_name="Family", status="On a family call")
    assert len(frame) == CARD_SIZE * CARD_SIZE * 4
    assert checkin_hit_test(200, 380, ringing=False) == "end"
    assert checkin_hit_test(100, 350, ringing=True) == "answer"
    assert checkin_hit_test(300, 350, ringing=True) == "decline"


def test_echo_spot_reports_camera_unavailable_not_error(tmp_path: Path) -> None:
    hub = CheckInHub(video_dir=tmp_path / "no-cam", camera_flag=False, config_path=tmp_path / "config.yaml")
    (tmp_path / "no-cam").mkdir()
    snap = hub.summary()
    assert snap["beacon_camera_available"] is False
    assert snap["camera_note"] == CAMERA_UNAVAILABLE_NOTE
    assert snap["caller_video"] is True
    assert snap["two_way_audio"] is True
    code, body = hub.handle_api("GET", "/api/checkin/beacon-frame", {})
    assert code == 200
    assert body["available"] is False
    assert body["beacon_camera_available"] is False
    assert "not available" in body["note"].lower()


def test_beacon_camera_when_v4l2_exists(tmp_path: Path) -> None:
    dev = tmp_path / "dev"
    dev.mkdir()
    (dev / "video0").write_bytes(b"")
    jpeg = b"\xff\xd8fakejpeg"
    hub = CheckInHub(video_dir=dev, capture_jpeg=lambda: jpeg)
    assert hub.camera_available() is True
    assert hub.summary()["beacon_camera_available"] is True
    assert hub.pull_beacon_jpeg() == jpeg


def test_dnd_pin_and_auto_answer(tmp_path: Path) -> None:
    chimed: list[str] = []
    hub = CheckInHub(
        pin="1234",
        auto_answer=False,
        require_answer=True,
        dnd=True,
        on_chime=lambda: chimed.append("chime"),
        config_path=tmp_path / "config.yaml",
        video_dir=tmp_path / "dev",
    )
    (tmp_path / "dev").mkdir()
    denied = hub.ring(pin="1234")
    assert denied["ok"] is False
    assert "disturb" in denied["error"].lower()
    hub.dnd = False
    bad_pin = hub.ring(pin="99")
    assert bad_pin["ok"] is False
    ringing = hub.ring(pin="1234", caller_name="Family")
    assert ringing["ok"] is True
    assert ringing["session"]["state"] == "ringing"
    assert chimed == ["chime"]
    answered = hub.answer()
    assert answered["session"]["state"] == "active"
    hub.end()
    hub.apply_config({"auto_answer": True, "require_answer": False})
    clock = {"t": 0.0}

    def now() -> float:
        return clock["t"]

    hub.clock = now
    hub.ring(pin="1234")
    assert hub.session is not None
    assert hub.session.auto_answer_at == 5.0
    clock["t"] = 4.9
    still = hub.tick()
    assert still["session"]["state"] == "ringing"
    clock["t"] = 5.0
    auto = hub.tick()
    assert auto["session"]["state"] == "active"
    assert tokens_match("1234", "1234") is True
    assert tokens_match("12", "1234") is False


def test_token_auth_pcm_and_persist(tmp_path: Path) -> None:
    played: list[bytes] = []
    hub = CheckInHub(
        callers=[ApprovedCaller(id="pat", name="Family", token="tok-family-1")],
        play_pcm=played.append,
        config_path=tmp_path / "config.yaml",
        video_dir=tmp_path / "dev",
        fb_path=tmp_path / "fb0",
    )
    (tmp_path / "dev").mkdir()
    (tmp_path / "fb0").write_bytes(b"\x00" * 16)
    missing = hub.ring()
    assert missing["ok"] is False
    start = hub.ring(token="tok-family-1")
    assert start["ok"] is True
    hub.answer()
    audio = hub.ingest_pcm(b"\x01\x02\x03\x04")
    assert audio["ok"] is True
    assert played == [b"\x01\x02\x03\x04"]
    frame = hub.ingest_frame(b"not-a-jpeg-but-nonempty")
    assert frame["ok"] is True
    assert (tmp_path / "fb0").stat().st_size >= 16
    code, added = hub.handle_api("POST", "/api/checkin/callers", {"name": "Relative"})
    assert code == 200
    assert added["token"]
    assert "tok-family-1" not in str(hub.summary())
    hub.handle_api("POST", "/api/checkin/dnd", {"dnd": True})
    assert hub.dnd is True
    assert (tmp_path / "config.yaml").is_file()
    assert stat.S_IMODE((tmp_path / "config.yaml").stat().st_mode) == 0o600
    raw = (tmp_path / "config.yaml").read_text(encoding="utf-8").lower()
    assert "mom" not in raw
    ws = hub.handle_ws({"type": "checkin.status"})
    assert ws["ok"] is True
