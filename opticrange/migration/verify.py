"""Final-state reconciliation after a migration run.

The check has three legs:

1. every active service's committed claims match its target placement;
2. no orphan or missing spectrum/regenerator claims exist (the audit engine's
   independent reference expansion);
3. a fresh independent recomputation from the post-migration ledger produces
   the same placements as the executed target.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..audit import AuditEngine
from ..reservation import ReservationLedger
from ..spectrum import ClaimPhase
from .model import MigrationPlan
from .reference import reference_target_state


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    ok: bool
    target_identity: str
    checked_services: int
    findings: tuple[dict[str, object], ...]
    reference_matches: bool
    reference_mismatches: tuple[dict[str, object], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-migration-reconciliation-v1",
            "ok": self.ok,
            "target_identity": self.target_identity,
            "checked_services": self.checked_services,
            "reference_matches": self.reference_matches,
            "reference_mismatches": [item for item in self.reference_mismatches],
            "findings": [item for item in self.findings],
        }


def _committed_claims(ledger: ReservationLedger) -> dict[tuple[str, str], frozenset[tuple[str, int, int, str]]]:
    result: dict[tuple[str, str], set[tuple[str, int, int, str]]] = {}
    for claim in ledger.spectrum.snapshot().claims:
        if claim.phase is not ClaimPhase.COMMITTED:
            continue
        result.setdefault((claim.owner, claim.role), set()).add(
            (claim.span_id, claim.occupied.start, claim.occupied.end, claim.role)
        )
    return {key: frozenset(value) for key, value in result.items()}


def reconcile(
    ledger: ReservationLedger,
    plan: MigrationPlan,
) -> ReconciliationReport:
    findings: list[dict[str, object]] = []

    # Leg 1: each service's final committed placement must equal its target.
    # A service may move more than once (a parking step then a target step), so
    # the target is taken from the last step touching each service.
    final_step: dict[str, object] = {}
    for step in plan.steps:
        final_step[step.service_id] = step
    committed = _committed_claims(ledger)
    checked = 0
    for service_id, step in final_step.items():
        record = ledger.active(service_id)
        if record is None:
            findings.append(
                {"code": "service_missing", "service_id": service_id}
            )
            continue
        if record.generation != step.to_generation:
            findings.append(
                {
                    "code": "generation_mismatch",
                    "service_id": service_id,
                    "expected": step.to_generation,
                    "actual": record.generation,
                }
            )
        for plan_item in step.plans:
            expected_locks = frozenset(
                (span_id, section.occupied.start, section.occupied.end, plan_item.role)
                for section in plan_item.sections
                for span_id in section.span_ids
            )
            actual_locks = committed.get((service_id, plan_item.role), frozenset())
            if expected_locks != actual_locks:
                findings.append(
                    {
                        "code": "placement_mismatch",
                        "service_id": service_id,
                        "role": plan_item.role,
                        "expected": sorted(item[:3] for item in expected_locks),
                        "actual": sorted(item[:3] for item in actual_locks),
                    }
                )
        checked += 1
    for service_id in plan.unchanged_services:
        if ledger.active(service_id) is None:
            findings.append({"code": "service_missing", "service_id": service_id})
        checked += 1

    # Leg 2: no orphans or missing claims relative to active records.
    # Warnings (e.g. a still-feasible budget policy identity change) are
    # surfaced for evidence but do not invalidate the reconciliation.
    audit = AuditEngine(ledger).run()
    for finding in audit.findings:
        findings.append(
            {
                "code": finding.code,
                "severity": finding.severity.value,
                "service_id": finding.service_id,
                "resources": list(finding.resources),
            }
        )
    blocking_findings = tuple(
        item for item in findings if item["severity"] == "critical"
    )

    # Leg 3: independent recomputation on the post-migration ledger agrees.
    reference = reference_target_state(ledger, keep_routes=True)
    reference_map = {(item.service_id, item.role): item for item in reference}
    reference_mismatches: list[dict[str, object]] = []
    for record in ledger.records:
        if not record.active:
            continue
        for plan_item in record.plans:
            ref = reference_map.get((record.service_id, plan_item.role))
            if ref is None:
                reference_mismatches.append(
                    {
                        "service_id": record.service_id,
                        "role": plan_item.role,
                        "reason": "reference produced no placement",
                    }
                )
                continue
            actual_spans = plan_item.span_ids
            actual_intervals = tuple(
                (section.occupied.start, section.occupied.end)
                for section in plan_item.sections
            )
            if (
                ref.span_ids != actual_spans
                or ref.occupied != actual_intervals
                or ref.regeneration_nodes != plan_item.regeneration_nodes
            ):
                reference_mismatches.append(
                    {
                        "service_id": record.service_id,
                        "role": plan_item.role,
                        "actual": {
                            "spans": list(actual_spans),
                            "intervals": [list(item) for item in actual_intervals],
                            "regenerators": list(plan_item.regeneration_nodes),
                        },
                        "reference": {
                            "spans": list(ref.span_ids),
                            "intervals": [list(item) for item in ref.occupied],
                            "regenerators": list(ref.regeneration_nodes),
                        },
                    }
                )

    ok = not blocking_findings and not reference_mismatches
    return ReconciliationReport(
        ok,
        plan.target_identity,
        checked,
        tuple(findings),
        not reference_mismatches,
        tuple(reference_mismatches),
    )
