"""Compare immutable audit reports without losing finding identity."""

from __future__ import annotations

from dataclasses import dataclass

from .model import AuditFinding, AuditReport


@dataclass(frozen=True, slots=True)
class FindingTransition:
    identity: str
    state: str
    finding: AuditFinding

    def to_dict(self) -> dict[str, object]:
        return {
            "identity": self.identity,
            "state": self.state,
            "finding": self.finding.to_dict(),
        }


@dataclass(frozen=True)
class AuditTransition:
    before_identity: str
    after_identity: str
    before_ledger_revision: int
    after_ledger_revision: int
    findings: tuple[FindingTransition, ...]
    newly_affected_services: tuple[str, ...]
    no_longer_affected_services: tuple[str, ...]

    @property
    def introduced(self) -> tuple[FindingTransition, ...]:
        return tuple(item for item in self.findings if item.state == "introduced")

    @property
    def resolved(self) -> tuple[FindingTransition, ...]:
        return tuple(item for item in self.findings if item.state == "resolved")

    @property
    def retained(self) -> tuple[FindingTransition, ...]:
        return tuple(item for item in self.findings if item.state == "retained")

    def to_dict(self) -> dict[str, object]:
        return {
            "before_identity": self.before_identity,
            "after_identity": self.after_identity,
            "before_ledger_revision": self.before_ledger_revision,
            "after_ledger_revision": self.after_ledger_revision,
            "findings": [item.to_dict() for item in self.findings],
            "newly_affected_services": list(self.newly_affected_services),
            "no_longer_affected_services": list(self.no_longer_affected_services),
            "introduced_count": len(self.introduced),
            "resolved_count": len(self.resolved),
            "retained_count": len(self.retained),
        }


def compare_reports(before: AuditReport, after: AuditReport) -> AuditTransition:
    before_findings = {item.identity: item for item in before.findings}
    after_findings = {item.identity: item for item in after.findings}
    transitions: list[FindingTransition] = []
    for identity in sorted(set(before_findings) | set(after_findings)):
        if identity not in before_findings:
            transitions.append(FindingTransition(identity, "introduced", after_findings[identity]))
        elif identity not in after_findings:
            transitions.append(FindingTransition(identity, "resolved", before_findings[identity]))
        else:
            transitions.append(FindingTransition(identity, "retained", after_findings[identity]))
    before_services = set(before.affected_services)
    after_services = set(after.affected_services)
    return AuditTransition(
        before.identity,
        after.identity,
        before.ledger_revision,
        after.ledger_revision,
        tuple(transitions),
        tuple(sorted(after_services - before_services)),
        tuple(sorted(before_services - after_services)),
    )
