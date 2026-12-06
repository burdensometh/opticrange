"""Time-window reservation vocabulary and timeline queries.

This module re-exports the absolute-time primitives and the time-aware
query/audit projection used by the reservation layer.  The canonical
implementation lives in :mod:`opticrange.temporal` and
:mod:`opticrange.reservation.timeline`.
"""

from ..temporal import (
    AbsoluteTimeWindow,
    TimeConflict,
    TimeInterval,
    TimeRange,
    TimeStatus,
    TimeWindow,
    peak_concurrent_units,
    window_intersection,
    window_overlaps,
)
from .timeline import TimelineEntry, TimelineReport, build_timeline, scan_time_conflicts

__all__ = [
    "TimeWindow",
    "TimeRange",
    "TimeInterval",
    "AbsoluteTimeWindow",
    "TimeStatus",
    "TimeConflict",
    "window_overlaps",
    "window_intersection",
    "peak_concurrent_units",
    "TimelineEntry",
    "TimelineReport",
    "build_timeline",
    "scan_time_conflicts",
]
