"""Absolute time windows and temporal conflict explanations.

This module is the public, stable import path for the time-multiplexed
reservation vocabulary.  The implementation lives in :mod:`opticrange.temporal`.
"""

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
    peak_concurrent_units,
    window_intersection,
    window_overlaps,
)

__all__ = [
    "TimeWindow",
    "TimeRange",
    "TimeInterval",
    "AbsoluteTimeWindow",
    "ReservationWindow",
    "TimeSlot",
    "ScheduledWindow",
    "TimeStatus",
    "TimeConflict",
    "window_overlaps",
    "window_intersection",
    "peak_concurrent_units",
]
