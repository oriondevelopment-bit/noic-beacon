"""Pluggable wake-word / push-to-talk detectors."""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Callable, Protocol

import numpy as np

logger = logging.getLogger("grok_spot.wake")

# Live-verified Beacon-only sherpa-onnx keywords. Anything else the model
# emits (stock ALEXA / GO HOME / HELLO WORLD / HEY SIRI, old Grok variants)
# is ignored so create_stream() cannot keep those active.
ALLOWED_KWS_KEYWORDS = frozenset({"BEACON", "HEY_BEACON"})
DEFAULT_KWS_THRESHOLD = 0.25
DEFAULT_KWS_SCORE = 1.0


def normalize_kws_keyword(raw: object) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    token = text.replace("@", " ").strip().split()[-1]
    name = token.replace("-", "_").replace(" ", "_").upper()
    compact = text.replace("@", "").replace("-", "_").replace(" ", "_").upper()
    collapsed = compact.replace("_", "")
    if name in ALLOWED_KWS_KEYWORDS:
        return name
    if compact in ALLOWED_KWS_KEYWORDS:
        return compact
    if collapsed == "HEYBEACON":
        return "HEY_BEACON"
    if collapsed == "BEACON":
        return "BEACON"
    return name


def is_allowed_kws_keyword(raw: object) -> bool:
    return normalize_kws_keyword(raw) in ALLOWED_KWS_KEYWORDS


class WakeDetector(Protocol):
    name: str

    def start(self) -> None: ...
    def stop(self) -> None: ...
    def wait(self, timeout: float | None = None) -> bool: ...
    def feed_audio(self, pcm16: bytes, sample_rate: int) -> None: ...
    def trigger(self) -> None: ...


class BaseWakeDetector:
    name = "base"

    def __init__(self) -> None:
        self._event = threading.Event()
        self._running = False

    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False
        self._event.set()

    def trigger(self) -> None:
        self._event.set()

    def wait(self, timeout: float | None = None) -> bool:
        fired = self._event.wait(timeout)
        if fired:
            self._event.clear()
        return fired

    def consume(self) -> bool:
        """Non-blocking: True if a wake word arrived since the last check."""
        if self._event.is_set():
            self._event.clear()
            return True
        return False

    def clear(self) -> None:
        self._event.clear()

    def feed_audio(self, pcm16: bytes, sample_rate: int) -> None:
        return None


class AlwaysOnWakeDetector(BaseWakeDetector):
    name = "always_on"

    def wait(self, timeout: float | None = None) -> bool:
        return self._running


class KeyboardWakeDetector(BaseWakeDetector):
    """Push-to-talk via Space / Enter, or any key in --ptt mode."""

    name = "keyboard"

    def __init__(self, keys: list[str] | None = None, ptt: bool = False):
        super().__init__()
        self.keys = {k.lower() for k in (keys or ["space", "enter"])}
        self.ptt = ptt
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        super().start()
        self._thread = threading.Thread(target=self._read_loop, name="grok-spot-ptt", daemon=True)
        self._thread.start()

    def notify_key(self, key_name: str) -> None:
        name = key_name.lower()
        if self.ptt or name in self.keys or name in {"return", "enter", "space"}:
            self.trigger()

    def _read_loop(self) -> None:
        if sys.platform == "win32":
            self._read_windows()
        else:
            self._read_unix()

    def _read_unix(self) -> None:
        if not sys.stdin or not sys.stdin.isatty():
            logger.info("keyboard wake: stdin is not a TTY; use the UI window or send Enter on a terminal")
            while self._running:
                time.sleep(0.2)
            return
        import termios
        import tty

        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while self._running:
                ch = sys.stdin.read(1)
                if not ch:
                    continue
                if ch in {" ", "\n", "\r"}:
                    self.trigger()
        except Exception as exc:  # noqa: BLE001
            logger.debug("keyboard wake ended: %s", exc)
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            except Exception:
                pass

    def _read_windows(self) -> None:
        import msvcrt

        while self._running:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in {" ", "\r", "\n"}:
                    self.trigger()
            else:
                time.sleep(0.05)


class OpenWakeWordDetector(BaseWakeDetector):
    name = "openwakeword"

    def __init__(
        self,
        models: list[str] | None = None,
        threshold: float = 0.5,
        inference_framework: str = "onnx",
    ):
        super().__init__()
        self.models = models or ["hey_jarvis"]
        self.threshold = threshold
        self.inference_framework = inference_framework
        self._model = None
        self._buffer = bytearray()

    def start(self) -> None:
        try:
            from openwakeword.model import Model
        except ImportError as exc:
            raise RuntimeError(
                "openWakeWord is not installed. Install with: pip install 'grok-spot[wake]' "
                "or use --ptt / --wake keyboard for desktop testing."
            ) from exc
        super().start()
        self._model = Model(wakeword_models=self.models, inference_framework=self.inference_framework)
        logger.info("openWakeWord ready: %s", ", ".join(self.models))

    def feed_audio(self, pcm16: bytes, sample_rate: int) -> None:
        if not self._running or self._model is None or not pcm16:
            return
        samples = np.frombuffer(pcm16, dtype=np.int16)
        if sample_rate != 16000:
            # openWakeWord expects 16 kHz; cheap linear resample is enough for wake detection.
            duration = samples.size / float(sample_rate)
            target = max(1, int(duration * 16000))
            x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, target, endpoint=False)
            samples = np.interp(x_new, x_old, samples.astype(np.float32)).astype(np.int16)
        self._buffer.extend(samples.tobytes())
        frame_bytes = 1280 * 2  # 80 ms at 16 kHz
        while len(self._buffer) >= frame_bytes:
            frame = np.frombuffer(bytes(self._buffer[:frame_bytes]), dtype=np.int16)
            del self._buffer[:frame_bytes]
            scores = self._model.predict(frame)
            if any(float(score) >= self.threshold for score in scores.values()):
                logger.info("wake word detected: %s", scores)
                self.trigger()
                if hasattr(self._model, "reset"):
                    self._model.reset()
                break


class SherpaKwsDetector(BaseWakeDetector):
    """Offline "Beacon" wake word via a long-lived sherpa-onnx helper process.

    The helper (/data/grok-spot/kws_worker.py) runs under the glibc Python in
    /data/grok-spot/glibc-py, reads raw 16 kHz mono int16 PCM on stdin and prints
    one JSON line {"keyword": ...} per detection. Raw mic frames are pushed here
    straight from the capture thread (before the echo-guard mute), so the wake
    word is heard even while the speaker is playing and the uplink is muted.
    Only BEACON / HEY_BEACON detections fire; other model keywords are ignored.
    """

    name = "sherpa_kws"
    GLIBC = "/data/grok-spot/glibc-py"

    def __init__(
        self,
        worker: str = "/data/grok-spot/kws_worker.py",
        model_dir: str = "/data/grok-spot/models/kws-gigaspeech-3.3m",
        threshold: float = DEFAULT_KWS_THRESHOLD,
        score: float = DEFAULT_KWS_SCORE,
        cooldown: float = 0.8,
    ):
        super().__init__()
        import queue as _queue

        self.worker = worker
        self.model_dir = model_dir
        self.threshold = threshold
        self.score = score
        self.cooldown = cooldown
        self._queue: "_queue.Queue[bytes]" = _queue.Queue(maxsize=50)
        self._proc = None
        self._threads: list[threading.Thread] = []
        self._last_hit = 0.0
        self._hits = 0
        self.ready = False
        self.attached = False

    def _command(self) -> list[str]:
        root = f"{self.GLIBC}/root"
        lib = f"{root}/usr/lib/aarch64-linux-gnu"
        return [
            f"{lib}/ld-linux-aarch64.so.1",
            "--library-path", lib,
            f"{root}/usr/bin/python3.13",
            "-u", self.worker,
        ]

    def _spawn(self) -> None:
        import os
        import subprocess

        env = dict(os.environ)
        env["NOIC_KWS_MODEL"] = self.model_dir
        env["NOIC_KWS_THRESHOLD"] = str(self.threshold)
        env["NOIC_KWS_SCORE"] = str(self.score)
        env["NOIC_KWS_COOLDOWN"] = str(self.cooldown)
        self._proc = subprocess.Popen(
            self._command(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            env=env,
        )
        logger.info("sherpa_kws worker started (pid=%s, model=%s, threshold=%.2f, score=%.1f)",
                    self._proc.pid, self.model_dir, self.threshold, self.score)

    def start(self) -> None:
        if self._running:
            return
        super().start()
        try:
            self._spawn()
        except Exception as exc:  # noqa: BLE001
            logger.error("sherpa_kws worker failed to start: %s", exc)
            self._proc = None
        for target, name in ((self._writer_loop, "sherpa-kws-writer"), (self._reader_loop, "sherpa-kws-reader")):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        super().stop()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def attach_audio(self, audio) -> bool:
        setter = getattr(audio, "set_raw_listener", None)
        if setter is None:
            return False
        setter(self.push_raw)
        self.attached = True
        return True

    def push_raw(self, pcm16_16k: bytes) -> None:
        """Called from the mic capture thread with raw (pre echo-mute) 16 kHz audio."""
        if not self._running or not pcm16_16k:
            return
        try:
            self._queue.put_nowait(pcm16_16k)
        except Exception:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(pcm16_16k)
            except Exception:
                pass

    def feed_audio(self, pcm16: bytes, sample_rate: int) -> None:
        # When attached to the capture thread the raw 16 kHz stream is used instead.
        if self.attached or not pcm16:
            return
        if sample_rate != 16000:
            samples = np.frombuffer(pcm16, dtype=np.int16)
            if samples.size == 0:
                return
            target = max(1, int(round(samples.size * 16000 / float(sample_rate))))
            x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, target, endpoint=False)
            pcm16 = np.interp(x_new, x_old, samples.astype(np.float32)).astype(np.int16).tobytes()
        self.push_raw(pcm16)

    def _writer_loop(self) -> None:
        import queue as _queue

        while self._running:
            try:
                chunk = self._queue.get(timeout=0.2)
            except _queue.Empty:
                continue
            proc = self._proc
            if proc is None or proc.stdin is None:
                continue
            try:
                proc.stdin.write(chunk)
            except Exception as exc:  # noqa: BLE001
                logger.warning("sherpa_kws worker write failed: %s", exc)
                time.sleep(0.2)

    def _reader_loop(self) -> None:
        import json

        while self._running:
            proc = self._proc
            if proc is None or proc.stdout is None:
                time.sleep(1.0)
                if self._running and self._proc is None:
                    try:
                        self._spawn()
                    except Exception:
                        self._proc = None
                continue
            try:
                line = proc.stdout.readline()
            except Exception:
                line = b""
            if not line:
                if not self._running:
                    break
                logger.warning("sherpa_kws worker exited; restarting")
                self.ready = False
                try:
                    proc.terminate()
                except Exception:
                    pass
                self._proc = None
                time.sleep(1.0)
                try:
                    self._spawn()
                except Exception as exc:  # noqa: BLE001
                    logger.error("sherpa_kws worker restart failed: %s", exc)
                    self._proc = None
                continue
            try:
                msg = json.loads(line.decode("utf-8", "replace").strip() or "{}")
            except Exception:
                continue
            if msg.get("ready"):
                self.ready = True
                logger.info("sherpa_kws worker ready (offline 'Beacon' keyword spotting active)")
                continue
            kw = msg.get("keyword")
            if kw:
                if not is_allowed_kws_keyword(kw):
                    logger.info("ignored keyword '%s' (Beacon-only allow-list)", kw)
                    continue
                self._hits += 1
                self._last_hit = time.monotonic()
                logger.info("wake word detected locally: %s", normalize_kws_keyword(kw))
                self.trigger()


def build_wake_detector(
    backend: str,
    *,
    ptt: bool = False,
    keys: list[str] | None = None,
    openwakeword_cfg: dict | None = None,
    sherpa_cfg: dict | None = None,
) -> BaseWakeDetector:
    mode = (backend or "keyboard").lower()
    if mode in {"sherpa_kws", "sherpa-kws", "sherpa", "kws"}:
        cfg = sherpa_cfg or {}
        return SherpaKwsDetector(
            worker=str(cfg.get("worker") or "/data/grok-spot/kws_worker.py"),
            model_dir=str(cfg.get("model_dir") or "/data/grok-spot/models/kws-gigaspeech-3.3m"),
            threshold=float(cfg.get("threshold") if cfg.get("threshold") is not None else DEFAULT_KWS_THRESHOLD),
            score=float(cfg.get("score") if cfg.get("score") is not None else DEFAULT_KWS_SCORE),
            cooldown=float(cfg.get("cooldown_seconds") or 0.8),
        )
    if mode in {"always_on", "always-on", "always"}:
        return AlwaysOnWakeDetector()
    if mode in {"openwakeword", "oww", "wakeword"}:
        cfg = openwakeword_cfg or {}
        return OpenWakeWordDetector(
            models=list(cfg.get("models") or ["hey_jarvis"]),
            threshold=float(cfg.get("threshold") or 0.5),
            inference_framework=str(cfg.get("inference_framework") or "onnx"),
        )
    return KeyboardWakeDetector(keys=keys, ptt=ptt or mode in {"ptt", "keyboard"})
