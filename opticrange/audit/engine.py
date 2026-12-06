"""Cross-check active plans against current topology and resource ownership."""

from __future__ import annotations

from collections import Counter
from typing import Iterable

from ..errors import RepairPreconditionFailed, TopologyError
from ..delay import evaluate_contract, first_waypoint_violation
from ..fiber import Topology, TopologyChange
from ..impairment import evaluate_path
from ..reservation import ReservationLedger, ReservationRecord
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
            # The ordered relay contract is checked against the committed node
            # sequence regardless of fiber damage, so the audit can always name
            # the first relay position that is no longer reached in order.
            findings.extend(self._waypoint_findings(record, plan))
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
            # Delay is recomputed from current span lengths only once the full
            # span sequence still resolves in the live topology.
            findings.extend(
                self._delay_findings(
                    record,
                    plan,
                    plan.regeneration_nodes,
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

    def _waypoint_findings(self, record: ReservationRecord, plan) -> list[AuditFinding]:
        """Locate the first required relay station not reached in order.

        This only inspects the committed node sequence, so it remains valid
        after a span removal that makes the route physically unresolvable.
        """

        findings: list[AuditFinding] = []
        demand = plan.demand
        if not demand.waypoints:
            return findings
        violation_index = first_waypoint_violation(plan.node_ids, demand.waypoint_contract)
        if violation_index is not None:
            waypoint = demand.waypoints[violation_index]
            findings.append(
                AuditFinding(
                    "waypoint_order_violation",
                    FindingSeverity.CRITICAL,
                    record.service_id,
                    record.generation,
                    plan.role,
                    "the committed lightpath no longer reaches the required relay station at this position",
                    (f"index:{violation_index}", f"waypoint:{waypoint}"),
                    expected=waypoint,
                    actual=list(plan.node_ids),
                )
            )
        return findings

    def _delay_findings(
        self,
        record: ReservationRecord,
        plan,
        regeneration_nodes: tuple[str, ...],
    ) -> list[AuditFinding]:
        """Recompute end-to-end latency from the current topology and policy.

        The audit never trusts a saved delay aggregate: latency is recomputed
        from current span lengths, detours and regeneration sites.
        """

        findings: list[AuditFinding] = []
        demand = plan.demand
        delay_policy = self.ledger.delay_policy
        evaluation = evaluate_contract(
            self.ledger.topology,
            plan.span_ids,
            plan.node_ids,
            demand.waypoint_contract,
            delay_policy,
            regeneration_nodes=regeneration_nodes,
            limit_us=demand.max_delay_us,
        )
        if plan.delay_policy_identity != delay_policy.identity:
            findings.append(
                AuditFinding(
                    "delay_model_changed",
                    FindingSeverity.WARNING,
                    record.service_id,
                    record.generation,
                    plan.role,
                    "delay was recomputed under a different delay policy identity",
                    plan.span_ids,
                    expected=plan.delay_policy_identity,
                    actual=delay_policy.identity,
                )
            )
        if demand.max_delay_us is not None and evaluation.delay_exceeded_by_us > 0:
            findings.append(
                AuditFinding(
                    "delay_limit_violation",
                    FindingSeverity.CRITICAL,
                    record.service_id,
                    record.generation,
                    plan.role,
                    "recomputed end-to-end latency exceeds the contractual ceiling",
                    (f"total_us:{evaluation.ledger.total_delay_us}", f"limit_us:{demand.max_delay_us}"),
                    expected=demand.max_delay_us,
                    actual=evaluation.ledger.total_delay_us,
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

    def run(self, change: TopologyChange | None = None) -> AuditReport:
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
            delay_policy_identity=self.ledger.delay_policy.identity,
            delay_policy_revision=self.ledger.delay_policy.revision,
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
