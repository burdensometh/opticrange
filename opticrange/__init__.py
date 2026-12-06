"""OpticRange public API."""

from .service import NetworkService, load_network
from .temporal import (
    AbsoluteTimeWindow,
    ReservationWindow,
    ScheduledWindow,
    TimeConflict,
    TimeInterval,
    TimeRange,
    TimeSlot,
    TimeStatus,
    TimeWindow,
)
from .reservation.timeline import TimelineEntry, TimelineReport, build_timeline

__all__ = [
    "NetworkService",
    "load_network",
    "TimeWindow",
    "TimeRange",
    "TimeInterval",
    "AbsoluteTimeWindow",
    "ReservationWindow",
    "TimeSlot",
    "ScheduledWindow",
    "TimeStatus",
    "TimeConflict",
    "TimelineReport",
    "TimelineEntry",
    "build_timeline",
]
__version__ = "1.0.0"
