"""Local spoken reminders, monthly hardware refresh, voice tools, REST."""

from __future__ import annotations

import json
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

from grok_spot.memory import MemoryStore
from grok_spot.reminders import (
    HW_REFRESH_DAY,
    HW_REFRESH_HOUR,
    HW_REFRESH_ID,
    HW_REFRESH_MINUTE,
    ReminderScheduler,
    ReminderStore,
    next_fire_at,
    reminder_hit_test,
)
from grok_spot.tasks import TaskEngine
from grok_spot.tools import ToolRegistry


def test_fresh_store_seeds_monthly_hardware_refresh(tmp_path: Path) -> None:
    path = tmp_path / "reminders.json"
    store = ReminderStore(path)
    rows = store.list_reminders()
    assert any(row["id"] == HW_REFRESH_ID for row in rows)
    hw = store.get(HW_REFRESH_ID)
    assert hw is not None
    assert hw["enabled"] is True
    assert hw["builtin"] is True
    assert hw["schedule"]["kind"] == "monthly"
    assert hw["schedule"]["day"] == HW_REFRESH_DAY
    assert hw["schedule"]["hour"] == HW_REFRESH_HOUR
    assert hw["schedule"]["minute"] == HW_REFRESH_MINUTE
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # Re-open does not duplicate.
    again = ReminderStore(path)
    assert sum(1 for row in again.list_reminders() if row["id"] == HW_REFRESH_ID) == 1


def test_monthly_next_fire_is_first_at_eleven() -> None:
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    nxt = next_fire_at({"kind": "monthly", "day": 1, "hour": 11, "minute": 0}, now=now)
    local = nxt.astimezone()
    assert local.day == 1
    assert local.hour == 11
    assert local.minute == 0
    assert local.month == 1
    assert local.year == 2027


def test_add_complete_snooze_delete_and_presets(tmp_path: Path) -> None:
    store = ReminderStore(tmp_path / "reminders.json")
    pills = store.add("", preset="pills")
    assert "pills" in pills["text"].lower()
    assert pills["schedule"]["kind"] == "daily"
    bp = store.add("", preset="blood_pressure")
    assert "blood pressure" in bp["text"].lower()
    family = store.add("", preset="call_family")
    assert family["schedule"]["kind"] == "weekly"
    once = store.add(
        "One-off stretch",
        schedule={"kind": "once", "hour": 7, "minute": 30},
        due_at_iso="2026-12-28T15:00:00+00:00",
    )
    assert once["schedule"]["kind"] == "once"
    snoozed = store.snooze(pills["id"], 12)
    assert snoozed["ok"] is True
    assert snoozed["snooze_minutes"] == 12
    done = store.complete(once["id"])
    assert done["ok"] is True
    assert done["reminder"]["status"] == "done"
    deleted = store.delete(bp["id"])
    assert deleted["deleted"] == bp["id"]
    disabled = store.delete(HW_REFRESH_ID)
    assert disabled["disabled"] is True
    assert store.hardware_refresh_enabled() is False
    store.set_hardware_refresh_enabled(True)
    assert store.hardware_refresh_enabled() is True


def test_scheduler_fires_due_reminder(tmp_path: Path) -> None:
    clock = {"now": datetime(2026, 12, 27, 8, 0, tzinfo=timezone.utc)}
    store = ReminderStore(tmp_path / "reminders.json", clock=lambda: clock["now"])
    item = store.add("Take evening pills", schedule={"kind": "once", "due_at": "2026-12-27T08:00:00+00:00"})
    fired: list[str] = []
    scheduler = ReminderScheduler(store, on_fire=lambda row: fired.append(row["id"]), clock=lambda: clock["now"])
    assert scheduler.tick()[0]["id"] == item["id"]
    assert fired == [item["id"]]
    assert store.firing()[0]["id"] == item["id"]
    store.complete(item["id"])
    clock["now"] = clock["now"] + timedelta(minutes=1)
    assert scheduler.tick() == []


def test_hit_test_and_api(tmp_path: Path) -> None:
    assert reminder_hit_test(100, 350) == "done"
    assert reminder_hit_test(300, 350) == "snooze"
    assert reminder_hit_test(10, 10) is None
    store = ReminderStore(tmp_path / "reminders.json")
    code, listing = store.handle_api("GET", "/api/reminders", {})
    assert code == 200
    assert listing["hardware_refresh_enabled"] is True
    code, created = store.handle_api("POST", "/api/reminders", {"preset": "pills"})
    assert code == 200
    ident = created["reminder"]["id"]
    code, snoozed = store.handle_api("POST", f"/api/reminders/{ident}/snooze", {"minutes": 15})
    assert code == 200
    code, completed = store.handle_api("POST", f"/api/reminders/{ident}/complete", {})
    assert code == 200
    code, toggled = store.handle_api("POST", "/api/reminders/hardware-refresh", {"enabled": False})
    assert code == 200
    assert store.hardware_refresh_enabled() is False
    raw = json.loads((tmp_path / "reminders.json").read_text(encoding="utf-8"))
    assert "Mom" not in json.dumps(raw)
    assert "password" not in json.dumps(raw).lower()


def test_voice_tools_prefer_reminder_store(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")
    tasks = TaskEngine(tmp_path / "db.sqlite")
    store = ReminderStore(tmp_path / "reminders.json")
    tools = ToolRegistry(memory, tasks, reminders=store)
    added = tools.execute("add_reminder", {"text": "Take morning pills", "schedule_kind": "daily", "hour": 8})
    assert added["text"] == "Take morning pills"
    listed = tools.execute("list_reminders", {})
    assert any(row["id"] == added["id"] for row in listed["reminders"])
    snoozed = tools.execute("snooze_reminder", {"reminder_id": added["id"], "minutes": 12})
    assert snoozed["ok"] is True
    done = tools.execute("complete_reminder", {"reminder_id": added["id"]})
    assert done["ok"] is True
    names = {item["name"] for item in tools.function_schemas()}
    assert {"add_reminder", "list_reminders", "complete_reminder", "snooze_reminder", "delete_reminder"} <= names
    memory.close()
    tasks.close()
