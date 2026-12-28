#!/usr/bin/env python3
"""Long-lived offline "Beacon" keyword-spotter worker (sherpa-onnx, glibc Python).

Reads raw 16 kHz mono int16 PCM from stdin, runs the sherpa-onnx Zipformer KWS
model locally, and prints one flushed JSON line {"keyword": "<hit>"} per
detection. A short cooldown after each hit stops one utterance double-firing.
Runs under /data/grok-spot/glibc-py so run_spot.py (Alpine/musl Python) never
has to load sherpa-onnx itself.

Uses a dedicated ``keywords_beacon.txt`` (BEACON / HEY_BEACON only). The model's
stock ``keywords.txt`` is never loaded — ``create_stream()`` would otherwise
keep ALEXA / GO HOME / HELLO WORLD / HEY SIRI active alongside extra keywords.
"""
from __future__ import annotations

import json
import os
import sys
import time

U = "\u2581"
BEACON_KEYWORDS_NAME = "keywords_beacon.txt"
BEACON_KEYWORD_LINES = [
    U + "BE A C ON @BEACON",
    U + "HE Y " + U + "BE A C ON @HEY_BEACON",
]
DEFAULT_THRESHOLD = 0.25
DEFAULT_SCORE = 1.0


def beacon_keywords_path(model_dir: str) -> str:
    return os.path.join(model_dir, BEACON_KEYWORDS_NAME)


def write_beacon_keywords_file(model_dir: str) -> str:
    """Write Beacon-only keywords into the KWS model directory. Never uses keywords.txt."""
    os.makedirs(model_dir, exist_ok=True)
    path = beacon_keywords_path(model_dir)
    content = "\n".join(BEACON_KEYWORD_LINES) + "\n"
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.replace(tmp, path)
    return path


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    sys.path.insert(0, "/data/grok-spot/glibc-py/site")

    import numpy as np  # noqa: E402
    import sherpa_onnx  # noqa: E402

    model_dir = os.environ.get("NOIC_KWS_MODEL", "/data/grok-spot/models/kws-gigaspeech-3.3m")
    threshold = float(os.environ.get("NOIC_KWS_THRESHOLD", str(DEFAULT_THRESHOLD)))
    score = float(os.environ.get("NOIC_KWS_SCORE", str(DEFAULT_SCORE)))
    cooldown_s = float(os.environ.get("NOIC_KWS_COOLDOWN", "0.8"))
    keywords_file = write_beacon_keywords_file(model_dir)
    # Do not pass extra keywords to create_stream() — that *adds* them on top of
    # keywords_file (and used to keep stock ALEXA / HEY SIRI / Grok variants live).
    spotter = sherpa_onnx.KeywordSpotter(
        tokens=model_dir + "/tokens.txt",
        encoder=model_dir + "/encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
        decoder=model_dir + "/decoder-epoch-12-avg-2-chunk-16-left-64.onnx",
        joiner=model_dir + "/joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
        keywords_file=keywords_file,
        num_threads=1,
        keywords_threshold=threshold,
        keywords_score=score,
        provider="cpu",
    )
    stream = spotter.create_stream()
    emit({"ready": True, "threshold": threshold, "score": score, "keywords_file": keywords_file})
    stdin = sys.stdin.buffer
    last_hit = 0.0
    pending = b""
    while True:
        data = stdin.read1(4096) if hasattr(stdin, "read1") else stdin.read(4096)
        if not data:
            break
        pending += data
        n = len(pending) - (len(pending) % 2)
        if n == 0:
            continue
        chunk, pending = pending[:n], pending[n:]
        samples = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
        stream.accept_waveform(16000, samples)
        while spotter.is_ready(stream):
            spotter.decode_stream(stream)
            result = spotter.get_result(stream)
            if result:
                spotter.reset_stream(stream)
                now = time.monotonic()
                if now - last_hit >= cooldown_s:
                    last_hit = now
                    emit({"keyword": result})


if __name__ == "__main__":
    main()
