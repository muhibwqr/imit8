"""Modifier-only hotkey detection, kept free of pynput so it stays testable."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable


class ModifierChord:
    """Fires when a chord of only modifier keys is tapped and released quickly.

    Pressing ctrl+option and letting go opens the spotlight, but the tap must
    complete within ``grace`` seconds and no other key may be pressed while the
    modifiers are held — so real shortcuts like ctrl+option+space or
    ctrl+option+arrow never trigger it. Keys are opaque values; the caller
    passes pynput-canonical keys.
    """

    def __init__(self, keys: Iterable, on_activate: Callable[[], None], grace: float = 0.4) -> None:
        self._keys = set(keys)
        self._on_activate = on_activate
        self._grace = grace
        self._pressed: set = set()
        self._armed_at: float | None = None
        self._used_in_combo = False

    def press(self, key, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if key in self._keys:
            self._pressed.add(key)
            if self._pressed == self._keys and self._armed_at is None:
                self._armed_at = now
        elif self._pressed:
            self._used_in_combo = True

    def release(self, key, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        armed_at, self._armed_at = self._armed_at, None
        self._pressed.discard(key)
        fire = (
            key in self._keys
            and armed_at is not None
            and not self._used_in_combo
            and now - armed_at <= self._grace
        )
        if not self._pressed:
            self._used_in_combo = False
        if fire:
            self._on_activate()


class DoubleEscapeDetector:
    """Fires an emergency stop when Escape is pressed twice within `window` seconds."""

    def __init__(
        self,
        escape_key,
        on_stop: Callable[[], None],
        window: float = 0.45,
    ) -> None:
        self._escape_key = escape_key
        self._on_stop = on_stop
        self._window = window
        self._last_press: float | None = None

    def press(self, key, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if key != self._escape_key:
            self._last_press = None
            return
        if self._last_press is not None and (now - self._last_press) <= self._window:
            self._last_press = None
            self._on_stop()
        else:
            self._last_press = now


class HoldToTalk:
    """Clicky/Skydive push-to-talk: hold the modifier chord past `hold_threshold` to speak.

    A quick tap (< hold_threshold) is ignored so ModifierChord can still open the
    spotlight; holding longer activates voice capture until release.
    """

    def __init__(
        self,
        keys: Iterable,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        hold_threshold: float = 0.38,
    ) -> None:
        self._keys = set(keys)
        self._on_start = on_start
        self._on_stop = on_stop
        self._hold_threshold = hold_threshold
        self._pressed: set = set()
        self._armed_at: float | None = None
        self._active = False
        self._used_in_combo = False

    @property
    def active(self) -> bool:
        return self._active

    def press(self, key, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        if key in self._keys:
            self._pressed.add(key)
            if self._pressed == self._keys and self._armed_at is None:
                self._armed_at = now
        elif self._pressed:
            self._used_in_combo = True

    def poll(self, now: float | None = None) -> bool:
        """Check whether the held chord has crossed `hold_threshold`."""
        now = time.monotonic() if now is None else now
        if (
            not self._active
            and self._armed_at is not None
            and not self._used_in_combo
            and self._pressed == self._keys
            and (now - self._armed_at) >= self._hold_threshold
        ):
            self._active = True
            self._on_start()
            return True
        return False

    def release(self, key, now: float | None = None) -> None:
        self._pressed.discard(key)
        if key in self._keys:
            self._armed_at = None
            if self._active:
                self._active = False
                self._on_stop()
        if not self._pressed:
            self._used_in_combo = False
