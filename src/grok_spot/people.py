"""Per-person friend folders under ``people/<slug>/``.

Each household member gets a human-readable directory of Markdown files
(likes, dislikes, schedules, favorites, birthdays & holidays, personal
details) plus a numerical ``voiceprint.json``. SQLite ``MemoryStore`` and
``MEMORY.md`` stay the runtime twin — folders never replace them.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Iterable

from grok_spot.memory import MemoryStore, Person, utcnow

logger = logging.getLogger("grok_spot.people")

CATEGORIES = (
    "likes",
    "dislikes",
    "schedules",
    "favorites",
    "birthdays_holidays",
    "personal_details",
)

CATEGORY_FILES: dict[str, str] = {
    "likes": "likes.md",
    "dislikes": "dislikes.md",
    "schedules": "schedules.md",
    "favorites": "favorites.md",
    "birthdays_holidays": "birthdays-holidays.md",
    "personal_details": "personal-details.md",
}

CATEGORY_TITLES: dict[str, str] = {
    "likes": "Likes",
    "dislikes": "Dislikes",
    "schedules": "Schedules",
    "favorites": "Favorites",
    "birthdays_holidays": "Birthdays & holidays",
    "personal_details": "Personal details",
}

# Map free-text / SQLite fact categories onto a folder file.
FACT_CATEGORY_ALIASES: dict[str, str] = {
    "like": "likes",
    "likes": "likes",
    "preference": "likes",
    "preferences": "likes",
    "dislike": "dislikes",
    "dislikes": "dislikes",
    "schedule": "schedules",
    "schedules": "schedules",
    "favorite": "favorites",
    "favorites": "favorites",
    "birthday": "birthdays_holidays",
    "birthdays": "birthdays_holidays",
    "holiday": "birthdays_holidays",
    "holidays": "birthdays_holidays",
    "birthdays_holidays": "birthdays_holidays",
    "personal": "personal_details",
    "personal_details": "personal_details",
    "details": "personal_details",
}

PROFILE_FIELDS = (
    "display_name",
    "nicknames",
    "relationship",
    "friend_mode",
    "vibe",
    "voice_enrolled",
    "voice_samples",
    "last_seen",
    "sqlite_id",
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_BULLET_RE = re.compile(r"^[-*+]\s+(.*)$")
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MDY = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b")
_MONTHS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
_NAMED_DATE = re.compile(
    r"\b(" + "|".join(_MONTHS) + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?\b",
    re.I,
)
_DAY_MONTH = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(_MONTHS) + r")\.?(?:,?\s*(\d{4}))?\b",
    re.I,
)


def slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", (name or "").strip().lower()).strip("-")
    return slug or "person"


def normalize_category(name: str | None) -> str | None:
    if not name:
        return None
    key = str(name).strip().lower().replace("-", "_").replace(" ", "_")
    if key in CATEGORY_FILES:
        return key
    return FACT_CATEGORY_ALIASES.get(key)


def _truthy(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_bool(value: str | None, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    return _truthy(value, default)


@dataclass
class PersonProfile:
    slug: str
    display_name: str
    nicknames: list[str] = field(default_factory=list)
    relationship: str | None = None
    friend_mode: bool = True
    vibe: str | None = None
    voice_enrolled: bool = False
    voice_samples: int = 0
    last_seen: str | None = None
    sqlite_id: int | None = None
    folder: Path | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "display_name": self.display_name,
            "nicknames": list(self.nicknames),
            "relationship": self.relationship,
            "friend_mode": self.friend_mode,
            "vibe": self.vibe,
            "voice_enrolled": self.voice_enrolled,
            "voice_samples": self.voice_samples,
            "last_seen": self.last_seen,
            "sqlite_id": self.sqlite_id,
        }


@dataclass
class UpcomingItem:
    slug: str
    display_name: str
    date: date
    label: str
    source: str
    days_away: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "display_name": self.display_name,
            "date": self.date.isoformat(),
            "label": self.label,
            "source": self.source,
            "days_away": self.days_away,
        }


class PeopleStore:
    """Create, read, and update ``people/<slug>/`` folders."""

    def __init__(
        self,
        people_dir: str | Path,
        memory: MemoryStore | None = None,
        *,
        friend_mode_default: bool = True,
        upcoming_days: int = 14,
    ):
        self.people_dir = Path(people_dir)
        self.memory = memory
        self.friend_mode_default = bool(friend_mode_default)
        self.upcoming_days = int(upcoming_days)
        self.people_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ paths
    def person_dir(self, slug: str) -> Path:
        return self.people_dir / slugify(slug)

    def profile_path(self, slug: str) -> Path:
        return self.person_dir(slug) / "profile.md"

    def voiceprint_path(self, slug: str) -> Path:
        return self.person_dir(slug) / "voiceprint.json"

    def category_path(self, slug: str, category: str) -> Path:
        key = normalize_category(category)
        if key is None:
            raise ValueError(f"unknown category '{category}'")
        return self.person_dir(slug) / CATEGORY_FILES[key]

    # ------------------------------------------------------------------ resolve
    def resolve(self, query: str | None) -> PersonProfile | None:
        if not query:
            return None
        needle = query.strip()
        if not needle:
            return None
        slug = slugify(needle)
        if self.profile_path(slug).is_file():
            return self.read_profile(slug)
        lowered = needle.lower()
        for profile in self.list_profiles():
            names = [profile.display_name, profile.slug, *profile.nicknames]
            if any(lowered == item.lower() or lowered in item.lower() for item in names if item):
                return profile
        return None

    def unique_slug(self, name: str) -> str:
        base = slugify(name)
        slug = base
        n = 2
        needle = name.strip().lower()
        while self.person_dir(slug).exists():
            path = self.profile_path(slug)
            if path.is_file():
                existing = self.read_profile(slug)
                if existing.display_name.lower() == needle:
                    return slug
            else:
                return slug
            slug = f"{base}-{n}"
            n += 1
        return slug

    # ------------------------------------------------------------------ CRUD
    def create_person(
        self,
        name: str,
        *,
        nicknames: Iterable[str] | None = None,
        relationship: str | None = None,
        friend_mode: bool | None = None,
        vibe: str | None = None,
        notes: str | None = None,
    ) -> PersonProfile:
        display = name.strip()
        if not display:
            raise ValueError("person name is required")
        existing = self.resolve(display)
        if existing:
            return self.update_profile(
                existing.slug,
                nicknames=list(nicknames) if nicknames is not None else None,
                relationship=relationship,
                friend_mode=friend_mode,
                vibe=vibe,
            )
        slug = self.unique_slug(display)
        sqlite_id = None
        if self.memory:
            created = self.memory.upsert_person(
                display,
                notes=notes,
                nickname=(list(nicknames)[0] if nicknames else None),
                aliases=list(nicknames) if nicknames else None,
                relationship=relationship,
            )
            sqlite_id = int(created["id"])
        profile = PersonProfile(
            slug=slug,
            display_name=display,
            nicknames=[n.strip() for n in (nicknames or []) if str(n).strip()],
            relationship=relationship,
            friend_mode=self.friend_mode_default if friend_mode is None else bool(friend_mode),
            vibe=vibe,
            sqlite_id=sqlite_id,
        )
        self._write_skeleton(profile)
        if notes:
            self.add_item(slug, "personal_details", notes)
        return self.read_profile(slug)

    def ensure_person(self, name: str, *, person: Person | None = None) -> PersonProfile:
        found = self.resolve(name)
        if found:
            return found
        if person is None and self.memory:
            person = self.memory.find_person(name)
        nicknames = list(person.aliases) if person else []
        if person and person.nickname and person.nickname not in nicknames:
            nicknames.insert(0, person.nickname)
        profile = self.create_person(
            name,
            nicknames=nicknames,
            relationship=person.relationship if person else None,
            notes=person.notes if person else None,
        )
        if person and person.last_seen:
            self.update_profile(profile.slug, last_seen=person.last_seen)
            profile = self.read_profile(profile.slug)
        return profile

    def list_profiles(self) -> list[PersonProfile]:
        if not self.people_dir.is_dir():
            return []
        profiles: list[PersonProfile] = []
        for child in sorted(self.people_dir.iterdir(), key=lambda p: p.name):
            if child.is_dir() and (child / "profile.md").is_file():
                try:
                    profiles.append(self.read_profile(child.name))
                except Exception:
                    logger.debug("skip unreadable person folder %s", child, exc_info=True)
        return profiles

    def list_summaries(self, *, active_slug: str | None = None) -> list[dict[str, Any]]:
        rows = []
        for profile in self.list_profiles():
            item = profile.as_dict()
            item["voiceprint"] = self.voiceprint_path(profile.slug).is_file()
            item["active"] = bool(active_slug) and profile.slug == active_slug
            rows.append(item)
        return rows

    def read_folder(self, slug: str) -> dict[str, Any]:
        profile = self.read_profile(slug)
        payload = profile.as_dict()
        payload["folder"] = str(self.person_dir(profile.slug))
        payload["voiceprint"] = self.load_voiceprint(profile.slug)
        payload["categories"] = {key: self.list_items(profile.slug, key) for key in CATEGORIES}
        payload["upcoming"] = [item.as_dict() for item in self.upcoming_for(profile.slug)]
        return payload

    def delete_person(self, slug: str, *, wipe_memory: bool = True) -> dict[str, Any]:
        profile = self.resolve(slug)
        if profile is None:
            return {"ok": False, "error": "person not found"}
        folder = self.person_dir(profile.slug)
        if folder.is_dir():
            for child in sorted(folder.rglob("*"), reverse=True):
                if child.is_file():
                    child.unlink()
                elif child.is_dir():
                    child.rmdir()
            try:
                folder.rmdir()
            except OSError:
                pass
        if wipe_memory and self.memory:
            self.memory.delete_person(profile.display_name)
        return {"ok": True, "slug": profile.slug, "display_name": profile.display_name}

    # ------------------------------------------------------------------ profile
    def read_profile(self, slug: str) -> PersonProfile:
        slug = slugify(slug)
        path = self.profile_path(slug)
        if not path.is_file():
            raise FileNotFoundError(f"no profile for '{slug}'")
        fields: dict[str, str] = {}
        display = slug
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("# "):
                display = line[2:].strip() or display
                continue
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            key = key.strip().lower().lstrip("-").strip()
            fields[key] = value.strip()
        nicknames_raw = fields.get("nicknames") or ""
        nicknames = [part.strip() for part in nicknames_raw.split(",") if part.strip()]
        sqlite_raw = fields.get("sqlite_id") or ""
        samples_raw = fields.get("voice_samples") or "0"
        return PersonProfile(
            slug=slug,
            display_name=fields.get("display_name") or display,
            nicknames=nicknames,
            relationship=fields.get("relationship") or None,
            friend_mode=_parse_bool(fields.get("friend_mode"), self.friend_mode_default),
            vibe=fields.get("vibe") or None,
            voice_enrolled=_parse_bool(fields.get("voice_enrolled"), False),
            voice_samples=int(samples_raw) if str(samples_raw).isdigit() else 0,
            last_seen=fields.get("last_seen") or None,
            sqlite_id=int(sqlite_raw) if str(sqlite_raw).isdigit() else None,
            folder=self.person_dir(slug),
        )

    def update_profile(self, slug: str, **kwargs: Any) -> PersonProfile:
        profile = self.read_profile(slug)
        if "display_name" in kwargs and kwargs["display_name"]:
            profile.display_name = str(kwargs["display_name"]).strip()
        if "nicknames" in kwargs and kwargs["nicknames"] is not None:
            if isinstance(kwargs["nicknames"], str):
                profile.nicknames = [p.strip() for p in kwargs["nicknames"].split(",") if p.strip()]
            else:
                profile.nicknames = [str(n).strip() for n in kwargs["nicknames"] if str(n).strip()]
        if "relationship" in kwargs and kwargs["relationship"] is not None:
            profile.relationship = str(kwargs["relationship"]) or None
        if "friend_mode" in kwargs and kwargs["friend_mode"] is not None:
            profile.friend_mode = _truthy(kwargs["friend_mode"], profile.friend_mode)
        if "vibe" in kwargs and kwargs["vibe"] is not None:
            profile.vibe = str(kwargs["vibe"]) or None
        if "voice_enrolled" in kwargs and kwargs["voice_enrolled"] is not None:
            profile.voice_enrolled = _truthy(kwargs["voice_enrolled"], False)
        if "voice_samples" in kwargs and kwargs["voice_samples"] is not None:
            profile.voice_samples = int(kwargs["voice_samples"])
        if "last_seen" in kwargs:
            profile.last_seen = kwargs["last_seen"]
        if "sqlite_id" in kwargs and kwargs["sqlite_id"] is not None:
            profile.sqlite_id = int(kwargs["sqlite_id"])
        self._write_profile(profile)
        if self.memory:
            self.memory.upsert_person(
                profile.display_name,
                nickname=profile.nicknames[0] if profile.nicknames else None,
                aliases=profile.nicknames,
                relationship=profile.relationship,
            )
        return self.read_profile(profile.slug)

    def touch(self, slug: str, when: str | None = None) -> PersonProfile:
        return self.update_profile(slug, last_seen=when or utcnow())

    # ------------------------------------------------------------------ items
    def list_items(self, slug: str, category: str) -> list[str]:
        path = self.category_path(slug, category)
        if not path.is_file():
            return []
        items: list[str] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            match = _BULLET_RE.match(raw.strip())
            if match:
                text = match.group(1).strip()
                if text:
                    items.append(text)
        return items

    def add_item(self, slug: str, category: str, item: str) -> dict[str, Any]:
        text = item.strip()
        if not text:
            raise ValueError("item text is required")
        profile = self.read_profile(slug)
        items = self.list_items(profile.slug, category)
        if text not in items:
            items.append(text)
            self._write_items(profile.slug, category, items)
            self._sync_fact(profile, category, text, remove=False)
        return {"ok": True, "slug": profile.slug, "category": normalize_category(category), "items": items}

    def remove_item(self, slug: str, category: str, item: str) -> dict[str, Any]:
        profile = self.read_profile(slug)
        needle = item.strip().lower()
        items = self.list_items(profile.slug, category)
        kept: list[str] = []
        removed: list[str] = []
        for entry in items:
            if needle and (entry.lower() == needle or needle in entry.lower()):
                removed.append(entry)
            else:
                kept.append(entry)
        if removed:
            self._write_items(profile.slug, category, kept)
            for entry in removed:
                self._sync_fact(profile, category, entry, remove=True)
        return {
            "ok": True,
            "slug": profile.slug,
            "category": normalize_category(category),
            "removed": removed,
            "items": kept,
        }

    def update_item(self, slug: str, category: str, old_item: str, new_item: str) -> dict[str, Any]:
        self.remove_item(slug, category, old_item)
        return self.add_item(slug, category, new_item)

    def apply_category_action(
        self,
        slug: str,
        *,
        category: str | None = None,
        action: str = "add",
        item: str | None = None,
        old_item: str | None = None,
        friend_mode: bool | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        act = (action or "add").strip().lower()
        if act in {"friend_mode", "set_friend_mode", "toggle_friend_mode"}:
            value = friend_mode if friend_mode is not None else extra.get("value")
            if value is None and item is not None:
                value = item
            profile = self.update_profile(slug, friend_mode=_truthy(value, True))
            return {"ok": True, "slug": profile.slug, "friend_mode": profile.friend_mode, "profile": profile.as_dict()}
        if act in {"vibe", "set_vibe"}:
            profile = self.update_profile(slug, vibe=item or extra.get("vibe"))
            return {"ok": True, "slug": profile.slug, "vibe": profile.vibe}
        if not category:
            raise ValueError("category is required")
        if act in {"add", "create"}:
            if not item:
                raise ValueError("item is required")
            return self.add_item(slug, category, item)
        if act in {"remove", "delete", "forget"}:
            if not item:
                raise ValueError("item is required")
            return self.remove_item(slug, category, item)
        if act in {"update", "replace"}:
            if not new_item_text(item, extra) or not (old_item or item):
                raise ValueError("old_item and item are required to update")
            return self.update_item(slug, category, old_item or item or "", new_item_text(item, extra))
        raise ValueError(f"unknown action '{action}'")

    # ------------------------------------------------------------------ voiceprint
    def load_voiceprint(self, slug: str) -> dict[str, Any] | None:
        path = self.voiceprint_path(slugify(slug))
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        return data

    def save_voiceprint(self, slug: str, payload: dict[str, Any]) -> dict[str, Any]:
        profile = self.read_profile(slug)
        folder = self.person_dir(profile.slug)
        folder.mkdir(parents=True, exist_ok=True)
        body = dict(payload)
        body.setdefault("version", 1)
        body["updated_at"] = utcnow()
        # Never persist raw audio — only numerical vectors.
        body.pop("pcm", None)
        body.pop("audio", None)
        body.pop("wav", None)
        path = self.voiceprint_path(profile.slug)
        path.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        samples = body.get("embeddings") or body.get("vectors") or []
        count = len(samples) if isinstance(samples, list) else int(body.get("sample_count") or 0)
        self.update_profile(profile.slug, voice_enrolled=True, voice_samples=count)
        return body

    def delete_voiceprint(self, slug: str) -> dict[str, Any]:
        profile = self.read_profile(slug)
        path = self.voiceprint_path(profile.slug)
        existed = path.is_file()
        if existed:
            path.unlink()
        self.update_profile(profile.slug, voice_enrolled=False, voice_samples=0)
        return {"ok": True, "slug": profile.slug, "deleted": existed}

    def enrolled_voiceprints(self) -> dict[str, list[list[float]]]:
        enrolled: dict[str, list[list[float]]] = {}
        for profile in self.list_profiles():
            data = self.load_voiceprint(profile.slug)
            if not data:
                continue
            vectors = data.get("embeddings") or data.get("vectors")
            centroid = data.get("centroid")
            items: list[list[float]] = []
            if isinstance(vectors, list):
                for vec in vectors:
                    if isinstance(vec, list) and vec:
                        items.append([float(x) for x in vec])
            if not items and isinstance(centroid, list) and centroid:
                items.append([float(x) for x in centroid])
            if items:
                enrolled[profile.slug] = items
        return enrolled

    # ------------------------------------------------------------------ upcoming
    def upcoming(self, *, days: int | None = None, today: date | None = None) -> list[UpcomingItem]:
        window = self.upcoming_days if days is None else int(days)
        now = today or date.today()
        hits: list[UpcomingItem] = []
        for profile in self.list_profiles():
            hits.extend(self.upcoming_for(profile.slug, days=window, today=now, profile=profile))
        hits.sort(key=lambda item: (item.days_away, item.display_name.lower()))
        return hits

    def upcoming_for(
        self,
        slug: str,
        *,
        days: int | None = None,
        today: date | None = None,
        profile: PersonProfile | None = None,
    ) -> list[UpcomingItem]:
        profile = profile or self.read_profile(slug)
        window = self.upcoming_days if days is None else int(days)
        now = today or date.today()
        hits: list[UpcomingItem] = []
        for source in ("birthdays_holidays", "schedules"):
            for item in self.list_items(profile.slug, source):
                parsed = parse_event_date(item, today=now)
                if parsed is None:
                    continue
                delta = (parsed - now).days
                if 0 <= delta <= window:
                    hits.append(
                        UpcomingItem(
                            slug=profile.slug,
                            display_name=profile.display_name,
                            date=parsed,
                            label=item,
                            source=source,
                            days_away=delta,
                        )
                    )
        hits.sort(key=lambda item: item.days_away)
        return hits

    # ------------------------------------------------------------------ friend context
    def friend_context(
        self,
        slug: str | None,
        *,
        global_friend_mode: bool = True,
        today: date | None = None,
    ) -> str:
        if not slug:
            return ""
        try:
            profile = self.read_profile(slug)
        except FileNotFoundError:
            return ""
        friend_on = bool(profile.friend_mode) if profile.friend_mode is not None else global_friend_mode
        if not friend_on:
            bits = [f"You are currently speaking with {profile.display_name}."]
            if profile.relationship:
                bits.append(f"Relationship: {profile.relationship}.")
            return " ".join(bits)

        lines = [
            f"You are currently talking with {profile.display_name}.",
        ]
        if profile.nicknames:
            lines.append("They also go by: " + ", ".join(profile.nicknames) + ".")
        if profile.relationship:
            lines.append(f"Relationship: {profile.relationship}.")
        if profile.vibe:
            lines.append(f"Preferred conversational vibe: {profile.vibe}.")
        lines.append(
            "Friend mode is on. Talk with them like a close friend who genuinely knows them, "
            "while still respecting the chosen persona. Bring up upcoming dates naturally when it fits. "
            "Do not announce that you are reading a profile."
        )
        for key in CATEGORIES:
            items = self.list_items(profile.slug, key)
            if not items:
                continue
            title = CATEGORY_TITLES[key]
            preview = "; ".join(items[:8])
            if len(preview) > 220:
                preview = preview[:217] + "..."
            lines.append(f"{title}: {preview}")
        upcoming = self.upcoming_for(profile.slug, today=today)
        if upcoming:
            bits = []
            for item in upcoming[:5]:
                when = "today" if item.days_away == 0 else ("tomorrow" if item.days_away == 1 else f"in {item.days_away} days")
                bits.append(f"{item.label} ({when})")
            lines.append("Upcoming: " + "; ".join(bits))
        text = "\n".join(lines)
        if len(text) > 1600:
            text = text[:1597] + "..."
        return text

    def inspect(self, slug: str | None = None, *, today: date | None = None) -> dict[str, Any]:
        if slug:
            folder = self.read_folder(slug)
            folder["friend_context"] = self.friend_context(folder["slug"], today=today)
            return folder
        return {
            "people": self.list_summaries(),
            "upcoming": [item.as_dict() for item in self.upcoming(today=today)],
        }

    # ------------------------------------------------------------------ memory sync
    def sync_from_memory(self) -> dict[str, Any]:
        """Create folders for SQLite people that do not have one yet. Never deletes."""
        if self.memory is None:
            return {"ok": True, "created": []}
        created: list[str] = []
        for person in self.memory.list_people():
            before = {p.slug for p in self.list_profiles()}
            profile = self.ensure_person(person.name, person=person)
            if profile.slug not in before:
                created.append(profile.slug)
                self._seed_from_facts(profile, person)
        return {"ok": True, "created": created}

    def _seed_from_facts(self, profile: PersonProfile, person: Person) -> None:
        if self.memory is None:
            return
        recalled = self.memory.recall_memory("", person_name=person.name, limit=40)
        for fact in recalled.get("facts") or []:
            category = normalize_category(fact.get("category"))
            content = str(fact.get("content") or "").strip()
            if category and content:
                existing = self.list_items(profile.slug, category)
                if content not in existing:
                    existing.append(content)
                    self._write_items(profile.slug, category, existing)

    def _sync_fact(self, profile: PersonProfile, category: str, content: str, *, remove: bool) -> None:
        if self.memory is None:
            return
        key = normalize_category(category) or category
        if remove:
            recalled = self.memory.recall_memory(content, person_name=profile.display_name, limit=20)
            for fact in recalled.get("facts") or []:
                if str(fact.get("content") or "").strip() == content.strip():
                    self.memory.forget_fact(fact["id"])
            return
        recalled = self.memory.recall_memory(content, person_name=profile.display_name, limit=20)
        for fact in recalled.get("facts") or []:
            if str(fact.get("content") or "").strip() == content.strip():
                return
        self.memory.remember_fact(content, category=key, person_name=profile.display_name)

    # ------------------------------------------------------------------ writers
    def _write_skeleton(self, profile: PersonProfile) -> None:
        folder = self.person_dir(profile.slug)
        folder.mkdir(parents=True, exist_ok=True)
        self._write_profile(profile)
        for key, filename in CATEGORY_FILES.items():
            path = folder / filename
            if not path.exists():
                path.write_text(f"# {CATEGORY_TITLES[key]}\n\n", encoding="utf-8")

    def _write_profile(self, profile: PersonProfile) -> None:
        folder = self.person_dir(profile.slug)
        folder.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# {profile.display_name}",
            "",
            f"display_name: {profile.display_name}",
            f"nicknames: {', '.join(profile.nicknames)}",
            f"relationship: {profile.relationship or ''}",
            f"friend_mode: {'true' if profile.friend_mode else 'false'}",
            f"vibe: {profile.vibe or ''}",
            f"voice_enrolled: {'true' if profile.voice_enrolled else 'false'}",
            f"voice_samples: {int(profile.voice_samples)}",
            f"last_seen: {profile.last_seen or ''}",
            f"sqlite_id: {profile.sqlite_id if profile.sqlite_id is not None else ''}",
            "",
        ]
        self.profile_path(profile.slug).write_text("\n".join(lines), encoding="utf-8")

    def _write_items(self, slug: str, category: str, items: list[str]) -> None:
        key = normalize_category(category)
        if key is None:
            raise ValueError(f"unknown category '{category}'")
        path = self.category_path(slug, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        body = [f"# {CATEGORY_TITLES[key]}", ""]
        for item in items:
            body.append(f"- {item}")
        if items:
            body.append("")
        path.write_text("\n".join(body), encoding="utf-8")


def new_item_text(item: str | None, extra: dict[str, Any]) -> str:
    return str(extra.get("new_item") or extra.get("value") or item or "").strip()


def parse_event_date(text: str, *, today: date | None = None) -> date | None:
    """Best-effort date from a markdown bullet (ISO, Month D, D Month, MM-DD)."""
    now = today or date.today()
    blob = (text or "").strip()
    if not blob:
        return None
    match = _ISO_DATE.search(blob)
    if match:
        year, month, day = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        return _safe_date(year, month, day)
    match = _NAMED_DATE.search(blob)
    if match:
        month = _MONTHS[match.group(1).lower()]
        day = int(match.group(2))
        year = int(match.group(3)) if match.group(3) else None
        return _annual_or_absolute(month, day, year, now)
    match = _DAY_MONTH.search(blob)
    if match:
        day = int(match.group(1))
        month = _MONTHS[match.group(2).lower()]
        year = int(match.group(3)) if match.group(3) else None
        return _annual_or_absolute(month, day, year, now)
    match = _MDY.search(blob)
    if match:
        a, b = int(match.group(1)), int(match.group(2))
        year_raw = match.group(3)
        if a > 12 and b <= 12:
            day, month = a, b
        elif b > 12 and a <= 12:
            month, day = a, b
        else:
            month, day = a, b  # MM-DD
        year = None
        if year_raw:
            year = int(year_raw)
            if year < 100:
                year += 2000
        return _annual_or_absolute(month, day, year, now)
    return None


def _annual_or_absolute(month: int, day: int, year: int | None, today: date) -> date | None:
    if year is not None:
        parsed = _safe_date(year, month, day)
        if parsed is None:
            return None
        if parsed < today:
            # Past dated event: treat as recurring anniversary if it is within the year.
            nxt = _safe_date(today.year, month, day)
            if nxt is None:
                return None
            if nxt < today:
                nxt = _safe_date(today.year + 1, month, day)
            return nxt
        return parsed
    parsed = _safe_date(today.year, month, day)
    if parsed is None:
        return None
    if parsed < today:
        parsed = _safe_date(today.year + 1, month, day)
    return parsed


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def compact_upcoming_line(items: Iterable[UpcomingItem]) -> str:
    bits = []
    for item in items:
        when = "today" if item.days_away == 0 else ("tomorrow" if item.days_away == 1 else f"in {item.days_away} days")
        bits.append(f"{item.display_name}: {item.label} ({when})")
    return "; ".join(bits)
