"""Skydive + Clicky visual screen overlay: animated buddy pointer, circles, arrows, callouts.

The state model (`OverlayState`, `Annotation`, `PointerState`, `parse_inline_tags`)
is pure Python with zero Qt dependency so it stays fast and unit-testable on any
platform. `ScreenCanvas` wraps it in a full-screen, click-through, transparent
PySide6 window that only ticks when animations are active.
"""

from __future__ import annotations

import math
import platform
import re
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class OverlayTheme:
    name: str
    accent: str
    text: str
    bg: str
    border: str


OVERLAY_THEMES: dict[str, OverlayTheme] = {
    "midnight": OverlayTheme(
        name="midnight",
        accent="#0a84ff",
        text="#f5f6fa",
        bg="#14161f",
        border="#3a4258",
    ),
    "neon": OverlayTheme(
        name="neon",
        accent="#30d158",
        text="#eafff0",
        bg="#0c1512",
        border="#24583c",
    ),
    "amber": OverlayTheme(
        name="amber",
        accent="#ff9f0a",
        text="#fff6e6",
        bg="#1b150d",
        border="#5c421c",
    ),
    "paper": OverlayTheme(
        name="paper",
        accent="#0066ff",
        text="#14151a",
        bg="#f6f7fb",
        border="#cfd5e6",
    ),
}


@dataclass
class Annotation:
    kind: str  # point | circle | box | arrow | path | note | callout | ripple
    x: float
    y: float
    x2: float = 0.0
    y2: float = 0.0
    radius: float = 28.0
    points: list[tuple[float, float]] = field(default_factory=list)
    label: str = ""
    color: str = ""
    bg_color: str = ""
    text_color: str = ""
    ttl: float = 6.0  # seconds; 0 means stay until cleared
    created_at: float = field(default_factory=time.monotonic)

    def alpha(self, now: float | None = None) -> float:
        """Opacity in [0, 1] with a smooth fade-out over the last 0.8s."""
        if self.ttl <= 0:
            return 1.0
        now = time.monotonic() if now is None else now
        age = now - self.created_at
        if age >= self.ttl:
            return 0.0
        fade_window = min(0.8, self.ttl * 0.3)
        remaining = self.ttl - age
        if remaining < fade_window:
            return max(0.0, remaining / fade_window)
        return 1.0

    def progress(self, now: float | None = None) -> float:
        """Normalized age in [0, 1] for animations like click ripples."""
        if self.ttl <= 0:
            return 0.0
        now = time.monotonic() if now is None else now
        return min(1.0, max(0.0, (now - self.created_at) / self.ttl))

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "x": self.x,
            "y": self.y,
            "x2": self.x2,
            "y2": self.y2,
            "radius": self.radius,
            "points": [[px, py] for px, py in self.points],
            "label": self.label,
            "color": self.color,
            "bg_color": self.bg_color,
            "text_color": self.text_color,
            "ttl": self.ttl,
        }


@dataclass
class PointerState:
    """Clicky-style floating buddy pointer that glides smoothly to targets."""

    x: float = 0.0
    y: float = 0.0
    target_x: float = 0.0
    target_y: float = 0.0
    label: str = ""
    visible: bool = False
    expires_at: float = 0.0

    def move_to(
        self, x: float, y: float, label: str = "", ttl: float = 6.0, now: float | None = None
    ) -> None:
        now = time.monotonic() if now is None else now
        if not self.visible:
            self.x, self.y = x, y
        self.target_x, self.target_y = x, y
        self.label = label
        self.visible = True
        self.expires_at = (now + ttl) if ttl > 0 else 0.0

    def step(self, dt: float = 0.016, now: float | None = None) -> bool:
        """Advance easing toward target. Returns True while still moving or visible."""
        now = time.monotonic() if now is None else now
        if not self.visible:
            return False
        if self.expires_at and now >= self.expires_at:
            self.visible = False
            return False
        factor = min(1.0, 1.0 - math.exp(-14.0 * max(dt, 0.001)))
        self.x += (self.target_x - self.x) * factor
        self.y += (self.target_y - self.y) * factor
        if math.hypot(self.target_x - self.x, self.target_y - self.y) < 0.5:
            self.x, self.y = self.target_x, self.target_y
        return True


class OverlayState:
    """Pure-Python state for all active screen annotations and the buddy pointer."""

    def __init__(self, theme: str = "midnight") -> None:
        self.theme: OverlayTheme = OVERLAY_THEMES.get(theme, OVERLAY_THEMES["midnight"])
        self.custom_text_color: str = ""
        self.custom_bg_color: str = ""
        self.annotations: list[Annotation] = []
        self.pointer = PointerState()

    def set_theme(
        self,
        name: str | None = None,
        *,
        text_color: str | None = None,
        bg_color: str | None = None,
    ) -> OverlayTheme:
        if name and name in OVERLAY_THEMES:
            self.theme = OVERLAY_THEMES[name]
        if text_color is not None:
            self.custom_text_color = text_color
        if bg_color is not None:
            self.custom_bg_color = bg_color
        return self.theme

    @property
    def effective_text_color(self) -> str:
        return self.custom_text_color or self.theme.text

    @property
    def effective_bg_color(self) -> str:
        return self.custom_bg_color or self.theme.bg

    def add(self, annotation: Annotation) -> Annotation:
        if annotation.kind == "point":
            self.pointer.move_to(
                annotation.x,
                annotation.y,
                label=annotation.label,
                ttl=annotation.ttl,
                now=annotation.created_at,
            )
        if annotation.kind == "callout":
            # Replace prior callouts so the screen stays clean and readable.
            self.annotations = [a for a in self.annotations if a.kind != "callout"]
        self.annotations.append(annotation)
        # Keep the list bounded in long sessions.
        if len(self.annotations) > 24:
            self.annotations = self.annotations[-24:]
        return annotation

    def ripple(self, x: float, y: float, label: str = "") -> Annotation:
        """Emit a brief expanding click ring at logical coordinates (x, y)."""
        return self.add(Annotation(kind="ripple", x=x, y=y, radius=34.0, label=label, ttl=0.75))

    def clear(self) -> None:
        self.annotations.clear()
        self.pointer.visible = False

    def tick(self, dt: float = 0.016, now: float | None = None) -> bool:
        """Prune expired annotations and advance pointer easing. Returns True if active."""
        now = time.monotonic() if now is None else now
        self.annotations = [a for a in self.annotations if a.alpha(now) > 0.0]
        ptr_active = self.pointer.step(dt=dt, now=now)
        return bool(self.annotations) or ptr_active

    def snapshot(self) -> dict[str, Any]:
        """JSON-serializable view of the current overlay (used by Studio / SSE)."""
        now = time.monotonic()
        return {
            "theme": self.theme.name,
            "accent": self.theme.accent,
            "text_color": self.effective_text_color,
            "bg_color": self.effective_bg_color,
            "pointer": {
                "visible": self.pointer.visible,
                "x": round(self.pointer.x, 1),
                "y": round(self.pointer.y, 1),
                "target_x": round(self.pointer.target_x, 1),
                "target_y": round(self.pointer.target_y, 1),
                "label": self.pointer.label,
            },
            "annotations": [
                {**a.to_dict(), "alpha": round(a.alpha(now), 3)}
                for a in self.annotations
                if a.alpha(now) > 0.0
            ],
        }


# Clicky-style inline annotation tag parser:
#   [POINT:420,180:Layer Mask]
#   [CIRCLE:420,180,36:Click here]
#   [ARROW:100,100,420,180:Drag to here]
_TAG_RE = re.compile(
    r"\[(POINT|CIRCLE|ARROW|BOX):([0-9.,\s]+)(?::([^\]]*))?\]",
    re.IGNORECASE,
)


def parse_inline_tags(text: str) -> tuple[str, list[Annotation]]:
    """Extract `[POINT:x,y:label]` / `[CIRCLE:...]` / `[ARROW:...]` tags from prose.

    Returns `(clean_text, annotations)` so TTS reads clean English while the
    overlay animates every referenced UI target.
    """
    annotations: list[Annotation] = []

    def _replace(match: re.Match[str]) -> str:
        kind = match.group(1).lower()
        nums = [float(n.strip()) for n in match.group(2).split(",") if n.strip()]
        label = (match.group(3) or "").strip()
        if kind == "point" and len(nums) >= 2:
            annotations.append(Annotation(kind="point", x=nums[0], y=nums[1], label=label))
        elif kind == "circle" and len(nums) >= 2:
            radius = nums[2] if len(nums) >= 3 else 30.0
            annotations.append(
                Annotation(kind="circle", x=nums[0], y=nums[1], radius=radius, label=label)
            )
        elif kind in {"arrow", "box"} and len(nums) >= 4:
            annotations.append(
                Annotation(
                    kind=kind,
                    x=nums[0],
                    y=nums[1],
                    x2=nums[2],
                    y2=nums[3],
                    label=label,
                )
            )
        return ""

    clean = _TAG_RE.sub(_replace, text)
    clean = re.sub(r"[ \t]{2,}", " ", clean).strip()
    return clean, annotations


def create_screen_canvas(state: OverlayState | None = None):
    """Build and return the PySide6 `ScreenCanvas` widget (lazy Qt import)."""
    from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer  # noqa: PLC0415
    from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen, QPolygonF  # noqa: PLC0415
    from PySide6.QtWidgets import QApplication, QWidget  # noqa: PLC0415

    class ScreenCanvas(QWidget):
        """Full-screen, click-through transparent canvas for live AI annotations."""

        def __init__(self, overlay_state: OverlayState | None = None) -> None:
            super().__init__()
            self.state = overlay_state or OverlayState()
            self.setWindowFlags(
                Qt.FramelessWindowHint
                | Qt.WindowStaysOnTopHint
                | Qt.Tool
                | Qt.WindowDoesNotAcceptFocus
            )
            self.setAttribute(Qt.WA_TranslucentBackground)
            self.setAttribute(Qt.WA_TransparentForMouseEvents)
            self.setAttribute(Qt.WA_ShowWithoutActivating)
            if platform.system() == "Darwin":
                self.setAttribute(Qt.WA_MacAlwaysShowToolWindow)
            self._fit_screens()
            self._last_tick = time.monotonic()
            self._timer = QTimer(self, interval=16, timeout=self._on_tick)

        def _fit_screens(self) -> None:
            geo = QRect()
            for screen in QApplication.screens():
                geo = geo.united(screen.geometry())
            if geo.isEmpty():
                geo = QRect(0, 0, 1440, 900)
            self.setGeometry(geo)

        def add_annotation(self, annotation: Annotation) -> None:
            self.state.add(annotation)
            self._ensure_running()

        def emit_ripple(self, x: float, y: float, label: str = "") -> None:
            self.state.ripple(x, y, label=label)
            self._ensure_running()

        def clear(self) -> None:
            self.state.clear()
            self._timer.stop()
            self.hide()

        def _configure_macos_window(self) -> None:
            if platform.system() != "Darwin":
                return
            try:
                import objc  # noqa: PLC0415
                from AppKit import (  # noqa: PLC0415
                    NSColor,
                    NSWindowCollectionBehaviorCanJoinAllSpaces,
                )

                view = objc.objc_object(c_void_p=int(self.winId()))
                window = view.window()
                if window is None:
                    return
                window.setIgnoresMouseEvents_(True)
                window.setOpaque_(False)
                window.setBackgroundColor_(NSColor.clearColor())
                window.setHasShadow_(False)
                window.setCollectionBehavior_(
                    window.collectionBehavior() | NSWindowCollectionBehaviorCanJoinAllSpaces
                )
            except Exception:  # noqa: BLE001 - Qt flags still apply
                pass

        def _ensure_running(self) -> None:
            self._fit_screens()
            if not self.isVisible():
                self.show()
                self._configure_macos_window()
            if not self._timer.isActive():
                self._last_tick = time.monotonic()
                self._timer.start()
            self.update()

        def _on_tick(self) -> None:
            now = time.monotonic()
            dt = now - self._last_tick
            self._last_tick = now
            active = self.state.tick(dt=dt, now=now)
            if not active:
                self._timer.stop()
                self.hide()
                return
            self.update()

        def paintEvent(self, _) -> None:  # noqa: N802 - Qt override
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing)
            origin = self.geometry().topLeft()
            ox, oy = origin.x(), origin.y()
            now = time.monotonic()

            for ann in self.state.annotations:
                alpha = ann.alpha(now)
                if alpha <= 0:
                    continue
                accent = QColor(ann.color or self.state.theme.accent)
                accent.setAlphaF(alpha)
                if ann.kind == "circle":
                    self._draw_circle(painter, ann, ox, oy, accent, alpha)
                elif ann.kind == "box":
                    self._draw_box(painter, ann, ox, oy, accent, alpha)
                elif ann.kind == "arrow":
                    self._draw_arrow(painter, ann, ox, oy, accent, alpha)
                elif ann.kind == "path":
                    self._draw_path(painter, ann, ox, oy, accent, alpha)
                elif ann.kind == "note":
                    self._draw_note(painter, ann, ox, oy, accent, alpha)
                elif ann.kind == "ripple":
                    self._draw_ripple(painter, ann, ox, oy, accent, ann.progress(now))
                elif ann.kind == "callout":
                    self._draw_callout(painter, ann, ox, oy, alpha)

            if self.state.pointer.visible:
                self._draw_pointer(painter, ox, oy, now)

            painter.end()

        def _draw_pill(
            self,
            painter: QPainter,
            x: float,
            y: float,
            text: str,
            alpha: float,
            bg_hex: str = "",
            text_hex: str = "",
        ) -> None:
            if not text:
                return
            font = QFont("Sans", 12, QFont.Medium)
            painter.setFont(font)
            fm = painter.fontMetrics()
            tw = min(360, fm.horizontalAdvance(text) + 22)
            th = fm.height() + 12
            rect = QRectF(x, y, tw, th)
            bg = QColor(bg_hex or self.state.effective_bg_color)
            bg.setAlphaF(0.92 * alpha)
            border = QColor(self.state.theme.border)
            border.setAlphaF(0.8 * alpha)
            painter.setPen(QPen(border, 1.2))
            painter.setBrush(bg)
            painter.drawRoundedRect(rect, 10, 10)
            fg = QColor(text_hex or self.state.effective_text_color)
            fg.setAlphaF(alpha)
            painter.setPen(fg)
            painter.drawText(rect.adjusted(10, 0, -10, 0), Qt.AlignVCenter | Qt.AlignLeft, text)

        def _draw_circle(
            self, painter: QPainter, ann: Annotation, ox: int, oy: int, accent: QColor, alpha: float
        ) -> None:
            cx, cy, r = ann.x - ox, ann.y - oy, ann.radius
            fill = QColor(accent)
            fill.setAlphaF(0.14 * alpha)
            painter.setBrush(fill)
            painter.setPen(QPen(accent, 3.0))
            painter.drawEllipse(QPointF(cx, cy), r, r)
            self._draw_pill(painter, cx + r + 10, cy - 14, ann.label, alpha)

        def _draw_box(
            self, painter: QPainter, ann: Annotation, ox: int, oy: int, accent: QColor, alpha: float
        ) -> None:
            x1, y1 = min(ann.x, ann.x2) - ox, min(ann.y, ann.y2) - oy
            w, h = max(12.0, abs(ann.x2 - ann.x)), max(12.0, abs(ann.y2 - ann.y))
            fill = QColor(accent)
            fill.setAlphaF(0.12 * alpha)
            painter.setBrush(fill)
            painter.setPen(QPen(accent, 2.5))
            painter.drawRoundedRect(QRectF(x1, y1, w, h), 10, 10)
            self._draw_pill(painter, x1, max(8.0, y1 - 36), ann.label, alpha)

        def _draw_arrow(
            self, painter: QPainter, ann: Annotation, ox: int, oy: int, accent: QColor, alpha: float
        ) -> None:
            sx, sy = ann.x - ox, ann.y - oy
            ex, ey = ann.x2 - ox, ann.y2 - oy
            painter.setPen(QPen(accent, 3.0, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(QPointF(sx, sy), QPointF(ex, ey))
            angle = math.atan2(ey - sy, ex - sx)
            size = 13.0
            p1 = QPointF(ex - size * math.cos(angle - 0.45), ey - size * math.sin(angle - 0.45))
            p2 = QPointF(ex - size * math.cos(angle + 0.45), ey - size * math.sin(angle + 0.45))
            painter.setBrush(accent)
            painter.drawPolygon(QPolygonF([QPointF(ex, ey), p1, p2]))
            self._draw_pill(painter, (sx + ex) / 2 + 8, (sy + ey) / 2 - 16, ann.label, alpha)

        def _draw_path(
            self, painter: QPainter, ann: Annotation, ox: int, oy: int, accent: QColor, alpha: float
        ) -> None:
            pts = ann.points
            if len(pts) < 2:
                return
            pen = QPen(accent, 3.2, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            poly = QPolygonF([QPointF(px - ox, py - oy) for px, py in pts])
            painter.drawPolyline(poly)
            if ann.label:
                lx, ly = pts[-1]
                self._draw_pill(painter, lx - ox + 10, ly - oy - 16, ann.label, alpha)

        def _draw_note(
            self, painter: QPainter, ann: Annotation, ox: int, oy: int, accent: QColor, alpha: float
        ) -> None:
            text = ann.label
            if not text:
                return
            font = QFont("Sans", 12)
            painter.setFont(font)
            fm = painter.fontMetrics()
            max_w = 260
            bounds = fm.boundingRect(QRect(0, 0, max_w, 300), Qt.TextWordWrap, text)
            w = max(140, min(max_w + 28, bounds.width() + 28))
            h = bounds.height() + 34
            nx, ny = ann.x - ox, ann.y - oy
            rect = QRectF(nx, ny, w, h)
            bg = QColor(ann.bg_color or "#231f14")
            bg.setAlphaF(0.95 * alpha)
            painter.setPen(QPen(accent, 1.5))
            painter.setBrush(bg)
            painter.drawRoundedRect(rect, 12, 12)
            bar = QRectF(nx + 1, ny + 1, w - 2, 6)
            bar_col = QColor(accent)
            bar_col.setAlphaF(0.85 * alpha)
            painter.setPen(Qt.NoPen)
            painter.setBrush(bar_col)
            painter.drawRoundedRect(bar, 4, 4)
            fg = QColor(ann.text_color or "#fff7e0")
            fg.setAlphaF(alpha)
            painter.setPen(fg)
            painter.drawText(
                rect.adjusted(12, 14, -12, -10),
                Qt.TextWordWrap | Qt.AlignLeft | Qt.AlignTop,
                text,
            )

        def _draw_ripple(
            self,
            painter: QPainter,
            ann: Annotation,
            ox: int,
            oy: int,
            accent: QColor,
            progress: float,
        ) -> None:
            cx, cy = ann.x - ox, ann.y - oy
            r = 8.0 + ann.radius * progress
            ring = QColor(accent)
            ring.setAlphaF(max(0.0, 1.0 - progress))
            painter.setBrush(Qt.NoBrush)
            painter.setPen(QPen(ring, max(1.0, 3.0 * (1.0 - progress))))
            painter.drawEllipse(QPointF(cx, cy), r, r)

        def _draw_callout(
            self, painter: QPainter, ann: Annotation, ox: int, oy: int, alpha: float
        ) -> None:
            text = ann.label
            if not text:
                return
            font = QFont("Sans", 13)
            painter.setFont(font)
            max_w = 460
            fm = painter.fontMetrics()
            bounds = fm.boundingRect(QRect(0, 0, max_w, 400), Qt.TextWordWrap, text)
            w = min(max_w + 32, bounds.width() + 36)
            h = bounds.height() + 26
            cx = ann.x - ox if ann.x > 0 else (self.width() - w) / 2
            cy = ann.y - oy if ann.y > 0 else 72
            rect = QRectF(cx, cy, w, h)
            bg = QColor(ann.bg_color or self.state.effective_bg_color)
            bg.setAlphaF(0.94 * alpha)
            border = QColor(ann.color or self.state.theme.accent)
            border.setAlphaF(0.7 * alpha)
            painter.setPen(QPen(border, 1.5))
            painter.setBrush(bg)
            painter.drawRoundedRect(rect, 14, 14)
            fg = QColor(ann.text_color or self.state.effective_text_color)
            fg.setAlphaF(alpha)
            painter.setPen(fg)
            painter.drawText(
                rect.adjusted(16, 12, -16, -12), Qt.TextWordWrap | Qt.AlignLeft, text
            )

        def _draw_pointer(self, painter: QPainter, ox: int, oy: int, now: float) -> None:
            px = self.state.pointer.x - ox
            py = self.state.pointer.y - oy
            pulse = 0.5 + 0.5 * math.sin(now * 6.0)
            accent = QColor(self.state.theme.accent)
            halo = QColor(accent)
            halo.setAlphaF(0.28 + 0.22 * pulse)
            painter.setPen(Qt.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(QPointF(px, py), 16 + 5 * pulse, 16 + 5 * pulse)

            # Crisp Clicky-style buddy cursor chevron
            path = QPainterPath()
            path.moveTo(px, py)
            path.lineTo(px + 6, py + 20)
            path.lineTo(px + 11, py + 13)
            path.lineTo(px + 19, py + 11)
            path.closeSubpath()
            painter.setBrush(accent)
            painter.setPen(QPen(QColor("#ffffff"), 1.6))
            painter.drawPath(path)

            if self.state.pointer.label:
                self._draw_pill(painter, px + 22, py + 14, self.state.pointer.label, 1.0)

    return ScreenCanvas(state)
