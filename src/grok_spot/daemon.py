"""Main grok-spot daemon: idle locally, open a paid realtime session on wake."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Callable

from grok_spot.audio import AudioConfig, AudioIO, NullAudioIO, rms_level
from grok_spot.bundle import export_bundle, import_bundle
from grok_spot.checkin import CheckInHub
from grok_spot.chime import synthesize_chime
from grok_spot.companion import CompanionHub, CompanionServer, CompanionStep
from grok_spot.config import AppConfig, normalize_voice
from grok_spot.find_device import FindDeviceHub
from grok_spot.firewall import FirewallEngine, FirewallPolicy, privacy_badge_label, privacy_badge_subtitle
from grok_spot.hardware import (
    BRIGHTNESS_DEFAULT,
    apply_backlight,
    build_hardware,
    clamp_brightness,
    parse_brightness_patch,
)
from grok_spot.homeassistant import HomeAssistantClient
from grok_spot.intercom import IntercomMesh
from grok_spot.memory import MemoryStore
from grok_spot.memory_md import viewer_lines
from grok_spot.people import PeopleStore
from grok_spot.speaker_id import SpeakerIdEngine, build_embedding_backend
from grok_spot.mesh import build_mesh_provider
from grok_spot.netstatus import lan_status
from grok_spot.mqtt_bridge import MQTTBridge
from grok_spot.offline import ConnectivityMonitor, OfflineManager, OfflineTTS
from grok_spot.ota import OtaManager, ota_from_mapping
from grok_spot.persona import build_system_prompt, load_persona, resolve_voice
from grok_spot.reminders import ReminderScheduler, ReminderStore
from grok_spot.pqe import build_provider as build_pqe_provider
from grok_spot.pqe import provider_status
from grok_spot.realtime import RealtimeClient, SessionState
from grok_spot.smart_home import LocalSmartHome, local_smart_home_from_mapping
from grok_spot.smarthome import SmartHomeController
from grok_spot.spot_settings import persist_settings
from grok_spot.tasks import TaskEngine, TaskScheduler
from grok_spot.tools import ToolRegistry
from grok_spot.tv_remote import SamsungTVRemote, tv_config_from_mapping
from grok_spot.ui import HeadlessUI, RoundUI
from grok_spot.usage import UsageTracker
from grok_spot.wake import KeyboardWakeDetector, build_wake_detector
from grok_spot.mobile_api import MobileRuntime, hooks_from_daemon
from grok_spot.webui import WebUIContext
from grok_spot.wyoming import WyomingSatellite, resolve_wake_models

logger = logging.getLogger("grok_spot.daemon")

# After a spoken reply finishes (and we are not thinking / running a tool),
# return to offline "Beacon" wake-word gating. Mid-reply barge-in keeps the
# session open for the new request. Silence with no reply still uses the
# sherpa_kws idle_timeout (10s).
POST_REPLY_CLOSE_SECONDS = 1.5


def session_is_busy(
    *,
    speaking: bool = False,
    thinking: bool = False,
    speaker_busy: bool = False,
    pending_tool_outputs: int = 0,
    awaiting_tool_followup: bool = False,
    response_active: bool = False,
) -> bool:
    return bool(
        speaking
        or thinking
        or speaker_busy
        or pending_tool_outputs > 0
        or awaiting_tool_followup
        or response_active
    )


def session_close_reason(
    *,
    now: float,
    last_activity: float,
    idle_timeout: float,
    had_reply: bool,
    reply_finished_at: float | None,
    busy: bool,
    post_reply_enabled: bool = True,
    post_reply_seconds: float = POST_REPLY_CLOSE_SECONDS,
) -> str | None:
    """Return a close reason, or None to keep the session open.

    ``busy`` covers speaking, playback drain, thinking, and tool calls.
    After a reply, close ~1.5s later. If no reply occurred, use ``idle_timeout``.
    """
    if busy:
        return None
    if post_reply_enabled and had_reply:
        if reply_finished_at is None:
            return None
        if now - reply_finished_at >= post_reply_seconds:
            return "post-reply idle"
        return None
    if now - last_activity >= idle_timeout:
        return "idle timeout"
    return None


class GrokSpotDaemon:
    def __init__(self, config: AppConfig, *, use_null_audio: bool = False):
        self.config = config
        self.memory = MemoryStore(config.db_path, markdown_path=config.memory_markdown_path)
        self.tasks = TaskEngine(config.db_path)
        memory_cfg = config.section("memory")
        speaker_cfg = config.section("speaker_id")
        friend_mode = bool(speaker_cfg.get("friend_mode", memory_cfg.get("friend_mode", True)))
        self.people = PeopleStore(
            config.people_dir,
            memory=self.memory,
            friend_mode_default=friend_mode,
        )
        try:
            self.people.sync_from_memory()
        except Exception as exc:  # noqa: BLE001
            logger.warning("people folder sync skipped: %s", exc)
        backend_name = str(speaker_cfg.get("backend") or "sherpa_speaker_id")
        enabled = bool(speaker_cfg.get("enabled", True)) and backend_name not in {"off", "disabled", "none", "false"}
        if not enabled:
            backend_name = "disabled"
        self.speaker_id = SpeakerIdEngine(
            self.people,
            build_embedding_backend(
                backend_name,
                worker=str(speaker_cfg.get("worker") or "/data/grok-spot/speaker_id_worker.py"),
                model_path=str(
                    speaker_cfg.get("model_path")
                    or "/data/grok-spot/models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx"
                ),
                python_bin=speaker_cfg.get("python_bin"),
            ),
            enabled=enabled,
            threshold=float(speaker_cfg.get("threshold") or 0.60),
            min_audio_seconds=float(speaker_cfg.get("min_audio_seconds") or 1.5),
            max_audio_seconds=float(speaker_cfg.get("max_audio_seconds") or 3.0),
            enroll_samples=int(speaker_cfg.get("enroll_samples") or 3),
            on_match=self._on_speaker_match,
            friend_mode_default=friend_mode,
        )
        self.persona = load_persona(config.persona_name)
        self.voice = resolve_voice(self.persona, config.configured_voice)
        self.language = config.language
        ha = None
        if config.ha_enabled and config.ha_url and config.ha_token:
            ha = HomeAssistantClient(
                config.ha_url,
                config.ha_token,
                timeout=float(config.section("home_assistant").get("timeout_seconds") or 8),
            )
        self.ha = ha
        self.mqtt: MQTTBridge | None = None
        mqtt_cfg = config.section("smarthome").get("mqtt") or {}
        if mqtt_cfg.get("enabled") and mqtt_cfg.get("host"):
            try:
                self.mqtt = MQTTBridge(
                    str(mqtt_cfg["host"]),
                    int(mqtt_cfg.get("port") or 1883),
                    username=config.mqtt_username,
                    password=config.mqtt_password,
                    topic_prefix=str(mqtt_cfg.get("topic_prefix") or "grok-spot"),
                )
                self.mqtt.connect()
            except Exception as exc:  # noqa: BLE001
                logger.warning("MQTT not started: %s", exc)
                self.mqtt = None
        self.smarthome = SmartHomeController(
            ha,
            self.mqtt,
            matter_via_ha=True,
            enabled=config.smarthome_enabled,
        )
        self.tv = SamsungTVRemote(
            tv_config_from_mapping(config.section("tv")),
            config_path=config.config_path,
        )
        self.local_home = local_smart_home_from_mapping(
            config.section("smart_home"),
            config_path=config.config_path,
        )
        self.reminders = ReminderStore(config.db_path.with_name("reminders.json"))
        rem_cfg = config.section("reminders")
        if rem_cfg.get("hardware_refresh") is False:
            self.reminders.set_hardware_refresh_enabled(False)
        self.reminder_scheduler = ReminderScheduler(self.reminders, on_fire=self._on_spoken_reminder)
        self.find_devices = FindDeviceHub.from_mapping(
            config.section("find_device"),
            config_path=config.config_path,
        )
        hw_cfg = config.section("hardware")
        self.checkin = CheckInHub.from_mapping(
            config.section("checkin"),
            config_path=config.config_path,
            camera_flag=bool(hw_cfg.get("camera_v4l2")),
            play_pcm=lambda pcm: self.audio.play(pcm),
            on_chime=self._play_chime,
            on_display=lambda extra: self._set_ui(extra=extra),
        )
        self.ota = OtaManager(
            ota_from_mapping(config.section("ota")),
            state_dir=config.db_path.with_name("ota"),
            config_path=config.config_path,
        )
        tools_cfg = config.section("tools")
        self.tools = ToolRegistry(
            self.memory,
            self.tasks,
            ha,
            smarthome=self.smarthome,
            tv=self.tv,
            smart_home=self.local_home,
            enable_web_search=bool(tools_cfg.get("web_search", True)),
            enable_x_search=bool(tools_cfg.get("x_search", False)),
            people=self.people,
            speaker_id=self.speaker_id,
            reminders=self.reminders,
            find_device=self.find_devices,
            checkin=self.checkin,
        )
        offline_cfg = config.section("offline")
        mesh_cfg = config.section("mesh")
        self.offline = OfflineManager(
            ConnectivityMonitor(
                host=str(offline_cfg.get("check_host") or "api.grok.com"),
                timeout=float(offline_cfg.get("check_timeout_seconds") or 3),
            ),
            build_mesh_provider(mesh_cfg),
            OfflineTTS(str(offline_cfg.get("tts_backend") or "auto"), voice=offline_cfg.get("tts_voice")),
            auto_failover=bool(offline_cfg.get("auto_failover", True)),
        )
        usage_cfg = config.section("usage")
        self.usage = UsageTracker(
            config.db_path.with_name("usage.json"),
            allowance_minutes=float(usage_cfg.get("allowance_minutes") or 300),
            reset_day=int(usage_cfg.get("reset_day") or 1),
        )
        companion_cfg = config.section("companion")
        self.companion = CompanionHub(hostname=config.hostname)
        self.companion_server: CompanionServer | None = None
        self._companion_cfg = companion_cfg
        self.mobile: MobileRuntime | None = None
        self.on_brightness: Callable[[int], None] | None = None
        saved_brightness = clamp_brightness(config.section("spot").get("brightness", BRIGHTNESS_DEFAULT))
        self.companion.update_status(
            brightness=saved_brightness,
        )
        fw_cfg = dict(config.section("firewall"))
        if config.ha_url and not fw_cfg.get("home_assistant_host"):
            from urllib.parse import urlparse as _urlparse

            host = _urlparse(config.ha_url).hostname
            if host:
                fw_cfg["home_assistant_host"] = host
        self.firewall = FirewallEngine(FirewallPolicy.from_config(fw_cfg))
        self.pqe = build_pqe_provider(config.section("pqe"))
        inter_cfg = config.section("intercom")
        self.intercom = IntercomMesh(
            hostname=config.hostname,
            http_port=int(companion_cfg.get("port") or 8742),
            group=str(inter_cfg.get("group") or "239.255.87.42"),
            port=int(inter_cfg.get("port") or 8744),
            enabled=bool(inter_cfg.get("enabled", True)),
            pqe=self.pqe,
        )
        wy_cfg = config.section("wyoming")
        wake_cfg = config.section("wake")
        phrases = list(wake_cfg.get("phrases") or ["Hey Grok", "Hey NOIC"])
        self.wyoming = WyomingSatellite(
            name=config.hostname,
            host=str(wy_cfg.get("bind") or "0.0.0.0"),
            port=int(wy_cfg.get("port") or 10700),
            phrases=phrases,
            on_detect=lambda _name: self.wake.trigger(),
            enabled=bool(wy_cfg.get("enabled", False)),
        )
        audio_cfg = config.section("audio")
        self.audio_config = AudioConfig(
            sample_rate=config.sample_rate,
            channels=int(audio_cfg.get("channels") or 1),
            block_ms=int(audio_cfg.get("block_ms") or 40),
            input_device=audio_cfg.get("input_device"),
            output_device=audio_cfg.get("output_device"),
            mute_mic_while_speaking=bool(audio_cfg.get("mute_mic_while_speaking", True)),
            duck_while_speaking=bool(audio_cfg.get("duck_while_speaking", True)),
            duck_gain=float(audio_cfg.get("duck_gain") or 0.15),
        )
        self.audio: AudioIO = NullAudioIO(self.audio_config) if use_null_audio else AudioIO(self.audio_config)
        hw = config.section("hardware")
        self.hardware = build_hardware(bool(hw.get("echo_spot")), str(hw.get("mute_sysfs")))
        wake_cfg = config.section("wake")
        resolved_wake = resolve_wake_models(
            phrases=list(wake_cfg.get("phrases") or ["Hey Grok", "Hey NOIC"]),
            custom_models=dict(wake_cfg.get("custom_models") or {}),
            openwakeword_models=list((wake_cfg.get("openwakeword") or {}).get("models") or ["hey_jarvis"]),
        )
        oww = dict(wake_cfg.get("openwakeword") or {})
        if resolved_wake["models"]:
            oww["models"] = resolved_wake["models"]
        self.wake = build_wake_detector(
            config.wake_mode,
            ptt=config.ptt,
            keys=list(wake_cfg.get("ptt_keys") or ["space", "enter"]),
            openwakeword_cfg=oww,
            sherpa_cfg=dict(wake_cfg.get("sherpa_kws") or {}),
        )
        self._active_client: RealtimeClient | None = None
        self._barge_in_requested = False
        self._barge_in_source = ""
        self.ui = self._build_ui()
        self._always_on_cooldown = 1.0
        self.scheduler = TaskScheduler(
            self.tasks,
            on_timer=self._on_timer_fired,
            on_reminder=self._on_reminder_fired,
        )
        self._stop = asyncio.Event()
        self._session_transcripts: list[str] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._audio_queue: asyncio.Queue[bytes] | None = None
        self.companion.on_complete = self._on_companion_complete
        self.mobile = MobileRuntime(
            hostname=config.hostname,
            hooks=hooks_from_daemon(self),
            refresh_hooks=lambda: hooks_from_daemon(self),
        )

    @property
    def persona_name(self) -> str:
        return self.persona.name

    @persona_name.setter
    def persona_name(self, value: str) -> None:
        self.apply_persona(value)

    def apply_persona(self, name: str) -> None:
        self.persona = load_persona(name)
        self._set_ui(persona=self.persona.name)
        self.companion.update_status(persona=self.persona.name)

    def apply_voice(self, name: str) -> None:
        self.voice = normalize_voice(name)
        self.companion.update_status(voice=self.voice)

    def apply_language(self, language: str) -> None:
        self.language = language
        self.companion.update_status(language=language)

    def set_force_offline(self, value: bool) -> None:
        self.offline.force_offline = bool(value)
        self.companion.update_status(offline=bool(value), mesh_mode=self.offline.decide().mode != "online")

    def _on_companion_complete(self, step: CompanionStep) -> None:
        self._play_chime()
        self._set_ui(mode="wink", caption=step.title or "Done", status="wink")

    def _build_ui(self):
        if not self.config.ui_enabled:
            return HeadlessUI()
        try:
            import pygame  # noqa: F401
        except ImportError:
            logger.warning("pygame is not installed; falling back to headless UI")
            return HeadlessUI()
        ui_cfg = self.config.section("ui")
        return RoundUI(
            size=int(ui_cfg.get("size") or 480),
            fps=int(ui_cfg.get("fps") or 30),
            circular=bool(ui_cfg.get("circular", True)),
            show_captions=bool(ui_cfg.get("show_captions", True)),
            on_key=self._on_ui_key,
            on_overlay=self._on_overlay_tap,
            persona=self.persona.name,
        )

    def _on_ui_key(self, name: str) -> None:
        if isinstance(self.wake, KeyboardWakeDetector):
            self.wake.notify_key(name)
        elif name.lower() in {"space", "return", "enter"}:
            self.wake.trigger()

    def _set_ui(self, **kwargs: Any) -> None:
        active = self.tasks.list_timers()
        if active:
            soonest = active[0]
            label = soonest.get("label") or "Timer"
            kwargs.setdefault("timer_label", f"{label}")
        else:
            kwargs.setdefault("timer_label", None)
        kwargs.setdefault("persona", self.persona.name)
        if kwargs.get("mode") and kwargs.get("mode") != "alert":
            kwargs.setdefault("alert", False)
        self.ui.update(**kwargs)

    def _on_timer_fired(self, timer: dict[str, Any]) -> None:
        label = timer.get("label") or "Timer"
        logger.info("timer fired: %s", label)
        self._play_chime()
        self._set_ui(mode="alert", alert=True, status=f"{label} done", caption=f"{label} finished")

    def _on_reminder_fired(self, reminder: dict[str, Any]) -> None:
        text = reminder.get("text") or "Reminder"
        logger.info("reminder due: %s", text)
        self._play_chime()
        self._set_ui(mode="alert", alert=True, status="Reminder", caption=text)

    def _on_spoken_reminder(self, reminder: dict[str, Any]) -> None:
        text = reminder.get("text") or "Reminder"
        logger.info("spoken reminder: %s", text)
        self._play_chime()
        try:
            tts = getattr(self.offline, "tts", None)
            if tts is not None and hasattr(tts, "speak"):
                audio = tts.speak(text)
                if audio:
                    self.audio.play(audio)
        except Exception:
            logger.debug("reminder TTS skipped", exc_info=True)
        self._set_ui(
            mode="alert",
            alert=True,
            status="Reminder",
            caption=text,
            extra={"reminder": reminder},
        )

    def _on_overlay_tap(self, kind: str, action: str) -> None:
        if kind == "reminder":
            firing = self.reminders.firing()
            current = firing[0] if firing else None
            if current is None:
                return
            ident = str(current.get("id") or "")
            if action == "done":
                self.reminders.complete(ident)
                self._set_ui(mode="idle", alert=False, extra={"reminder": None})
            elif action == "snooze":
                self.reminders.snooze(ident)
                self._set_ui(mode="idle", alert=False, extra={"reminder": None})
            return
        if kind == "checkin":
            if action == "answer":
                self.checkin.answer()
            elif action in {"end", "decline"}:
                self.checkin.end(reason=action)

    def _play_chime(self) -> None:
        samples = synthesize_chime(self.config.sample_rate)
        self.audio.play(samples.tobytes())

    def build_instructions(self) -> str:
        memory_cfg = self.config.section("memory")
        summary = self.memory.prompt_summary(
            max_people=int(memory_cfg.get("max_people_in_prompt") or 12),
            max_facts=int(memory_cfg.get("max_facts_in_prompt") or 16),
            max_notes=int(memory_cfg.get("max_notes_in_prompt") or 4),
        )
        extras = []
        timers = self.tasks.list_timers()
        if timers:
            extras.append("Active timers: " + ", ".join(
                f"{t.get('label') or 'timer'}#{t['id']}" for t in timers
            ))
        if self.language and self.language != "English":
            extras.append(f"Always reply in {self.language}.")
        if not self.smarthome.enabled:
            extras.append("Smart home control is turned off in Settings.")
        if self.tv.config.enabled and self.tv.config.configured:
            extras.append(
                "A Samsung Smart TV is available on the local LAN. Use tv_power, tv_volume, "
                "tv_remote, tv_launch_app, tv_type_text, and tv_search. "
                "When they say 'search YouTube for …' or 'search the TV for …', call tv_search. "
                "When they say 'type … on the TV', call tv_type_text. "
                "Never spell search queries with D-pad left/right/enter. "
                "Do not stream video on this device."
            )
        elif self.tv.config.configured:
            extras.append("A Samsung TV is saved but the remote is disabled until enabled or paired.")
        else:
            extras.append("No Samsung TV is paired yet. tv_discover finds TVs on the Wi-Fi.")
        lights = self.local_home.lights.lights
        if lights:
            names = ", ".join(item.name for item in lights[:8])
            extras.append(
                f"SmartLife / Tuya Wi-Fi lights on the LAN: {names}. Use control_lights (on/off/brightness/color/temp/status)."
            )
        else:
            extras.append(
                "No SmartLife lights are configured yet. If asked to control lights, say they need to be added in the phone UI or config.yaml."
            )
        thermo = self.local_home.thermostat.config
        if thermo.configured:
            extras.append(
                f"A Matter thermostat named {thermo.name} is paired on the LAN. Use control_thermostat for status, set_temp, and set_mode "
                f"(off/heat/cool/heat_cool/eco). Temperatures stay between {thermo.min_temp_f:g} and {thermo.max_temp_f:g}°F."
            )
        else:
            extras.append(
                "The Matter thermostat is not paired yet. Pairing uses the 11-digit code from Google Home → Linked Matter apps & services; no Google SDM developer fee."
            )
        speaker_ctx = self._speaker_friend_context()
        if speaker_ctx:
            extras.append(speaker_ctx)
        extras.append(
            "When someone says who they are, or asks you to remember their voice, "
            "use set_active_speaker / start_voice_enrollment and the person-folder tools. "
            "Keep likes, dislikes, schedules, favorites, birthdays, and personal details in their folder."
        )
        extras.append(
            "Use add_reminder / list_reminders / complete_reminder / snooze_reminder / delete_reminder "
            "for pills, blood pressure, calling family, and other repeating household reminders. "
            "A built-in monthly hardware-refresh reminder asks them to unplug the Beacon for 10 seconds."
        )
        if self.find_devices.devices:
            names = ", ".join(item.name for item in self.find_devices.devices[:6])
            extras.append(
                f"Find My Devices is set up for: {names}. When they ask where their phone or iPad is, "
                "call find_device. Never ask for an Apple password."
            )
        else:
            extras.append(
                "Find My Devices is not set up yet. If they ask to find a phone or iPad, say it can be "
                "added on the companion page in two short steps — never ask for an Apple password."
            )
        return build_system_prompt(
            self.persona,
            summary,
            custom_instructions=self.config.custom_instructions,
            extra_context="\n".join(extras) if extras else None,
            tool_names=self.tools.names,
        )

    def _speaker_friend_context(self) -> str:
        slug = getattr(self.speaker_id, "active_slug", None)
        if not slug:
            return ""
        try:
            return self.people.friend_context(slug, global_friend_mode=self.config.friend_mode)
        except Exception:
            logger.debug("friend context failed", exc_info=True)
            return ""

    def _active_speaker_snapshot(self) -> dict[str, Any] | None:
        slug = getattr(self.speaker_id, "active_slug", None)
        if not slug:
            return None
        try:
            profile = self.people.read_profile(slug)
        except FileNotFoundError:
            return {"slug": slug}
        data = profile.as_dict()
        if self.speaker_id.last_result and self.speaker_id.last_result.slug == slug:
            data["score"] = round(float(self.speaker_id.last_result.score), 4)
        return data

    def _on_speaker_match(self, result: Any) -> None:
        slug = getattr(result, "slug", None)
        name = getattr(result, "display_name", None) or slug
        if not slug:
            return
        self.companion.update_status(caption=f"Hi {name}" if name else self.companion.caption)
        self._set_ui(extra={"speaker": name})
        loop = self._loop
        client = self._active_client
        if loop is None or client is None:
            return

        async def _refresh() -> None:
            try:
                await client.refresh_instructions(self.build_instructions())
            except Exception:
                logger.debug("speaker session refresh failed", exc_info=True)

        try:
            asyncio.run_coroutine_threadsafe(_refresh(), loop)
        except Exception:
            logger.debug("could not schedule speaker session refresh", exc_info=True)

    def handle_people_api(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        """REST dispatcher for /api/people used by the phone companion UI."""
        route = path.rstrip("/") or "/"
        parts = [p for p in route.split("/") if p]
        # parts: ["api", "people"] or ["api", "people", slug, ...]
        try:
            return self._handle_people_api(method, parts, body)
        except FileNotFoundError:
            return 404, {"ok": False, "error": "person not found"}
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            logger.warning("people API failed: %s", exc)
            return 500, {"ok": False, "error": str(exc)}

    def _handle_people_api(self, method: str, parts: list[str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if len(parts) < 2 or parts[0] != "api" or parts[1] != "people":
            return 404, {"ok": False, "error": "not found"}
        rest = parts[2:]
        if method == "GET" and not rest:
            return 200, {
                "ok": True,
                "people": self.people.list_summaries(active_slug=self.speaker_id.active_slug),
                "active_speaker": self._active_speaker_snapshot(),
                "people_count": len(self.people.list_profiles()),
                "upcoming": [item.as_dict() for item in self.people.upcoming()],
                "speaker_id": self.speaker_id.status(),
            }
        if method == "POST" and not rest:
            name = str(body.get("name") or body.get("display_name") or "").strip()
            if not name:
                return 400, {"ok": False, "error": "name is required"}
            profile = self.people.create_person(
                name,
                nicknames=body.get("nicknames") or body.get("aliases"),
                relationship=body.get("relationship"),
                friend_mode=body.get("friend_mode"),
                vibe=body.get("vibe"),
                notes=body.get("notes"),
            )
            return 200, {"ok": True, "person": profile.as_dict()}
        if not rest:
            return 405, {"ok": False, "error": "method not allowed"}
        slug = rest[0]
        action = rest[1] if len(rest) > 1 else None
        if method == "GET" and action is None:
            folder = self.people.read_folder(slug)
            folder["ok"] = True
            folder["active"] = self.speaker_id.active_slug == folder["slug"]
            return 200, folder
        if method == "DELETE" and action is None:
            result = self.people.delete_person(slug)
            if result.get("ok") and self.speaker_id.active_slug == slug:
                self.speaker_id.active_slug = None
            code = 200 if result.get("ok") else 404
            return code, result
        if method == "DELETE" and action == "voiceprint":
            return 200, self.speaker_id.forget_voiceprint(slug)
        if method != "POST":
            return 405, {"ok": False, "error": "method not allowed"}
        if action == "activate":
            return 200, self.speaker_id.set_active(slug)
        if action == "enroll":
            return 200, self.speaker_id.enroll_audio_payload(slug, body)
        if action in {"category", "item"}:
            profile = self.people.resolve(slug)
            if profile is None:
                return 404, {"ok": False, "error": "person not found"}
            result = self.people.apply_category_action(
                profile.slug,
                category=body.get("category"),
                action=str(body.get("action") or "add"),
                item=body.get("item"),
                old_item=body.get("old_item"),
                friend_mode=body.get("friend_mode"),
                new_item=body.get("new_item"),
                vibe=body.get("vibe"),
            )
            return 200, result
        return 404, {"ok": False, "error": "not found"}

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._audio_queue = asyncio.Queue(maxsize=64)
        logging.basicConfig(
            level=getattr(logging, str(self.config.section("logging").get("level") or "INFO").upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        logger.info("grok-spot starting (wake=%s, persona=%s, voice=%s)", self.config.wake_mode, self.persona.name, self.voice)
        try:
            self.speaker_id.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("speaker_id not started: %s", exc)
        self._start_companion()
        try:
            self.intercom.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("intercom not started: %s", exc)
        try:
            self.wyoming.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("wyoming satellite not started: %s", exc)
        self.ui.start()
        if getattr(self.ui, "error", None):
            logger.warning("%s; continuing headless", self.ui.error)
            self.ui = HeadlessUI()
        self.wake.start()
        attach = getattr(self.wake, "attach_audio", None)
        self.scheduler.start()
        try:
            self.reminder_scheduler.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("reminder scheduler not started: %s", exc)
        try:
            self.ota.on_startup(health_ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("OTA startup guard: %s", exc)
        try:
            self.ota.start_daily_scheduler()
        except Exception as exc:  # noqa: BLE001
            logger.warning("OTA scheduler not started: %s", exc)
        if self.ota.config.enabled:
            try:
                threading.Thread(
                    target=lambda: self.ota.check(apply_if_newer=bool(self.ota.config.auto_update)),
                    name="grok-spot-ota-boot",
                    daemon=True,
                ).start()
            except Exception as exc:  # noqa: BLE001
                logger.warning("OTA boot check not started: %s", exc)
        try:
            self.audio.start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("audio device unavailable (%s); continuing with silent I/O", exc)
            self.audio = NullAudioIO(self.audio_config)
            self.audio.start()
        if attach is not None:
            try:
                if attach(self.audio):
                    logger.info("wake detector %s attached to raw 16 kHz mic stream", self.wake.name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("could not attach wake detector to mic: %s", exc)
        try:
            if self.speaker_id.attach_audio(self.audio):
                logger.info("speaker_id attached to raw mic stream")
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not attach speaker_id to mic: %s", exc)

        self._set_ui(mode="idle", status="idle", caption="")
        try:
            while not self._stop.is_set():
                await self._idle_until_wake()
                if self._stop.is_set():
                    break
                await self._run_session()
                self._set_ui(mode="idle", status="idle", caption="")
                if self.config.wake_mode == "always_on":
                    await asyncio.sleep(self._always_on_cooldown)
        finally:
            await self.shutdown()

    async def _idle_until_wake(self) -> None:
        clear = getattr(self.wake, "clear", None)
        if clear is not None:
            clear()  # drop wake hits left over from the session that just ended
        logger.info("idle — waiting for wake (%s)", self.wake.name)
        idle_caption = 'Say "Beacon"' if self.wake.name == "sherpa_kws" else ""
        if self.wake.name == "sherpa_kws":
            logger.info("IDLE: wake-word-only; no audio is streamed to Grok Voice until 'Beacon' is heard")
        self._set_ui(mode="idle", status="waiting", caption=idle_caption)
        while not self._stop.is_set():
            muted = self.hardware.is_muted()
            self.audio.set_hardware_muted(muted)
            ui_mode = "idle"
            caption = idle_caption
            if self.companion.snapshot().get("wink"):
                ui_mode = "wink"
                caption = self.companion.caption
            elif self.companion.snapshot().get("companion", {}).get("busy"):
                ui_mode = "companion"
                caption = self.companion.caption
            self.firewall.offline_mesh = self.offline.decide().mode != "online"
            badge = self.firewall.status().badge
            try:
                self.checkin.tick()
            except Exception:
                logger.debug("checkin tick skipped", exc_info=True)
            extra: dict[str, Any] = {"privacy_badge": badge}
            firing = self.reminders.firing()
            if firing:
                extra["reminder"] = firing[0]
                ui_mode = "alert"
            else:
                extra["reminder"] = None
            if self.checkin.session is not None:
                extra["checkin"] = self.checkin.session.public_dict()
                ui_mode = "alert"
            else:
                extra["checkin"] = None
            self._set_ui(muted=muted, mode=ui_mode, caption=caption, extra=extra)
            net = lan_status()
            self.companion.update_status(
                muted=muted,
                voice=self.voice,
                persona=self.persona.name,
                wifi=net.wifi,
            )
            chunk = await asyncio.to_thread(self.audio.read, 0.05)
            if chunk:
                self.wake.feed_audio(chunk, self.config.sample_rate)
            if self.hardware.poll_wake():
                self.wake.trigger()
            if await asyncio.to_thread(self.wake.wait, 0.05):
                if muted:
                    logger.info("wake ignored while muted")
                    continue
                return
            await asyncio.sleep(0)

    def _start_companion(self) -> None:
        cfg = self._companion_cfg
        if not cfg.get("enabled", True):
            return
        try:
            server = CompanionServer(
                self.companion,
                host=str(cfg.get("bind") or "0.0.0.0"),
                port=int(cfg.get("port") or 8742),
                extra=self._companion_extra,
                mdns=bool(cfg.get("mdns", True)),
                webui=self._webui_context() if cfg.get("webui", True) else None,
            )
            server.start()
            self.companion_server = server
            self.intercom.http_port = server.port
        except Exception as exc:  # noqa: BLE001
            logger.warning("companion server not started: %s", exc)

    def _privacy_badge(self) -> str | None:
        self.firewall.offline_mesh = self.offline.decide().mode != "online" or bool(self.offline.force_offline)
        return privacy_badge_label(
            amazon_blocked=self.firewall.policy.amazon_would_be_blocked(),
            offline_mesh=self.firewall.offline_mesh,
        )

    def _companion_extra(self) -> dict[str, Any]:
        fw = self.firewall.status()
        net = lan_status()
        return {
            "usage": self.usage.snapshot().as_dict(),
            "offline": self.offline.status(),
            "smarthome": self.smarthome.summary(),
            "tv": self.tv.summary(),
            "smart_home": self.local_home.summary(),
            "firewall": fw.as_dict(),
            "privacy_badge": fw.badge,
            "privacy_subtitle": privacy_badge_subtitle(fw.badge),
            "intercom": self.intercom.status(),
            "wyoming": self.wyoming.status(),
            "pqe": provider_status(self.pqe),
            "memory_preview": viewer_lines(self.memory),
            "wifi": net.wifi,
            "network": net.as_dict(),
            "active_speaker": self._active_speaker_snapshot(),
            "people_count": len(self.people.list_profiles()),
            "speaker_id": {
                "enabled": self.speaker_id.enabled,
                "backend": self.speaker_id.backend_name,
                "available": self.speaker_id.available(),
                "enrollment": self.speaker_id.enrollment_status(),
            },
            "ota": self.ota.status(),
            "reminders": {
                "count": len(self.reminders.list_reminders()),
                "hardware_refresh_enabled": self.reminders.hardware_refresh_enabled(),
                "firing": self.reminders.firing(),
            },
            "find_device": self.find_devices.summary(),
            "checkin": self.checkin.summary(),
        }

    def _webui_context(self) -> WebUIContext:
        return WebUIContext(
            extra=self._companion_extra,
            on_settings=self.apply_web_settings,
            get_memory=self.memory.export_markdown,
            put_memory=lambda text, replace: self.memory.import_markdown(text, replace=replace),
            export_bundle=self.export_settings_bundle,
            import_bundle=self.import_settings_bundle,
            get_firewall=lambda: self.firewall.status().as_dict(),
            get_intercom=self.intercom.status,
            drop_in=lambda payload: self.intercom.handle_invite(payload).as_dict()
            if payload.get("invite_id") or payload.get("status")
            else self.intercom.invite(payload.get("to_id")).as_dict(),
            get_tv=lambda: self.tv.status(probe=False),
            handle_tv=self.handle_tv_api,
            handle_smarthome=self.handle_smarthome_api,
            people_dispatch=self.handle_people_api,
            handle_ota=self.ota.handle_api,
            handle_reminders=self.reminders.handle_api,
            handle_find_device=self.find_devices.handle_api,
            handle_checkin=self.checkin.handle_api,
            handle_checkin_ws=self.checkin.handle_ws,
            mobile=self.mobile,
        )

    def apply_web_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Apply phone-UI settings, persist to YAML, and update live daemon state."""
        if "persona" in patch and patch["persona"]:
            self.apply_persona(str(patch["persona"]))
        if "voice" in patch and patch["voice"]:
            self.apply_voice(str(patch["voice"]))
        if "language" in patch and patch["language"]:
            self.apply_language(str(patch["language"]))
        if "muted" in patch:
            muted = bool(patch["muted"])
            self.audio.set_hardware_muted(muted)
            self.companion.update_status(muted=muted)
            self._set_ui(muted=muted)
        if "volume_pct" in patch:
            self.companion.update_status(volume_pct=int(patch["volume_pct"]))
        if patch.get("brightness") is not None or patch.get("brightness_pct") is not None:
            value = parse_brightness_patch(patch, int(self.companion.brightness))
            self._apply_brightness(value, persist=False)
        if "smarthome_enabled" in patch:
            self.smarthome.enabled = bool(patch["smarthome_enabled"])
        if "mesh_enabled" in patch:
            self.set_force_offline(bool(patch["mesh_enabled"]))
        if "firewall_enabled" in patch:
            self.firewall.policy.enabled = bool(patch["firewall_enabled"])
        if "intercom_enabled" in patch:
            self.intercom.enabled = bool(patch["intercom_enabled"])
        path = self.config.config_path
        if path:
            persist_settings(
                path,
                voice=self.voice.capitalize() if self.voice else None,
                persona=self.persona.name,
                language=self.language,
                smarthome_enabled=self.smarthome.enabled,
                mesh_enabled=bool(self.offline.force_offline),
                auto_failover=self.offline.auto_failover,
                companion_enabled=bool(self._companion_cfg.get("enabled", True)),
                firewall_enabled=self.firewall.policy.enabled,
                intercom_enabled=self.intercom.enabled,
                brightness=int(self.companion.brightness),
            )
        return {"ok": True, **self.companion.snapshot(), **self._companion_extra()}

    def handle_tv_api(self, method: str, route: str, body: dict[str, Any]) -> dict[str, Any]:
        """Companion REST dispatcher for /api/tv/*. Never returns the pairing token."""
        if route.endswith("/status") or route == "/api/tv":
            return self.tv.status(probe=method == "GET")
        if route.endswith("/discover"):
            return self.tv.discover()
        if route.endswith("/config"):
            return self.tv.apply_config(body)
        if route.endswith("/pair"):
            return self.tv.pair()
        if route.endswith("/power"):
            return self.tv.power(str(body.get("action") or "toggle"))
        if route.endswith("/key"):
            return self.tv.send_key(str(body.get("key") or ""), count=int(body.get("count") or 1))
        if route.endswith("/app"):
            return self.tv.launch_app(str(body.get("app") or ""))
        if route.endswith("/type") or route.endswith("/text"):
            submit = body.get("submit")
            return self.tv.type_text(
                str(body.get("text") or body.get("query") or ""),
                submit=True if submit is None else bool(submit),
            )
        if route.endswith("/search"):
            submit = body.get("submit")
            return self.tv.search(
                str(body.get("query") or body.get("text") or ""),
                app=body.get("app"),
                submit=True if submit is None else bool(submit),
            )
        return {"ok": False, "error": f"unknown TV route {route}"}

    def handle_smarthome_api(self, method: str, route: str, body: dict[str, Any]) -> dict[str, Any]:
        """Companion REST dispatcher for /api/smarthome/*. Never returns Tuya local keys."""
        return self.local_home.handle_api(method, route, body)

    def _apply_brightness(self, value: int, *, persist: bool = True) -> int:
        """Update live backlight, companion snapshot, and optionally config.yaml."""
        value = clamp_brightness(value)
        if self.on_brightness is not None:
            self.on_brightness(value)
        else:
            apply_backlight(value, self.config.section("hardware").get("backlight_sysfs"))
        self.companion.update_status(brightness=value)
        if persist and self.config.config_path:
            persist_settings(self.config.config_path, brightness=value)
        return value

    def export_settings_bundle(self) -> dict[str, Any]:
        raw = dict(self.config.raw)
        return export_bundle(raw, memory_markdown=self.memory.export_markdown())

    def import_settings_bundle(self, bundle: dict[str, Any]) -> dict[str, Any]:
        merged = import_bundle(self.config.raw, bundle)
        self.config.raw.update(merged)
        markdown = str(bundle.get("memory_markdown") or "")
        if markdown.strip():
            self.memory.import_markdown(markdown, replace=False)
        path = self.config.config_path
        if path:
            persist_settings(
                path,
                voice=str((merged.get("voice") or {}).get("name") or self.voice),
                persona=str((merged.get("persona") or {}).get("preset") or self.persona.name),
                language=str((merged.get("spot") or {}).get("language") or self.language),
                smarthome_enabled=bool((merged.get("smarthome") or {}).get("enabled", self.smarthome.enabled)),
                mesh_enabled=bool((merged.get("mesh") or {}).get("enabled", False)),
                firewall_enabled=bool((merged.get("firewall") or {}).get("enabled", True)),
                intercom_enabled=bool((merged.get("intercom") or {}).get("enabled", True)),
                brightness=(merged.get("spot") or {}).get("brightness"),
            )
        brightness = (merged.get("spot") or {}).get("brightness")
        if brightness is not None:
            self._apply_brightness(int(brightness), persist=False)
        persona = (merged.get("persona") or {}).get("preset")
        if persona:
            self.apply_persona(str(persona))
        voice = (merged.get("persona") or {}).get("voice") or (merged.get("voice") or {}).get("name")
        if voice:
            self.apply_voice(str(voice))
        return {"ok": True}

    async def _run_offline_session(self, decision_reason: str) -> None:
        logger.info("offline / mesh session (%s)", decision_reason)
        self._set_ui(mode="offline", status="offline", caption="Offline")
        self.companion.update_status(offline=True, mode="offline")
        reply = self.offline.handle_query_text("internet down")
        if reply.audio:
            self.audio.play(reply.audio)
        else:
            self._play_chime()
        self._set_ui(mode="offline", caption=(reply.text or "")[:80])
        await asyncio.sleep(2.0)

    def _speaker_busy(self) -> bool:
        """True while Grok audio is queued/playing or the echo-guard tail is running."""
        fn = getattr(self.audio, "playback_active", None)
        if fn is not None:
            try:
                return bool(fn())
            except Exception:
                return False
        return False

    def is_speaking_now(self) -> bool:
        client = self._active_client
        if client is None:
            return False
        return bool(client.state.speaking) or self._speaker_busy()

    def request_barge_in(self, source: str = "tap") -> bool:
        """Thread-safe: ask the session loop to stop Grok talking (touchscreen tap)."""
        if not self.is_speaking_now():
            return False
        self._barge_in_source = source
        self._barge_in_requested = True
        return True

    def _wake_hit(self) -> bool:
        consume = getattr(self.wake, "consume", None)
        if consume is not None:
            return bool(consume())
        return False

    async def _barge_in(self, client: RealtimeClient, source: str) -> None:
        logger.info("barge-in (%s): stopping Grok speech", source)
        self.audio.clear_playback()
        await client.cancel_response()
        self.audio.clear_playback()
        self.audio.set_speaking(False)
        tone = getattr(self.audio, "play_tone", None)
        if tone is not None:
            try:
                tone([(1318.5, 0.06), (1760.0, 0.08)], amp=0.16)
            except Exception:
                pass
        self._set_ui(mode="listening", status="listening", caption="Stopped")

    async def _run_session(self) -> None:
        decision = self.offline.decide()
        if decision.mode != "online":
            await self._run_offline_session(decision.reason)
            return
        if not self.config.api_key:
            logger.error("XAI_API_KEY is not set; cannot open a realtime session")
            self._set_ui(mode="idle", caption="Set XAI_API_KEY")
            await asyncio.sleep(1.5)
            return
        self.usage.begin_session()

        self._session_transcripts = []
        last_activity = time.monotonic()
        idle_timeout = self.config.idle_timeout_seconds
        sherpa_cfg = self.config.section("wake").get("sherpa_kws") or {}
        post_reply_enabled = self.wake.name == "sherpa_kws"
        post_reply_seconds = POST_REPLY_CLOSE_SECONDS
        if self.wake.name == "sherpa_kws":
            idle_timeout = float(sherpa_cfg.get("idle_timeout_seconds") or 10)
            try:
                post_reply_seconds = float(
                    sherpa_cfg.get("post_reply_close_seconds") or POST_REPLY_CLOSE_SECONDS
                )
            except (TypeError, ValueError):
                post_reply_seconds = POST_REPLY_CLOSE_SECONDS
        had_reply = False
        reply_finished_at: float | None = None

        def on_audio(pcm: bytes) -> None:
            self.audio.set_speaking(True)
            self.audio.play(pcm)
            self._set_ui(mode="speaking", audio_level=rms_level(pcm), status="speaking")

        def on_interrupt() -> None:
            self.audio.clear_playback()
            self.audio.set_speaking(False)
            self._set_ui(mode="listening", status="listening")

        def on_state(state: SessionState) -> None:
            nonlocal last_activity
            last_activity = time.monotonic()
            if state.user_transcript:
                self._session_transcripts.append(state.user_transcript)
            mode = "listening" if state.listening else "thinking" if state.thinking else "speaking" if state.speaking else "listening"
            caption = state.user_transcript or state.assistant_transcript
            self.audio.set_speaking(state.speaking)
            self._set_ui(mode=mode, caption=caption[-80:] if caption else "", status=mode)

        self._barge_in_requested = False
        try:
            self.speaker_id.begin_identify()
        except Exception:
            logger.debug("speaker identify start failed", exc_info=True)
        client = RealtimeClient(
            url=self.config.realtime_url,
            api_key=self.config.api_key,
            instructions=self.build_instructions(),
            voice=normalize_voice(self.voice),
            tools=self.tools,
            sample_rate=self.config.sample_rate,
            reasoning_effort=self.config.section("api").get("reasoning_effort"),
            goodbye_phrases=self.config.goodbye_phrases,
            on_audio=on_audio,
            on_interrupt=on_interrupt,
            on_state=on_state,
        )
        self._active_client = client
        logger.info("opening realtime session %s", self.config.realtime_url)
        self._set_ui(mode="listening", status="connecting")
        try:
            await client.connect()
        except Exception as exc:  # noqa: BLE001
            logger.error("failed to connect: %s", exc)
            if self.offline.auto_failover or self.offline.force_offline:
                await self._run_offline_session(str(exc))
                return
            self._set_ui(mode="idle", caption="Connection failed")
            await asyncio.sleep(1.5)
            return

        try:
            while not self._stop.is_set() and not client.state.closed:
                muted = self.hardware.is_muted()
                self.audio.set_hardware_muted(muted)
                chunk = await asyncio.to_thread(self.audio.read, 0.04)
                if chunk and not muted:
                    await client.send_audio(chunk)
                    if rms_level(chunk) > 0.04:
                        last_activity = time.monotonic()
                    if not self.speaker_id.attached:
                        try:
                            self.speaker_id.feed(chunk, self.config.sample_rate)
                        except Exception:
                            pass
                # Same wake word interrupts Grok mid-sentence (mic uplink stays
                # echo-muted; the local spotter hears the raw mic instead).
                hit = self._wake_hit()
                tap = self._barge_in_requested
                if hit or tap:
                    self._barge_in_requested = False
                    source = self._barge_in_source if tap and not hit else "wake word"
                    if self.is_speaking_now():
                        await self._barge_in(client, source)
                        # Mid-reply "Beacon" barge-in: keep the session open for
                        # the new request instead of closing after the old reply.
                        had_reply = False
                        reply_finished_at = None
                    else:
                        logger.info("wake word heard during session while not speaking; ignored")
                    last_activity = time.monotonic()
                speaker_busy = self._speaker_busy()
                busy = session_is_busy(
                    speaking=bool(client.state.speaking),
                    thinking=bool(client.state.thinking),
                    speaker_busy=speaker_busy,
                    pending_tool_outputs=int(client.state.pending_tool_outputs or 0),
                    awaiting_tool_followup=bool(client.state.awaiting_tool_followup),
                    response_active=bool(getattr(client, "_response_active", False)),
                )
                now = time.monotonic()
                if client.state.speaking or speaker_busy:
                    had_reply = True
                    reply_finished_at = None
                    last_activity = now
                elif busy:
                    last_activity = now
                    reply_finished_at = None
                elif had_reply and reply_finished_at is None:
                    reply_finished_at = now
                if client.goodbye_requested:
                    logger.info("goodbye detected; closing session")
                    break
                reason = session_close_reason(
                    now=now,
                    last_activity=last_activity,
                    idle_timeout=idle_timeout,
                    had_reply=had_reply,
                    reply_finished_at=reply_finished_at,
                    busy=busy,
                    post_reply_enabled=post_reply_enabled,
                    post_reply_seconds=post_reply_seconds,
                )
                if reason:
                    logger.info("%s; closing session", reason)
                    break
                if client.ws is None:
                    break
                await asyncio.sleep(0)
        finally:
            self._active_client = None
            self._barge_in_requested = False
            await client.close()
            self.audio.set_speaking(False)
            self.audio.clear_playback()
            self.usage.end_session()
            self._save_session_note()

    def _save_session_note(self) -> None:
        snippets = [text.strip() for text in self._session_transcripts if text and text.strip()]
        if not snippets:
            return
        unique: list[str] = []
        for item in snippets:
            if item not in unique:
                unique.append(item)
        summary = " / ".join(unique[-4:])
        if len(summary) > 240:
            summary = summary[:237] + "..."
        self.memory.add_conversation_note(summary)

    async def shutdown(self) -> None:
        self._stop.set()
        self.scheduler.stop()
        try:
            self.reminder_scheduler.stop()
        except Exception:
            pass
        try:
            self.ota.stop()
        except Exception:
            pass
        self.wake.stop()
        try:
            self.speaker_id.stop()
        except Exception:
            pass
        self.audio.stop()
        self.ui.stop()
        self.hardware.close()
        self.memory.close()
        self.tasks.close()
        if self.companion_server:
            self.companion_server.stop()
        self.intercom.stop()
        self.wyoming.stop()
        if self.mqtt:
            self.mqtt.close()
        logger.info("grok-spot stopped")

    def request_stop(self) -> None:
        self._stop.set()
        self.wake.trigger()
