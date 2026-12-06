"""Bandwidth change (resize) workflow for committed OpticRange services."""

from .engine import execute_resize, resize_bandwidth
from .history import ResizeHistory, records_to_dicts
from .model import (
    STRATEGY_PRESERVE_ROUTE_CENTER,
    IntervalChange,
    ResizeChangeSet,
    ResizeDirection,
    ResizeOutcome,
    ResizeRecord,
    ResizeRequest,
    ResizeStatus,
    RoleResizeChange,
    centered_payload,
    interval_delta,
)
from .planner import PlannedResize, PlannedRole, adjudicate_preserved_resize, direction_for
from .service import ResizeService

# Descriptive aliases for callers that think in terms of bandwidth changes.
BandwidthChangeRequest = ResizeRequest
BandwidthChangeRecord = ResizeRecord
BandwidthResizeResult = ResizeOutcome
BandwidthChange = ResizeChangeSet
ChangeHistory = ResizeHistory
ResizeLog = ResizeHistory
ResizeResult = ResizeOutcome
ResizePlan = PlannedResize

__all__ = [
    "execute_resize",
    "resize_bandwidth",
    "ResizeHistory",
    "records_to_dicts",
    "STRATEGY_PRESERVE_ROUTE_CENTER",
    "IntervalChange",
    "ResizeChangeSet",
    "ResizeDirection",
    "ResizeOutcome",
    "ResizeRecord",
    "ResizeRequest",
    "ResizeStatus",
    "RoleResizeChange",
    "centered_payload",
    "interval_delta",
    "PlannedResize",
    "PlannedRole",
    "adjudicate_preserved_resize",
    "direction_for",
    "ResizeService",
    "BandwidthChangeRequest",
    "BandwidthChangeRecord",
    "BandwidthResizeResult",
    "BandwidthChange",
    "ChangeHistory",
    "ResizeLog",
    "ResizeResult",
    "ResizePlan",
]
