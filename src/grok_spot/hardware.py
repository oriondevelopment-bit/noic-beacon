"""Hardware button / mute hook interface, including Echo Spot sysfs mute."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger("grok_spot.hardware")

# 1st-gen Echo Spot LCD backlight. Users cannot dim below 10% (black-out guard).
BACKLIGHT_SYSFS = Path("/sys/class/leds/lcd-backlight/brightness")
BRIGHTNESS_MIN = 25
BRIGHTNESS_MAX = 255
BRIGHTNESS_DEFAULT = 200  # ~78%
BRIGHTNESS_STEP = 26  # ~10% of the 25–255 span


def clamp_brightness(value: Any) -> int:
    """Clamp a raw backlight value to the safe 25–255 (10%–100%) range."""
    try:
        raw = int(round(float(value)))
    except (TypeError, ValueError):
        return BRIGHTNESS_DEFAULT
    return max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, raw))


def brightness_to_pct(value: Any) -> int:
    """Map 25–255 onto 10–100 so the phone slider and touchscreen % agree."""
    clamped = clamp_brightness(value)
    span = BRIGHTNESS_MAX - BRIGHTNESS_MIN
    return int(round(10 + (clamped - BRIGHTNESS_MIN) * 90 / span))


def pct_to_brightness(pct: Any) -> int:
    """Map 10–100% onto the safe 25–255 backlight range."""
    try:
        pct_i = int(round(float(pct)))
    except (TypeError, ValueError):
        pct_i = brightness_to_pct(BRIGHTNESS_DEFAULT)
    pct_i = max(10, min(100, pct_i))
    span = BRIGHTNESS_MAX - BRIGHTNESS_MIN
    return int(round(BRIGHTNESS_MIN + (pct_i - 10) * span / 90))


def parse_brightness_patch(patch: dict[str, Any], current: int = BRIGHTNESS_DEFAULT) -> int:
    """Accept ``brightness`` (25–255) or ``brightness_pct`` (10–100) from the phone UI."""
    if patch.get("brightness") is not None:
        return clamp_brightness(patch["brightness"])
    if patch.get("brightness_pct") is not None:
        return pct_to_brightness(patch["brightness_pct"])
    return clamp_brightness(current)


def apply_backlight(value: Any, path: str | Path | None = None) -> bool:
    """Write clamped brightness to sysfs. No-op (False) if the path is missing."""
    target = Path(path) if path is not None else BACKLIGHT_SYSFS
    clamped = clamp_brightness(value)
    try:
        if not target.exists():
            return False
        target.write_text(f"{clamped}\n", encoding="utf-8")
        return True
    except OSError as exc:
        logger.debug("backlight sysfs write skipped: %s", exc)
        return False


class HardwareHooks(Protocol):
    def is_muted(self) -> bool: ...
    def poll_wake(self) -> bool: ...
    def close(self) -> None: ...


class NullHardware:
    def is_muted(self) -> bool:
        return False

    def poll_wake(self) -> bool:
        return False

    def close(self) -> None:
        return None


class EchoSpotHardware:
    """Best-effort hooks for a rooted Echo Spot 1st gen (rook).

    Mute state is read from the MediaTek privacy sysfs node used by Fire OS.
    Action / mute button wake can be extended by a board-specific input reader.
    """

    def __init__(self, mute_sysfs: str = "/sys/devices/soc/10010000.keypad/privacy_state"):
        self.mute_path = Path(mute_sysfs)
        self._last_wake = False

    def is_muted(self) -> bool:
        try:
            raw = self.mute_path.read_text(encoding="utf-8").strip().lower()
        except OSError:
            return False
        return raw in {"1", "on", "muted", "true", "privacy"}

    def poll_wake(self) -> bool:
        return False

    def close(self) -> None:
        return None


def build_hardware(echo_spot: bool, mute_sysfs: str) -> HardwareHooks:
    if echo_spot:
        logger.info("Echo Spot hardware hooks enabled (%s)", mute_sysfs)
        return EchoSpotHardware(mute_sysfs)
    return NullHardware()
