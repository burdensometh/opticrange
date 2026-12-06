"""Make-before-break spectrum defragmentation migrations."""

from .engine import build_migration_plan
from .executor import MigrationExecution, StepOutcome, execute_migration_plan
from .model import (
    BudgetEvidence,
    CycleEvidence,
    MigrationPlan,
    MigrationStep,
    ProtectionEvidence,
    ResourceLock,
)
from .occupancy import OccupancyView, Placement, placement_from_pair
from .reference import ReferencePlacement, reference_target_state, verify_target_against_reference
from .target import TargetPlacement, TargetState, compute_target_state
from .verify import ReconciliationReport, reconcile

__all__ = [
    "build_migration_plan",
    "execute_migration_plan",
    "MigrationExecution",
    "StepOutcome",
    "MigrationPlan",
    "MigrationStep",
    "ResourceLock",
    "BudgetEvidence",
    "ProtectionEvidence",
    "CycleEvidence",
    "OccupancyView",
    "Placement",
    "placement_from_pair",
    "ReferencePlacement",
    "reference_target_state",
    "verify_target_against_reference",
    "TargetPlacement",
    "TargetState",
    "compute_target_state",
    "ReconciliationReport",
    "reconcile",
]
