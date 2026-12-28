"""Tool schemas and dispatch for Grok Voice function calls."""

from __future__ import annotations

import json
from typing import Any, Callable

from grok_spot.homeassistant import HomeAssistantClient
from grok_spot.memory import MemoryStore
from grok_spot.people import CATEGORIES, PeopleStore
from grok_spot.smart_home import LocalSmartHome
from grok_spot.smarthome import SmartHomeController
from grok_spot.tasks import TaskEngine
from grok_spot.tv_remote import SamsungTVRemote

ToolHandler = Callable[[dict[str, Any]], Any]


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        payload["required"] = required
    return payload


def function_tool(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "name": name,
        "description": description,
        "parameters": parameters,
    }


def _arg_bool(args: dict[str, Any], key: str, default: bool = True) -> bool:
    if key not in args or args.get(key) is None:
        return default
    value = args.get(key)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class ToolRegistry:
    def __init__(
        self,
        memory: MemoryStore,
        tasks: TaskEngine,
        ha: HomeAssistantClient | None = None,
        smarthome: SmartHomeController | None = None,
        tv: SamsungTVRemote | None = None,
        smart_home: LocalSmartHome | None = None,
        *,
        enable_web_search: bool = True,
        enable_x_search: bool = False,
        people: PeopleStore | None = None,
        speaker_id: Any | None = None,
        reminders: Any | None = None,
        find_device: Any | None = None,
        checkin: Any | None = None,
    ):
        self.memory = memory
        self.tasks = tasks
        self.ha = ha
        self.smarthome = smarthome
        self.tv = tv
        self.smart_home = smart_home
        self.people = people
        self.speaker_id = speaker_id
        self.reminders = reminders
        self.find_device = find_device
        self.checkin = checkin
        self.enable_web_search = enable_web_search
        self.enable_x_search = enable_x_search
        self._handlers: dict[str, ToolHandler] = {}
        self._register_defaults()

    def _register_defaults(self) -> None:
        self._handlers.update(
            {
                "remember_fact": lambda args: self.memory.remember_fact(
                    content=str(args["content"]),
                    category=args.get("category"),
                    person_name=args.get("person_name"),
                    key=args.get("key"),
                ),
                "recall_memory": lambda args: self.memory.recall_memory(
                    query=str(args.get("query") or ""),
                    person_name=args.get("person_name"),
                ),
                "forget_fact": lambda args: self.memory.forget_fact(args["fact_id_or_query"]),
                "upsert_person": lambda args: self._upsert_person(args),
                "list_people": lambda args: {"people": [self.memory._person_dict(p) for p in self.memory.list_people()]},
                "set_timer": lambda args: self.tasks.set_timer(
                    duration_seconds=int(args["duration_seconds"]),
                    label=args.get("label"),
                ),
                "cancel_timer": lambda args: self.tasks.cancel_timer(args["timer_id_or_label"]),
                "list_timers": lambda args: {"timers": self.tasks.list_timers()},
                "add_reminder": lambda args: self._add_reminder(args),
                "list_reminders": lambda args: self._list_reminders(args),
                "complete_reminder": lambda args: self._complete_reminder(args),
                "snooze_reminder": lambda args: self._snooze_reminder(args),
                "delete_reminder": lambda args: self._delete_reminder(args),
                "add_todo": lambda args: self.tasks.add_todo(
                    text=str(args["text"]),
                    person_name=args.get("person_name"),
                ),
                "list_todos": lambda args: {"todos": self.tasks.list_todos(person_name=args.get("person_name"))},
                "complete_todo": lambda args: self.tasks.complete_todo(int(args["todo_id"])),
                "get_current_time": lambda args: self.tasks.get_current_time(),
                "set_active_speaker": lambda args: self._set_active_speaker(args),
                "start_voice_enrollment": lambda args: self._start_voice_enrollment(args),
                "update_person_folder": lambda args: self._update_person_folder(args),
                "inspect_person_folder": lambda args: self._inspect_person_folder(args),
                "forget_person_detail": lambda args: self._forget_person_detail(args),
                "forget_voiceprint": lambda args: self._forget_voiceprint(args),
                "delete_person_folder": lambda args: self._delete_person_folder(args),
                "find_device": lambda args: self._find_device(args),
            }
        )
        if self.ha is not None:
            self._handlers.update(
                {
                    "ha_get_state": lambda args: self.ha.get_state(str(args["entity_id"])),
                    "ha_call_service": lambda args: self.ha.call_service(
                        domain=str(args["domain"]),
                        service=str(args["service"]),
                        entity_id=args.get("entity_id"),
                        data=args.get("data"),
                    ),
                    "ha_list_entities": lambda args: {"entities": self.ha.list_entities(args.get("domain"))},
                }
            )
        if self.smarthome is not None:
            self._handlers.update(
                {
                    "smarthome_list": lambda args: {
                        "devices": [d.as_dict() for d in self.smarthome.list_devices(args.get("kind"))]
                    },
                    "smarthome_get": lambda args: self.smarthome.get_state(str(args["device_id"])),
                    "smarthome_set": lambda args: self.smarthome.set_state(
                        str(args["device_id"]),
                        str(args["action"]),
                        data=args.get("data"),
                    ),
                }
            )
        if self.tv is not None:
            self._handlers.update(
                {
                    "tv_power": lambda args: self.tv.power(str(args.get("action") or "toggle")),
                    "tv_volume": lambda args: self.tv.volume(
                        str(args.get("action") or "up"),
                        steps=int(args.get("steps") or 1),
                    ),
                    "tv_remote": lambda args: self.tv.send_key(
                        str(args.get("command") or args.get("key") or ""),
                        count=int(args.get("count") or 1),
                    ),
                    "tv_launch_app": lambda args: self.tv.launch_app(str(args.get("app") or "")),
                    "tv_type_text": lambda args: self.tv.type_text(
                        str(args.get("text") or args.get("query") or ""),
                        submit=_arg_bool(args, "submit", True),
                    ),
                    "tv_search": lambda args: self.tv.search(
                        str(args.get("query") or args.get("text") or args.get("q") or ""),
                        app=args.get("app") or args.get("target") or args.get("service"),
                        submit=_arg_bool(args, "submit", True),
                    ),
                    "tv_discover": lambda args: self.tv.discover(),
                    "tv_playa_query": lambda args: self.tv.playa_query(
                        str(args.get("query") or ""),
                        action=str(args.get("action") or "watch_memory"),
                    ),
                }
            )
        if self.smart_home is not None:
            self._handlers.update(
                {
                    "control_lights": lambda args: self.smart_home.control_lights(
                        str(args.get("action") or "status"),
                        str(args.get("target") or args.get("name") or "all"),
                        args.get("value", args.get("brightness", args.get("color", args.get("temp")))),
                        brightness=args.get("brightness"),
                        color=args.get("color"),
                        temp=args.get("temp") or args.get("temperature"),
                    ),
                    "control_thermostat": lambda args: self.smart_home.control_thermostat(
                        str(args.get("action") or "status"),
                        temperature=args.get("temperature") if args.get("temperature") is not None else args.get("temp"),
                        mode=args.get("mode"),
                        unit=args.get("unit"),
                    ),
                }
            )

    @property
    def names(self) -> list[str]:
        names = list(self._handlers)
        if self.tv is not None and not self.tv.config.playa_configured:
            names = [name for name in names if name != "tv_playa_query"]
        if self.enable_web_search:
            names.append("web_search")
        if self.enable_x_search:
            names.append("x_search")
        return names

    def session_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        if self.enable_web_search:
            tools.append({"type": "web_search"})
        if self.enable_x_search:
            tools.append({"type": "x_search"})
        tools.extend(self.function_schemas())
        return tools

    def function_schemas(self) -> list[dict[str, Any]]:
        schemas = [
            function_tool(
                "remember_fact",
                "Store a household fact for later recall.",
                _schema(
                    {
                        "content": {"type": "string", "description": "Fact to remember"},
                        "category": {"type": "string", "description": "Optional category such as preference or schedule"},
                        "person_name": {"type": "string", "description": "Optional person this fact is about"},
                    },
                    ["content"],
                ),
            ),
            function_tool(
                "recall_memory",
                "Search household memory for people, facts, and recent session notes.",
                _schema(
                    {
                        "query": {"type": "string"},
                        "person_name": {"type": "string"},
                    },
                    ["query"],
                ),
            ),
            function_tool(
                "forget_fact",
                "Delete a fact by numeric id or by a search query.",
                _schema({"fact_id_or_query": {"type": "string"}}, ["fact_id_or_query"]),
            ),
            function_tool(
                "upsert_person",
                "Create or update a household member.",
                _schema(
                    {
                        "name": {"type": "string"},
                        "notes": {"type": "string"},
                        "preferences": {"type": "string", "description": "Free-text or JSON preferences"},
                    },
                    ["name"],
                ),
            ),
            function_tool("list_people", "List known people in the household.", _schema({})),
            function_tool(
                "set_timer",
                "Start a countdown timer.",
                _schema(
                    {
                        "duration_seconds": {"type": "integer"},
                        "label": {"type": "string"},
                    },
                    ["duration_seconds"],
                ),
            ),
            function_tool(
                "cancel_timer",
                "Cancel an active timer by id or label.",
                _schema({"timer_id_or_label": {"type": "string"}}, ["timer_id_or_label"]),
            ),
            function_tool("list_timers", "List active timers.", _schema({})),
            function_tool(
                "add_reminder",
                "Create a one-off or repeating reminder (pills, blood pressure, calling family). Use schedule_kind daily, weekdays, weekly, or monthly plus a local hour and minute. One-off reminders may use due_at_iso.",
                _schema(
                    {
                        "text": {"type": "string", "description": "What to say when the reminder fires"},
                        "due_at_iso": {"type": "string", "description": "ISO-8601 time for a one-off reminder"},
                        "title": {"type": "string"},
                        "schedule_kind": {
                            "type": "string",
                            "description": "once, daily, weekdays, weekly, or monthly",
                        },
                        "hour": {"type": "integer", "description": "Local hour 0-23"},
                        "minute": {"type": "integer"},
                        "weekdays": {
                            "type": "string",
                            "description": "Comma-separated weekdays (monday, friday) or 'weekdays'",
                        },
                        "day": {"type": "integer", "description": "Day of month for monthly reminders"},
                        "preset": {
                            "type": "string",
                            "description": "pills, blood_pressure, or call_family",
                        },
                    },
                    ["text"],
                ),
            ),
            function_tool("list_reminders", "List reminders, including the next fire time.", _schema({})),
            function_tool(
                "complete_reminder",
                "Mark a reminder done (for example the person said they took their pills).",
                _schema(
                    {
                        "reminder_id": {"type": "string", "description": "Reminder id or title"},
                    },
                    ["reminder_id"],
                ),
            ),
            function_tool(
                "snooze_reminder",
                "Snooze a ringing reminder by a few minutes (default 12).",
                _schema(
                    {
                        "reminder_id": {"type": "string"},
                        "minutes": {"type": "integer"},
                    },
                    ["reminder_id"],
                ),
            ),
            function_tool(
                "delete_reminder",
                "Delete a reminder, or turn off the built-in monthly hardware refresh.",
                _schema({"reminder_id": {"type": "string"}}, ["reminder_id"]),
            ),
            function_tool(
                "find_device",
                "Ring or ping a phone or tablet (Where's my phone? Find my iPhone. Find my iPad) using the family's configured webhook, ntfy, or Pushover alert — never by scraping an Apple password.",
                _schema(
                    {
                        "device": {
                            "type": "string",
                            "description": "phone, iphone, ipad, tablet, or a configured device name",
                        }
                    }
                ),
            ),
            function_tool(
                "add_todo",
                "Add a todo item.",
                _schema(
                    {
                        "text": {"type": "string"},
                        "person_name": {"type": "string"},
                    },
                    ["text"],
                ),
            ),
            function_tool("list_todos", "List open todos.", _schema({})),
            function_tool(
                "complete_todo",
                "Mark a todo complete.",
                _schema({"todo_id": {"type": "integer"}}, ["todo_id"]),
            ),
            function_tool("get_current_time", "Get the current local date and time.", _schema({})),
            function_tool(
                "set_active_speaker",
                "Identify who is speaking, switch the active household member, or introduce someone by name (for example when they say 'it's Alice').",
                _schema(
                    {
                        "name": {"type": "string", "description": "Display name or folder slug of the speaker"},
                    },
                    ["name"],
                ),
            ),
            function_tool(
                "start_voice_enrollment",
                "Start on-device voice enrollment when someone says they want you to remember their voice (for example 'remember my voice, I'm Alex'). Creates their folder if needed and captures a few short speech samples. Never stores raw audio.",
                _schema(
                    {
                        "name": {"type": "string", "description": "Person's name"},
                        "samples": {"type": "integer", "description": "How many short utterances to capture (default 3)"},
                    },
                    ["name"],
                ),
            ),
            function_tool(
                "update_person_folder",
                "Add, update, or remove an item in a person's friend folder, or toggle friend_mode. Categories: likes, dislikes, schedules, favorites, birthdays_holidays, personal_details.",
                _schema(
                    {
                        "name": {"type": "string", "description": "Person name or slug; omit to use the active speaker"},
                        "category": {
                            "type": "string",
                            "description": "likes | dislikes | schedules | favorites | birthdays_holidays | personal_details | friend_mode",
                        },
                        "action": {"type": "string", "description": "add, update, remove, or set_friend_mode"},
                        "item": {"type": "string", "description": "The detail to store or remove"},
                        "old_item": {"type": "string", "description": "Existing text when action is update"},
                        "friend_mode": {"type": "boolean"},
                    },
                    ["category"],
                ),
            ),
            function_tool(
                "inspect_person_folder",
                "Read a person's folder (likes, dislikes, schedules, favorites, birthdays, personal details) and upcoming dates in the next 14 days. Omit name to list everyone plus upcoming household dates.",
                _schema({"name": {"type": "string"}}),
            ),
            function_tool(
                "forget_person_detail",
                "Remove one stored detail from a person's folder (likes, dislikes, schedules, favorites, birthdays_holidays, or personal_details).",
                _schema(
                    {
                        "name": {"type": "string"},
                        "category": {"type": "string"},
                        "item": {"type": "string"},
                    },
                    ["item"],
                ),
            ),
            function_tool(
                "forget_voiceprint",
                "Delete a person's on-device voiceprint embeddings. Does not delete their friend folder.",
                _schema({"name": {"type": "string"}}, ["name"]),
            ),
            function_tool(
                "delete_person_folder",
                "Permanently delete a person's folder, voiceprint, and matching household memory entry. Only when they clearly ask to be forgotten.",
                _schema({"name": {"type": "string"}}, ["name"]),
            ),
        ]
        if self.ha is not None:
            schemas.extend(
                [
                    function_tool(
                        "ha_get_state",
                        "Read a Home Assistant entity state.",
                        _schema({"entity_id": {"type": "string"}}, ["entity_id"]),
                    ),
                    function_tool(
                        "ha_call_service",
                        "Call a Home Assistant service.",
                        _schema(
                            {
                                "domain": {"type": "string"},
                                "service": {"type": "string"},
                                "entity_id": {"type": "string"},
                                "data": {"type": "object"},
                            },
                            ["domain", "service"],
                        ),
                    ),
                    function_tool(
                        "ha_list_entities",
                        "List Home Assistant entities, optionally filtered by domain.",
                        _schema({"domain": {"type": "string"}}),
                    ),
                ]
            )
        if self.smarthome is not None:
            schemas.extend(
                [
                    function_tool(
                        "smarthome_list",
                        "List smart-home devices (lights, plugs, thermostats, locks, sensors) from Home Assistant, MQTT, Matter-via-HA, and LAN discovery.",
                        _schema({"kind": {"type": "string", "description": "light, plug, thermostat, lock, or sensor"}}),
                    ),
                    function_tool(
                        "smarthome_get",
                        "Read a smart-home device state by device_id (Home Assistant entity_id or mqtt: topic).",
                        _schema({"device_id": {"type": "string"}}, ["device_id"]),
                    ),
                    function_tool(
                        "smarthome_set",
                        "Control a light, plug, thermostat, or lock. Actions: on, off, toggle, lock, unlock, set_temperature.",
                        _schema(
                            {
                                "device_id": {"type": "string"},
                                "action": {"type": "string"},
                                "data": {"type": "object"},
                            },
                            ["device_id", "action"],
                        ),
                    ),
                ]
            )
        if self.tv is not None:
            schemas.extend(
                [
                    function_tool(
                        "tv_power",
                        "Turn the Samsung TV on (Wake-on-LAN), off, or toggle power over the local LAN.",
                        _schema(
                            {
                                "action": {
                                    "type": "string",
                                    "description": "on, off, or toggle",
                                }
                            },
                            ["action"],
                        ),
                    ),
                    function_tool(
                        "tv_volume",
                        "Change Samsung TV volume or mute. Use steps for 'turn it up 5'.",
                        _schema(
                            {
                                "action": {
                                    "type": "string",
                                    "description": "up, down, or mute",
                                },
                                "steps": {
                                    "type": "integer",
                                    "description": "Repeat count for up/down (default 1)",
                                },
                            },
                            ["action"],
                        ),
                    ),
                    function_tool(
                        "tv_remote",
                        "Send a Samsung TV remote key: play, pause, stop, home, back, source/input, up/down/left/right, enter, menu, exit, channel up/down, rewind, ff.",
                        _schema(
                            {
                                "command": {"type": "string", "description": "Friendly name or KEY_* code"},
                                "count": {"type": "integer"},
                            },
                            ["command"],
                        ),
                    ),
                    function_tool(
                        "tv_launch_app",
                        "Open an app on the Samsung TV (YouTube, Netflix, Prime Video, Apple TV, Hulu, Disney+, Plex, Spotify, browser). Not for commercial streaming on this device.",
                        _schema({"app": {"type": "string"}}, ["app"]),
                    ),
                    function_tool(
                        "tv_type_text",
                        "Type text directly into the Samsung TV (search boxes, URLs, on-screen keyboards) over the paired LAN WebSocket. Use this instead of D-pad left/right/enter. Set submit true (default) to press Enter after typing.",
                        _schema(
                            {
                                "text": {"type": "string", "description": "Text to type on the TV"},
                                "submit": {
                                    "type": "boolean",
                                    "description": "Press Enter after typing (default true)",
                                },
                            },
                            ["text"],
                        ),
                    ),
                    function_tool(
                        "tv_search",
                        "Search on the Samsung TV. For 'search YouTube for …' set app to youtube (launches YouTube and searches). For typing into whichever search box is already open, omit app or set app to current. Never spell queries with the D-pad.",
                        _schema(
                            {
                                "query": {"type": "string", "description": "Search query"},
                                "app": {
                                    "type": "string",
                                    "description": "youtube, current, netflix, or another app name",
                                },
                                "submit": {
                                    "type": "boolean",
                                    "description": "Press Enter after typing (default true)",
                                },
                            },
                            ["query"],
                        ),
                    ),
                    function_tool(
                        "tv_discover",
                        "Find Samsung Smart TVs on the local Wi-Fi (SSDP) and report IP, name, and model so they can be paired.",
                        _schema({}),
                    ),
                ]
            )
            if self.tv.config.playa_configured:
                schemas.append(
                    function_tool(
                        "tv_playa_query",
                        "Query the local TV Playa REST backend (Watch Memory, profiles, Anti-Flip Rescue). Local only — do not use Grok for video.",
                        _schema(
                            {
                                "query": {"type": "string"},
                                "action": {
                                    "type": "string",
                                    "description": "watch_memory, profiles, or anti_flip",
                                },
                            }
                        ),
                    )
                )
        if self.smart_home is not None:
            schemas.extend(
                [
                    function_tool(
                        "control_lights",
                        "Control SmartLife / Tuya Wi-Fi lights on the local LAN (no hub). Actions: on, off, brightness, color, temp, status. Target a light name, a room, or 'all'.",
                        _schema(
                            {
                                "action": {
                                    "type": "string",
                                    "description": "on, off, brightness, color, temp, or status",
                                },
                                "target": {
                                    "type": "string",
                                    "description": "Light name, room name, or 'all'",
                                },
                                "value": {
                                    "type": "string",
                                    "description": "Brightness 1-100, color name/hex, or color temp (warm/neutral/cool or Kelvin)",
                                },
                                "brightness": {"type": "integer"},
                                "color": {"type": "string"},
                                "temp": {"type": "string"},
                            },
                            ["action"],
                        ),
                    ),
                    function_tool(
                        "control_thermostat",
                        "Control a Matter thermostat (cluster 0x0201) on the local LAN, including a Nest Thermostat paired via Google Home's Linked Matter apps code. No Google SDM fee. Actions: status, set_temp, set_mode.",
                        _schema(
                            {
                                "action": {
                                    "type": "string",
                                    "description": "status, set_temp, or set_mode",
                                },
                                "temperature": {
                                    "type": "number",
                                    "description": "Target temperature for set_temp",
                                },
                                "mode": {
                                    "type": "string",
                                    "description": "off, heat, cool, heat_cool, or eco",
                                },
                                "unit": {
                                    "type": "string",
                                    "description": "F or C (optional; defaults to configured unit)",
                                },
                            },
                            ["action"],
                        ),
                    ),
                ]
            )
        return schemas

    def execute(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        handler = self._handlers.get(name)
        if handler is None:
            return {"ok": False, "error": f"unknown tool '{name}'"}
        try:
            return handler(arguments or {})
        except Exception as exc:  # noqa: BLE001 - tool errors must return to the model
            return {"ok": False, "error": str(exc)}

    def execute_json(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        result = self.execute(name, arguments)
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)

    def _upsert_person(self, args: dict[str, Any]) -> Any:
        result = self.memory.upsert_person(
            name=str(args["name"]),
            notes=args.get("notes"),
            preferences=args.get("preferences"),
            nickname=args.get("nickname"),
            aliases=args.get("aliases"),
            relationship=args.get("relationship"),
        )
        if self.people is not None:
            nicknames = list(args.get("aliases") or [])
            if args.get("nickname"):
                nicknames.insert(0, str(args["nickname"]))
            profile = self.people.ensure_person(str(args["name"]))
            self.people.update_profile(
                profile.slug,
                nicknames=nicknames or None,
                relationship=args.get("relationship"),
            )
            notes = args.get("notes")
            if notes:
                items = self.people.list_items(profile.slug, "personal_details")
                if str(notes) not in items:
                    self.people.add_item(profile.slug, "personal_details", str(notes))
        return result

    def _people_or_error(self) -> PeopleStore | dict[str, Any]:
        if self.people is None:
            return {"ok": False, "error": "people folders are not configured"}
        return self.people

    def _resolve_name(self, args: dict[str, Any]) -> str | None:
        name = args.get("name") or args.get("person_name") or args.get("slug")
        if name:
            return str(name)
        speaker = self.speaker_id
        if speaker is not None and getattr(speaker, "active_slug", None):
            return str(speaker.active_slug)
        return None

    def _set_active_speaker(self, args: dict[str, Any]) -> Any:
        name = args.get("name") or args.get("person_name")
        if not name:
            return {"ok": False, "error": "name is required"}
        people = self._people_or_error()
        if isinstance(people, dict):
            return people
        profile = people.resolve(str(name)) or people.create_person(str(name))
        if self.speaker_id is not None:
            return self.speaker_id.set_active(profile.slug)
        people.touch(profile.slug)
        return {"ok": True, "active_speaker": profile.as_dict()}

    def _start_voice_enrollment(self, args: dict[str, Any]) -> Any:
        name = args.get("name") or args.get("person_name")
        if not name:
            return {"ok": False, "error": "name is required"}
        people = self._people_or_error()
        if isinstance(people, dict):
            return people
        profile = people.resolve(str(name)) or people.create_person(str(name))
        if self.speaker_id is None:
            return {
                "ok": True,
                "slug": profile.slug,
                "enrolled": False,
                "message": "Folder is ready. Voice enrollment is unavailable until speaker_id is enabled.",
            }
        samples = args.get("samples")
        return self.speaker_id.start_enrollment(profile.slug, samples=int(samples) if samples else None)

    def _update_person_folder(self, args: dict[str, Any]) -> Any:
        people = self._people_or_error()
        if isinstance(people, dict):
            return people
        name = self._resolve_name(args)
        if not name:
            return {"ok": False, "error": "name is required (or identify the speaker first)"}
        profile = people.resolve(name) or people.create_person(name)
        category = str(args.get("category") or "")
        action = str(args.get("action") or "add")
        if category.replace("-", "_") in {"friend_mode", "friendmode"}:
            action = "set_friend_mode"
            category = "likes"
        try:
            return people.apply_category_action(
                profile.slug,
                category=category or None,
                action=action,
                item=args.get("item"),
                old_item=args.get("old_item"),
                friend_mode=args.get("friend_mode"),
                new_item=args.get("new_item"),
                vibe=args.get("vibe"),
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def _inspect_person_folder(self, args: dict[str, Any]) -> Any:
        people = self._people_or_error()
        if isinstance(people, dict):
            return people
        name = args.get("name") or args.get("person_name") or args.get("slug")
        if name:
            profile = people.resolve(str(name))
            if profile is None:
                return {"ok": False, "error": f"no folder for '{name}'"}
            return people.inspect(profile.slug)
        active = None
        if self.speaker_id is not None:
            active = getattr(self.speaker_id, "active_slug", None)
        payload = people.inspect(None)
        payload["active_speaker"] = active
        return payload

    def _forget_person_detail(self, args: dict[str, Any]) -> Any:
        people = self._people_or_error()
        if isinstance(people, dict):
            return people
        name = self._resolve_name(args)
        if not name:
            return {"ok": False, "error": "name is required"}
        profile = people.resolve(name)
        if profile is None:
            return {"ok": False, "error": "person not found"}
        category = str(args.get("category") or args.get("from") or "")
        item = str(args.get("item") or args.get("query") or "")
        if not item:
            return {"ok": False, "error": "item is required"}
        if category:
            return people.remove_item(profile.slug, category, item)
        removed_any = []
        for key in CATEGORIES:
            result = people.remove_item(profile.slug, key, item)
            removed_any.extend(result.get("removed") or [])
        return {"ok": True, "slug": profile.slug, "removed": removed_any}

    def _forget_voiceprint(self, args: dict[str, Any]) -> Any:
        name = args.get("name") or args.get("person_name")
        if not name:
            return {"ok": False, "error": "name is required"}
        if self.speaker_id is not None:
            return self.speaker_id.forget_voiceprint(str(name))
        people = self._people_or_error()
        if isinstance(people, dict):
            return people
        profile = people.resolve(str(name))
        if profile is None:
            return {"ok": False, "error": "person not found"}
        return people.delete_voiceprint(profile.slug)

    def _delete_person_folder(self, args: dict[str, Any]) -> Any:
        people = self._people_or_error()
        if isinstance(people, dict):
            return people
        name = args.get("name") or args.get("person_name")
        if not name:
            return {"ok": False, "error": "name is required"}
        profile = people.resolve(str(name))
        if profile is None:
            return {"ok": False, "error": "person not found"}
        if self.speaker_id is not None and getattr(self.speaker_id, "active_slug", None) == profile.slug:
            self.speaker_id.active_slug = None
        return people.delete_person(profile.slug)

    def _add_reminder(self, args: dict[str, Any]) -> Any:
        if self.reminders is not None:
            schedule = args.get("schedule") if isinstance(args.get("schedule"), dict) else {}
            if args.get("schedule_kind") or args.get("kind"):
                schedule = dict(schedule)
                schedule["kind"] = args.get("schedule_kind") or args.get("kind")
            for key in ("hour", "minute", "time", "weekdays", "weekday", "day"):
                if args.get(key) is not None:
                    schedule[key] = args[key]
            return self.reminders.add(
                str(args.get("text") or ""),
                title=args.get("title"),
                due_at_iso=args.get("due_at_iso") or args.get("due_at"),
                schedule=schedule or None,
                preset=args.get("preset"),
            )
        due = args.get("due_at_iso") or args.get("due_at")
        if not due:
            return {"ok": False, "error": "due_at_iso is required"}
        return self.tasks.add_reminder(text=str(args.get("text") or ""), due_at_iso=str(due))

    def _list_reminders(self, args: dict[str, Any]) -> Any:
        if self.reminders is not None:
            return {"reminders": self.reminders.list_reminders(include_disabled=False, include_done=False)}
        return {"reminders": self.tasks.list_reminders()}

    def _complete_reminder(self, args: dict[str, Any]) -> Any:
        ident = args.get("reminder_id") if args.get("reminder_id") is not None else args.get("id")
        if ident is None:
            firing = self.reminders.firing() if self.reminders is not None else []
            if len(firing) == 1:
                ident = firing[0]["id"]
        if ident is None:
            return {"ok": False, "error": "reminder_id is required"}
        if self.reminders is not None:
            return self.reminders.complete(ident)
        return self.tasks.complete_reminder(int(ident))

    def _snooze_reminder(self, args: dict[str, Any]) -> Any:
        if self.reminders is None:
            return {"ok": False, "error": "snooze is not available"}
        ident = args.get("reminder_id") if args.get("reminder_id") is not None else args.get("id")
        if ident is None:
            firing = self.reminders.firing()
            if len(firing) == 1:
                ident = firing[0]["id"]
        if ident is None:
            return {"ok": False, "error": "reminder_id is required"}
        return self.reminders.snooze(ident, args.get("minutes"))

    def _delete_reminder(self, args: dict[str, Any]) -> Any:
        if self.reminders is None:
            return {"ok": False, "error": "delete reminder is not available"}
        ident = args.get("reminder_id") if args.get("reminder_id") is not None else args.get("id")
        if ident is None:
            return {"ok": False, "error": "reminder_id is required"}
        return self.reminders.delete(ident)

    def _find_device(self, args: dict[str, Any]) -> Any:
        if self.find_device is None:
            return {
                "ok": False,
                "error": "Find My Devices is not set up yet. Add a Phone or Tablet on the companion page.",
            }
        query = args.get("device") or args.get("name") or args.get("query")
        return self.find_device.ping(query)
