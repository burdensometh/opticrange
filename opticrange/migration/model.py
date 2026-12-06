"""Data contracts for make-before-break spectrum defragmentation.

A migration plan is an *ordered* list of migration steps.  Each step moves one
service (one lightpath, or a working/protection pair) from one committed
generation to the next.  The ordering is deadlock free by construction:
``blocked_by`` names the services that still occupy a resource the step needs,
and every named blocker appears at a strictly smaller step index.  When a cycle
of blocking dependencies exists, a parking step moves a service into an
otherwise-free temporary placement first, which breaks the cycle.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Mapping

from ..errors import ValidationError
from ..routing import LightpathPlan, PlanPair


@dataclass(frozen=True, slots=True)
class ResourceLock:
    """A span/slot interval that a step reserves before switching owners."""

    span_id: str
    occupied: tuple[int, int]
    role: str
    regenerator_node: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "occupied": list(self.occupied),
            "role": self.role,
            "regenerator_node": self.regenerator_node,
        }


@dataclass(frozen=True, slots=True)
class BudgetEvidence:
    """Recomputed transparent-section evidence attached to a replacement plan."""

    policy_version: str
    section_count: int
    worst_osnr_db: float
    total_length_km: float
    feasible: bool

    @classmethod
    def from_plan(cls, plan: LightpathPlan) -> "BudgetEvidence":
        return cls(
            plan.proof.policy_version,
            len(plan.proof.sections),
            plan.proof.worst_osnr_db,
            plan.proof.total_length_km,
            plan.proof.feasible,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "policy_version": self.policy_version,
            "section_count": self.section_count,
            "worst_osnr_db": self.worst_osnr_db,
            "total_length_km": self.total_length_km,
            "feasible": self.feasible,
        }


@dataclass(frozen=True, slots=True)
class ProtectionEvidence:
    """Risk-separation proof for a protected replacement pair."""

    separation: str
    working_spans: tuple[str, ...]
    protection_spans: tuple[str, ...]
    shared_spans: tuple[str, ...]
    disjoint: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "separation": self.separation,
            "working_spans": list(self.working_spans),
            "protection_spans": list(self.protection_spans),
            "shared_spans": list(self.shared_spans),
            "disjoint": self.disjoint,
        }


@dataclass(frozen=True, slots=True)
class MigrationStep:
    """One make-before-break move for a single service.

    Phases encoded by the step, in order:
      1. lock the new path's spans and slot intervals (prepare),
      2. confirm the impairment budget and protection separation,
      3. switch the service owner to a new generation (commit),
      4. release the old generation's spectrum and regenerator claims.
    """

    index: int
    service_id: str
    kind: str  # "direct" | "parking" | "parked_to_target"
    from_generation: int
    to_generation: int
    replacement: LightpathPlan | PlanPair
    locks: tuple[ResourceLock, ...]
    budget: tuple[BudgetEvidence, ...]
    protection: ProtectionEvidence | None
    blocked_by: tuple[str, ...]
    releases_after_switch: tuple[ResourceLock, ...]
    cycle_breaker: bool = False
    note: str = ""

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValidationError("migration step index must be non-negative")
        if not self.service_id:
            raise ValidationError("migration step requires a service id")
        if self.kind not in {"direct", "parking", "parked_to_target"}:
            raise ValidationError(f"unknown migration step kind {self.kind!r}")
        if self.to_generation <= self.from_generation:
            raise ValidationError("migration must advance the service generation")
        if not self.locks:
            raise ValidationError("a migration step must lock at least one resource")
        if any(not item.feasible for item in self.budget):
            raise ValidationError("cannot migrate onto an infeasible budget proof")
        if self.protection is not None and not self.protection.disjoint:
            raise ValidationError("protected replacement lost risk separation")

    @property
    def plans(self) -> tuple[LightpathPlan, ...]:
        if isinstance(self.replacement, PlanPair):
            return (self.replacement.working, self.replacement.protection)
        return (self.replacement,)

    def to_dict(self) -> dict[str, object]:
        replacement = (
            self.replacement.to_dict()
            if isinstance(self.replacement, PlanPair)
            else self.replacement.to_dict()
        )
        return {
            "index": self.index,
            "service_id": self.service_id,
            "kind": self.kind,
            "from_generation": self.from_generation,
            "to_generation": self.to_generation,
            "cycle_breaker": self.cycle_breaker,
            "note": self.note,
            "blocked_by": list(self.blocked_by),
            "locks": [item.to_dict() for item in self.locks],
            "budget_evidence": [item.to_dict() for item in self.budget],
            "protection_evidence": self.protection.to_dict() if self.protection else None,
            "releases_after_switch": [item.to_dict() for item in self.releases_after_switch],
            "replacement": replacement,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MigrationStep":
        from ..routing.model import PlanPair as PlanPairModel

        replacement_raw = raw["replacement"]
        if isinstance(replacement_raw, Mapping) and "working" in replacement_raw:
            replacement: LightpathPlan | PlanPair = PlanPairModel(
                LightpathPlan.from_dict(replacement_raw["working"]),
                LightpathPlan.from_dict(replacement_raw["protection"]),
                str(replacement_raw["separation"]),
            )
        else:
            replacement = LightpathPlan.from_dict(replacement_raw)
        return cls(
            index=int(raw["index"]),
            service_id=str(raw["service_id"]),
            kind=str(raw["kind"]),
            from_generation=int(raw["from_generation"]),
            to_generation=int(raw["to_generation"]),
            replacement=replacement,
            locks=tuple(
                ResourceLock(
                    str(item["span_id"]),
                    (int(item["occupied"][0]), int(item["occupied"][1])),
                    str(item["role"]),
                    item.get("regenerator_node"),
                )
                for item in raw.get("locks", [])
            ),
            budget=tuple(
                BudgetEvidence(
                    str(item["policy_version"]),
                    int(item["section_count"]),
                    float(item["worst_osnr_db"]),
                    float(item["total_length_km"]),
                    bool(item["feasible"]),
                )
                for item in raw.get("budget_evidence", [])
            ),
            protection=None,
            blocked_by=tuple(str(item) for item in raw.get("blocked_by", [])),
            releases_after_switch=tuple(
                ResourceLock(
                    str(item["span_id"]),
                    (int(item["occupied"][0]), int(item["occupied"][1])),
                    str(item["role"]),
                    item.get("regenerator_node"),
                )
                for item in raw.get("releases_after_switch", [])
            ),
            cycle_breaker=bool(raw.get("cycle_breaker", False)),
            note=str(raw.get("note", "")),
        )


@dataclass(frozen=True, slots=True)
class CycleEvidence:
    """A detected blocking cycle and the parking move that breaks it."""

    services: tuple[str, ...]
    edges: tuple[tuple[str, str], ...]
    broken_by: str
    parking_locks: tuple[ResourceLock, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "services": list(self.services),
            "edges": [list(edge) for edge in self.edges],
            "broken_by": self.broken_by,
            "parking_locks": [item.to_dict() for item in self.parking_locks],
        }


@dataclass(frozen=True)
class MigrationPlan:
    """A complete, ordered, deadlock-free defragmentation plan.

    ``feasible`` is False only when at least one service has no placement under
    the current topology/budget or an unbreakable resource cycle remains.
    """

    format: str
    topology_revision: int
    topology_identity: str
    spectrum_revision: int
    spectrum_identity: str
    regenerator_revision: int
    regenerator_identity: str
    budget_policy_identity: str
    steps: tuple[MigrationStep, ...]
    cycles: tuple[CycleEvidence, ...]
    unchanged_services: tuple[str, ...]
    infeasible_services: tuple[tuple[str, str], ...]
    target_identity: str
    notes: tuple[str, ...] = field(default=())

    @property
    def feasible(self) -> bool:
        return not self.infeasible_services

    @property
    def service_count(self) -> int:
        return len(self.steps) + len(self.unchanged_services) + len(self.infeasible_services)

    def to_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "feasible": self.feasible,
            "topology_revision": self.topology_revision,
            "topology_identity": self.topology_identity,
            "spectrum_revision": self.spectrum_revision,
            "spectrum_identity": self.spectrum_identity,
            "regenerator_revision": self.regenerator_revision,
            "regenerator_identity": self.regenerator_identity,
            "budget_policy_identity": self.budget_policy_identity,
            "target_identity": self.target_identity,
            "service_count": self.service_count,
            "unchanged_services": list(self.unchanged_services),
            "infeasible_services": [list(item) for item in self.infeasible_services],
            "cycles": [item.to_dict() for item in self.cycles],
            "steps": [item.to_dict() for item in self.steps],
            "notes": list(self.notes),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "MigrationPlan":
        return cls(
            format=str(raw.get("format", "opticrange-migration-plan-v1")),
            topology_revision=int(raw["topology_revision"]),
            topology_identity=str(raw["topology_identity"]),
            spectrum_revision=int(raw["spectrum_revision"]),
            spectrum_identity=str(raw["spectrum_identity"]),
            regenerator_revision=int(raw["regenerator_revision"]),
            regenerator_identity=str(raw["regenerator_identity"]),
            budget_policy_identity=str(raw["budget_policy_identity"]),
            steps=tuple(MigrationStep.from_dict(item) for item in raw.get("steps", [])),
            cycles=tuple(),
            unchanged_services=tuple(str(item) for item in raw.get("unchanged_services", [])),
            infeasible_services=tuple(
                (str(item[0]), str(item[1])) for item in raw.get("infeasible_services", [])
            ),
            target_identity=str(raw["target_identity"]),
            notes=tuple(str(item) for item in raw.get("notes", [])),
        )
