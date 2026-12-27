"""Family Check-In: approved relatives say hello with live audio and video.

Caller → Beacon video works on 1st-gen Echo Spot: JPEG frames arrive over
HTTP/WebSocket and are painted onto the 480×480 framebuffer with a caller
banner. Beacon → caller video is automatic when a V4L2 ``/dev/video*`` node
exists. On TECHO5 v1 Echo Spot (``VN94DQ``) the GC0312 camera has no V4L2
node, so we report ``beacon_camera_available: false`` with a friendly note
instead of erroring.

Privacy: approved-caller token and/or PIN, Require Answer vs Family Auto-Answer
(with a 5-second chime and on-screen warning), and Do Not Disturb.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import logging
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import yaml

from grok_spot.splash import pixels_to_bgra

logger = logging.getLogger("grok_spot.checkin")

CARD_SIZE = 480
AUTO_ANSWER_SECONDS = 5.0
CAMERA_UNAVAILABLE_NOTE = (
    "2-way audio + your video on the Beacon screen. "
    "Beacon camera is not available on this OS."
)
CAMERA_AVAILABLE_NOTE = "2-way video is on. This Beacon has a camera."
BANNER = "FAMILY CALL"
END_HIT = (160, 360, 320, 430)
ANSWER_HIT = (70, 330, 230, 410)
DECLINE_HIT = (250, 330, 410, 410)

HttpFn = Callable[..., dict[str, Any]]
PlayFn = Callable[[bytes], None]


def tokens_match(offered: str, expected: str) -> bool:
    """Constant-time compare that never throws on length mismatch."""
    a = hashlib.sha256((offered or "").encode("utf-8")).digest()
    b = hashlib.sha256((expected or "").encode("utf-8")).digest()
    return secrets.compare_digest(a, b) and bool(offered) and bool(expected)


def _slug(value: str) -> str:
    text = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in str(value or "").strip().lower())
    return text.strip("-") or "caller"


def probe_v4l2_cameras(*, dev_dir: str | Path = "/dev") -> list[str]:
    """Return existing ``/dev/video*`` nodes. Empty on 1st-gen Echo Spot TECHO5 v1."""
    root = Path(dev_dir)
    found = sorted(str(path) for path in root.glob("video*") if path.exists())
    if found:
        return found
    return sorted(glob.glob(str(root / "video*")))


def beacon_camera_available(*, dev_dir: str | Path = "/dev", extra_flag: bool = False) -> bool:
    if extra_flag:
        return True
    return bool(probe_v4l2_cameras(dev_dir=dev_dir))


def jpeg_to_rgb(jpeg: bytes, *, size: int = CARD_SIZE) -> tuple[bytes, int, int] | None:
    """Decode JPEG bytes to RGB, scaled to ``size``×``size``. None if decoders missing."""
    if not jpeg:
        return None
    try:
        from PIL import Image
        import io

        image = Image.open(io.BytesIO(jpeg)).convert("RGB")
        image = image.resize((size, size))
        return image.tobytes(), size, size
    except Exception:
        pass
    try:
        import pygame
        import io

        surface = pygame.image.load(io.BytesIO(jpeg), "jpeg")
        surface = pygame.transform.smoothscale(surface, (size, size))
        raw = pygame.image.tostring(surface, "RGB")
        return raw, size, size
    except Exception:
        return None


def rgb_to_bgra(rgb: bytes, width: int, height: int) -> bytes:
    out = bytearray()
    row_stride = width * 3
    for y in range(height):
        start = y * row_stride
        row = rgb[start : start + row_stride]
        for x in range(width):
            i = x * 3
            r, g, b = row[i], row[i + 1], row[i + 2]
            out.extend((b, g, r, 255))
    return bytes(out)


def write_fb_bgra(data: bytes, path: str | Path = "/dev/fb0") -> bool:
    target = Path(path)
    try:
        with target.open("r+b", buffering=0) as fb:
            fb.write(data)
        return True
    except OSError as exc:
        logger.debug("framebuffer write skipped: %s", exc)
        return False


def circle_mask(size: int, x: int, y: int) -> bool:
    cx = cy = size / 2.0
    dx = x + 0.5 - cx
    dy = y + 0.5 - cy
    radius = size / 2.0 - 2
    return dx * dx + dy * dy <= radius * radius


def compose_call_bgra(
    frame_rgb: bytes | None,
    *,
    size: int = CARD_SIZE,
    caller_name: str = "Family",
    status: str = "On a family call",
    auto_answer_remaining: float | None = None,
) -> bytes:
    """Build a 480×480 BGRA frame with caller video (or a solid card) + banner."""
    pixels: list[list[tuple[int, int, int]]] = [[(8, 12, 18) for _ in range(size)] for _ in range(size)]
    if frame_rgb and len(frame_rgb) >= size * size * 3:
        for y in range(size):
            for x in range(size):
                if not circle_mask(size, x, y):
                    continue
                i = (y * size + x) * 3
                pixels[y][x] = (frame_rgb[i], frame_rgb[i + 1], frame_rgb[i + 2])
    else:
        for y in range(size):
            for x in range(size):
                if circle_mask(size, x, y):
                    pixels[y][x] = (12, 28, 36)
    # Banner strip
    for y in range(28, 78):
        for x in range(size):
            if circle_mask(size, x, y):
                pixels[y][x] = (20, 220, 255) if 32 <= y <= 36 or 70 <= y <= 74 else (8, 40, 48)
    _blit_label(pixels, BANNER, cy=52, color=(8, 12, 18), scale=3)
    _blit_label(pixels, caller_name.upper()[:18], cy=110, color=(20, 220, 255), scale=2)
    label = status if auto_answer_remaining is None else f"ANSWERING IN {int(auto_answer_remaining)} S"
    _blit_label(pixels, label.upper()[:28], cy=300, color=(236, 242, 248), scale=2)
    _blit_label(pixels, "END CALL", cy=390, color=(8, 12, 18), scale=2)
    # End-call pill
    for y in range(368, 422):
        for x in range(168, 312):
            if circle_mask(size, x, y):
                pixels[y][x] = (230, 80, 90)
    _blit_label(pixels, "END CALL", cy=395, color=(255, 255, 255), scale=2)
    return pixels_to_bgra(pixels)


_FONT = {
    " ": ["00000"] * 7,
    "A": ["01110", "10001", "10001", "11111", "10001", "10001", "10001"],
    "B": ["11110", "10001", "10001", "11110", "10001", "10001", "11110"],
    "C": ["01110", "10001", "10000", "10000", "10000", "10001", "01110"],
    "D": ["11110", "10001", "10001", "10001", "10001", "10001", "11110"],
    "E": ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
    "F": ["11111", "10000", "10000", "11110", "10000", "10000", "10000"],
    "G": ["01110", "10001", "10000", "10111", "10001", "10001", "01110"],
    "H": ["10001", "10001", "10001", "11111", "10001", "10001", "10001"],
    "I": ["11111", "00100", "00100", "00100", "00100", "00100", "11111"],
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
    "L": ["10000", "10000", "10000", "10000", "10000", "10000", "11111"],
    "M": ["10001", "11011", "10101", "10001", "10001", "10001", "10001"],
    "N": ["10001", "11001", "10101", "10011", "10001", "10001", "10001"],
    "O": ["01110", "10001", "10001", "10001", "10001", "10001", "01110"],
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "R": ["11110", "10001", "10001", "11110", "10100", "10010", "10001"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
    "U": ["10001", "10001", "10001", "10001", "10001", "10001", "01110"],
    "W": ["10001", "10001", "10001", "10101", "10101", "10101", "01010"],
    "Y": ["10001", "10001", "01010", "00100", "00100", "00100", "00100"],
    "0": ["01110", "10001", "10011", "10101", "11001", "10001", "01110"],
    "1": ["00100", "01100", "00100", "00100", "00100", "00100", "01110"],
    "2": ["01110", "10001", "00001", "00010", "00100", "01000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["10001", "10001", "10001", "11111", "00001", "00001", "00001"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["01110", "10000", "11110", "10001", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00001", "01110"],
    "-": ["00000", "00000", "00000", "11111", "00000", "00000", "00000"],
}


def _blit_label(
    pixels: list[list[tuple[int, int, int]]],
    text: str,
    *,
    cy: int,
    color: tuple[int, int, int],
    scale: int,
) -> None:
    glyphs = [_FONT.get(ch.upper(), _FONT[" "]) for ch in text]
    width = (5 * scale + scale) * len(glyphs)
    size = len(pixels)
    x0 = max(0, (size - width) // 2)
    for index, glyph in enumerate(glyphs):
        gx = x0 + index * (5 * scale + scale)
        for row, bits in enumerate(glyph):
            for col, bit in enumerate(bits):
                if bit != "1":
                    continue
                for dy in range(scale):
                    yy = cy + row * scale + dy - (7 * scale) // 2
                    if yy < 0 or yy >= size:
                        continue
                    for dx in range(scale):
                        xx = gx + col * scale + dx
                        if 0 <= xx < size:
                            pixels[yy][xx] = color


def checkin_hit_test(x: int, y: int, *, ringing: bool) -> str | None:
    def inside(rect: tuple[int, int, int, int]) -> bool:
        x0, y0, x1, y1 = rect
        return x0 <= x <= x1 and y0 <= y <= y1

    if ringing:
        if inside(ANSWER_HIT):
            return "answer"
        if inside(DECLINE_HIT):
            return "decline"
        return None
    if inside(END_HIT):
        return "end"
    return None


def draw_checkin_overlay(
    pygame: Any,
    surface: Any,
    session: dict[str, Any],
    *,
    size: int = CARD_SIZE,
    frame_surface: Any | None = None,
) -> None:
    cyan = (20, 220, 255)
    ink = (236, 242, 248)
    danger = (230, 80, 90)
    live = (70, 200, 138)
    bg = (8, 12, 18)
    cx = cy = size // 2
    if frame_surface is not None:
        scaled = pygame.transform.smoothscale(frame_surface, (size, size))
        surface.blit(scaled, (0, 0))
    else:
        pygame.draw.circle(surface, bg, (cx, cy), size // 2 - 2)
    pygame.draw.circle(surface, cyan, (cx, cy), size // 2 - 8, 5)
    try:
        title_font = pygame.font.SysFont("dejavusans", 28, bold=True)
        body_font = pygame.font.SysFont("dejavusans", 22, bold=True)
        btn_font = pygame.font.SysFont("dejavusans", 20, bold=True)
    except Exception:
        title_font = pygame.font.Font(None, 28)
        body_font = pygame.font.Font(None, 22)
        btn_font = pygame.font.Font(None, 20)
    banner = title_font.render(BANNER, True, cyan)
    surface.blit(banner, banner.get_rect(center=(cx, 56)))
    name = body_font.render(str(session.get("caller_name") or "Family"), True, ink)
    surface.blit(name, name.get_rect(center=(cx, 100)))
    ringing = str(session.get("state") or "") == "ringing"
    if ringing:
        remain = session.get("auto_answer_remaining")
        caption = "Incoming family call"
        if remain is not None:
            caption = f"Auto-answer in {int(remain)} s"
        cap = body_font.render(caption, True, ink)
        surface.blit(cap, cap.get_rect(center=(cx, 300)))
        answer = pygame.Rect(70, 330, 160, 80)
        decline = pygame.Rect(250, 330, 160, 80)
        pygame.draw.rect(surface, live, answer, border_radius=22)
        pygame.draw.rect(surface, danger, decline, border_radius=22)
        a = btn_font.render("Answer", True, bg)
        d = btn_font.render("Decline", True, ink)
        surface.blit(a, a.get_rect(center=answer.center))
        surface.blit(d, d.get_rect(center=decline.center))
    else:
        cap = body_font.render(str(session.get("status") or "On a family call"), True, ink)
        surface.blit(cap, cap.get_rect(center=(cx, 300)))
        end = pygame.Rect(160, 360, 160, 70)
        pygame.draw.rect(surface, danger, end, border_radius=22)
        e = btn_font.render("End Call", True, ink)
        surface.blit(e, e.get_rect(center=end.center))


@dataclass
class ApprovedCaller:
    id: str
    name: str
    token: str
    enabled: bool = True

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "enabled": bool(self.enabled),
            "token_present": bool(self.token),
        }

    def persist_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "token": self.token, "enabled": bool(self.enabled)}


def caller_from_mapping(raw: dict[str, Any] | None) -> ApprovedCaller:
    data = raw if isinstance(raw, dict) else {}
    name = str(data.get("name") or "Family").strip() or "Family"
    ident = str(data.get("id") or _slug(name)).strip() or _slug(name)
    token = str(data.get("token") or data.get("pin") or "").strip()
    return ApprovedCaller(id=ident, name=name, token=token, enabled=bool(data.get("enabled", True)))


def persist_checkin(path: str | Path, hub: "CheckInHub") -> None:
    config_path = Path(path)
    data: dict[str, Any] = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    data["checkin"] = hub.persist_dict()
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        logger.debug("could not chmod 600 %s", config_path)


@dataclass
class CheckInSession:
    id: str
    caller_id: str
    caller_name: str
    state: str = "ringing"  # ringing | active | ended
    started_at: float = field(default_factory=time.monotonic)
    auto_answer_at: float | None = None
    banner: str = BANNER

    def public_dict(self, *, now: float | None = None) -> dict[str, Any]:
        current = now if now is not None else time.monotonic()
        remaining = None
        if self.state == "ringing" and self.auto_answer_at is not None:
            remaining = max(0.0, self.auto_answer_at - current)
        return {
            "id": self.id,
            "caller_id": self.caller_id,
            "caller_name": self.caller_name,
            "state": self.state,
            "banner": self.banner,
            "status": "Incoming family call" if self.state == "ringing" else "On a family call",
            "auto_answer_remaining": remaining,
            "elapsed": max(0.0, current - self.started_at),
        }


class CheckInHub:
    def __init__(
        self,
        *,
        enabled: bool = True,
        require_answer: bool = True,
        auto_answer: bool = False,
        auto_answer_seconds: float = AUTO_ANSWER_SECONDS,
        dnd: bool = False,
        pin: str = "",
        callers: list[ApprovedCaller] | None = None,
        config_path: str | Path | None = None,
        camera_flag: bool = False,
        video_dir: str | Path = "/dev",
        fb_path: str | Path = "/dev/fb0",
        play_pcm: PlayFn | None = None,
        capture_pcm: Callable[[], bytes] | None = None,
        capture_jpeg: Callable[[], bytes | None] | None = None,
        clock: Callable[[], float] | None = None,
        on_chime: Callable[[], None] | None = None,
        on_display: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.enabled = bool(enabled)
        self.require_answer = bool(require_answer) and not bool(auto_answer)
        self.auto_answer = bool(auto_answer)
        self.auto_answer_seconds = float(auto_answer_seconds or AUTO_ANSWER_SECONDS)
        self.dnd = bool(dnd)
        self.pin = str(pin or "")
        self.callers = list(callers or [])
        self.config_path = Path(config_path) if config_path else None
        self.camera_flag = bool(camera_flag)
        self.video_dir = Path(video_dir)
        self.fb_path = Path(fb_path)
        self.play_pcm = play_pcm
        self.capture_pcm = capture_pcm
        self.capture_jpeg = capture_jpeg
        self.clock = clock or time.monotonic
        self.on_chime = on_chime
        self.on_display = on_display
        self.session: CheckInSession | None = None
        self.last_frame_jpeg: bytes | None = None
        self.last_frame_rgb: bytes | None = None
        self.outbound_pcm: list[bytes] = []
        self.inbound_pcm: list[bytes] = []
        self._lock = threading.Lock()

    @classmethod
    def from_mapping(
        cls,
        raw: dict[str, Any] | None,
        *,
        config_path: str | Path | None = None,
        camera_flag: bool = False,
        video_dir: str | Path = "/dev",
        **kwargs: Any,
    ) -> "CheckInHub":
        data = raw if isinstance(raw, dict) else {}
        rows = data.get("callers") if isinstance(data.get("callers"), list) else []
        callers = [caller_from_mapping(row) for row in rows if isinstance(row, dict)]
        auto = bool(data.get("auto_answer", False))
        require = bool(data.get("require_answer", not auto))
        return cls(
            enabled=bool(data.get("enabled", True)),
            require_answer=require,
            auto_answer=auto,
            auto_answer_seconds=float(data.get("auto_answer_seconds") or AUTO_ANSWER_SECONDS),
            dnd=bool(data.get("dnd") or data.get("do_not_disturb") or False),
            pin=str(data.get("pin") or data.get("family_pin") or ""),
            callers=callers,
            config_path=config_path,
            camera_flag=camera_flag,
            video_dir=video_dir,
            **kwargs,
        )

    def persist_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "require_answer": bool(self.require_answer),
            "auto_answer": bool(self.auto_answer),
            "auto_answer_seconds": float(self.auto_answer_seconds),
            "dnd": bool(self.dnd),
            "pin": self.pin,
            "callers": [item.persist_dict() for item in self.callers],
        }

    def camera_nodes(self) -> list[str]:
        return probe_v4l2_cameras(dev_dir=self.video_dir)

    def camera_available(self) -> bool:
        return beacon_camera_available(dev_dir=self.video_dir, extra_flag=self.camera_flag)

    def summary(self) -> dict[str, Any]:
        cam = self.camera_available()
        session = self.session.public_dict(now=self.clock()) if self.session else None
        return {
            "enabled": bool(self.enabled),
            "dnd": bool(self.dnd),
            "require_answer": bool(self.require_answer),
            "auto_answer": bool(self.auto_answer),
            "auto_answer_seconds": float(self.auto_answer_seconds),
            "pin_configured": bool(self.pin),
            "callers": [item.public_dict() for item in self.callers],
            "session": session,
            "banner": session["banner"] if session else None,
            "beacon_camera_available": cam,
            "beacon_camera_nodes": self.camera_nodes() if cam else [],
            "camera_note": CAMERA_AVAILABLE_NOTE if cam else CAMERA_UNAVAILABLE_NOTE,
            "caller_video": True,
            "two_way_audio": True,
        }

    def _persist(self) -> None:
        if self.config_path is None:
            return
        try:
            persist_checkin(self.config_path, self)
        except Exception:
            logger.warning("could not persist checkin config", exc_info=True)

    def apply_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if "enabled" in patch:
            self.enabled = bool(patch["enabled"])
        if "dnd" in patch or "do_not_disturb" in patch:
            self.dnd = bool(patch.get("dnd", patch.get("do_not_disturb")))
        if "auto_answer" in patch:
            self.auto_answer = bool(patch["auto_answer"])
            if self.auto_answer:
                self.require_answer = False
        if "require_answer" in patch:
            self.require_answer = bool(patch["require_answer"])
            if self.require_answer:
                self.auto_answer = False
        if "auto_answer_seconds" in patch and patch["auto_answer_seconds"] not in (None, ""):
            try:
                self.auto_answer_seconds = max(1.0, float(patch["auto_answer_seconds"]))
            except (TypeError, ValueError):
                return {"ok": False, "error": "auto_answer_seconds must be a number"}
        if "pin" in patch:
            self.pin = str(patch.get("pin") or "")
        if isinstance(patch.get("callers"), list):
            self.callers = [caller_from_mapping(row) for row in patch["callers"] if isinstance(row, dict)]
        self._persist()
        return {"ok": True, **self.summary()}

    def upsert_caller(self, payload: dict[str, Any]) -> dict[str, Any]:
        caller = caller_from_mapping(payload)
        if not caller.token:
            caller.token = secrets.token_urlsafe(12)
        existing = next((item for item in self.callers if item.id == caller.id), None)
        if existing:
            existing.name = caller.name or existing.name
            if payload.get("token") or payload.get("pin"):
                existing.token = caller.token
            if "enabled" in payload:
                existing.enabled = caller.enabled
            saved = existing
        else:
            self.callers.append(caller)
            saved = caller
        self._persist()
        return {"ok": True, "caller": saved.public_dict(), "token": saved.token}

    def remove_caller(self, caller_id: str) -> dict[str, Any]:
        before = len(self.callers)
        self.callers = [item for item in self.callers if item.id != caller_id]
        if len(self.callers) == before:
            return {"ok": False, "error": "caller not found"}
        self._persist()
        return {"ok": True, "deleted": caller_id}

    def authorize(self, *, token: str | None = None, pin: str | None = None, caller_id: str | None = None) -> tuple[ApprovedCaller | None, str | None]:
        if not self.enabled:
            return None, "Family Check-In is turned off."
        if self.dnd:
            return None, "Do Not Disturb is on. Nobody can drop in right now."
        offered_token = str(token or "").strip()
        offered_pin = str(pin or "").strip()
        if self.pin and offered_pin and not tokens_match(offered_pin, self.pin):
            return None, "That PIN did not match."
        if self.pin and not offered_pin and not offered_token:
            return None, "This Beacon asks for a family PIN or an approved-caller token."
        if caller_id:
            match = next((item for item in self.callers if item.id == caller_id and item.enabled), None)
            if match is None:
                return None, "That caller is not on the approved list."
            if match.token and offered_token and not tokens_match(offered_token, match.token):
                return None, "That caller token did not match."
            if match.token and not offered_token and not (self.pin and offered_pin):
                return None, "This Beacon asks for an approved-caller token."
            return match, None
        if offered_token:
            for item in self.callers:
                if item.enabled and item.token and tokens_match(offered_token, item.token):
                    return item, None
            if self.callers:
                return None, "That caller token is not approved."
        if self.pin and offered_pin and tokens_match(offered_pin, self.pin):
            return ApprovedCaller(id="family", name="Family", token=""), None
        if not self.callers and not self.pin:
            return None, "Add an approved family member or a PIN in Settings before anyone can check in."
        return None, "This Beacon asks for a family PIN or an approved-caller token."

    def ring(
        self,
        *,
        token: str | None = None,
        pin: str | None = None,
        caller_id: str | None = None,
        caller_name: str | None = None,
    ) -> dict[str, Any]:
        caller, error = self.authorize(token=token, pin=pin, caller_id=caller_id)
        if error:
            return {"ok": False, "error": error, **self.summary()}
        assert caller is not None
        with self._lock:
            if self.session and self.session.state != "ended":
                return {"ok": False, "error": "A family call is already in progress.", **self.summary()}
            now = self.clock()
            auto_at = None
            state = "ringing"
            if self.auto_answer and not self.require_answer:
                auto_at = now + float(self.auto_answer_seconds)
            session = CheckInSession(
                id=secrets.token_hex(4),
                caller_id=caller.id,
                caller_name=str(caller_name or caller.name or "Family"),
                state=state,
                started_at=now,
                auto_answer_at=auto_at,
            )
            self.session = session
            self.last_frame_jpeg = None
            self.last_frame_rgb = None
            self.outbound_pcm.clear()
            self.inbound_pcm.clear()
        if self.on_chime:
            try:
                self.on_chime()
            except Exception:
                logger.debug("checkin chime failed", exc_info=True)
        self._push_display()
        if self.auto_answer and not self.require_answer:
            # Immediate auto-answer still waits the chime window; tick() completes it.
            pass
        return {"ok": True, "ringing": True, **self.summary()}

    def tick(self) -> dict[str, Any]:
        session = self.session
        if session is None or session.state != "ringing" or session.auto_answer_at is None:
            return self.summary()
        if self.clock() >= session.auto_answer_at:
            return self.answer()
        self._push_display()
        return self.summary()

    def answer(self) -> dict[str, Any]:
        with self._lock:
            if self.session is None:
                return {"ok": False, "error": "No incoming family call.", **self.summary()}
            self.session.state = "active"
            self.session.auto_answer_at = None
        self._push_display()
        return {"ok": True, "answered": True, **self.summary()}

    def decline(self) -> dict[str, Any]:
        return self.end(reason="declined")

    def end(self, *, reason: str = "ended") -> dict[str, Any]:
        with self._lock:
            if self.session is None:
                return {"ok": True, "ended": True, "reason": reason, **self.summary()}
            self.session.state = "ended"
            self.session = None
            self.last_frame_jpeg = None
            self.last_frame_rgb = None
        self._push_display(clear=True)
        return {"ok": True, "ended": True, "reason": reason, **self.summary()}

    def ingest_frame(self, jpeg: bytes | str | None) -> dict[str, Any]:
        if self.session is None or self.session.state == "ended":
            return {"ok": False, "error": "No active family call."}
        raw = jpeg
        if isinstance(raw, str):
            try:
                raw = base64.b64decode(raw)
            except Exception:
                return {"ok": False, "error": "frame was not valid Base64"}
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            return {"ok": False, "error": "frame is empty"}
        decoded = jpeg_to_rgb(bytes(raw))
        self.last_frame_jpeg = bytes(raw)
        if decoded:
            rgb, width, height = decoded
            self.last_frame_rgb = rgb
            bgra = rgb_to_bgra(rgb, width, height)
        else:
            bgra = compose_call_bgra(
                None,
                caller_name=self.session.caller_name,
                status="On a family call",
            )
        if decoded:
            banner = compose_call_bgra(
                decoded[0],
                caller_name=self.session.caller_name,
                status="On a family call",
            )
            # Prefer the live JPEG scaled into the circle; fall back to composed card.
            bgra = banner
        write_fb_bgra(bgra, self.fb_path)
        self._push_display()
        return {"ok": True, "frame_bytes": len(self.last_frame_jpeg)}

    def ingest_pcm(self, pcm: bytes | str | None) -> dict[str, Any]:
        if self.session is None or self.session.state != "active":
            return {"ok": False, "error": "No active family call."}
        raw = pcm
        if isinstance(raw, str):
            try:
                raw = base64.b64decode(raw)
            except Exception:
                return {"ok": False, "error": "audio was not valid Base64"}
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            return {"ok": False, "error": "audio is empty"}
        chunk = bytes(raw)
        self.inbound_pcm.append(chunk)
        if self.play_pcm:
            try:
                self.play_pcm(chunk)
            except Exception:
                logger.debug("checkin play_pcm failed", exc_info=True)
        return {"ok": True, "bytes": len(chunk)}

    def pull_beacon_pcm(self) -> bytes:
        if self.capture_pcm is None:
            if self.outbound_pcm:
                return self.outbound_pcm.pop(0)
            return b""
        try:
            return self.capture_pcm() or b""
        except Exception:
            return b""

    def pull_beacon_jpeg(self) -> bytes | None:
        if not self.camera_available():
            return None
        if self.capture_jpeg is not None:
            try:
                return self.capture_jpeg()
            except Exception:
                return None
        return None

    def handle_ws(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        kind = str(payload.get("type") or payload.get("event") or "")
        if not kind.startswith("checkin"):
            return None
        action = kind.split(".", 1)[-1] if "." in kind else str(payload.get("action") or "")
        if action in {"frame", "video"}:
            return self.ingest_frame(payload.get("jpeg") or payload.get("jpeg_b64") or payload.get("frame"))
        if action in {"audio", "pcm"}:
            return self.ingest_pcm(payload.get("pcm") or payload.get("pcm_b64") or payload.get("audio"))
        if action in {"ring", "start"}:
            return self.ring(
                token=payload.get("token"),
                pin=payload.get("pin"),
                caller_id=payload.get("caller_id") or payload.get("callerId"),
                caller_name=payload.get("caller_name") or payload.get("name"),
            )
        if action in {"answer"}:
            return self.answer()
        if action in {"end", "hangup", "decline"}:
            return self.end(reason=action)
        if action in {"status"}:
            return {"ok": True, **self.summary()}
        return {"ok": False, "error": f"unknown check-in event '{kind}'"}

    def handle_api(self, method: str, route: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        path = route.rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]
        rest = parts[2:] if len(parts) >= 2 else []
        if method in {"GET", "HEAD"} and not rest:
            return 200, {"ok": True, **self.summary()}
        if method in {"GET", "HEAD"} and rest == ["status"]:
            return 200, {"ok": True, **self.summary()}
        if method in {"GET", "HEAD"} and rest == ["beacon-frame"]:
            jpeg = self.pull_beacon_jpeg()
            if jpeg is None:
                return 200, {
                    "ok": True,
                    "available": False,
                    "beacon_camera_available": False,
                    "note": CAMERA_UNAVAILABLE_NOTE,
                }
            return 200, {"ok": True, "available": True, "jpeg_b64": base64.b64encode(jpeg).decode("ascii")}
        if method == "POST" and rest == ["config"]:
            return 200, self.apply_config(body)
        if method == "POST" and rest == ["callers"]:
            return 200, self.upsert_caller(body)
        if method == "DELETE" and len(rest) == 2 and rest[0] == "callers":
            result = self.remove_caller(rest[1])
            return (200 if result.get("ok") else 404), result
        if method == "POST" and rest == ["dnd"]:
            self.dnd = bool(body.get("dnd", body.get("on", not self.dnd)))
            self._persist()
            return 200, {"ok": True, **self.summary()}
        if method == "POST" and rest == ["ring"]:
            result = self.ring(
                token=body.get("token"),
                pin=body.get("pin"),
                caller_id=body.get("caller_id") or body.get("callerId"),
                caller_name=body.get("name") or body.get("caller_name"),
            )
            return (200 if result.get("ok") else 403), result
        if method == "POST" and rest == ["answer"]:
            result = self.answer()
            return (200 if result.get("ok") else 400), result
        if method == "POST" and rest in {["end"], ["hangup"], ["decline"]}:
            return 200, self.end(reason=rest[0])
        if method == "POST" and rest == ["frame"]:
            result = self.ingest_frame(body.get("jpeg") or body.get("jpeg_b64") or body.get("frame"))
            return (200 if result.get("ok") else 400), result
        if method == "POST" and rest == ["audio"]:
            result = self.ingest_pcm(body.get("pcm") or body.get("pcm_b64") or body.get("audio"))
            return (200 if result.get("ok") else 400), result
        if method == "GET" and rest == ["audio"]:
            chunk = self.pull_beacon_pcm()
            return 200, {"ok": True, "pcm_b64": base64.b64encode(chunk).decode("ascii") if chunk else ""}
        return 404, {"ok": False, "error": "not found"}

    def _push_display(self, *, clear: bool = False) -> None:
        if self.on_display is None:
            return
        if clear or self.session is None:
            try:
                self.on_display({"checkin": None})
            except Exception:
                logger.debug("checkin display clear failed", exc_info=True)
            return
        payload = self.session.public_dict(now=self.clock())
        payload["has_frame"] = bool(self.last_frame_jpeg)
        try:
            self.on_display({"checkin": payload})
        except Exception:
            logger.debug("checkin display push failed", exc_info=True)


def token_fingerprint(token: str) -> str:
    """Non-secret handle so logs never print the raw token."""
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:10]
