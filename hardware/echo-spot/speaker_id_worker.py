#!/usr/bin/env python3
"""Long-lived offline speaker-embedding worker (sherpa-onnx, glibc Python).

Reads one JSON line per request on stdin and prints one flushed JSON line on
stdout. Uses sherpa-onnx SpeakerEmbeddingExtractor (and SpeakerEmbeddingManager
for optional in-process search). Runs under /data/grok-spot/glibc-py so
run_spot.py (Alpine/musl Python) never has to load sherpa-onnx itself.

Never writes raw audio to disk. PCM arrives as base64 in the request and is
discarded after the embedding is computed.
"""
import base64
import json
import os
import sys

sys.path.insert(0, "/data/grok-spot/glibc-py/site")

import numpy as np  # noqa: E402
import sherpa_onnx  # noqa: E402

MODEL = os.environ.get(
    "NOIC_SPEAKER_MODEL",
    "/data/grok-spot/models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx",
)
THREADS = int(os.environ.get("NOIC_SPEAKER_THREADS", "1"))


def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def pcm_from_msg(msg):
    raw = msg.get("pcm16_b64") or ""
    if not raw:
        return None, int(msg.get("sample_rate") or 16000)
    data = base64.b64decode(raw)
    samples = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    rate = int(msg.get("sample_rate") or 16000)
    return samples, rate


def embed(extractor, samples, sample_rate):
    if samples is None or samples.size == 0:
        return None
    stream = extractor.create_stream()
    stream.accept_waveform(sample_rate, samples)
    stream.input_finished()
    if not extractor.is_ready(stream):
        return None
    vector = extractor.compute(stream)
    if vector is None:
        return None
    return [float(x) for x in vector]


def search(extractor, samples, sample_rate, speakers, threshold):
    query = embed(extractor, samples, sample_rate)
    if query is None:
        return None, None
    dim = extractor.dim
    manager = sherpa_onnx.SpeakerEmbeddingManager(dim)
    for name, vectors in (speakers or {}).items():
        if not isinstance(vectors, list) or not vectors:
            continue
        added = False
        for vec in vectors:
            if not isinstance(vec, list) or len(vec) != dim:
                continue
            arr = np.asarray(vec, dtype=np.float32)
            if not added:
                manager.add(str(name), arr)
                added = True
            else:
                adder = getattr(manager, "add", None)
                if adder is not None:
                    try:
                        manager.add(str(name), arr)
                    except Exception:
                        break
        if not added:
            continue
    hit = manager.search(np.asarray(query, dtype=np.float32), threshold)
    return query, hit


def main():
    config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
        model=MODEL,
        num_threads=THREADS,
        provider="cpu",
    )
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
    emit({"ready": True, "dim": int(extractor.dim), "model": MODEL})
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            emit({"ok": False, "error": "invalid json"})
            continue
        op = str(msg.get("op") or msg.get("cmd") or "embed").lower()
        if op in {"ping", "ready"}:
            emit({"ok": True, "ready": True, "dim": int(extractor.dim)})
            continue
        samples, rate = pcm_from_msg(msg)
        if op == "search":
            query, hit = search(
                extractor,
                samples,
                rate,
                msg.get("speakers") or {},
                float(msg.get("threshold") or 0.60),
            )
            emit(
                {
                    "ok": query is not None,
                    "embedding": query,
                    "match": hit,
                    "threshold": float(msg.get("threshold") or 0.60),
                }
            )
            continue
        vector = embed(extractor, samples, rate)
        emit({"ok": vector is not None, "embedding": vector, "dim": None if vector is None else len(vector)})


if __name__ == "__main__":
    main()
