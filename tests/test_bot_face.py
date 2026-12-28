import os

import pytest

from grok_spot.bot_face import DEMO_SEQUENCE, blink_amount, compute_pose
from grok_spot.cli import build_parser
from grok_spot.ui import UIState, demo_state_at, render_frame

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")

pygame = pytest.importorskip("pygame")


STATES = [
    UIState(mode="idle", persona="snarky"),
    UIState(mode="listening", persona="snarky", audio_level=0.7),
    UIState(mode="thinking", persona="snarky"),
    UIState(mode="speaking", persona="friendly", audio_level=0.8),
    UIState(mode="speaking", persona="snarky", audio_level=0.8),
    UIState(mode="alert", persona="snarky", alert=True, timer_label="Tea"),
    UIState(mode="idle", persona="snarky", muted=True),
    UIState(mode="wink", persona="snarky"),
    UIState(mode="companion", persona="snarky", caption="Running tests"),
]


def test_demo_ui_cli_flag() -> None:
    args = build_parser().parse_args(["--demo-ui"])
    assert args.demo_ui is True


def test_blink_and_pose_vary_by_state() -> None:
    assert 0.0 <= blink_amount(0.2) <= 1.0
    idle = compute_pose(UIState(mode="idle"), 0.4)
    listening = compute_pose(UIState(mode="listening", audio_level=0.9), 0.4)
    thinking = compute_pose(UIState(mode="thinking"), 0.4)
    speaking = compute_pose(UIState(mode="speaking", persona="snarky", audio_level=0.8), 0.4)
    assert listening.eye_open > idle.eye_open
    assert thinking.eye_open < idle.eye_open
    assert speaking.mouth > idle.mouth
    assert speaking.smirk > 0
    assert listening.ring_energy > idle.ring_energy
    wink = compute_pose(UIState(mode="wink"), 0.4)
    assert wink.wink >= 0.5
    assert wink.smirk > idle.smirk * 0.5


@pytest.mark.parametrize("state", STATES)
def test_headless_render_all_states(state: UIState) -> None:
    surface = render_frame(state, 1.25, size=480, dummy=True)
    assert surface.get_width() == 480
    assert surface.get_height() == 480
    # The slate-gray head should occupy the middle of the round panel.
    color = surface.get_at((240, 220))
    assert color[3] > 0
    assert tuple(color[:3]) != (0, 0, 0)
    # Headset cyan should appear on at least one earcup.
    cyanish = False
    for y in range(180, 310, 3):
        for x in list(range(50, 130, 3)) + list(range(350, 430, 3)):
            pixel = surface.get_at((x, y))
            if pixel[2] > 160 and pixel[1] > 140 and pixel[0] < 120:
                cyanish = True
                break
        if cyanish:
            break
    if state.mode != "alert" and not state.muted:
        assert cyanish


def test_transparent_logo_corners() -> None:
    surface = render_frame(UIState(mode="idle"), 0.4, transparent=True, dummy=True)
    assert surface.get_at((0, 0))[3] == 0
    assert surface.get_at((240, 220))[3] > 0


def test_demo_timeline_cycles_showcase_states() -> None:
    names = [name for name, _ in DEMO_SEQUENCE]
    assert names == ["idle", "listening", "thinking", "speaking", "snarky"]
    assert demo_state_at(0.1).mode == "idle"
    assert demo_state_at(3.0).mode == "listening"
    speaking = demo_state_at(8.0)
    assert speaking.mode == "speaking"


def _count_color(surface, color, box) -> int:
    x0, y0, x1, y1 = box
    return sum(
        1
        for y in range(y0, y1)
        for x in range(x0, x1)
        if tuple(surface.get_at((x, y))[:3]) == color
    )


METAL_DIM_RGB = (132, 142, 154)
AMBER_RGB = (255, 176, 32)
TOP_BADGE_BAND = (150, 18, 330, 56)
BOTTOM_CLOCK_SLOT = (150, 395, 330, 450)


def _badge_band_pixels(surface):
    x0, y0, x1, y1 = TOP_BADGE_BAND
    return [tuple(surface.get_at((x, y))[:3]) for y in range(y0, y1) for x in range(x0, x1)]


def test_idle_muted_label_does_not_overlap_privacy_badge() -> None:
    from grok_spot.bot_face import AMBER

    assert tuple(AMBER) == AMBER_RGB
    for badge in ("LOCAL ONLY", "OFFLINE MESH"):
        plain = render_frame(UIState(mode="idle", extra={"privacy_badge": badge}), 1.25, size=480, dummy=True)
        muted = render_frame(
            UIState(mode="idle", muted=True, extra={"privacy_badge": badge}), 1.25, size=480, dummy=True
        )
        # The badge band must look exactly as it does when not muted: the old
        # "Muted" text used to be painted across the pill here.
        assert _badge_band_pixels(muted) == _badge_band_pixels(plain)
        # The mute indicator moves to its own amber pill in the clock slot.
        assert _count_color(muted, AMBER_RGB, BOTTOM_CLOCK_SLOT) > 40
        assert _count_color(plain, AMBER_RGB, BOTTOM_CLOCK_SLOT) == 0


def test_idle_muted_pill_stays_inside_round_panel() -> None:
    muted = render_frame(UIState(mode="idle", muted=True), 1.25, size=480, dummy=True)
    assert _count_color(muted, AMBER_RGB, BOTTOM_CLOCK_SLOT) > 40
    amber_pts = [
        (x, y)
        for y in range(380, 480)
        for x in range(0, 480)
        if tuple(muted.get_at((x, y))[:3]) == AMBER_RGB
    ]
    assert amber_pts
    for x, y in amber_pts:
        assert (x - 239.5) ** 2 + (y - 239.5) ** 2 < (240 - 12) ** 2


def test_non_idle_muted_label_keeps_top_position() -> None:
    muted = render_frame(UIState(mode="listening", muted=True), 1.25, size=480, dummy=True)
    assert _count_color(muted, METAL_DIM_RGB, TOP_BADGE_BAND) > 10
    assert _count_color(muted, AMBER_RGB, BOTTOM_CLOCK_SLOT) == 0
