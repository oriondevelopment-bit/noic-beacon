"""Offline speaker identification with a mockable embedding interface.

Production path: a long-lived ``sherpa-onnx`` helper process
(``hardware/echo-spot/speaker_id_worker.py``) running under the isolated
glibc Python, matching ``kws_worker.py``. Tests use ``MockEmbeddingBackend``
so CI never downloads ONNX models.

Raw PCM is held only in RAM long enough to extract a float embedding, then
discarded. Voiceprints on disk are JSON float vectors only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import threading
import time
import wave
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Protocol

import numpy as np

from grok_spot.audio import rms_level
from grok_spot.people import PeopleStore

logger = logging.getLogger("grok_spot.speaker_id")

DEFAULT_THRESHOLD = 0.60
DEFAULT_MIN_AUDIO_SECONDS = 1.5
DEFAULT_MAX_AUDIO_SECONDS = 3.0
DEFAULT_ENROLL_SAMPLES = 3
SPEECH_RMS = 0.025
GLIBC = "/data/grok-spot/glibc-py"
DEFAULT_MODEL = "/data/grok-spot/models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx"
DEFAULT_WORKER = "/data/grok-spot/speaker_id_worker.py"
DEFAULT_PYTHON_BIN = "/data/grok-spot/glibc-py/bin/python3"
MOCK_DIM = 8


class EmbeddingBackend(Protocol):
    name: str

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def extract(self, pcm16: bytes, sample_rate: int, timeout: float = 8.0) -> list[float] | None: ...
    def available(self) -> bool: ...


def resample_pcm16(pcm16: bytes, src_rate: int, dst_rate: int = 16000) -> bytes:
    if not pcm16 or src_rate == dst_rate:
        return pcm16
    samples = np.frombuffer(pcm16, dtype=np.int16)
    if samples.size == 0:
        return b""
    target = max(1, int(round(samples.size * dst_rate / float(src_rate))))
    x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, target, endpoint=False)
    return np.interp(x_new, x_old, samples.astype(np.float32)).astype(np.int16).tobytes()


def l2_normalize(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-12:
        return vec.astype(np.float64)
    return (vec / norm).astype(np.float64)


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    na = l2_normalize(np.asarray(a, dtype=np.float64))
    nb = l2_normalize(np.asarray(b, dtype=np.float64))
    if na.size == 0 or nb.size == 0 or na.size != nb.size:
        return 0.0
    return float(np.clip(np.dot(na, nb), -1.0, 1.0))


def average_embeddings(vectors: list[list[float]]) -> list[float]:
    arrays = [l2_normalize(np.asarray(v, dtype=np.float64)) for v in vectors if v]
    if not arrays:
        return []
    stacked = np.mean(np.stack(arrays, axis=0), axis=0)
    return l2_normalize(stacked).tolist()


def pcm_duration_seconds(pcm16: bytes, sample_rate: int) -> float:
    if not pcm16 or sample_rate <= 0:
        return 0.0
    return (len(pcm16) // 2) / float(sample_rate)


def decode_wav_pcm(data: bytes) -> tuple[bytes, int]:
    """Return (pcm16_mono, sample_rate) from a WAV byte string."""
    with wave.open(BytesIO(data), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        frames = handle.readframes(handle.getnframes())
    if width != 2:
        raise ValueError("WAV sample width must be 16-bit")
    samples = np.frombuffer(frames, dtype=np.int16)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int16)
    return samples.tobytes(), int(rate)


class DisabledEmbeddingBackend:
    name = "disabled"

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def extract(self, pcm16: bytes, sample_rate: int, timeout: float = 8.0) -> list[float] | None:
        return None

    def available(self) -> bool:
        return False


class MockEmbeddingBackend:
    """Deterministic, ONNX-free embeddings for unit tests and CI."""

    name = "mock"
    dim = MOCK_DIM

    def __init__(self, dim: int = MOCK_DIM):
        self.dim = int(dim)
        self._forced: list[float] | None = None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def available(self) -> bool:
        return True

    def force(self, vector: list[float] | None) -> None:
        self._forced = list(vector) if vector is not None else None

    def extract(self, pcm16: bytes, sample_rate: int, timeout: float = 8.0) -> list[float] | None:
        if self._forced is not None:
            return list(self._forced)
        if not pcm16:
            return None
        digest = hashlib.sha256(pcm16).digest()
        raw = np.frombuffer(digest, dtype=np.uint8).astype(np.float64)
        # Mix in a couple of cheap audio stats so identical-hash collisions stay rare
        # while still matching when the same PCM is reused in tests.
        samples = np.frombuffer(pcm16, dtype=np.int16)
        stats = np.array(
            [
                float(samples.size),
                float(samples.mean()) if samples.size else 0.0,
                float(np.abs(samples).mean()) if samples.size else 0.0,
                float(sample_rate),
            ],
            dtype=np.float64,
        )
        seed = np.concatenate([raw[: self.dim], stats])[: self.dim]
        if seed.size < self.dim:
            seed = np.pad(seed, (0, self.dim - seed.size))
        centered = seed - seed.mean()
        return l2_normalize(centered).tolist()


class SherpaWorkerBackend:
    """JSON-line client for the isolated glibc ``speaker_id_worker.py``."""

    name = "sherpa_speaker_id"

    def __init__(
        self,
        *,
        worker: str = DEFAULT_WORKER,
        model_path: str = DEFAULT_MODEL,
        python_bin: str | None = DEFAULT_PYTHON_BIN,
        glibc_root: str = GLIBC,
    ):
        self.worker = worker
        self.model_path = model_path
        self.python_bin = python_bin
        self.glibc_root = glibc_root
        self._proc = None
        self._lock = threading.Lock()
        self._pending: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._running = False
        self.ready = False
        self.last_error: str | None = None
        self.dim: int | None = None

    def _command(self) -> list[str]:
        bin_path = (self.python_bin or "").strip()
        if bin_path and Path(bin_path).exists():
            return [bin_path, "-u", self.worker]
        root = f"{self.glibc_root}/root"
        lib = f"{root}/usr/lib/aarch64-linux-gnu"
        python313 = f"{root}/usr/bin/python3.13"
        loader = f"{lib}/ld-linux-aarch64.so.1"
        if Path(loader).exists() and Path(python313).exists():
            return [loader, "--library-path", lib, python313, "-u", self.worker]
        return ["python3", "-u", self.worker]

    def start(self) -> None:
        if self._running:
            return
        if not Path(self.worker).is_file():
            self.last_error = f"worker missing: {self.worker}"
            logger.warning("speaker_id worker not found at %s; voice ID disabled", self.worker)
            return
        if not Path(self.model_path).is_file():
            self.last_error = f"model missing: {self.model_path}"
            logger.warning("speaker_id ONNX model not found at %s; voice ID disabled", self.model_path)
            return
        import subprocess

        env = dict(os.environ)
        env["NOIC_SPEAKER_MODEL"] = self.model_path
        try:
            self._proc = subprocess.Popen(
                self._command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                env=env,
            )
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            logger.warning("speaker_id worker failed to start: %s", exc)
            self._proc = None
            return
        self._running = True
        self._reader = threading.Thread(target=self._reader_loop, name="speaker-id-reader", daemon=True)
        self._reader.start()
        # Wait briefly for {"ready": true} so identify does not race startup.
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not self.ready and self._proc is not None:
            time.sleep(0.05)
        logger.info(
            "speaker_id worker started (pid=%s, model=%s, ready=%s)",
            getattr(self._proc, "pid", None),
            self.model_path,
            self.ready,
        )

    def stop(self) -> None:
        self._running = False
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        self._proc = None
        self.ready = False
        try:
            self._pending.put_nowait(None)
        except Exception:
            pass

    def available(self) -> bool:
        return self._proc is not None and self._running

    def extract(self, pcm16: bytes, sample_rate: int, timeout: float = 8.0) -> list[float] | None:
        if not pcm16 or not self.available():
            return None
        payload = {
            "op": "embed",
            "pcm16_b64": base64.b64encode(pcm16).decode("ascii"),
            "sample_rate": int(sample_rate),
        }
        reply = self._roundtrip(payload, timeout=timeout)
        if not reply or not reply.get("ok"):
            return None
        embedding = reply.get("embedding")
        if not isinstance(embedding, list) or not embedding:
            return None
        return [float(x) for x in embedding]

    def search(
        self,
        pcm16: bytes,
        speakers: dict[str, list[list[float]]],
        threshold: float,
        sample_rate: int = 16000,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        if not pcm16 or not self.available() or not speakers:
            return None
        payload = {
            "op": "search",
            "pcm16_b64": base64.b64encode(pcm16).decode("ascii"),
            "sample_rate": int(sample_rate),
            "threshold": float(threshold),
            "speakers": speakers,
        }
        reply = self._roundtrip(payload, timeout=timeout)
        return reply if isinstance(reply, dict) else None

    def _roundtrip(self, payload: dict[str, Any], timeout: float) -> dict[str, Any] | None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            return None
        line = json.dumps(payload) + "\n"
        with self._lock:
            try:
                proc.stdin.write(line.encode("utf-8"))
                proc.stdin.flush()
            except Exception as exc:  # noqa: BLE001
                logger.warning("speaker_id worker write failed: %s", exc)
                return None
            try:
                reply = self._pending.get(timeout=timeout)
            except queue.Empty:
                logger.warning("speaker_id worker timed out")
                return None
        return reply if isinstance(reply, dict) else None

    def _reader_loop(self) -> None:
        while self._running:
            proc = self._proc
            if proc is None or proc.stdout is None:
                time.sleep(0.2)
                continue
            try:
                raw = proc.stdout.readline()
            except Exception:
                raw = b""
            if not raw:
                if not self._running:
                    break
                logger.warning("speaker_id worker exited")
                self.ready = False
                self._proc = None
                break
            try:
                msg = json.loads(raw.decode("utf-8", "replace").strip() or "{}")
            except Exception:
                continue
            if msg.get("ready"):
                self.ready = True
                self.dim = msg.get("dim")
                logger.info("speaker_id worker ready (dim=%s)", self.dim)
                continue
            try:
                self._pending.put_nowait(msg)
            except Exception:
                try:
                    self._pending.get_nowait()
                    self._pending.put_nowait(msg)
                except Exception:
                    pass


def build_embedding_backend(
    backend: str,
    *,
    worker: str = DEFAULT_WORKER,
    model_path: str = DEFAULT_MODEL,
    python_bin: str | None = DEFAULT_PYTHON_BIN,
) -> EmbeddingBackend:
    mode = (backend or "disabled").strip().lower().replace("-", "_")
    if mode in {"mock", "test"}:
        return MockEmbeddingBackend()
    if mode in {"sherpa_speaker_id", "sherpa", "onnx", "sherpa_onnx"}:
        return SherpaWorkerBackend(worker=worker, model_path=model_path, python_bin=python_bin)
    return DisabledEmbeddingBackend()


@dataclass
class IdentifyResult:
    slug: str
    score: float
    display_name: str | None = None
    threshold: float = DEFAULT_THRESHOLD

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "score": round(float(self.score), 4),
            "display_name": self.display_name,
            "threshold": self.threshold,
        }


@dataclass
class EnrollmentState:
    slug: str
    needed: int = DEFAULT_ENROLL_SAMPLES
    embeddings: list[list[float]] = field(default_factory=list)
    buffer: bytearray = field(default_factory=bytearray)
    buffer_rate: int = 16000
    started_at: float = field(default_factory=time.monotonic)

    @property
    def remaining(self) -> int:
        return max(0, self.needed - len(self.embeddings))


class SpeakerIdEngine:
    """Score live PCM against stored voiceprints without blocking capture."""

    def __init__(
        self,
        people: PeopleStore,
        backend: EmbeddingBackend | None = None,
        *,
        enabled: bool = True,
        threshold: float = DEFAULT_THRESHOLD,
        min_audio_seconds: float = DEFAULT_MIN_AUDIO_SECONDS,
        max_audio_seconds: float = DEFAULT_MAX_AUDIO_SECONDS,
        enroll_samples: int = DEFAULT_ENROLL_SAMPLES,
        on_match: Callable[[IdentifyResult], None] | None = None,
        friend_mode_default: bool = True,
    ):
        self.people = people
        self.backend = backend or DisabledEmbeddingBackend()
        self.enabled = bool(enabled)
        self.threshold = float(threshold)
        self.min_audio_seconds = float(min_audio_seconds)
        self.max_audio_seconds = float(max_audio_seconds)
        self.enroll_samples = int(enroll_samples)
        self.on_match = on_match
        self.friend_mode_default = bool(friend_mode_default)
        self.active_slug: str | None = None
        self.last_result: IdentifyResult | None = None
        self.last_error: str | None = None
        self.attached = False
        self._lock = threading.Lock()
        self._identify_buffer = bytearray()
        self._identify_rate = 16000
        self._identify_active = False
        self._identify_started = 0.0
        self._identify_inflight = False
        self._enrollment: EnrollmentState | None = None
        self._jobs: queue.Queue[tuple[str, bytes, int, str | None]] = queue.Queue(maxsize=8)
        self._worker: threading.Thread | None = None
        self._running = False

    @property
    def backend_name(self) -> str:
        return getattr(self.backend, "name", "disabled")

    def available(self) -> bool:
        return self.enabled and self.backend.available()

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        if self.enabled:
            try:
                self.backend.start()
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                logger.warning("speaker_id backend failed to start: %s", exc)
        self._worker = threading.Thread(target=self._job_loop, name="speaker-id-jobs", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._running = False
        try:
            self.backend.stop()
        except Exception:
            pass
        try:
            self._jobs.put_nowait(("stop", b"", 16000, None))
        except Exception:
            pass

    def attach_audio(self, audio: Any) -> bool:
        adder = getattr(audio, "add_raw_listener", None)
        if adder is None:
            adder = getattr(audio, "set_raw_listener", None)
        if adder is None:
            return False
        adder(self.push_raw)
        self.attached = True
        return True

    def push_raw(self, pcm16_16k: bytes) -> None:
        if not self._running or not pcm16_16k:
            return
        self.feed(pcm16_16k, 16000)

    def feed(self, pcm16: bytes, sample_rate: int) -> None:
        """Accept a capture chunk. Never blocks; PCM is not written to disk."""
        if not pcm16 or not self._running:
            return
        with self._lock:
            enrolling = self._enrollment is not None
            identifying = self._identify_active
        if not enrolling and not identifying:
            return
        pcm = resample_pcm16(pcm16, sample_rate, 16000)
        if enrolling:
            self._feed_enrollment(pcm, 16000)
        if identifying:
            self._feed_identify(pcm, 16000)

    def begin_identify(self) -> None:
        with self._lock:
            self._identify_buffer = bytearray()
            self._identify_rate = 16000
            self._identify_active = True
            self._identify_started = time.monotonic()
            self._identify_inflight = False

    def cancel_identify(self) -> None:
        with self._lock:
            self._identify_active = False
            self._identify_buffer = bytearray()
            self._identify_inflight = False

    def start_enrollment(self, slug: str, *, samples: int | None = None) -> dict[str, Any]:
        profile = self.people.resolve(slug) or self.people.ensure_person(slug)
        needed = int(samples or self.enroll_samples)
        with self._lock:
            self._enrollment = EnrollmentState(slug=profile.slug, needed=max(1, needed))
        logger.info("voice enrollment started for %s (%d samples)", profile.slug, needed)
        return {
            "ok": True,
            "slug": profile.slug,
            "display_name": profile.display_name,
            "needed": needed,
            "collected": 0,
            "message": f"Speak naturally for a few seconds. Collecting {needed} short samples.",
        }

    def cancel_enrollment(self) -> dict[str, Any]:
        with self._lock:
            self._enrollment = None
        return {"ok": True, "cancelled": True}

    def enrollment_status(self) -> dict[str, Any] | None:
        with self._lock:
            state = self._enrollment
            if state is None:
                return None
            return {
                "slug": state.slug,
                "needed": state.needed,
                "collected": len(state.embeddings),
                "remaining": state.remaining,
            }

    def set_active(self, slug: str | None, *, touch: bool = True) -> dict[str, Any]:
        if not slug:
            self.active_slug = None
            self.last_result = None
            return {"ok": True, "active_speaker": None}
        profile = self.people.resolve(slug) or self.people.ensure_person(slug)
        self.active_slug = profile.slug
        if touch:
            self.people.touch(profile.slug)
        result = IdentifyResult(
            slug=profile.slug,
            score=1.0,
            display_name=profile.display_name,
            threshold=self.threshold,
        )
        self.last_result = result
        if self.on_match:
            try:
                self.on_match(result)
            except Exception:
                logger.debug("speaker on_match failed", exc_info=True)
        return {"ok": True, "active_speaker": profile.as_dict()}

    def identify_pcm(self, pcm16: bytes, sample_rate: int = 16000) -> IdentifyResult | None:
        if not self.enabled:
            return None
        pcm = resample_pcm16(pcm16, sample_rate, 16000)
        if pcm_duration_seconds(pcm, 16000) < self.min_audio_seconds * 0.5:
            return None
        embedding = self.backend.extract(pcm, 16000)
        if not embedding:
            return None
        return self.match_embedding(embedding)

    def match_embedding(self, embedding: list[float]) -> IdentifyResult | None:
        enrolled = self.people.enrolled_voiceprints()
        if not enrolled:
            return None
        best_slug = None
        best_score = -1.0
        query = np.asarray(embedding, dtype=np.float64)
        for slug, vectors in enrolled.items():
            centroid = np.asarray(average_embeddings(vectors), dtype=np.float64)
            score = cosine_similarity(query, centroid)
            if score > best_score:
                best_score = score
                best_slug = slug
        if best_slug is None or best_score < self.threshold:
            return None
        try:
            profile = self.people.read_profile(best_slug)
            name = profile.display_name
        except FileNotFoundError:
            name = best_slug
        return IdentifyResult(slug=best_slug, score=best_score, display_name=name, threshold=self.threshold)

    def enroll_pcm(self, slug: str, pcm16: bytes, sample_rate: int = 16000) -> dict[str, Any]:
        profile = self.people.resolve(slug) or self.people.ensure_person(slug)
        pcm = resample_pcm16(pcm16, sample_rate, 16000)
        embedding = self.backend.extract(pcm, 16000)
        if not embedding:
            return {"ok": False, "error": "could not extract embedding (backend unavailable or audio too short)"}
        existing = self.people.load_voiceprint(profile.slug) or {}
        vectors = existing.get("embeddings") or existing.get("vectors") or []
        if not isinstance(vectors, list):
            vectors = []
        vectors = [list(v) for v in vectors if isinstance(v, list)]
        vectors.append(list(embedding))
        centroid = average_embeddings(vectors)
        payload = {
            "version": 1,
            "backend": self.backend_name,
            "dim": len(embedding),
            "embeddings": vectors,
            "centroid": centroid,
            "sample_count": len(vectors),
        }
        saved = self.people.save_voiceprint(profile.slug, payload)
        return {
            "ok": True,
            "slug": profile.slug,
            "voice_samples": saved.get("sample_count") or len(vectors),
            "dim": len(embedding),
        }

    def enroll_audio_payload(self, slug: str, body: dict[str, Any]) -> dict[str, Any]:
        pcm, rate = extract_pcm_from_body(body)
        if not pcm:
            if str(body.get("trigger") or "").lower() in {"mic", "live", "spot", "1", "true"}:
                return self.start_enrollment(slug)
            return {"ok": False, "error": "provide pcm16_b64, wav_b64, or trigger=mic"}
        return self.enroll_pcm(slug, pcm, rate)

    def forget_voiceprint(self, slug: str) -> dict[str, Any]:
        profile = self.people.resolve(slug)
        if profile is None:
            return {"ok": False, "error": "person not found"}
        if self.active_slug == profile.slug:
            self.active_slug = None
        return self.people.delete_voiceprint(profile.slug)

    def status(self) -> dict[str, Any]:
        active = None
        if self.active_slug:
            try:
                active = self.people.read_profile(self.active_slug).as_dict()
            except FileNotFoundError:
                active = {"slug": self.active_slug}
        return {
            "enabled": self.enabled,
            "backend": self.backend_name,
            "available": self.available(),
            "threshold": self.threshold,
            "min_audio_seconds": self.min_audio_seconds,
            "active_speaker": active,
            "people_count": len(self.people.list_profiles()),
            "enrollment": self.enrollment_status(),
            "last_error": self.last_error,
            "last_match": self.last_result.as_dict() if self.last_result else None,
        }

    def _feed_identify(self, pcm16: bytes, sample_rate: int) -> None:
        if rms_level(pcm16) < SPEECH_RMS:
            with self._lock:
                if self._identify_active and time.monotonic() - self._identify_started > self.max_audio_seconds + 1.0:
                    self._identify_active = False
            return
        with self._lock:
            if not self._identify_active or self._identify_inflight:
                return
            self._identify_buffer.extend(pcm16)
            duration = pcm_duration_seconds(bytes(self._identify_buffer), sample_rate)
            elapsed = time.monotonic() - self._identify_started
            ready = duration >= self.min_audio_seconds or (
                duration >= self.min_audio_seconds * 0.7 and elapsed >= self.max_audio_seconds
            )
            too_long = duration >= self.max_audio_seconds or elapsed >= self.max_audio_seconds + 0.5
            if not ready and not too_long:
                return
            blob = bytes(self._identify_buffer)
            self._identify_buffer = bytearray()
            self._identify_active = False
            self._identify_inflight = True
        self._submit("identify", blob, sample_rate, None)

    def _feed_enrollment(self, pcm16: bytes, sample_rate: int) -> None:
        if rms_level(pcm16) < SPEECH_RMS:
            return
        with self._lock:
            state = self._enrollment
            if state is None:
                return
            state.buffer.extend(pcm16)
            duration = pcm_duration_seconds(bytes(state.buffer), sample_rate)
            if duration < self.min_audio_seconds:
                return
            blob = bytes(state.buffer)
            state.buffer = bytearray()
            slug = state.slug
        self._submit("enroll", blob, sample_rate, slug)

    def _submit(self, kind: str, pcm16: bytes, sample_rate: int, slug: str | None) -> None:
        try:
            self._jobs.put_nowait((kind, pcm16, sample_rate, slug))
        except queue.Full:
            logger.debug("speaker_id job queue full; dropping %s", kind)

    def _job_loop(self) -> None:
        while self._running:
            try:
                kind, pcm16, sample_rate, slug = self._jobs.get(timeout=0.2)
            except queue.Empty:
                continue
            if kind == "stop":
                break
            try:
                if kind == "identify":
                    self._finish_identify(pcm16, sample_rate)
                elif kind == "enroll" and slug:
                    self._finish_enroll_sample(slug, pcm16, sample_rate)
            except Exception:
                logger.debug("speaker_id job failed", exc_info=True)

    def _finish_identify(self, pcm16: bytes, sample_rate: int) -> None:
        try:
            result = self.identify_pcm(pcm16, sample_rate)
        finally:
            with self._lock:
                self._identify_inflight = False
        if result is None:
            logger.info("speaker_id: no match above threshold %.2f", self.threshold)
            return
        self.active_slug = result.slug
        self.last_result = result
        try:
            self.people.touch(result.slug)
        except Exception:
            pass
        logger.info("speaker_id matched %s (score=%.3f)", result.slug, result.score)
        if self.on_match:
            try:
                self.on_match(result)
            except Exception:
                logger.debug("speaker on_match failed", exc_info=True)

    def _finish_enroll_sample(self, slug: str, pcm16: bytes, sample_rate: int) -> None:
        embedding = self.backend.extract(pcm16, sample_rate)
        if not embedding:
            logger.info("speaker_id enrollment sample skipped (no embedding)")
            return
        done = False
        collected = 0
        needed = 0
        with self._lock:
            state = self._enrollment
            if state is None or state.slug != slug:
                return
            state.embeddings.append(list(embedding))
            collected = len(state.embeddings)
            needed = state.needed
            if collected >= needed:
                vectors = list(state.embeddings)
                self._enrollment = None
                done = True
            else:
                vectors = []
        if not done:
            logger.info("speaker_id enrollment %s %d/%d", slug, collected, needed)
            return
        centroid = average_embeddings(vectors)
        payload = {
            "version": 1,
            "backend": self.backend_name,
            "dim": len(embedding),
            "embeddings": vectors,
            "centroid": centroid,
            "sample_count": len(vectors),
        }
        self.people.save_voiceprint(slug, payload)
        logger.info("speaker_id enrollment complete for %s (%d samples)", slug, len(vectors))


def extract_pcm_from_body(body: dict[str, Any]) -> tuple[bytes, int]:
    rate = int(body.get("sample_rate") or 16000)
    pcm_b64 = body.get("pcm16_b64") or body.get("pcm_b64")
    wav_b64 = body.get("wav_b64") or body.get("wav")
    if pcm_b64:
        try:
            return base64.b64decode(str(pcm_b64)), rate
        except Exception as exc:
            raise ValueError(f"invalid pcm16_b64: {exc}") from exc
    if wav_b64:
        raw = wav_b64 if isinstance(wav_b64, bytes) else base64.b64decode(str(wav_b64))
        return decode_wav_pcm(raw)
    return b"", rate
