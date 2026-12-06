"""Audit findings and guarded repair descriptions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError


class FindingSeverity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class AuditFinding:
    code: str
    severity: FindingSeverity
    service_id: str | None
    generation: int | None
    role: str | None
    message: str
    resources: tuple[str, ...] = ()
    expected: object | None = None
    actual: object | None = None

    def __post_init__(self) -> None:
        if not self.code or not self.message:
            raise ValidationError("audit finding code and message cannot be empty")
        if self.generation is not None and self.generation < 1:
            raise ValidationError("finding generation must be positive")

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "severity": self.severity.value,
            "service_id": self.service_id,
            "generation": self.generation,
            "role": self.role,
            "message": self.message,
            "resources": list(self.resources),
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True, slots=True)
class RepairAction:
    action: str
    service_id: str | None
    generation: int | None
    resource: str
    details: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if self.action not in {"release_orphan_claim", "release_orphan_regenerator", "replan_service"}:
            raise ValidationError(f"unsupported repair action {self.action}")
        if not self.resource:
            raise ValidationError("repair resource cannot be empty")

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "service_id": self.service_id,
            "generation": self.generation,
            "resource": self.resource,
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class RepairPlan:
    topology_revision: int
    topology_identity: str
    spectrum_revision: int
    spectrum_identity: str
    regenerator_revision: int
    regenerator_identity: str
    ledger_revision: int
    actions: tuple[RepairAction, ...]

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "topology_revision": self.topology_revision,
            "topology_identity": self.topology_identity,
            "spectrum_revision": self.spectrum_revision,
            "spectrum_identity": self.spectrum_identity,
            "regenerator_revision": self.regenerator_revision,
            "regenerator_identity": self.regenerator_identity,
            "ledger_revision": self.ledger_revision,
            "actions": [item.to_dict() for item in self.actions],
        }


@dataclass(frozen=True)
class AuditReport:
    topology_revision: int
    topology_identity: str
    spectrum_revision: int
    spectrum_identity: str
    regenerator_revision: int
    regenerator_identity: str
    ledger_revision: int
    budget_policy_identity: str
    affected_services: tuple[str, ...]
    findings: tuple[AuditFinding, ...]
    repair_plan: RepairPlan
    checked_services: int
    checked_claims: int
    timeline: object | None = None

    @property
    def healthy(self) -> bool:
        return not any(item.severity is FindingSeverity.CRITICAL for item in self.findings)

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    @property
    def future_reservations(self) -> tuple[object, ...]:
        return self.timeline.future if self.timeline is not None else ()

    @property
    def active_reservations(self) -> tuple[object, ...]:
        return self.timeline.active if self.timeline is not None else ()

    def to_dict(self) -> dict[str, object]:
        return {
            "topology_revision": self.topology_revision,
            "topology_identity": self.topology_identity,
            "spectrum_revision": self.spectrum_revision,
            "spectrum_identity": self.spectrum_identity,
            "regenerator_revision": self.regenerator_revision,
            "regenerator_identity": self.regenerator_identity,
            "ledger_revision": self.ledger_revision,
            "budget_policy_identity": self.budget_policy_identity,
            "affected_services": list(self.affected_services),
            "findings": [item.to_dict() for item in self.findings],
            "repair_plan": self.repair_plan.to_dict(),
            "checked_services": self.checked_services,
            "checked_claims": self.checked_claims,
            "healthy": self.healthy,
            "timeline": self.timeline.to_dict() if self.timeline is not None else None,
        }
