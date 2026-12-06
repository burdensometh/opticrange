"""Flex-grid spectrum state."""

from .intervals import SlotRange, first_fit, intersect_ranges, subtract_ranges
from .model import Claim, ClaimPhase, GridSpec, SpectrumSnapshot
from .state import SpectrumState
from .legacy import LegacySpectrumV1, LegacyMigrationResult, MigrationOwner, migrate_ownerless_v1
from .index import MaskFit, SpanMask, SpectrumMaskIndex
from .metrics import NetworkSpectrumMetrics, PathContinuityMetric, SpanFragmentation, network_metrics, path_continuity
from ..temporal import TimeConflict, TimeWindow, TimeRange, AbsoluteTimeWindow

__all__ = [
    "SlotRange",
    "first_fit",
    "intersect_ranges",
    "subtract_ranges",
    "Claim",
    "ClaimPhase",
    "GridSpec",
    "SpectrumSnapshot",
    "SpectrumState",
    "LegacySpectrumV1",
    "LegacyMigrationResult",
    "MigrationOwner",
    "migrate_ownerless_v1",
    "MaskFit",
    "SpanMask",
    "SpectrumMaskIndex",
    "NetworkSpectrumMetrics",
    "PathContinuityMetric",
    "SpanFragmentation",
    "network_metrics",
    "path_continuity",
    "TimeWindow",
    "TimeRange",
    "AbsoluteTimeWindow",
    "TimeConflict",
]
