#!/usr/bin/env python3
"""Long-lived offline "Grok" keyword-spotter worker (sherpa-onnx, glibc Python).

Reads raw 16 kHz mono int16 PCM from stdin, runs the sherpa-onnx Zipformer KWS
model locally, and prints one flushed JSON line {"keyword": "<hit>"} per
detection. A short cooldown after each hit stops one utterance double-firing.
Runs under /data/grok-spot/glibc-py so run_spot.py (Alpine/musl Python) never
has to load sherpa-onnx itself.
"""
import json
import os
import sys
import time

sys.path.insert(0, "/data/grok-spot/glibc-py/site")

import numpy as np  # noqa: E402
import sherpa_onnx  # noqa: E402

MODEL_DIR = os.environ.get("NOIC_KWS_MODEL", "/data/grok-spot/models/kws-gigaspeech-3.3m")
THRESHOLD = float(os.environ.get("NOIC_KWS_THRESHOLD", "0.20"))
SCORE = float(os.environ.get("NOIC_KWS_SCORE", "1.5"))
COOLDOWN_S = float(os.environ.get("NOIC_KWS_COOLDOWN", "0.8"))
U = "\u2581"
KEYWORDS = "/".join([
    U + "G RO CK @GROCK",
    U + "G RO K @GROK",
    U + "G RO C @GROC",
    U + "HE Y " + U + "G RO CK @HEY_GROCK",
    U + "HE Y " + U + "G RO K @HEY_GROK",
])


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main():
    spotter = sherpa_onnx.KeywordSpotter(
        tokens=MODEL_DIR + "/tokens.txt",
        encoder=MODEL_DIR + "/encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
        decoder=MODEL_DIR + "/decoder-epoch-12-avg-2-chunk-16-left-64.onnx",
        joiner=MODEL_DIR + "/joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx",
        keywords_file=MODEL_DIR + "/keywords.txt",
        num_threads=1,
        keywords_threshold=THRESHOLD,
        keywords_score=SCORE,
        provider="cpu",
    )
    stream = spotter.create_stream(KEYWORDS)
    emit({"ready": True, "threshold": THRESHOLD, "score": SCORE})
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
                if now - last_hit >= COOLDOWN_S:
                    last_hit = now
                    emit({"keyword": result})


if __name__ == "__main__":
    main()
