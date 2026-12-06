"""Absolute time windows for time-multiplexed reservations.

Time windows use the same half-open interval convention as spectrum
:class:`~opticrange.spectrum.intervals.SlotRange`: a window ``[start, end)``
contains every absolute tick ``t`` with ``start <= t < end``.  Two windows that
only share an endpoint (``[a, b)`` and ``[b, c)``) do not overlap and may
reuse the same frequency slot or regenerator channel.

A ``None`` window on a resource claim denotes a permanent (legacy)
reservation that occupies the resource at every time.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping

from .errors import ValidationError


class TimeStatus(str, Enum):
    """Lifecycle position of a window relative to a query clock."""

    FUTURE = "future"
    ACTIVE = "active"
    EXPIRED = "expired"
    PERMANENT = "permanent"

    @classmethod
    def classify(cls, window: "TimeWindow | None", now: int | None) -> "TimeStatus":
        if window is None:
            return cls.PERMANENT
        if now is None:
            # Without a clock the absolute window cannot be positioned; callers
            # that need a classification must supply one.
            return cls.FUTURE
        return window.status_at(now)


def resolve_now(value: object) -> int | None:
    """Normalize a clock argument to an integer tick.

    Accepts ``None``, an integer tick, a zero-argument callable returning one,
    or a clock object exposing an integer ``now``/``current``/``current_time``
    attribute (or method).
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if callable(value):
        return int(value())
    for attribute in ("now", "current", "current_time", "tick", "time"):
        if hasattr(value, attribute):
            candidate = getattr(value, attribute)
            return int(candidate() if callable(candidate) else candidate)
    raise ValidationError("clock must be an integer tick, callable or clock object")


@dataclass(frozen=True, order=True, slots=True, init=False)
class TimeWindow:
    """An absolute half-open time interval ``[start, end)``."""

    start: int
    end: int

    def __init__(
        self,
        start: int | None = None,
        end: int | None = None,
        *,
        start_time: int | None = None,
        end_time: int | None = None,
        begin: int | None = None,
        finish: int | None = None,
    ) -> None:
        if start is None:
            start = start_time if start_time is not None else begin
        if end is None:
            end = end_time if end_time is not None else finish
        if start is None or end is None:
            raise ValidationError("TimeWindow requires both start and end")
        object.__setattr__(self, "start", start)
        object.__setattr__(self, "end", end)
        self.__post_init__()

    def __post_init__(self) -> None:
        if isinstance(self.start, bool) or isinstance(self.end, bool):
            raise ValidationError("time window endpoints must be integers")
        if not isinstance(self.start, int) or not isinstance(self.end, int):
            raise ValidationError("time window endpoints must be integer absolute ticks")
        if self.end <= self.start:
            raise ValidationError(f"invalid half-open time window [{self.start}, {self.end})")

    @property
    def duration(self) -> int:
        return self.end - self.start

    # Readable alias parallel to SlotRange.width.
    @property
    def width(self) -> int:
        return self.duration

    def overlaps(self, other: "TimeWindow") -> bool:
        """True when the windows share at least one tick."""
        return self.start < other.end and other.start < self.end

    def touches(self, other: "TimeWindow") -> bool:
        """True when the windows meet at exactly one boundary."""
        return self.end == other.start or other.end == self.start

    def contains(self, other: "TimeWindow") -> bool:
        return self.start <= other.start and other.end <= self.end

    def intersection(self, other: "TimeWindow") -> "TimeWindow | None":
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        return TimeWindow(start, end) if end > start else None

    def status_at(self, now: int) -> TimeStatus:
        if now < self.start:
            return TimeStatus.FUTURE
        if now < self.end:
            return TimeStatus.ACTIVE
        return TimeStatus.EXPIRED

    def is_future(self, now: int) -> bool:
        return now < self.start

    def is_active(self, now: int) -> bool:
        return self.start <= now < self.end

    def is_expired(self, now: int) -> bool:
        return now >= self.end

    def ensure_not_past(self, now: int) -> None:
        """Reject a booking whose whole window already lies before ``now``."""
        if self.end <= now:
            raise ValidationError(
                f"time window [{self.start}, {self.end}) is already over at now={now}"
            )

    def to_list(self) -> list[int]:
        return [self.start, self.end]

    def to_dict(self) -> dict[str, int]:
        return {"start": self.start, "end": self.end}

    def __str__(self) -> str:
        return f"[{self.start}, {self.end})"

    @classmethod
    def parse(cls, value: object) -> "TimeWindow":
        if isinstance(value, TimeWindow):
            return value
        if isinstance(value, Mapping):
            start = value.get("start", value.get("start_time", value.get("from")))
            end = value.get("end", value.get("end_time", value.get("to")))
            if start is None or end is None:
                raise ValidationError("time window object must contain start and end")
            return cls(int(start), int(end))
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return cls(int(value[0]), int(value[1]))
        raise ValidationError("time window must be [start, end] or {start, end}")

    @classmethod
    def coerce(cls, value: object) -> "TimeWindow | None":
        if value is None or isinstance(value, TimeWindow):
            return value
        return cls.parse(value)


def window_overlaps(left: TimeWindow | None, right: TimeWindow | None) -> bool:
    """Time-overlap test where ``None`` means an all-time/permanent claim."""
    if left is None or right is None:
        return True
    return left.overlaps(right)


def window_intersection(left: TimeWindow | None, right: TimeWindow | None) -> TimeWindow | None:
    """Intersect two windows; a ``None`` side leaves the other window."""
    if left is None:
        return right
    if right is None:
        return left
    return left.intersection(right)


def peak_concurrent_units(entries: Iterable[tuple[TimeWindow | None, int]]) -> int:
    """Maximum sum of ``units`` active at any tick.

    Half-open boundaries are respected: a window ending at ``t`` and another
    starting at ``t`` never count concurrently.  A ``None`` window is treated
    as permanent (active at every tick).
    """
    permanent = 0
    events: list[tuple[int, int]] = []
    for window, units in entries:
        if units <= 0:
            continue
        if window is None:
            permanent += units
        else:
            events.append((window.start, units))
            # Removal is ordered before additions at the same coordinate so
            # touching windows do not inflate the peak.
            events.append((window.end, -units))
    events.sort(key=lambda item: (item[0], item[1]))
    current = 0
    peak = 0
    for _time, delta in events:
        current += delta
        if current > peak:
            peak = current
    return permanent + peak


@dataclass(frozen=True, slots=True)
class TimeConflict:
    """A single resource clash explained with its conflicting time segment."""

    kind: str
    resource: str
    owner_a: str
    generation_a: int
    role_a: str
    window_a: TimeWindow | None
    owner_b: str
    generation_b: int
    role_b: str
    window_b: TimeWindow | None
    time_overlap: TimeWindow | None
    channel: str = ""
    slot_overlap: object | None = None
    capacity: int | None = None
    concurrent: int | None = None
    message: str = ""

    def __post_init__(self) -> None:
        if self.kind not in {"spectrum", "regenerator"}:
            raise ValidationError("time conflict kind must be spectrum or regenerator")
        if not self.resource or not self.owner_a or not self.owner_b:
            raise ValidationError("time conflict requires a resource and both owners")

    def to_dict(self) -> dict[str, object]:
        slot_overlap = self.slot_overlap
        if slot_overlap is not None and hasattr(slot_overlap, "to_list"):
            slot_value: object = slot_overlap.to_list()
        else:
            slot_value = slot_overlap
        return {
            "kind": self.kind,
            "resource": self.resource,
            "channel": self.channel,
            "slot_overlap": slot_value,
            "time_overlap": self.time_overlap.to_dict() if self.time_overlap else None,
            "window_a": self.window_a.to_dict() if self.window_a else None,
            "window_b": self.window_b.to_dict() if self.window_b else None,
            "owner_a": self.owner_a,
            "generation_a": self.generation_a,
            "role_a": self.role_a,
            "owner_b": self.owner_b,
            "generation_b": self.generation_b,
            "role_b": self.role_b,
            "capacity": self.capacity,
            "concurrent": self.concurrent,
            "message": self.message,
        }


# Convenience aliases for callers that prefer the "range" / "interval" naming.
TimeRange = TimeWindow
AbsoluteTimeWindow = TimeWindow
TimeInterval = TimeWindow
ReservationWindow = TimeWindow
TimeSlot = TimeWindow
ScheduledWindow = TimeWindow
