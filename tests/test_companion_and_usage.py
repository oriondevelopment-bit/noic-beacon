import logging
import sys
import types
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from grok_spot.companion import CompanionHub, CompanionServer
from grok_spot.usage import UsageTracker, next_reset, previous_reset


def test_companion_step_and_wink() -> None:
    hub = CompanionHub()
    assert hub.hostname == "grok-spot"
    completed: list[str] = []
    hub.on_complete = lambda step: completed.append(step.title)
    hub.push_step("Running tests", status="running")
    snap = hub.snapshot()
    assert snap["companion"]["busy"] is True
    hub.handle_event({"type": "done", "title": "Tests passed"})
    snap = hub.snapshot()
    assert snap["wink"] is True
    assert completed == ["Tests passed"]
    status = hub.handle_event({"type": "nope"})
    assert status["ok"] is False


def test_companion_http_status(tmp_path) -> None:
    hub = CompanionHub()
    hub.push_step("Hello", status="running")
    server = CompanionServer(hub, host="127.0.0.1", port=0, mdns=False)
    server.start()
    try:
        from grok_spot.watcher import get_json, post_json

        url = f"http://127.0.0.1:{server.port}"
        status = get_json(f"{url}/status")
        assert status["companion"]["busy"] is True
        assert status["brightness"] == 200
        assert status["brightness_pct"] == 78
        post_json(f"{url}/companion/complete", {"title": "Done"})
        status = get_json(f"{url}/status")
        assert status["wink"] is True
        health = get_json(f"{url}/health")
        assert health["ok"] is True
        for path in ("/", "/status"):
            req = Request(url + path, method="HEAD")
            with urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                assert resp.read() == b""
    finally:
        server.stop()


def test_mdns_nonunique_name_is_graceful(monkeypatch, caplog) -> None:
    class NonUniqueNameException(Exception):
        def __str__(self) -> str:
            return ""

    class FakeZeroconf:
        def register_service(self, info):
            raise NonUniqueNameException()

        def close(self):
            pass

    class ServiceInfo:
        def __init__(self, *args, **kwargs):
            pass

    fake = types.ModuleType("zeroconf")
    fake.ServiceInfo = ServiceInfo
    fake.Zeroconf = FakeZeroconf
    fake.NonUniqueNameException = NonUniqueNameException
    monkeypatch.setitem(sys.modules, "zeroconf", fake)

    hub = CompanionHub()
    server = CompanionServer(hub, host="127.0.0.1", port=0, mdns=False)
    server.port = 8742
    with caplog.at_level(logging.DEBUG):
        server._register_mdns()
    assert server._zeroconf is not None
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)
    assert any("already registered" in rec.getMessage() for rec in caplog.records)


def test_usage_reset_math(tmp_path) -> None:
    now = datetime(2026, 12, 26, tzinfo=timezone.utc)
    nxt = next_reset(now, reset_day=1)
    assert nxt.month == 1 and nxt.year == 2027
    prev = previous_reset(now, reset_day=1)
    assert prev.month == 12 and prev.day == 1
    tracker = UsageTracker(tmp_path / "usage.json", allowance_minutes=100, reset_day=1)
    tracker.add_minutes(12.5)
    snap = tracker.snapshot(now)
    assert snap.used_minutes == 12.5
    assert snap.remaining_minutes == 87.5
    assert 0 < snap.fraction_used < 1
