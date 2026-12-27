from datetime import date
from pathlib import Path

from grok_spot.memory import MemoryStore
from grok_spot.people import PeopleStore, parse_event_date, slugify
from grok_spot.tools import ToolRegistry
from grok_spot.tasks import TaskEngine


def _store(tmp_path: Path) -> tuple[PeopleStore, MemoryStore]:
    memory = MemoryStore(tmp_path / "grok-spot.db", markdown_path=tmp_path / "MEMORY.md")
    people = PeopleStore(tmp_path / "people", memory=memory, friend_mode_default=True)
    return people, memory


def test_slugify_and_folder_layout(tmp_path: Path) -> None:
    assert slugify("Alice Example") == "alice-example"
    people, memory = _store(tmp_path)
    try:
        profile = people.create_person("Alice", nicknames=["Al"], relationship="roommate", vibe="warm")
        folder = tmp_path / "people" / "alice"
        assert folder.is_dir()
        assert (folder / "profile.md").is_file()
        assert (folder / "likes.md").is_file()
        assert (folder / "voiceprint.json").is_file() is False
        people.add_item("alice", "likes", "espresso")
        people.add_item("alice", "dislikes", "cilantro")
        people.add_item("alice", "favorites", "jazz")
        people.add_item("alice", "schedules", "piano Tuesday 4pm")
        people.add_item("alice", "birthdays_holidays", "Birthday: March 3")
        people.add_item("alice", "personal_details", "night owl")
        folder_data = people.read_folder("alice")
        assert folder_data["display_name"] == "Alice"
        assert "espresso" in folder_data["categories"]["likes"]
        assert people.resolve("Al").slug == "alice"
        summary = memory.prompt_summary()
        assert "Alice" in summary
        assert "espresso" in memory.recall_memory("espresso", person_name="Alice")["facts"][0]["content"]
        assert profile.friend_mode is True
    finally:
        memory.close()


def test_sync_from_existing_sqlite_people(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "grok-spot.db")
    try:
        memory.upsert_person("Bob", notes="likes tea", relationship="housemate", nickname="Bobby")
        memory.remember_fact("Bob drinks tea at 10pm", category="likes", person_name="Bob")
        people = PeopleStore(tmp_path / "people", memory=memory)
        result = people.sync_from_memory()
        assert "bob" in result["created"]
        folder = people.read_folder("bob")
        assert folder["display_name"] == "Bob"
        assert any("tea" in item.lower() for item in folder["categories"]["likes"])
        assert people.resolve("Bobby") is not None
        # Second sync must not wipe or duplicate the folder.
        people.sync_from_memory()
        assert len(people.list_profiles()) == 1
    finally:
        memory.close()


def test_upcoming_birthdays_and_schedules(tmp_path: Path) -> None:
    people, memory = _store(tmp_path)
    try:
        people.create_person("Alice")
        today = date(2026, 12, 27)
        people.add_item("alice", "birthdays_holidays", "Birthday: December 28")
        people.add_item("alice", "birthdays_holidays", "Holiday: January 2")
        people.add_item("alice", "schedules", "Dentist 2026-12-27")
        people.add_item("alice", "schedules", "far-away trip 2027-06-01")
        upcoming = people.upcoming(days=14, today=today)
        labels = [item.label for item in upcoming]
        assert any("December 28" in label for label in labels)
        assert any("Dentist" in label for label in labels)
        assert any("January 2" in label for label in labels)
        assert not any("2027-06-01" in label for label in labels)
        assert parse_event_date("March 3", today=date(2026, 3, 1)).month == 3
        ctx = people.friend_context("alice", today=today)
        assert "Alice" in ctx
        assert "Friend mode is on" in ctx
        people.update_profile("alice", friend_mode=False)
        quiet = people.friend_context("alice", today=today)
        assert "Friend mode is on" not in quiet
        assert "Alice" in quiet
    finally:
        memory.close()


def test_delete_person_and_voiceprint(tmp_path: Path) -> None:
    people, memory = _store(tmp_path)
    try:
        people.create_person("Bob")
        people.save_voiceprint("bob", {"embeddings": [[0.1, 0.2], [0.2, 0.1]], "centroid": [0.15, 0.15]})
        assert people.voiceprint_path("bob").is_file()
        people.delete_voiceprint("bob")
        assert people.voiceprint_path("bob").is_file() is False
        people.delete_person("bob")
        assert people.resolve("Bob") is None
        assert memory.find_person("Bob") is None
    finally:
        memory.close()


def test_voice_tools_use_fictional_names(tmp_path: Path) -> None:
    people, memory = _store(tmp_path)
    tasks = TaskEngine(tmp_path / "grok-spot.db")
    try:
        registry = ToolRegistry(memory, tasks, people=people, speaker_id=None)
        created = registry.execute("upsert_person", {"name": "Alice", "notes": "likes espresso"})
        assert created["name"] == "Alice"
        listed = registry.execute("inspect_person_folder", {})
        assert any(p["display_name"] == "Alice" for p in listed["people"])
        registry.execute(
            "update_person_folder",
            {"name": "Alice", "category": "likes", "action": "add", "item": "oat lattes"},
        )
        folder = registry.execute("inspect_person_folder", {"name": "Alice"})
        assert "oat lattes" in folder["categories"]["likes"]
        names = {tool["name"] for tool in registry.function_schemas() if tool.get("name")}
        assert "start_voice_enrollment" in names
        assert "set_active_speaker" in names
        enroll = registry.execute("start_voice_enrollment", {"name": "Alice"})
        assert enroll["ok"] is True
        assert enroll["enrolled"] is False
    finally:
        tasks.close()
        memory.close()
