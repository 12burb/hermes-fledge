"""Fledge settings, read from ``plugins.entries.fledge.settings`` through ``ctx.get_config``.

Values are re-read on a short TTL so a change in the Desktop settings form or ``hermes config set``
takes effect without a restart. Anything invalid falls back to its default (and is logged once).
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import Any

logger = logging.getLogger(__name__)

STRICTNESS_THRESHOLDS = {"lenient": 4, "standard": 3, "strict": 2}
_CHOICES = {
    "mode": ("enforce", "watch", "off"),
    "strictness": tuple(STRICTNESS_THRESHOLDS),
    "on_hand_edit": ("protect", "lock"),
    "foreground_bad_run": ("approve", "stage", "allow"),
}
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


@dataclass(frozen=True)
class Settings:
    mode: str = "enforce"
    strictness: str = "standard"
    graduate_after: int = 3
    ground_after: int = 2
    auto_archive: bool = True
    protect_hand_edits: bool = True
    on_hand_edit: str = "protect"
    foreground_bad_run: str = "approve"
    notify: bool = True
    settle_hours: float = 6.0

    @property
    def bad_threshold(self) -> int:
        return STRICTNESS_THRESHOLDS[self.strictness]

    @property
    def active(self) -> bool:
        return self.mode in ("enforce", "watch")

    @property
    def enforcing(self) -> bool:
        return self.mode == "enforce"

    @property
    def settle_seconds(self) -> float:
        return self.settle_hours * 3600.0


_DEFAULTS = Settings()


def _coerce(name: str, raw: Any) -> Any:
    """Return a valid value for field *name* or raise ValueError."""
    default = getattr(_DEFAULTS, name)
    if isinstance(default, bool):
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise ValueError(f"expected a boolean, got {raw!r}")
    if isinstance(default, int):
        if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
            raise ValueError(f"expected an integer, got {raw!r}")
        count = int(raw)
        if count < 1 or count > 100:
            raise ValueError(f"expected 1..100, got {count}")
        return count
    if isinstance(default, float):
        if isinstance(raw, bool):
            raise ValueError(f"expected a number of hours, got {raw!r}")
        hours = float(raw)
        # NaN passes every comparison below, and a NaN settle time means quiet runs never settle.
        if not math.isfinite(hours) or hours <= 0 or hours > 24 * 30:
            raise ValueError(f"expected 0 < hours <= 720, got {hours}")
        return hours
    text = str(raw).strip().lower()
    if text not in _CHOICES[name]:
        raise ValueError(f"expected one of {', '.join(_CHOICES[name])}, got {raw!r}")
    return text


def build_settings(getter: Callable[..., Any], warn: Callable[[str], None] | None = None) -> Settings:
    """Build Settings from ``getter(key, default=...)`` (``ctx.get_config``)."""
    values: dict[str, Any] = {}
    for f in fields(Settings):
        default = getattr(_DEFAULTS, f.name)
        try:
            raw = getter(f.name, default=default)
        except Exception:  # a broken config read must never break the agent
            raw = default
        if raw is None:
            raw = default
        try:
            values[f.name] = _coerce(f.name, raw)
        except (TypeError, ValueError) as exc:
            if warn is not None:
                warn(f"fledge: setting {f.name!r} ignored ({exc}); using {default!r}")
            values[f.name] = default
    return Settings(**values)


class SettingsLoader:
    """TTL-cached Settings, one cache entry per profile (``key`` names the active one); thread-safe."""

    def __init__(self, getter: Callable[..., Any], ttl: float = 2.0, clock: Callable[[], float] = time.monotonic,
                 *, key: Callable[[], str] = lambda: ""):
        self._getter = getter
        self._ttl = ttl
        self._clock = clock
        self._key = key
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[Settings, float, list[str]]] = {}
        self._warned: set[str] = set()
        self._ignored: list[str] = []

    def _profile(self) -> str:
        try:
            return self._key()
        except Exception:  # outside Hermes there is one set of settings
            return ""

    def ignored(self) -> list[str]:
        """Settings the last read could not use (shown by /fledge doctor so a typo isn't silent)."""
        self.get()
        with self._lock:
            entry = self._cache.get(self._profile())
            return list(entry[2]) if entry else []

    def _warn_once(self, message: str) -> None:
        self._ignored.append(message.removeprefix("fledge: "))
        if message not in self._warned:
            self._warned.add(message)
            logger.warning(message)

    def get(self) -> Settings:
        with self._lock:
            now = self._clock()
            profile = self._profile()
            entry = self._cache.get(profile)
            if entry is None or now - entry[1] >= self._ttl:
                self._ignored = []
                settings = build_settings(self._getter, self._warn_once)
                entry = (settings, now, self._ignored)
                self._cache[profile] = entry
            return entry[0]

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()
