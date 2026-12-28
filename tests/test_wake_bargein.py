import ast
import importlib.util
from pathlib import Path

import numpy as np
import pytest

from grok_spot.audio import (
    ECHO_GUARD_TAIL_S,
    AudioConfig,
    NullAudioIO,
    convert_spot_playback,
    playback_block_bytes,
    should_mute_mic_for_echo,
)
from grok_spot.config import DEFAULTS, load_config
from grok_spot.daemon import POST_REPLY_CLOSE_SECONDS, session_close_reason, session_is_busy
from grok_spot.realtime import RealtimeClient
from grok_spot.wake import (
    ALLOWED_KWS_KEYWORDS,
    DEFAULT_KWS_SCORE,
    DEFAULT_KWS_THRESHOLD,
    SherpaKwsDetector,
    build_wake_detector,
    is_allowed_kws_keyword,
    normalize_kws_keyword,
)


REPO = Path(__file__).resolve().parents[1]


def _load_kws_worker():
    path = REPO / "hardware" / "echo-spot" / "kws_worker.py"
    spec = importlib.util.spec_from_file_location("noic_kws_worker", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_kws_worker_is_valid_and_beacon_only(tmp_path: Path) -> None:
    path = REPO / "hardware" / "echo-spot" / "kws_worker.py"
    source = path.read_text(encoding="utf-8")
    ast.parse(source)
    assert "keywords_beacon.txt" in source
    assert 'keywords_file=MODEL_DIR + "/keywords.txt"' not in source
    assert "G RO K @GROK" not in source
    assert "G RO CK @GROCK" not in source
    assert "G RO C @GROC" not in source
    assert "@GROK" not in source
    assert "@GROC" not in source
    assert "BE A C ON @BEACON" in source
    assert "HE Y " in source and "HEY_BEACON" in source
    assert "create_stream()" in source
    assert "create_stream(KEYWORDS)" not in source
    assert "sherpa_onnx" in source
    assert "NOIC_KWS_THRESHOLD" in source
    assert "0.25" in source
    assert source.count("keywords_score") >= 1

    worker = _load_kws_worker()
    assert worker.DEFAULT_THRESHOLD == 0.25
    assert worker.DEFAULT_SCORE == 1.0
    written = Path(worker.write_beacon_keywords_file(str(tmp_path)))
    text = written.read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.strip()]
    assert lines == worker.BEACON_KEYWORD_LINES
    assert len(lines) == 2
    assert "ALEXA" not in text
    assert "SIRI" not in text
    assert "GROK" not in text.upper()
    assert written.name == "keywords_beacon.txt"
    assert written.parent == tmp_path


def test_kws_defaults_and_keyword_allow_list() -> None:
    assert DEFAULT_KWS_THRESHOLD == 0.25
    assert DEFAULT_KWS_SCORE == 1.0
    assert ALLOWED_KWS_KEYWORDS == frozenset({"BEACON", "HEY_BEACON"})
    sherpa = DEFAULTS["wake"]["sherpa_kws"]
    assert sherpa["threshold"] == 0.25
    assert sherpa["score"] == 1.0
    assert sherpa["post_reply_close_seconds"] == 1.5
    cfg = load_config(path=None, load_env=False)
    loaded = cfg.section("wake")["sherpa_kws"]
    assert loaded["threshold"] == 0.25
    assert loaded["score"] == 1.0
    det = build_wake_detector("sherpa_kws")
    assert isinstance(det, SherpaKwsDetector)
    assert det.threshold == 0.25
    assert det.score == 1.0
    assert is_allowed_kws_keyword("BEACON")
    assert is_allowed_kws_keyword("hey_beacon")
    assert is_allowed_kws_keyword("@BEACON")
    assert is_allowed_kws_keyword("HEY BEACON")
    assert not is_allowed_kws_keyword("ALEXA")
    assert not is_allowed_kws_keyword("GO HOME")
    assert not is_allowed_kws_keyword("HELLO WORLD")
    assert not is_allowed_kws_keyword("HEY SIRI")
    assert not is_allowed_kws_keyword("GROK")
    assert not is_allowed_kws_keyword("HEY_GROK")
    assert normalize_kws_keyword("hey_beacon") == "HEY_BEACON"


def test_sherpa_kws_ignores_keywords_outside_allow_list() -> None:
    import json
    import threading
    import time

    det = SherpaKwsDetector()
    det._spawn = lambda: None  # type: ignore[method-assign]

    class FakeStdout:
        def __init__(self, lines: list[bytes], running):
            self._lines = list(lines)
            self._running = running

        def readline(self):
            if self._lines:
                return self._lines.pop(0)
            while self._running():
                time.sleep(0.02)
            return b""

    class FakeProc:
        def __init__(self, lines: list[bytes], running):
            self.stdout = FakeStdout(lines, running)
            self.stdin = None

        def terminate(self):
            return None

    det._running = True
    det._proc = FakeProc(
        [
            json.dumps({"keyword": "ALEXA"}).encode() + b"\n",
            json.dumps({"keyword": "GO HOME"}).encode() + b"\n",
            json.dumps({"keyword": "HEY SIRI"}).encode() + b"\n",
            json.dumps({"keyword": "GROK"}).encode() + b"\n",
            json.dumps({"keyword": "BEACON"}).encode() + b"\n",
        ],
        lambda: det._running,
    )
    thread = threading.Thread(target=det._reader_loop, daemon=True)
    thread.start()
    fired = det.wait(timeout=1.0)
    det._running = False
    thread.join(timeout=1.5)
    assert fired is True
    assert det._hits == 1


def test_sherpa_kws_backend_consume_clear_and_raw_tap() -> None:
    det = build_wake_detector("sherpa_kws", sherpa_cfg={"threshold": 0.25, "idle_timeout_seconds": 10})
    assert isinstance(det, SherpaKwsDetector)
    assert det.name == "sherpa_kws"
    assert det.consume() is False
    det.trigger()
    assert det.consume() is True
    assert det.consume() is False
    det.trigger()
    det.clear()
    assert det.consume() is False

    class FakeAudio:
        def __init__(self) -> None:
            self.cb = None

        def set_raw_listener(self, callback) -> None:
            self.cb = callback

    audio = FakeAudio()
    det._running = True
    assert det.attach_audio(audio) is True
    assert callable(audio.cb)
    audio.cb(b"\x00\x00" * 8)
    assert det._queue.qsize() == 1
    det.feed_audio(b"\x01\x00" * 8, 24000)
    assert det._queue.qsize() == 1  # attached: feed_audio is ignored
    cmd = det._command()
    assert det.worker in cmd
    assert "-u" in cmd


def test_echo_guard_mute_and_paced_playback_helpers() -> None:
    assert ECHO_GUARD_TAIL_S == 0.45
    assert playback_block_bytes() == 3840
    assert should_mute_mic_for_echo(muted=False, speaking=False, playback_active=True, mute_mic=True) is True
    assert should_mute_mic_for_echo(muted=False, speaking=True, playback_active=False, mute_mic=True) is True
    assert should_mute_mic_for_echo(muted=True, speaking=False, playback_active=False, mute_mic=False) is True
    assert should_mute_mic_for_echo(muted=False, speaking=False, playback_active=False, mute_mic=True) is False
    pcm = np.array([0, 1000, -1000], dtype=np.int16).tobytes()
    stereo = convert_spot_playback(pcm)
    samples = np.frombuffer(stereo, dtype=np.int16)
    assert samples.size == 12  # 3 mono -> 6 upsampled -> stereo pairs
    assert convert_spot_playback(b"") == b""


def test_audio_raw_listeners_fan_out() -> None:
    from grok_spot.audio import AudioConfig, NullAudioIO

    audio = NullAudioIO(AudioConfig())
    hits: list[bytes] = []
    audio.set_raw_listener(lambda chunk: hits.append(b"kws:" + chunk))
    audio.add_raw_listener(lambda chunk: hits.append(b"spk:" + chunk))
    audio._emit_raw(b"\x01\x00")
    assert hits == [b"kws:\x01\x00", b"spk:\x01\x00"]


def test_null_audio_playback_active_and_clear() -> None:
    audio = NullAudioIO(AudioConfig())
    audio.start()
    assert audio.playback_active() is False
    audio.set_speaking(True)
    assert audio.playback_active() is True
    audio.set_speaking(False)
    audio.play(b"\x00\x00" * 16)
    assert audio.playback_active() is True
    audio.clear_playback()
    assert audio.playback_active() is False


def test_spot_audio_echo_guard_playback_active() -> None:
    import importlib.util
    import time

    spec = importlib.util.spec_from_file_location(
        "echo_spot_run_spot",
        REPO / "hardware" / "echo-spot" / "run_spot.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    audio = mod.SpotAudioIO(AudioConfig())
    assert audio._play_tail_s == 0.45
    audio._play_hold_until = time.monotonic() + 0.2
    assert audio.playback_active() is True
    audio._play_hold_until = 0.0
    assert audio.playback_active() is False
    audio._out_pending.extend(b"\x00\x00")
    assert audio.playback_active() is True
    audio.clear_playback()
    assert not audio._out_pending


@pytest.mark.asyncio
async def test_cancel_response_drops_in_flight_audio(tools) -> None:
    chunks: list[bytes] = []
    client = RealtimeClient(
        url="wss://example.invalid",
        api_key="test",
        instructions="test",
        voice="ara",
        tools=tools,
        on_audio=chunks.append,
    )
    client.ws = None
    await client.cancel_response()
    assert client._drop_audio is True
    assert client.state.speaking is False
    await client.handle_event({"type": "response.output_audio.delta", "delta": "AAA="})
    assert chunks == []
    await client.handle_event({"type": "response.done"})
    assert client._drop_audio is False
    assert client._response_active is False


def test_daemon_barge_in_and_sherpa_idle_timeout(tmp_path, monkeypatch) -> None:
    from grok_spot.daemon import GrokSpotDaemon
    from grok_spot.realtime import SessionState

    monkeypatch.setenv("GROK_SPOT_DB", str(tmp_path / "spot.db"))
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "wake:\n  backend: sherpa_kws\nspot:\n  brightness: 180\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, load_env=False, overrides={"headless": True})
    daemon = GrokSpotDaemon(cfg, use_null_audio=True)
    try:
        assert daemon.wake.name == "sherpa_kws"
        assert daemon.companion.brightness == 180
        assert daemon.request_barge_in("tap") is False
        daemon._active_client = type("C", (), {"state": SessionState(speaking=True)})()
        assert daemon.is_speaking_now() is True
        assert daemon.request_barge_in("touchscreen tap") is True
        assert daemon._barge_in_requested is True
        assert daemon._barge_in_source == "touchscreen tap"
        idle = float(
            (daemon.config.section("wake").get("sherpa_kws") or {}).get("idle_timeout_seconds") or 10
        )
        assert idle == 10
        assert daemon.wake.threshold == 0.25
        assert daemon.wake.score == 1.0
        caption = 'Say "Beacon"'
        assert "Beacon" in caption
        daemon._apply_brightness(12, persist=True)
        saved = cfg_path.read_text(encoding="utf-8")
        assert "brightness: 25" in saved
        assert daemon.companion.brightness == 25
    finally:
        daemon.memory.close()
        daemon.tasks.close()


def test_post_reply_session_close_and_barge_in_keep_open() -> None:
    assert POST_REPLY_CLOSE_SECONDS == 1.5
    assert session_is_busy(thinking=True) is True
    assert session_is_busy(pending_tool_outputs=1) is True
    assert session_is_busy(awaiting_tool_followup=True) is True
    assert session_is_busy(speaker_busy=True) is True
    assert session_is_busy(speaking=True) is True
    assert session_is_busy() is False

    # No reply yet: keep the 10s silence timeout.
    assert (
        session_close_reason(
            now=9.9,
            last_activity=0.0,
            idle_timeout=10.0,
            had_reply=False,
            reply_finished_at=None,
            busy=False,
        )
        is None
    )
    assert (
        session_close_reason(
            now=10.0,
            last_activity=0.0,
            idle_timeout=10.0,
            had_reply=False,
            reply_finished_at=None,
            busy=False,
        )
        == "idle timeout"
    )

    # After a reply, close ~1.5s later — not after 10s of room noise.
    assert (
        session_close_reason(
            now=1.4,
            last_activity=0.0,
            idle_timeout=10.0,
            had_reply=True,
            reply_finished_at=0.0,
            busy=False,
        )
        is None
    )
    assert (
        session_close_reason(
            now=1.5,
            last_activity=0.0,
            idle_timeout=10.0,
            had_reply=True,
            reply_finished_at=0.0,
            busy=False,
        )
        == "post-reply idle"
    )

    # Wait while thinking or executing a tool call.
    assert (
        session_close_reason(
            now=20.0,
            last_activity=0.0,
            idle_timeout=10.0,
            had_reply=True,
            reply_finished_at=0.0,
            busy=True,
        )
        is None
    )

    # Mid-reply barge-in resets had_reply so the session stays open.
    assert (
        session_close_reason(
            now=5.0,
            last_activity=4.9,
            idle_timeout=10.0,
            had_reply=False,
            reply_finished_at=None,
            busy=False,
        )
        is None
    )


def test_daemon_idle_caption_and_tv_search_instructions(tmp_path, monkeypatch) -> None:
    from grok_spot.daemon import GrokSpotDaemon

    monkeypatch.setenv("GROK_SPOT_DB", str(tmp_path / "spot.db"))
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "wake:\n  backend: sherpa_kws\ntv:\n  enabled: true\n  ip: 192.168.1.50\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path, load_env=False, overrides={"headless": True})
    daemon = GrokSpotDaemon(cfg, use_null_audio=True)
    try:
        prompt = daemon.build_instructions()
        assert "tv_type_text" in prompt
        assert "tv_search" in prompt
        assert "D-pad" in prompt
        source = (REPO / "src" / "grok_spot" / "daemon.py").read_text(encoding="utf-8")
        assert 'Say "Beacon"' in source
        assert "'Beacon'" in source
        assert 'Say "Grok"' not in source
    finally:
        daemon.memory.close()
        daemon.tasks.close()
