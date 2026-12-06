"""Cross-check active plans against current topology and resource ownership."""

from __future__ import annotations

from collections import Counter
from typing import Iterable

from ..errors import RepairPreconditionFailed, TopologyError
from ..fiber import Topology, TopologyChange
from ..impairment import BudgetPolicy, evaluate_path
from ..reservation import ReservationLedger, ReservationRecord
from ..reservation.timeline import TimelineReport, build_timeline
from ..spectrum import ClaimPhase
from .impact import ImpactIndex
from .model import AuditFinding, AuditReport, FindingSeverity, RepairAction, RepairPlan
from .reference import reference_claims_for_records


class AuditEngine:
    def __init__(self, ledger: ReservationLedger) -> None:
        self.ledger = ledger

    def _topology_findings(self, record: ReservationRecord) -> list[AuditFinding]:
        findings: list[AuditFinding] = []
        topology = self.ledger.topology
        budget = self.ledger.budget
        roles_seen: dict[str, set[str]] = {}
        for plan in record.plans:
            missing = tuple(span for span in plan.span_ids if span not in topology.spans)
            disabled = tuple(
                span for span in plan.span_ids if span in topology.spans and not topology.spans[span].enabled
            )
            if missing:
                findings.append(
                    AuditFinding(
                        "missing_span",
                        FindingSeverity.CRITICAL,
                        record.service_id,
                        record.generation,
                        plan.role,
                        "the committed lightpath refers to spans absent from the current topology",
                        missing,
                    )
                )
                continue
            if disabled:
                findings.append(
                    AuditFinding(
                        "disabled_span",
                        FindingSeverity.CRITICAL,
                        record.service_id,
                        record.generation,
                        plan.role,
                        "the committed lightpath traverses a disabled span",
                        disabled,
                    )
                )
            try:
                topology.verify_path(plan.span_ids, plan.demand.source, plan.demand.target)
            except TopologyError as exc:
                findings.append(
                    AuditFinding(
                        "broken_path",
                        FindingSeverity.CRITICAL,
                        record.service_id,
                        record.generation,
                        plan.role,
                        str(exc),
                        plan.span_ids,
                    )
                )
                continue
            proof = evaluate_path(topology, plan.span_ids, budget, plan.regeneration_nodes)
            if not proof.feasible:
                findings.append(
                    AuditFinding(
                        "budget_invalid",
                        FindingSeverity.CRITICAL,
                        record.service_id,
                        record.generation,
                        plan.role,
                        "the current impairment policy rejects at least one transparent section",
                        plan.span_ids,
                        expected=True,
                        actual=False,
                    )
                )
            elif plan.budget_policy_identity != budget.identity:
                findings.append(
                    AuditFinding(
                        "budget_model_changed",
                        FindingSeverity.WARNING,
                        record.service_id,
                        record.generation,
                        plan.role,
                        "the path remains feasible after recomputation under a different policy identity",
                        plan.span_ids,
                        expected=plan.budget_policy_identity,
                        actual=budget.identity,
                    )
                )
            role_risks: set[str] = set()
            for span_id in plan.span_ids:
                span = topology.spans[span_id]
                role_risks.add("lineage:" + span.lineage)
                role_risks.update("srlg:" + value for value in span.srlgs)
            roles_seen[plan.role] = role_risks
        if "working" in roles_seen and "protection" in roles_seen:
            shared = tuple(sorted(roles_seen["working"] & roles_seen["protection"]))
            if shared:
                findings.append(
                    AuditFinding(
                        "protection_risk_overlap",
                        FindingSeverity.CRITICAL,
                        record.service_id,
                        record.generation,
                        None,
                        "working and protection paths no longer satisfy physical-risk separation",
                        shared,
                    )
                )
        return findings

    def _resource_findings(self, records: Iterable[ReservationRecord]) -> tuple[list[AuditFinding], list[RepairAction], int]:
        expected_spectrum, expected_regenerators = reference_claims_for_records(records)
        spectrum_snapshot = self.ledger.spectrum.snapshot()
        regenerator_snapshot = self.ledger.regenerators.snapshot()
        actual_spectrum = Counter(
            (
                claim.span_id,
                claim.occupied.start,
                claim.occupied.end,
                claim.payload.start,
                claim.payload.end,
                claim.owner,
                claim.generation,
                claim.role,
            )
            for claim in spectrum_snapshot.claims
            if claim.phase is ClaimPhase.COMMITTED
        )
        expected_spectrum_counter = Counter(item.key for item in expected_spectrum)
        findings: list[AuditFinding] = []
        repairs: list[RepairAction] = []
        for key, count in sorted((expected_spectrum_counter - actual_spectrum).items()):
            span, start, end, _, _, owner, generation, role = key
            findings.append(
                AuditFinding(
                    "missing_spectrum_claim",
                    FindingSeverity.CRITICAL,
                    str(owner),
                    int(generation),
                    str(role),
                    "a committed plan has no matching spectrum owner record",
                    (f"{span}:{start}-{end}",),
                    expected=count,
                    actual=0,
                )
            )
        for key, count in sorted((actual_spectrum - expected_spectrum_counter).items()):
            span, start, end, _, _, owner, generation, role = key
            findings.append(
                AuditFinding(
                    "orphan_spectrum_claim",
                    FindingSeverity.CRITICAL,
                    str(owner),
                    int(generation),
                    str(role),
                    "a committed spectrum owner record is not backed by an active plan",
                    (f"{span}:{start}-{end}",),
                    expected=0,
                    actual=count,
                )
            )
            repairs.append(
                RepairAction(
                    "release_orphan_claim",
                    str(owner),
                    int(generation),
                    f"{span}:{start}-{end}",
                    (("role", str(role)),),
                )
            )
        actual_regenerators = Counter(
            (claim.node_id, claim.owner, claim.generation, claim.capability)
            for claim in regenerator_snapshot.claims
            if claim.phase.value == "committed"
        )
        expected_regenerator_counter = Counter(
            (item.node_id, item.owner, item.generation, item.capability)
            for item in expected_regenerators
        )
        for key, count in sorted((expected_regenerator_counter - actual_regenerators).items()):
            node, owner, generation, _ = key
            findings.append(
                AuditFinding(
                    "missing_regenerator_claim",
                    FindingSeverity.CRITICAL,
                    owner,
                    generation,
                    None,
                    "a regenerated plan has no matching inventory owner record",
                    (node,),
                    expected=count,
                    actual=0,
                )
            )
        for key, count in sorted((actual_regenerators - expected_regenerator_counter).items()):
            node, owner, generation, capability = key
            findings.append(
                AuditFinding(
                    "orphan_regenerator_claim",
                    FindingSeverity.CRITICAL,
                    owner,
                    generation,
                    None,
                    "a committed regenerator owner record is not backed by an active plan",
                    (node,),
                    expected=0,
                    actual=count,
                )
            )
            repairs.append(
                RepairAction(
                    "release_orphan_regenerator",
                    owner,
                    generation,
                    node,
                    (("capability", capability),),
                )
            )
        prepared = [claim for claim in spectrum_snapshot.claims if claim.phase is ClaimPhase.PREPARED]
        for claim in prepared:
            findings.append(
                AuditFinding(
                    "prepared_claim_survived_recovery",
                    FindingSeverity.CRITICAL,
                    claim.owner,
                    claim.generation,
                    claim.role,
                    "a prepared spectrum claim remains outside an active transaction",
                    (f"{claim.span_id}:{claim.occupied.start}-{claim.occupied.end}",),
                )
            )
        return findings, repairs, len(spectrum_snapshot.claims)

    def _time_findings(
        self, timeline: TimelineReport
    ) -> tuple[list[AuditFinding], list[RepairAction], set[str]]:
        findings: list[AuditFinding] = []
        repairs: list[RepairAction] = []
        affected: set[str] = set()
        for entry in timeline.future:
            window = entry.time_window
            findings.append(
                AuditFinding(
                    "future_reservation",
                    FindingSeverity.INFO,
                    entry.service_id,
                    entry.generation,
                    None,
                    f"reservation is a future absolute time window {window} at now={timeline.now}",
                    (f"time:{window.start}-{window.end}",) if window else (),
                    expected="future",
                    actual=entry.status,
                )
            )
            affected.add(entry.service_id)
        for entry in timeline.active:
            if entry.time_window is None:
                continue
            findings.append(
                AuditFinding(
                    "active_reservation",
                    FindingSeverity.INFO,
                    entry.service_id,
                    entry.generation,
                    None,
                    f"reservation is currently active during absolute window {entry.time_window} "
                    f"at now={timeline.now}",
                    (f"time:{entry.time_window.start}-{entry.time_window.end}",),
                    expected="active",
                    actual=entry.status,
                )
            )
            affected.add(entry.service_id)
        for conflict in timeline.conflicts:
            overlap = conflict.time_overlap
            resources = [
                f"{conflict.kind}:{conflict.resource}",
                f"time:{overlap.start}-{overlap.end}" if overlap is not None else "time:all",
                f"owner:{conflict.owner_b}@{conflict.generation_b}",
            ]
            if conflict.channel:
                resources.append(f"channel:{conflict.channel}")
            findings.append(
                AuditFinding(
                    "temporal_conflict",
                    FindingSeverity.CRITICAL,
                    conflict.owner_a,
                    conflict.generation_a,
                    conflict.role_a,
                    conflict.message,
                    tuple(resources),
                    expected="time-disjoint reuse",
                    actual=conflict.to_dict(),
                )
            )
            findings.append(
                AuditFinding(
                    "temporal_conflict",
                    FindingSeverity.CRITICAL,
                    conflict.owner_b,
                    conflict.generation_b,
                    conflict.role_b,
                    f"clash with {conflict.owner_a}@{conflict.generation_a}: {conflict.message}",
                    tuple(resources),
                    expected="time-disjoint reuse",
                    actual=conflict.to_dict(),
                )
            )
            # Code alias for callers that name the finding after the overlapping
            # time segment rather than the conflict family.
            findings.append(
                AuditFinding(
                    "time_overlap",
                    FindingSeverity.CRITICAL,
                    None,
                    None,
                    None,
                    conflict.message,
                    tuple(resources),
                    expected="non-overlapping absolute windows",
                    actual=conflict.to_dict(),
                )
            )
            affected.update((conflict.owner_a, conflict.owner_b))
            repairs.append(
                RepairAction(
                    "replan_service",
                    conflict.owner_a,
                    conflict.generation_a,
                    conflict.owner_a,
                    (("conflict", conflict.kind), ("resource", conflict.resource)),
                )
            )
            repairs.append(
                RepairAction(
                    "replan_service",
                    conflict.owner_b,
                    conflict.generation_b,
                    conflict.owner_b,
                    (("conflict", conflict.kind), ("resource", conflict.resource)),
                )
            )
        return findings, repairs, affected

    def run(
        self,
        change: TopologyChange | None = None,
        now: int | None = None,
    ) -> AuditReport:
        records = tuple(record for record in self.ledger.records if record.active)
        findings: list[AuditFinding] = []
        repairs: list[RepairAction] = []
        affected: set[str] = set()
        if change is not None:
            index = ImpactIndex(records)
            index.add_topology_semantics(records, self.ledger.topology)
            for reason in index.topology_change(change):
                affected.add(reason.service_id)
                findings.append(
                    AuditFinding(
                        "topology_change_impact",
                        FindingSeverity.INFO,
                        reason.service_id,
                        reason.generation,
                        reason.role,
                        f"resource change reaches this lightpath through {reason.kind}",
                        (reason.resource,),
                    )
                )
        for record in records:
            per_record = self._topology_findings(record)
            findings.extend(per_record)
            if per_record:
                affected.add(record.service_id)
            if any(item.severity is FindingSeverity.CRITICAL for item in per_record):
                repairs.append(
                    RepairAction("replan_service", record.service_id, record.generation, record.service_id)
                )
        resource_findings, resource_repairs, checked_claims = self._resource_findings(records)
        findings.extend(resource_findings)
        repairs.extend(resource_repairs)
        affected.update(item.service_id for item in resource_findings if item.service_id)
        clock = now if now is not None else self.ledger.now
        timeline = build_timeline(self.ledger, clock if clock is not None else 0)
        time_findings, time_repairs, time_affected = self._time_findings(timeline)
        findings.extend(time_findings)
        repairs.extend(time_repairs)
        affected.update(time_affected)
        spectrum = self.ledger.spectrum.snapshot()
        regenerators = self.ledger.regenerators.snapshot()
        repair_plan = RepairPlan(
            self.ledger.topology.revision,
            self.ledger.topology.identity,
            spectrum.revision,
            spectrum.identity,
            regenerators.revision,
            regenerators.identity,
            self.ledger.revision,
            tuple(sorted(set(repairs), key=lambda item: (item.action, item.service_id or "", item.resource))),
        )
        return AuditReport(
            topology_revision=self.ledger.topology.revision,
            topology_identity=self.ledger.topology.identity,
            spectrum_revision=spectrum.revision,
            spectrum_identity=spectrum.identity,
            regenerator_revision=regenerators.revision,
            regenerator_identity=regenerators.identity,
            ledger_revision=self.ledger.revision,
            budget_policy_identity=self.ledger.budget.identity,
            affected_services=tuple(sorted(affected)),
            findings=tuple(sorted(findings, key=lambda item: (item.service_id or "", item.code, item.resources))),
            repair_plan=repair_plan,
            checked_services=len(records),
            checked_claims=checked_claims,
            timeline=timeline,
        )

    def apply_safe_releases(self, plan: RepairPlan) -> tuple[dict[str, object], ...]:
        spectrum = self.ledger.spectrum.snapshot()
        regenerators = self.ledger.regenerators.snapshot()
        actual = (
            self.ledger.topology.revision,
            self.ledger.topology.identity,
            spectrum.revision,
            spectrum.identity,
            regenerators.revision,
            regenerators.identity,
            self.ledger.revision,
        )
        expected = (
            plan.topology_revision,
            plan.topology_identity,
            plan.spectrum_revision,
            plan.spectrum_identity,
            plan.regenerator_revision,
            plan.regenerator_identity,
            plan.ledger_revision,
        )
        if actual != expected:
            raise RepairPreconditionFailed("resource state changed after the repair plan was produced")
        results: list[dict[str, object]] = []
        released: set[tuple[str, int]] = set()
        for action in plan.actions:
            if action.action not in {"release_orphan_claim", "release_orphan_regenerator"}:
                continue
            if action.service_id is None or action.generation is None:
                continue
            key = (action.service_id, action.generation)
            if key in released:
                continue
            spectrum_removed, _ = self.ledger.spectrum.release(*key)
            regenerator_removed, _ = self.ledger.regenerators.release(*key)
            released.add(key)
            results.append(
                {
                    "service_id": key[0],
                    "generation": key[1],
                    "spectrum_claims": spectrum_removed,
                    "regenerator_claims": regenerator_removed,
                }
            )
        if results:
            self.ledger.revision += 1
            self.ledger.save()
        return tuple(results)
