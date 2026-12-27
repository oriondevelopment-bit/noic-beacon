"""Local spoken + on-screen reminders for NOIC Beacon.

Reminders persist as JSON in the data directory (chmod 600) so they keep
firing when Wi-Fi drops. Recurring schedules (daily, weekdays, weekly,
monthly) and a built-in monthly hardware-refresh reminder are first-class.

When a reminder fires the daemon plays a gentle chime, speaks the text, and
paints a high-contrast 480×480 card until the person confirms or snoozes.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger("grok_spot.reminders")

REMINDERS_FILENAME = "reminders.json"
HW_REFRESH_ID = "monthly-hardware-refresh"
HW_REFRESH_HOUR = 11
HW_REFRESH_MINUTE = 0
HW_REFRESH_DAY = 1
DEFAULT_SNOOZE_MINUTES = 12
FILE_MODE = 0o600

HW_REFRESH_TEXT = (
    "Please unplug this Beacon's power for about 10 seconds, then plug it back in. "
    "That refreshes the older Echo hardware and lets it check for updates."
)
HW_REFRESH_TITLE = "Monthly hardware refresh"

PRESETS: dict[str, dict[str, Any]] = {
    "pills": {
        "id": "preset-pills",
        "title": "Pills",
        "text": "Time to take your pills.",
        "schedule": {"kind": "daily", "hour": 8, "minute": 0},
    },
    "blood_pressure": {
        "id": "preset-blood-pressure",
        "title": "Blood pressure",
        "text": "Time to check your blood pressure.",
        "schedule": {"kind": "daily", "hour": 9, "minute": 0},
    },
    "call_family": {
        "id": "preset-call-family",
        "title": "Call family",
        "text": "Time to call family.",
        "schedule": {"kind": "weekly", "weekdays": [6], "hour": 14, "minute": 0},
    },
}

WEEKDAY_NAMES = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
WEEKDAY_ALIASES = {
    "mon": 0,
    "tue": 1,
    "tues": 1,
    "wed": 2,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
    "weekday": "weekdays",
    "weekdays": "weekdays",
    "weekend": "weekend",
    "weekends": "weekend",
}
WEEKDAYS_ONLY = [0, 1, 2, 3, 4]
WEEKEND = [5, 6]

ClockFn = Callable[[], datetime]


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def local_now() -> datetime:
    return datetime.now().astimezone().replace(microsecond=0)


def iso(ts: datetime | None = None) -> str:
    value = ts or utcnow()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def secure_chmod(path: Path, mode: int = FILE_MODE) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        logger.debug("could not chmod %s %s", oct(mode), path)


def default_reminders_path(data_dir: Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir) / REMINDERS_FILENAME
    return Path.home() / ".local" / "share" / "grok-spot" / REMINDERS_FILENAME


def normalize_weekday(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = int(value)
        if 0 <= number <= 6:
            return number
        if 1 <= number <= 7:
            return number % 7
        return None
    text = str(value).strip().lower()
    if text.isdigit():
        return normalize_weekday(int(text))
    if text in WEEKDAY_ALIASES and isinstance(WEEKDAY_ALIASES[text], int):
        return int(WEEKDAY_ALIASES[text])
    for index, name in enumerate(WEEKDAY_NAMES):
        if text == name or text == name[:3]:
            return index
    return None


def normalize_weekdays(values: Any) -> list[int]:
    if values is None or values == "":
        return []
    if isinstance(values, str):
        lowered = values.strip().lower()
        if lowered in {"weekdays", "weekday"}:
            return list(WEEKDAYS_ONLY)
        if lowered in {"weekend", "weekends"}:
            return list(WEEKEND)
        values = [part.strip() for part in values.replace(";", ",").split(",") if part.strip()]
    if not isinstance(values, (list, tuple)):
        values = [values]
    out: list[int] = []
    for item in values:
        if isinstance(item, str) and item.strip().lower() in {"weekdays", "weekday"}:
            for day in WEEKDAYS_ONLY:
                if day not in out:
                    out.append(day)
            continue
        if isinstance(item, str) and item.strip().lower() in {"weekend", "weekends"}:
            for day in WEEKEND:
                if day not in out:
                    out.append(day)
            continue
        day = normalize_weekday(item)
        if day is not None and day not in out:
            out.append(day)
    return sorted(out)


def parse_hour_minute(hour: Any = None, minute: Any = None, time_text: str | None = None) -> tuple[int, int]:
    if time_text:
        text = str(time_text).strip().lower().replace(" ", "")
        am = text.endswith("am")
        pm = text.endswith("pm")
        text = text.replace("am", "").replace("pm", "")
        if ":" in text:
            left, right = text.split(":", 1)
        else:
            left, right = text, "0"
        try:
            hour_i = int(left)
            minute_i = int("".join(ch for ch in right if ch.isdigit()) or "0")
        except ValueError as exc:
            raise ValueError(f"invalid time '{time_text}'") from exc
        if am or pm:
            if hour_i == 12:
                hour_i = 0
            if pm:
                hour_i += 12
        return hour_i % 24, max(0, min(59, minute_i))
    try:
        hour_i = int(hour if hour not in (None, "") else 9)
        minute_i = int(minute if minute not in (None, "") else 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("hour and minute must be numbers") from exc
    return hour_i % 24, max(0, min(59, minute_i))


def normalize_schedule(raw: dict[str, Any] | None, *, due_at: str | None = None) -> dict[str, Any]:
    data = dict(raw or {})
    kind = str(data.get("kind") or data.get("repeat") or data.get("type") or "").strip().lower()
    if not kind:
        kind = "once" if due_at else "daily"
    aliases = {
        "one_off": "once",
        "one-off": "once",
        "onetime": "once",
        "one_time": "once",
        "single": "once",
        "at": "once",
        "everyday": "daily",
        "every_day": "daily",
        "day": "daily",
        "weekly": "weekly",
        "every_week": "weekly",
        "week": "weekly",
        "weekdays": "weekdays",
        "weekday": "weekdays",
        "monthly": "monthly",
        "every_month": "monthly",
        "month": "monthly",
    }
    kind = aliases.get(kind, kind)
    if kind not in {"once", "daily", "weekly", "weekdays", "monthly"}:
        raise ValueError(f"unknown reminder schedule '{kind}'")
    hour, minute = parse_hour_minute(data.get("hour"), data.get("minute"), data.get("time"))
    schedule: dict[str, Any] = {"kind": kind, "hour": hour, "minute": minute}
    if kind == "once":
        when = due_at or data.get("due_at") or data.get("at")
        if when:
            parsed = parse_iso(str(when))
            if parsed is None:
                raise ValueError("due_at must be an ISO-8601 timestamp")
            schedule["due_at"] = iso(parsed)
        else:
            now = local_now()
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now:
                candidate = candidate + timedelta(days=1)
            schedule["due_at"] = iso(candidate.astimezone(timezone.utc))
    if kind in {"weekly", "weekdays"}:
        days = normalize_weekdays(data.get("weekdays") if data.get("weekdays") is not None else data.get("weekday"))
        if kind == "weekdays" and not days:
            days = list(WEEKDAYS_ONLY)
        if kind == "weekly" and not days:
            raw_day = data.get("day")
            days = normalize_weekdays(raw_day if raw_day is not None else 0)
        if not days:
            raise ValueError("weekly reminders need at least one weekday")
        schedule["weekdays"] = days
        schedule["kind"] = "weekly" if kind == "weekly" else "weekdays"
    if kind == "monthly":
        try:
            day = int(data.get("day") if data.get("day") not in (None, "") else data.get("day_of_month") or 1)
        except (TypeError, ValueError) as exc:
            raise ValueError("monthly reminders need a day of the month") from exc
        schedule["day"] = max(1, min(28, day))
    return schedule


def _at_local(now: datetime, hour: int, minute: int, *, day: int | None = None) -> datetime:
    current = now.astimezone() if now.tzinfo else now.replace(tzinfo=timezone.utc).astimezone()
    year, month = current.year, current.month
    if day is None:
        day = current.day
    try:
        stamp = current.replace(year=year, month=month, day=day, hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        stamp = current.replace(day=28, hour=hour, minute=minute, second=0, microsecond=0)
    return stamp


def next_fire_at(schedule: dict[str, Any], *, now: datetime | None = None, after: datetime | None = None) -> datetime:
    current = after or now or local_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    local = current.astimezone()
    kind = str(schedule.get("kind") or "once")
    hour = int(schedule.get("hour") or 0)
    minute = int(schedule.get("minute") or 0)
    if kind == "once":
        due = parse_iso(str(schedule.get("due_at") or ""))
        if due is None:
            due = _at_local(local, hour, minute)
            if due <= local:
                due = due + timedelta(days=1)
        return due.astimezone(timezone.utc)
    if kind == "daily":
        candidate = _at_local(local, hour, minute)
        if candidate <= local:
            candidate = candidate + timedelta(days=1)
        return candidate.astimezone(timezone.utc)
    if kind in {"weekly", "weekdays"}:
        days = list(schedule.get("weekdays") or (WEEKDAYS_ONLY if kind == "weekdays" else [0]))
        for offset in range(0, 8):
            day = local + timedelta(days=offset)
            if int(day.weekday()) not in days:
                continue
            candidate = _at_local(day, hour, minute)
            if candidate <= local:
                continue
            return candidate.astimezone(timezone.utc)
        raise ValueError("could not compute next weekly fire time")
    if kind == "monthly":
        day_n = int(schedule.get("day") or 1)
        candidate = _at_local(local, hour, minute, day=day_n)
        if candidate <= local:
            month = local.month + 1
            year = local.year
            if month > 12:
                month = 1
                year += 1
            candidate = candidate.replace(year=year, month=month, day=day_n)
        return candidate.astimezone(timezone.utc)
    raise ValueError(f"unknown reminder schedule '{kind}'")


def hardware_refresh_record(*, enabled: bool = True, now: datetime | None = None) -> dict[str, Any]:
    schedule = {
        "kind": "monthly",
        "day": HW_REFRESH_DAY,
        "hour": HW_REFRESH_HOUR,
        "minute": HW_REFRESH_MINUTE,
    }
    created = iso(now or utcnow())
    return {
        "id": HW_REFRESH_ID,
        "title": HW_REFRESH_TITLE,
        "text": HW_REFRESH_TEXT,
        "enabled": bool(enabled),
        "builtin": True,
        "status": "open",
        "schedule": schedule,
        "next_fire_at": iso(next_fire_at(schedule, now=now)),
        "snooze_until": None,
        "last_fired_at": None,
        "created_at": created,
        "updated_at": created,
        "preset": None,
    }


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def public_reminder(row: dict[str, Any]) -> dict[str, Any]:
    schedule = dict(row.get("schedule") or {})
    weekdays = schedule.get("weekdays")
    weekday_labels = [WEEKDAY_NAMES[int(d)].title() for d in weekdays] if isinstance(weekdays, list) else []
    return {
        "id": row.get("id"),
        "title": row.get("title") or "",
        "text": row.get("text") or "",
        "enabled": bool(row.get("enabled", True)),
        "builtin": bool(row.get("builtin")),
        "status": row.get("status") or "open",
        "schedule": schedule,
        "schedule_kind": schedule.get("kind"),
        "weekday_labels": weekday_labels,
        "next_fire_at": row.get("next_fire_at"),
        "snooze_until": row.get("snooze_until"),
        "last_fired_at": row.get("last_fired_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "preset": row.get("preset"),
        "hardware_refresh": row.get("id") == HW_REFRESH_ID,
    }


# High-contrast 480×480 card geometry (circular panel; keep copy in the inner disc).
CARD_SIZE = 480
DONE_HIT = (70, 330, 230, 410)
SNOOZE_HIT = (250, 330, 410, 410)


def reminder_hit_test(x: int, y: int) -> str | None:
    def inside(rect: tuple[int, int, int, int]) -> bool:
        x0, y0, x1, y1 = rect
        return x0 <= x <= x1 and y0 <= y <= y1

    if inside(DONE_HIT):
        return "done"
    if inside(SNOOZE_HIT):
        return "snooze"
    return None


def wrap_words(text: str, width: int) -> list[str]:
    words = str(text or "").split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if len(trial) <= width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines[:8]


def draw_reminder_card(pygame: Any, surface: Any, reminder: dict[str, Any], *, size: int = CARD_SIZE) -> None:
    """Paint a large-type, high-contrast reminder card onto a pygame surface."""
    bg = (8, 12, 18)
    ink = (248, 252, 255)
    dim = (186, 198, 210)
    cyan = (20, 220, 255)
    live = (70, 200, 138)
    warn = (255, 176, 32)
    surface.fill((0, 0, 0, 0) if hasattr(surface, "fill") else bg)
    cx = cy = size // 2
    pygame.draw.circle(surface, bg, (cx, cy), size // 2 - 2)
    pygame.draw.circle(surface, cyan, (cx, cy), size // 2 - 8, 6)
    title = str(reminder.get("title") or "Reminder")
    body = str(reminder.get("text") or "")
    try:
        title_font = pygame.font.SysFont("dejavusans", 36, bold=True)
        body_font = pygame.font.SysFont("dejavusans", 28, bold=True)
        btn_font = pygame.font.SysFont("dejavusans", 22, bold=True)
        small = pygame.font.SysFont("dejavusans", 16)
    except Exception:
        title_font = pygame.font.Font(None, 36)
        body_font = pygame.font.Font(None, 28)
        btn_font = pygame.font.Font(None, 22)
        small = pygame.font.Font(None, 16)
    title_s = title_font.render(title[:32], True, cyan)
    surface.blit(title_s, title_s.get_rect(center=(cx, 92)))
    y = 140
    for line in wrap_words(body, 22):
        rendered = body_font.render(line, True, ink)
        surface.blit(rendered, rendered.get_rect(center=(cx, y)))
        y += 36
        if y > 300:
            break
    hint = small.render("Say “I took them” or tap Done", True, dim)
    surface.blit(hint, hint.get_rect(center=(cx, 318)))
    done_rect = pygame.Rect(*_xywh(DONE_HIT))
    snooze_rect = pygame.Rect(*_xywh(SNOOZE_HIT))
    pygame.draw.rect(surface, live, done_rect, border_radius=22)
    pygame.draw.rect(surface, warn, snooze_rect, border_radius=22)
    done_s = btn_font.render("Done", True, (8, 12, 18))
    snooze_s = btn_font.render("Snooze 12 min", True, (8, 12, 18))
    surface.blit(done_s, done_s.get_rect(center=done_rect.center))
    surface.blit(snooze_s, snooze_s.get_rect(center=snooze_rect.center))


def _xywh(rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = rect
    return x0, y0, x1 - x0, y1 - y0


class ReminderStore:
    """JSON-backed reminder store. Seeds the monthly hardware-refresh reminder once."""

    def __init__(self, path: str | Path | None = None, *, clock: ClockFn | None = None):
        self.path = Path(path) if path else default_reminders_path()
        self.clock = clock or utcnow
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        self._load()
        self.seed_hardware_refresh()

    def close(self) -> None:
        return None

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("could not read reminders file %s", self.path)
            return
        rows: list[Any]
        if isinstance(raw, dict) and isinstance(raw.get("reminders"), list):
            rows = raw["reminders"]
        elif isinstance(raw, list):
            rows = raw
        else:
            rows = []
        for row in rows:
            if isinstance(row, dict) and row.get("id"):
                self._items[str(row["id"])] = row

    def _dump(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updated_at": iso(self.clock()),
            "reminders": [self._items[key] for key in sorted(self._items)],
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        secure_chmod(tmp)
        tmp.replace(self.path)
        secure_chmod(self.path)

    def seed_hardware_refresh(self, *, enabled: bool = True) -> dict[str, Any]:
        with self._lock:
            existing = self._items.get(HW_REFRESH_ID)
            if existing:
                return public_reminder(existing)
            row = hardware_refresh_record(enabled=enabled, now=self.clock())
            self._items[HW_REFRESH_ID] = row
            self._dump()
            return public_reminder(row)

    def set_hardware_refresh_enabled(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            row = self._items.get(HW_REFRESH_ID) or hardware_refresh_record(enabled=enabled, now=self.clock())
            row["enabled"] = bool(enabled)
            if enabled and row.get("status") in {"done", "disabled"}:
                row["status"] = "open"
                row["next_fire_at"] = iso(next_fire_at(row["schedule"], now=self.clock()))
            row["updated_at"] = iso(self.clock())
            self._items[HW_REFRESH_ID] = row
            self._dump()
            return public_reminder(row)

    def hardware_refresh_enabled(self) -> bool:
        row = self._items.get(HW_REFRESH_ID)
        return bool(row and row.get("enabled", True))

    def list_reminders(self, *, include_disabled: bool = True, include_done: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            rows = [public_reminder(item) for item in self._items.values()]
        if not include_disabled:
            rows = [row for row in rows if row.get("enabled")]
        if not include_done:
            rows = [row for row in rows if row.get("status") not in {"done"}]
        rows.sort(key=lambda row: (row.get("next_fire_at") or "", row.get("id") or ""))
        return rows

    def get(self, reminder_id: str | int) -> dict[str, Any] | None:
        row = self._resolve(str(reminder_id))
        return public_reminder(row) if row else None

    def add(
        self,
        text: str,
        *,
        title: str | None = None,
        due_at_iso: str | None = None,
        schedule: dict[str, Any] | None = None,
        preset: str | None = None,
        enabled: bool = True,
        reminder_id: str | None = None,
    ) -> dict[str, Any]:
        if preset:
            spec = PRESETS.get(str(preset).strip().lower().replace(" ", "_").replace("-", "_"))
            if spec is None:
                raise ValueError(f"unknown reminder preset '{preset}'")
            text = text or str(spec["text"])
            title = title or str(spec["title"])
            schedule = schedule or dict(spec["schedule"])
            reminder_id = reminder_id or str(spec.get("id") or "") or None
        body = str(text or "").strip()
        if not body:
            raise ValueError("reminder text is required")
        normalized = normalize_schedule(schedule, due_at=due_at_iso)
        now = self.clock()
        ident = str(reminder_id or _new_id())
        with self._lock:
            if ident in self._items and ident != HW_REFRESH_ID:
                ident = _new_id()
            row = {
                "id": ident,
                "title": str(title or body.split(".")[0][:40]),
                "text": body,
                "enabled": bool(enabled),
                "builtin": ident == HW_REFRESH_ID,
                "status": "open",
                "schedule": normalized,
                "next_fire_at": iso(next_fire_at(normalized, now=now)),
                "snooze_until": None,
                "last_fired_at": None,
                "created_at": iso(now),
                "updated_at": iso(now),
                "preset": preset,
            }
            self._items[ident] = row
            self._dump()
            return public_reminder(row)

    def update(self, reminder_id: str | int, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            row = self._resolve_locked(str(reminder_id))
            if row is None:
                return {"ok": False, "error": f"reminder {reminder_id} not found"}
            if "text" in patch and patch["text"]:
                row["text"] = str(patch["text"]).strip()
            if "title" in patch and patch["title"]:
                row["title"] = str(patch["title"]).strip()
            if "enabled" in patch:
                row["enabled"] = bool(patch["enabled"])
            if patch.get("schedule") or patch.get("due_at_iso") or patch.get("kind"):
                incoming = dict(patch.get("schedule") or {})
                if patch.get("kind"):
                    incoming["kind"] = patch["kind"]
                for key in ("hour", "minute", "time", "weekdays", "weekday", "day"):
                    if key in patch:
                        incoming[key] = patch[key]
                row["schedule"] = normalize_schedule(incoming, due_at=patch.get("due_at_iso"))
                row["next_fire_at"] = iso(next_fire_at(row["schedule"], now=self.clock()))
                row["status"] = "open"
            row["updated_at"] = iso(self.clock())
            self._dump()
            return {"ok": True, "reminder": public_reminder(row)}

    def complete(self, reminder_id: str | int) -> dict[str, Any]:
        with self._lock:
            row = self._resolve_locked(str(reminder_id))
            if row is None:
                return {"ok": False, "error": f"reminder {reminder_id} not found"}
            kind = str((row.get("schedule") or {}).get("kind") or "once")
            now = self.clock()
            row["last_fired_at"] = iso(now)
            row["snooze_until"] = None
            row["updated_at"] = iso(now)
            if kind == "once":
                row["status"] = "done"
                row["enabled"] = False if not row.get("builtin") else row.get("enabled", True)
            else:
                row["status"] = "open"
                row["next_fire_at"] = iso(next_fire_at(row["schedule"], now=now, after=now + timedelta(seconds=1)))
            self._dump()
            return {"ok": True, "reminder": public_reminder(row)}

    def snooze(self, reminder_id: str | int, minutes: int | None = None) -> dict[str, Any]:
        with self._lock:
            row = self._resolve_locked(str(reminder_id))
            if row is None:
                return {"ok": False, "error": f"reminder {reminder_id} not found"}
            mins = int(minutes if minutes not in (None, "") else DEFAULT_SNOOZE_MINUTES)
            if mins <= 0:
                mins = DEFAULT_SNOOZE_MINUTES
            until = self.clock()
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            until = until + timedelta(minutes=mins)
            row["status"] = "open"
            row["enabled"] = True
            row["snooze_until"] = iso(until)
            row["next_fire_at"] = iso(until)
            row["updated_at"] = iso(self.clock())
            self._dump()
            return {"ok": True, "reminder": public_reminder(row), "snooze_minutes": mins}

    def delete(self, reminder_id: str | int) -> dict[str, Any]:
        with self._lock:
            row = self._resolve_locked(str(reminder_id))
            if row is None:
                return {"ok": False, "error": f"reminder {reminder_id} not found"}
            if row.get("id") == HW_REFRESH_ID:
                row["enabled"] = False
                row["status"] = "disabled"
                row["updated_at"] = iso(self.clock())
                self._dump()
                return {"ok": True, "disabled": True, "reminder": public_reminder(row)}
            ident = str(row["id"])
            del self._items[ident]
            self._dump()
            return {"ok": True, "deleted": ident}

    def due(self, now: datetime | None = None) -> list[dict[str, Any]]:
        current = now or self.clock()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        current = current.astimezone(timezone.utc)
        due: list[dict[str, Any]] = []
        with self._lock:
            for row in self._items.values():
                if not row.get("enabled", True):
                    continue
                if row.get("status") not in {"open", "firing"}:
                    continue
                stamp = parse_iso(str(row.get("snooze_until") or row.get("next_fire_at") or ""))
                if stamp is None:
                    continue
                if stamp.astimezone(timezone.utc) <= current:
                    due.append(public_reminder(row))
        return due

    def mark_firing(self, reminder_id: str | int) -> dict[str, Any] | None:
        with self._lock:
            row = self._resolve_locked(str(reminder_id))
            if row is None:
                return None
            row["status"] = "firing"
            row["last_fired_at"] = iso(self.clock())
            row["updated_at"] = iso(self.clock())
            self._dump()
            return public_reminder(row)

    def firing(self) -> list[dict[str, Any]]:
        with self._lock:
            return [public_reminder(row) for row in self._items.values() if row.get("status") == "firing"]

    def _resolve(self, reminder_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._resolve_locked(reminder_id)

    def _resolve_locked(self, reminder_id: str) -> dict[str, Any] | None:
        raw = str(reminder_id).strip()
        if raw in self._items:
            return self._items[raw]
        lowered = raw.lower()
        for row in self._items.values():
            if str(row.get("id") or "").lower() == lowered:
                return row
            if str(row.get("title") or "").lower() == lowered:
                return row
            if str(row.get("preset") or "").lower() == lowered:
                return row
        return None

    def handle_api(self, method: str, route: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        path = route.rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]
        # ["api", "reminders", ...]
        rest = parts[2:] if len(parts) >= 2 else []
        if method in {"GET", "HEAD"} and not rest:
            return 200, {
                "ok": True,
                "reminders": self.list_reminders(),
                "presets": [
                    {"id": key, "title": spec["title"], "text": spec["text"]}
                    for key, spec in PRESETS.items()
                ],
                "hardware_refresh": self.get(HW_REFRESH_ID),
                "hardware_refresh_enabled": self.hardware_refresh_enabled(),
                "firing": self.firing(),
            }
        if method == "POST" and not rest:
            try:
                reminder = self.add(
                    str(body.get("text") or ""),
                    title=body.get("title"),
                    due_at_iso=body.get("due_at_iso") or body.get("due_at"),
                    schedule=body.get("schedule") if isinstance(body.get("schedule"), dict) else None,
                    preset=body.get("preset"),
                    enabled=bool(body.get("enabled", True)),
                )
            except ValueError as exc:
                return 400, {"ok": False, "error": str(exc)}
            return 200, {"ok": True, "reminder": reminder}
        if rest and rest[0] == "hardware-refresh":
            if method in {"GET", "HEAD"}:
                return 200, {"ok": True, "reminder": self.get(HW_REFRESH_ID), "enabled": self.hardware_refresh_enabled()}
            if method == "POST":
                enabled = bool(body.get("enabled", True))
                return 200, {"ok": True, "reminder": self.set_hardware_refresh_enabled(enabled)}
        if not rest:
            return 405, {"ok": False, "error": "method not allowed"}
        ident = rest[0]
        action = rest[1] if len(rest) > 1 else None
        if method in {"GET", "HEAD"} and action is None:
            row = self.get(ident)
            if row is None:
                return 404, {"ok": False, "error": "reminder not found"}
            return 200, {"ok": True, "reminder": row}
        if method == "POST" and action == "complete":
            result = self.complete(ident)
            code = 200 if result.get("ok") else 404
            return code, result
        if method == "POST" and action == "snooze":
            result = self.snooze(ident, body.get("minutes"))
            code = 200 if result.get("ok") else 404
            return code, result
        if method in {"POST", "PUT", "PATCH"} and action is None:
            result = self.update(ident, body)
            code = 200 if result.get("ok") else 404
            return code, result
        if method == "DELETE" and action is None:
            result = self.delete(ident)
            code = 200 if result.get("ok") else 404
            return code, result
        return 404, {"ok": False, "error": "not found"}


class ReminderScheduler:
    """Polls the store and fires callbacks when reminders become due."""

    def __init__(
        self,
        store: ReminderStore,
        *,
        interval_seconds: float = 1.0,
        on_fire: Callable[[dict[str, Any]], None] | None = None,
        clock: ClockFn | None = None,
    ):
        self.store = store
        self.interval_seconds = interval_seconds
        self.on_fire = on_fire
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.fired: list[dict[str, Any]] = []

    def tick(self, now: datetime | None = None) -> list[dict[str, Any]]:
        due = self.store.due(now or self.clock())
        fired: list[dict[str, Any]] = []
        already = {item.get("id") for item in self.store.firing()}
        for reminder in due:
            ident = reminder.get("id")
            if ident in already and reminder.get("status") == "firing":
                continue
            marked = self.store.mark_firing(str(ident))
            item = marked or reminder
            fired.append(item)
            self.fired.append(item)
            if self.on_fire:
                try:
                    self.on_fire(item)
                except Exception:
                    logger.debug("reminder on_fire failed", exc_info=True)
        return fired

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="grok-spot-reminders", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logger.debug("reminder scheduler tick failed", exc_info=True)
            self._stop.wait(self.interval_seconds)
