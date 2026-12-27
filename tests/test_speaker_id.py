import ast
from pathlib import Path

import numpy as np

from grok_spot.config import load_config
from grok_spot.memory import MemoryStore
from grok_spot.people import PeopleStore
from grok_spot.speaker_id import (
    MockEmbeddingBackend,
    SpeakerIdEngine,
    average_embeddings,
    build_embedding_backend,
    cosine_similarity,
    pcm_duration_seconds,
)
from grok_spot.wake import SherpaKwsDetector

REPO = Path(__file__).resolve().parents[1]


def _tone(freq: float, seconds: float = 1.6, rate: int = 16000) -> bytes:
    t = np.linspace(0, seconds, int(rate * seconds), endpoint=False)
    wave = (0.25 * np.sin(2.0 * np.pi * freq * t) * 32767.0).astype(np.int16)
    return wave.tobytes()


def test_speaker_id_worker_is_valid_and_offline() -> None:
    path = REPO / "hardware" / "echo-spot" / "speaker_id_worker.py"
    source = path.read_text(encoding="utf-8")
    ast.parse(source)
    assert "SpeakerEmbeddingExtractor" in source
    assert "SpeakerEmbeddingManager" in source
    assert "sherpa_onnx" in source
    assert "NOIC_SPEAKER_MODEL" in source
    assert "pcm16_b64" in source


def test_mock_enroll_and_identify(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "grok-spot.db")
    people = PeopleStore(tmp_path / "people", memory=memory)
    backend = MockEmbeddingBackend()
    engine = SpeakerIdEngine(people, backend, enabled=True, threshold=0.50, min_audio_seconds=0.5)
    try:
        people.create_person("Alice")
        people.create_person("Bob")
        alice_pcm = _tone(220.0)
        bob_pcm = _tone(880.0)
        assert engine.enroll_pcm("alice", alice_pcm)["ok"] is True
        assert engine.enroll_pcm("bob", bob_pcm)["ok"] is True
        hit = engine.identify_pcm(alice_pcm)
        assert hit is not None
        assert hit.slug == "alice"
        assert hit.score >= 0.50
        other = engine.identify_pcm(bob_pcm)
        assert other is not None
        assert other.slug == "bob"
        assert people.voiceprint_path("alice").is_file()
        raw = people.voiceprint_path("alice").read_text(encoding="utf-8")
        assert "pcm" not in raw.lower() or '"pcm"' not in raw
        forgotten = engine.forget_voiceprint("alice")
        assert forgotten["ok"] is True
        assert engine.identify_pcm(alice_pcm) is None or engine.identify_pcm(alice_pcm).slug != "alice"
    finally:
        engine.stop()
        memory.close()


def test_disabled_backend_does_not_crash(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "grok-spot.db")
    people = PeopleStore(tmp_path / "people", memory=memory)
    engine = SpeakerIdEngine(people, build_embedding_backend("disabled"), enabled=False)
    try:
        people.create_person("Alice")
        assert engine.identify_pcm(_tone(440.0)) is None
        engine.set_active("Alice")
        assert engine.active_slug == "alice"
        assert engine.status()["enabled"] is False
    finally:
        engine.stop()
        memory.close()


def test_cosine_and_average_helpers() -> None:
    a = [1.0, 0.0, 0.0]
    b = [1.0, 0.0, 0.0]
    c = [0.0, 1.0, 0.0]
    assert cosine_similarity(a, b) > 0.99
    assert cosine_similarity(a, c) < 0.05
    centroid = average_embeddings([[1.0, 0.0], [1.0, 0.0]])
    assert abs(centroid[0] - 1.0) < 1e-6
    assert pcm_duration_seconds(b"\x00\x00" * 16000, 16000) == 1.0


def test_config_speaker_id_defaults(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    cfg = load_config(tmp_path / "missing.yaml", load_env=False)
    speaker = cfg.section("speaker_id")
    assert speaker["backend"] == "sherpa_speaker_id"
    assert abs(float(speaker["threshold"]) - 0.60) < 1e-6
    assert abs(float(speaker["min_audio_seconds"]) - 1.5) < 1e-6
    assert cfg.people_dir.name == "people"
    assert cfg.friend_mode is True


def test_async_identify_from_feed(tmp_path: Path) -> None:
    import time

    memory = MemoryStore(tmp_path / "grok-spot.db")
    people = PeopleStore(tmp_path / "people", memory=memory)
    engine = SpeakerIdEngine(
        people,
        MockEmbeddingBackend(),
        enabled=True,
        threshold=0.5,
        min_audio_seconds=0.4,
        max_audio_seconds=2.0,
    )
    try:
        people.create_person("Alice")
        pcm = _tone(330.0, seconds=1.0)
        engine.enroll_pcm("alice", pcm)
        engine.start()
        engine.begin_identify()
        engine.feed(pcm, 16000)
        deadline = time.time() + 2.0
        while engine.active_slug is None and time.time() < deadline:
            time.sleep(0.05)
        assert engine.active_slug == "alice"
    finally:
        engine.stop()
        memory.close()


def test_sherpa_kws_and_speaker_id_share_glibc_pattern() -> None:
    det = SherpaKwsDetector()
    cmd = det._command()
    assert "python3.13" in " ".join(cmd) or "python3" in cmd[-1]
    backend = build_embedding_backend("mock")
    assert backend.name == "mock"
    assert backend.available() is True
