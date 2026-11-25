"""Compatibility checks for stored v1 records before opening mutable state."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..fiber import Topology
from ..impairment import BudgetPolicy, RegeneratorSnapshot
from ..spectrum import SpectrumSnapshot
from .model import ReservationRecord


@dataclass(frozen=True, slots=True)
class CompatibilityIssue:
    code: str
    service_id: str | None
    generation: int | None
    message: str
    resources: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "service_id": self.service_id,
            "generation": self.generation,
            "message": self.message,
            "resources": list(self.resources),
        }


@dataclass(frozen=True)
class CompatibilityReport:
    issues: tuple[CompatibilityIssue, ...]
    active_records: int
    spectrum_claims: int
    regenerator_claims: int

    @property
    def compatible(self) -> bool:
        return not self.issues

    def to_dict(self) -> dict[str, object]:
        return {
            "issues": [item.to_dict() for item in self.issues],
            "active_records": self.active_records,
            "spectrum_claims": self.spectrum_claims,
            "regenerator_claims": self.regenerator_claims,
            "compatible": self.compatible,
        }


def check_v1_compatibility(
    topology: Topology,
    budget: BudgetPolicy,
    spectrum: SpectrumSnapshot,
    regenerators: RegeneratorSnapshot,
    records: Iterable[ReservationRecord],
) -> CompatibilityReport:
    active = tuple(item for item in records if item.active)
    issues: list[CompatibilityIssue] = []
    seen_active: set[str] = set()
    for record in active:
        if record.service_id in seen_active:
            issues.append(
                CompatibilityIssue(
                    "multiple_active_generations",
                    record.service_id,
                    record.generation,
                    "more than one active generation exists for the service",
                )
            )
        seen_active.add(record.service_id)
        for plan in record.plans:
            missing = tuple(sorted(set(plan.span_ids) - set(topology.spans)))
            if missing:
                issues.append(
                    CompatibilityIssue(
                        "missing_topology_span",
                        record.service_id,
                        record.generation,
                        "stored plan cannot be interpreted by the current topology",
                        missing,
                    )
                )
            if plan.budget_policy_identity != budget.identity:
                issues.append(
                    CompatibilityIssue(
                        "budget_policy_changed",
                        record.service_id,
                        record.generation,
                        "stored proof belongs to another budget policy and requires audit",
                    )
                )
    active_keys = {(item.service_id, item.generation) for item in active}
    for claim in spectrum.claims:
        if (claim.owner, claim.generation) not in active_keys:
            issues.append(
                CompatibilityIssue(
                    "orphan_spectrum_owner",
                    claim.owner,
                    claim.generation,
                    "spectrum claim has no active stored service",
                    (claim.span_id,),
                )
            )
    for claim in regenerators.claims:
        if (claim.owner, claim.generation) not in active_keys:
            issues.append(
                CompatibilityIssue(
                    "orphan_regenerator_owner",
                    claim.owner,
                    claim.generation,
                    "regenerator claim has no active stored service",
                    (claim.node_id,),
                )
            )
    return CompatibilityReport(tuple(issues), len(active), len(spectrum.claims), len(regenerators.claims))
