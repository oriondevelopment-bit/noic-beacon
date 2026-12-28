"""Configuration loading for grok-spot."""

from __future__ import annotations

import os
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from grok_spot.ota import DEFAULT_OTA_PUBLIC_KEY

DEFAULTS: dict[str, Any] = {
    "api": {
        "model": "grok-voice-latest",
        "url": "wss://api.grok.com/v1/realtime",
        "reasoning_effort": "none",
    },
    "session": {
        "idle_timeout_seconds": 20,
        "goodbye_phrases": [
            "goodbye",
            "good bye",
            "stop",
            "that's all",
            "that is all",
            "end session",
            "hang up",
        ],
    },
    "voice": {"name": "Ara", "sample_rate": 24000},
    "wake": {
        "backend": "keyboard",
        "ptt_keys": ["space", "enter"],
        "phrases": ["Hey Grok", "Hey NOIC"],
        "custom_models": {},
        "openwakeword": {
            "models": ["hey_jarvis"],
            "threshold": 0.5,
            "inference_framework": "onnx",
        },
        "sherpa_kws": {
            "worker": "/data/grok-spot/kws_worker.py",
            "model_dir": "/data/grok-spot/models/kws-gigaspeech-3.3m",
            "threshold": 0.25,
            "score": 1.0,
            "cooldown_seconds": 0.8,
            "idle_timeout_seconds": 10,
            "post_reply_close_seconds": 1.5,
        },
    },
    "audio": {
        "input_device": None,
        "output_device": None,
        "sample_rate": 24000,
        "channels": 1,
        "block_ms": 40,
        "mute_mic_while_speaking": True,
        "duck_while_speaking": True,
        "duck_gain": 0.15,
    },
    "persona": {"preset": "snarky", "custom_instructions": None, "voice": None},
    "tools": {"web_search": True, "x_search": False},
    "home_assistant": {"enabled": "auto", "timeout_seconds": 8},
    "smarthome": {
        "enabled": True,
        "lan_discovery": True,
        "mqtt": {"enabled": False, "host": None, "port": 1883, "topic_prefix": "grok-spot"},
        "matter": {"enabled": "auto"},
    },
    "tv": {
        "enabled": False,
        "ip": "",
        "mac": "",
        "port": 8002,
        "use_tls": True,
        "token": "",
        "name": "NOIC Beacon",
        "tv_playa_url": "",
    },
    "smart_home": {
        "lights": [],
        "thermostat": {
            "enabled": False,
            "name": "Thermostat",
            "backend": "matter_server",
            "matter_server_url": "ws://127.0.0.1:5580/ws",
            "node_id": None,
            "endpoint_id": 1,
            "unit": "F",
            "min_temp_f": 50,
            "max_temp_f": 85,
            "chip_tool": "",
        },
    },
    "mesh": {
        "enabled": False,
        "auto_failover": True,
        "provider": "external",
        "url": None,
        "node_command": None,
        "repeater_command": None,
        "plugin": None,
    },
    "offline": {
        "auto_failover": True,
        "tts_backend": "auto",
        "tts_voice": None,
        "check_host": "api.grok.com",
        "check_timeout_seconds": 3,
    },
    "companion": {
        "enabled": True,
        "bind": "0.0.0.0",
        "port": 8742,
        "mdns": True,
        "wink_seconds": 1.6,
        "webui": True,
    },
    "firewall": {
        "enabled": True,
        "mode": "dry-run",
        "allow_hosts": [],
        "allow_cidrs": [],
        "block_hosts": [],
        "home_assistant_host": None,
    },
    "intercom": {
        "enabled": True,
        "group": "239.255.87.42",
        "port": 8744,
    },
    "wyoming": {
        "enabled": False,
        "bind": "0.0.0.0",
        "port": 10700,
    },
    "pqe": {
        "backend": "unconfigured",
        "plugin": None,
    },
    "ota": {
        "enabled": True,
        "auto_update": True,
        "check_hour": 3,
        "manifest_url": "https://github.com/oriondevelopment-bit/noic-beacon/releases/latest/download/manifest.json",
        "public_key": DEFAULT_OTA_PUBLIC_KEY,
        "repo": "oriondevelopment-bit/noic-beacon",
        "install_root": "",
    },
    "reminders": {
        "enabled": True,
        "hardware_refresh": True,
        "snooze_minutes": 12,
    },
    "find_device": {"enabled": True, "devices": []},
    "checkin": {
        "enabled": True,
        "require_answer": True,
        "auto_answer": False,
        "auto_answer_seconds": 5,
        "dnd": False,
        "pin": "",
        "callers": [],
    },
    "usage": {"allowance_minutes": 300, "reset_day": 1},
    "spot": {"language": "English", "hostname": "grok-spot", "brightness": 200},
    "ui": {
        "enabled": True,
        "size": 480,
        "circular": True,
        "fps": 30,
        "show_captions": True,
    },
    "memory": {
        "db_path": "~/.local/share/grok-spot/grok-spot.db",
        "markdown_path": None,
        "people_dir": None,
        "max_people_in_prompt": 12,
        "max_facts_in_prompt": 16,
        "max_notes_in_prompt": 4,
        "friend_mode": True,
    },
    "speaker_id": {
        "enabled": True,
        "backend": "sherpa_speaker_id",
        "model_path": "/data/grok-spot/models/3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx",
        "worker": "/data/grok-spot/speaker_id_worker.py",
        "python_bin": "/data/grok-spot/glibc-py/bin/python3",
        "threshold": 0.60,
        "min_audio_seconds": 1.5,
        "max_audio_seconds": 3.0,
        "enroll_samples": 3,
        "friend_mode": True,
    },
    "hardware": {
        "echo_spot": False,
        "mute_sysfs": "/sys/devices/soc/10010000.keypad/privacy_state",
        "backlight_sysfs": "/sys/class/leds/lcd-backlight/brightness",
        # Phase 2 MediaTek ISP/V4L2 bridge. Echo Spot VN94DQ TECHO5 v1 stays false.
        "camera_v4l2": False,
    },
    "logging": {"level": "INFO"},
}

VOICE_ALIASES = {
    "ara": "ara",
    "rex": "rex",
    "sal": "sal",
    "eve": "eve",
    "leo": "leo",
}


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = deepcopy(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def expand_path(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def normalize_voice(name: str | None) -> str:
    if not name:
        return "ara"
    key = str(name).strip().lower()
    return VOICE_ALIASES.get(key, key)


def default_config_paths() -> list[Path]:
    env_path = os.environ.get("GROK_SPOT_CONFIG")
    paths: list[Path] = []
    if env_path:
        paths.append(Path(env_path).expanduser())
    paths.extend(
        [
            Path.cwd() / "config.yaml",
            Path.home() / ".config" / "grok-spot" / "config.yaml",
            Path("/etc/grok-spot/config.yaml"),
        ]
    )
    return paths


def load_yaml(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file {path} must contain a mapping")
    return data


@dataclass
class AppConfig:
    raw: dict[str, Any]
    config_path: Path | None = None
    api_key: str | None = None
    ha_url: str | None = None
    ha_token: str | None = None
    mqtt_username: str | None = None
    mqtt_password: str | None = None
    headless: bool = False
    ptt: bool = False
    wake_backend: str | None = None
    persona_override: str | None = None
    voice_override: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def section(self, name: str) -> dict[str, Any]:
        value = self.raw.get(name, {})
        return value if isinstance(value, dict) else {}

    @property
    def db_path(self) -> Path:
        env_db = os.environ.get("GROK_SPOT_DB")
        if env_db:
            return expand_path(env_db)
        return expand_path(self.section("memory").get("db_path", DEFAULTS["memory"]["db_path"]))

    @property
    def memory_markdown_path(self) -> Path:
        raw = self.section("memory").get("markdown_path")
        if raw:
            return expand_path(raw)
        return self.db_path.with_name("MEMORY.md")

    @property
    def people_dir(self) -> Path:
        raw = self.section("memory").get("people_dir")
        if raw:
            return expand_path(raw)
        return self.db_path.with_name("people")

    @property
    def friend_mode(self) -> bool:
        speaker = self.section("speaker_id")
        if "friend_mode" in speaker:
            return bool(speaker.get("friend_mode"))
        return bool(self.section("memory").get("friend_mode", True))

    @property
    def sample_rate(self) -> int:
        audio_rate = self.section("audio").get("sample_rate")
        voice_rate = self.section("voice").get("sample_rate")
        return int(audio_rate or voice_rate or 24000)

    @property
    def idle_timeout_seconds(self) -> float:
        return float(self.section("session").get("idle_timeout_seconds", 20))

    @property
    def goodbye_phrases(self) -> list[str]:
        phrases = self.section("session").get("goodbye_phrases") or DEFAULTS["session"]["goodbye_phrases"]
        return [str(p).lower() for p in phrases]

    @property
    def persona_name(self) -> str:
        return str(self.persona_override or self.section("persona").get("preset") or "snarky")

    @property
    def custom_instructions(self) -> str | None:
        value = self.section("persona").get("custom_instructions")
        return str(value) if value else None

    @property
    def configured_voice(self) -> str | None:
        return self.voice_override or self.section("persona").get("voice") or self.section("voice").get("name")

    @property
    def language(self) -> str:
        return str(self.section("spot").get("language") or "English")

    @property
    def hostname(self) -> str:
        return str(self.section("spot").get("hostname") or "grok-spot")

    @property
    def smarthome_enabled(self) -> bool:
        return bool(self.section("smarthome").get("enabled", True))

    @property
    def tv_enabled(self) -> bool:
        return bool(self.section("tv").get("enabled", False))

    @property
    def wake_mode(self) -> str:
        if self.wake_backend:
            return self.wake_backend
        if self.ptt:
            return "keyboard"
        return str(self.section("wake").get("backend") or "keyboard")

    @property
    def ui_enabled(self) -> bool:
        if self.headless:
            return False
        return bool(self.section("ui").get("enabled", True))

    @property
    def ha_enabled(self) -> bool:
        flag = self.section("home_assistant").get("enabled", "auto")
        if flag is False or str(flag).lower() in {"false", "off", "0", "no"}:
            return False
        if flag is True or str(flag).lower() in {"true", "on", "1", "yes"}:
            return bool(self.ha_url and self.ha_token)
        return bool(self.ha_url and self.ha_token)

    @property
    def realtime_url(self) -> str:
        api = self.section("api")
        base = str(api.get("url") or DEFAULTS["api"]["url"]).rstrip("?")
        model = str(api.get("model") or DEFAULTS["api"]["model"])
        if "model=" in base:
            return base
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}model={model}"


def load_config(
    path: str | Path | None = None,
    *,
    load_env: bool = True,
    overrides: dict[str, Any] | None = None,
) -> AppConfig:
    if load_env:
        load_dotenv()

    config_path: Path | None = None
    if path:
        config_path = Path(path).expanduser()
        file_data = load_yaml(config_path)
    else:
        file_data = {}
        for candidate in default_config_paths():
            if candidate.is_file():
                config_path = candidate
                file_data = load_yaml(candidate)
                break

    raw = _deep_merge(DEFAULTS, file_data)
    overrides = overrides or {}
    cfg = AppConfig(
        raw=raw,
        config_path=config_path,
        api_key=os.environ.get("XAI_API_KEY") or None,
        ha_url=(os.environ.get("HA_URL") or "").rstrip("/") or None,
        ha_token=os.environ.get("HA_TOKEN") or None,
        mqtt_username=os.environ.get("MQTT_USERNAME") or None,
        mqtt_password=os.environ.get("MQTT_PASSWORD") or None,
        headless=bool(overrides.get("headless", False)),
        ptt=bool(overrides.get("ptt", False)),
        wake_backend=overrides.get("wake_backend"),
        persona_override=overrides.get("persona"),
        voice_override=overrides.get("voice"),
    )
    return cfg
