"""Tool schemas and dispatch for Grok Voice function calls."""

from __future__ import annotations

import json
from typing import Any, Callable

from grok_spot.homeassistant import HomeAssistantClient
from grok_spot.memory import MemoryStore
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


class ToolRegistry:
    def __init__(
        self,
        memory: MemoryStore,
        tasks: TaskEngine,
        ha: HomeAssistantClient | None = None,
        smarthome: SmartHomeController | None = None,
        tv: SamsungTVRemote | None = None,
        *,
        enable_web_search: bool = True,
        enable_x_search: bool = False,
    ):
        self.memory = memory
        self.tasks = tasks
        self.ha = ha
        self.smarthome = smarthome
        self.tv = tv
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
                "upsert_person": lambda args: self.memory.upsert_person(
                    name=str(args["name"]),
                    notes=args.get("notes"),
                    preferences=args.get("preferences"),
                    nickname=args.get("nickname"),
                    aliases=args.get("aliases"),
                    relationship=args.get("relationship"),
                ),
                "list_people": lambda args: {"people": [self.memory._person_dict(p) for p in self.memory.list_people()]},
                "set_timer": lambda args: self.tasks.set_timer(
                    duration_seconds=int(args["duration_seconds"]),
                    label=args.get("label"),
                ),
                "cancel_timer": lambda args: self.tasks.cancel_timer(args["timer_id_or_label"]),
                "list_timers": lambda args: {"timers": self.tasks.list_timers()},
                "add_reminder": lambda args: self.tasks.add_reminder(
                    text=str(args["text"]),
                    due_at_iso=str(args["due_at_iso"]),
                ),
                "list_reminders": lambda args: {"reminders": self.tasks.list_reminders()},
                "complete_reminder": lambda args: self.tasks.complete_reminder(int(args["reminder_id"])),
                "add_todo": lambda args: self.tasks.add_todo(
                    text=str(args["text"]),
                    person_name=args.get("person_name"),
                ),
                "list_todos": lambda args: {"todos": self.tasks.list_todos(person_name=args.get("person_name"))},
                "complete_todo": lambda args: self.tasks.complete_todo(int(args["todo_id"])),
                "get_current_time": lambda args: self.tasks.get_current_time(),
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
                    "tv_discover": lambda args: self.tv.discover(),
                    "tv_playa_query": lambda args: self.tv.playa_query(
                        str(args.get("query") or ""),
                        action=str(args.get("action") or "watch_memory"),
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
                "Create a reminder due at an ISO-8601 timestamp.",
                _schema(
                    {
                        "text": {"type": "string"},
                        "due_at_iso": {"type": "string"},
                    },
                    ["text", "due_at_iso"],
                ),
            ),
            function_tool("list_reminders", "List open reminders.", _schema({})),
            function_tool(
                "complete_reminder",
                "Mark a reminder complete.",
                _schema({"reminder_id": {"type": "integer"}}, ["reminder_id"]),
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
                        "Open an app on the Samsung TV (YouTube, Netflix, Prime Video, Apple TV, Hulu, Disney+, Plex, Spotify). Not for commercial streaming on this device.",
                        _schema({"app": {"type": "string"}}, ["app"]),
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
