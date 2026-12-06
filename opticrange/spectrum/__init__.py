"""Flex-grid spectrum state."""

from .intervals import SlotRange, first_fit, intersect_ranges, subtract_ranges
from .model import Claim, ClaimPhase, GridSpec, SpectrumSnapshot
from .state import Conflict, SpectrumState, can_share
from .legacy import LegacySpectrumV1, LegacyMigrationResult, MigrationOwner, migrate_ownerless_v1
from .index import MaskFit, SpanMask, SpectrumMaskIndex
from .metrics import NetworkSpectrumMetrics, PathContinuityMetric, SpanFragmentation, network_metrics, path_continuity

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
    "Conflict",
    "can_share",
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
]
