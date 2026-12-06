"""Atomic spectrum and regenerator reservation state machine."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ..codec import digest
from ..errors import ReservationConflict, SharedProtectionConflict, StalePlan, ValidationError
from ..fiber import Topology
from ..impairment import (
    BudgetPolicy,
    RegeneratorClaim,
    RegeneratorPhase,
    RegeneratorPool,
)
from ..routing import LightpathPlan, PlanPair
from ..spectrum import Claim, ClaimPhase, SpectrumState
from ..protection.model import ActivationState
from .model import ReservationRecord, ReservationReceipt, ReservationStatus
from .store import ReservationStore


Failpoint = Callable[[str, str], None]


@dataclass(frozen=True, slots=True)
class ReleaseReceipt:
    service_id: str
    generation: int
    removed_spectrum_claims: int
    removed_regenerator_claims: int
    spectrum_revision: int
    regenerator_revision: int
    ledger_revision: int
    replayed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "removed_spectrum_claims": self.removed_spectrum_claims,
            "removed_regenerator_claims": self.removed_regenerator_claims,
            "spectrum_revision": self.spectrum_revision,
            "regenerator_revision": self.regenerator_revision,
            "ledger_revision": self.ledger_revision,
            "replayed": self.replayed,
        }


class ReservationLedger:
    """Coordinate plans and both resource stores under one durable transaction."""

    def __init__(
        self,
        topology: Topology,
        budget: BudgetPolicy,
        spectrum: SpectrumState,
        regenerators: RegeneratorPool,
        *,
        state_dir: str | Path | None = None,
        failpoint: Failpoint | None = None,
    ) -> None:
        self.topology = topology
        self.budget = budget
        self.spectrum = spectrum
        self.regenerators = regenerators
        self.revision = 1
        self.sequence = 0
        self._records: dict[tuple[str, int], ReservationRecord] = {}
        self._active: dict[str, int] = {}
        self.activation: ActivationState | None = None
        self._store = ReservationStore(state_dir) if state_dir is not None else None
        self._failpoint = failpoint

    @property
    def records(self) -> tuple[ReservationRecord, ...]:
        return tuple(self._records[key] for key in sorted(self._records))

    def active(self, service_id: str) -> ReservationRecord | None:
        generation = self._active.get(service_id)
        return self._records.get((service_id, generation)) if generation is not None else None

    def _next_generation(self, service_id: str) -> int:
        values = [generation for owner, generation in self._records if owner == service_id]
        return max(values, default=0) + 1

    def _event(self, transaction_id: str, stage: str, **fields: object) -> None:
        self.sequence += 1
        if self._store is not None:
            self._store.append(
                {
                    "format": "opticrange-transaction-event-v1",
                    "sequence": self.sequence,
                    "transaction_id": transaction_id,
                    "stage": stage,
                    **fields,
                }
            )
        if self._failpoint is not None:
            self._failpoint(stage, transaction_id)

    def _persist(self) -> None:
        if self._store is not None:
            self._store.save(
                spectrum=self.spectrum.snapshot(),
                regenerators=self.regenerators.snapshot(),
                records=self.records,
                revision=self.revision,
                sequence=self.sequence,
                activation=self.activation,
            )

    def _validate_plan(self, plan: LightpathPlan) -> None:
        stale: list[str] = []
        if plan.topology_revision != self.topology.revision or plan.topology_identity != self.topology.identity:
            stale.append("topology")
        snapshot = self.spectrum.snapshot()
        if plan.spectrum_revision != snapshot.revision or plan.spectrum_identity != snapshot.identity:
            stale.append("spectrum")
        regen = self.regenerators.snapshot()
        if plan.regenerator_revision != regen.revision or plan.regenerator_identity != regen.identity:
            stale.append("regenerators")
        if plan.budget_policy_identity != self.budget.identity:
            stale.append("budget_policy")
        if stale:
            raise StalePlan("plan is stale for " + ", ".join(stale))
        self.topology.verify_path(plan.span_ids, plan.demand.source, plan.demand.target)

    def _claims(
        self,
        plans: Iterable[LightpathPlan],
        *,
        generation: int,
        transaction_id: str,
        trigger_risks: frozenset[str],
    ) -> tuple[tuple[Claim, ...], tuple[RegeneratorClaim, ...]]:
        spectrum: list[Claim] = []
        regenerators: list[RegeneratorClaim] = []
        for plan in plans:
            # Working paths always require exclusive capacity; only standby protection
            # claims carry the trigger risk set that permits sharing.
            plan_risks = trigger_risks if plan.role == "protection" else frozenset()
            for span_id, occupied, payload in plan.all_claims():
                spectrum.append(
                    Claim(
                        span_id,
                        occupied,
                        payload,
                        plan.demand.id,
                        generation,
                        transaction_id,
                        ClaimPhase.PREPARED,
                        plan.role,
                        plan_risks,
                    )
                )
            for node in plan.regeneration_nodes:
                regenerators.append(
                    RegeneratorClaim(
                        node,
                        plan.demand.id,
                        generation,
                        transaction_id,
                        plan.demand.regenerator_capability,
                        1,
                        RegeneratorPhase.PREPARED,
                    )
                )
        return tuple(spectrum), tuple(regenerators)

    def _admit_shared_protection(
        self,
        protection: LightpathPlan,
        trigger_risks: frozenset[str],
    ) -> None:
        """Commit-time admission control for shared standby capacity.

        A new backup may overlap an existing committed claim only when both are
        standby protection claims whose trigger risk sets are disjoint and whose
        path budgets are compatible (identical occupied interval and payload width).
        Working paths and simultaneously activatable backups stay exclusive.
        """

        committed = tuple(
            claim
            for claim in self.spectrum.snapshot().claims
            if claim.phase is ClaimPhase.COMMITTED
        )
        for span_id, occupied, payload in protection.all_claims():
            for blocker in committed:
                if blocker.span_id != span_id or not blocker.occupied.overlaps(occupied):
                    continue
                evidence = {
                    "rejected_service": protection.demand.id,
                    "span_id": span_id,
                    "requested": occupied.to_list(),
                    "blocking_service": blocker.owner,
                    "blocking_generation": blocker.generation,
                    "blocking_role": blocker.role,
                    "blocking_range": blocker.occupied.to_list(),
                    "blocking_trigger_risks": sorted(blocker.trigger_risks),
                    "candidate_trigger_risks": sorted(trigger_risks),
                }
                if blocker.role != "protection" or not blocker.trigger_risks:
                    raise SharedProtectionConflict(
                        f"backup of {protection.demand.id} overlaps working/non-shareable "
                        f"claim of {blocker.owner} on {span_id}",
                        evidence={**evidence, "reason": "overlap_with_working_claim"},
                    )
                shared = trigger_risks & blocker.trigger_risks
                if shared:
                    raise SharedProtectionConflict(
                        f"backup of {protection.demand.id} can activate simultaneously with "
                        f"{blocker.owner}: shared trigger risks {sorted(shared)} on {span_id}",
                        evidence={
                            **evidence,
                            "reason": "trigger_risks_intersect",
                            "intersecting_risks": sorted(shared),
                        },
                    )
                if blocker.occupied != occupied:
                    raise SharedProtectionConflict(
                        f"backup of {protection.demand.id} uses {occupied} but {blocker.owner} "
                        f"holds {blocker.occupied} on {span_id}",
                        evidence={**evidence, "reason": "occupied_intervals_differ"},
                    )
                if blocker.payload.width != payload.width:
                    raise SharedProtectionConflict(
                        f"backup of {protection.demand.id} payload width {payload.width} is "
                        f"incompatible with {blocker.owner} width {blocker.payload.width} on {span_id}",
                        evidence={**evidence, "reason": "payload_widths_differ"},
                    )

    def _receipt(self, record: ReservationRecord, *, replayed: bool) -> ReservationReceipt:
        return ReservationReceipt(
            service_id=record.service_id,
            generation=record.generation,
            transaction_id=record.transaction_id,
            status=record.status.value,
            working_plan_identity=record.working.identity,
            protection_plan_identity=record.protection.identity if record.protection else None,
            spectrum_revision=self.spectrum.revision,
            regenerator_revision=self.regenerators.revision,
            ledger_revision=self.revision,
            replayed=replayed,
        )

    def reserve(self, plan_or_pair: LightpathPlan | PlanPair) -> ReservationReceipt:
        if self.activation is not None:
            raise ReservationConflict(
                "a failure activation is in effect; clear it before changing reservations"
            )
        if isinstance(plan_or_pair, PlanPair):
            working = plan_or_pair.working
            protection = plan_or_pair.protection
            plans = (working, protection)
        else:
            working = plan_or_pair
            protection = None
            plans = (working,)
        existing = self.active(working.demand.id)
        if existing is not None:
            same = existing.working.identity == working.identity and (
                (existing.protection is None and protection is None)
                or (
                    existing.protection is not None
                    and protection is not None
                    and existing.protection.identity == protection.identity
                )
            )
            if same:
                return self._receipt(existing, replayed=True)
            raise ReservationConflict(f"service {working.demand.id} already has an active generation")
        for plan in plans:
            self._validate_plan(plan)
        trigger_risks = (
            self.topology.risk_set(working.span_ids) if protection is not None else frozenset()
        )
        if protection is not None:
            self._admit_shared_protection(protection, trigger_risks)
        generation = self._next_generation(working.demand.id)
        transaction_id = digest(
            {
                "service_id": working.demand.id,
                "generation": generation,
                "working": working.identity,
                "protection": protection.identity if protection else None,
            }
        )[:24]
        spectrum_claims, regenerator_claims = self._claims(
            plans,
            generation=generation,
            transaction_id=transaction_id,
            trigger_risks=trigger_risks,
        )
        self._event(
            transaction_id,
            "intent",
            service_id=working.demand.id,
            generation=generation,
            working_plan=working.identity,
            protection_plan=protection.identity if protection else None,
        )
        spectrum_prepared = False
        regenerators_prepared = False
        try:
            self.spectrum.prepare(spectrum_claims, expected_revision=self.spectrum.revision)
            spectrum_prepared = True
            self._persist()
            self._event(transaction_id, "spectrum_prepared", claims=len(spectrum_claims))
            self.regenerators.prepare(
                regenerator_claims, expected_revision=self.regenerators.revision
            )
            regenerators_prepared = True
            self._persist()
            self._event(transaction_id, "resources_prepared", regenerators=len(regenerator_claims))
            self.spectrum.commit_transaction(transaction_id)
            self.regenerators.commit_transaction(transaction_id)
            self.sequence += 1
            record = ReservationRecord(
                working.demand.id,
                generation,
                working,
                protection,
                transaction_id,
                ReservationStatus.COMMITTED,
                self.sequence,
                trigger_risks=trigger_risks,
            )
            self._records[(record.service_id, record.generation)] = record
            self._active[record.service_id] = record.generation
            self.revision += 1
            self._event(transaction_id, "committed", ledger_revision=self.revision)
            self._persist()
            return self._receipt(record, replayed=False)
        except BaseException:
            if regenerators_prepared:
                self.regenerators.abort_transaction(transaction_id)
            if spectrum_prepared:
                self.spectrum.abort_transaction(transaction_id)
            self.revision += 1
            self._event(transaction_id, "aborted", ledger_revision=self.revision)
            self._persist()
            raise

    def release(self, service_id: str, generation: int | None = None) -> ReleaseReceipt:
        if self.activation is not None:
            raise ReservationConflict(
                "a failure activation is in effect; clear it before releasing reservations"
            )
        record = self.active(service_id)
        if record is None:
            if generation is not None:
                previous = self._records.get((service_id, generation))
                if previous is not None and previous.status is ReservationStatus.RELEASED:
                    return ReleaseReceipt(
                        service_id,
                        generation,
                        0,
                        0,
                        self.spectrum.revision,
                        self.regenerators.revision,
                        self.revision,
                        True,
                    )
            raise ReservationConflict(f"service {service_id} has no active reservation")
        target = record.generation if generation is None else generation
        if target != record.generation:
            previous = self._records.get((service_id, target))
            if previous is not None and previous.status is ReservationStatus.RELEASED:
                return ReleaseReceipt(
                    service_id,
                    target,
                    0,
                    0,
                    self.spectrum.revision,
                    self.regenerators.revision,
                    self.revision,
                    True,
                )
            raise ReservationConflict(
                f"release generation {target} does not match active {record.generation}"
            )
        transaction_id = digest({"release": service_id, "generation": target})[:24]
        self._event(transaction_id, "release_intent", service_id=service_id, generation=target)
        spectrum_removed, _ = self.spectrum.release(service_id, target)
        regenerator_removed, _ = self.regenerators.release(service_id, target)
        self.sequence += 1
        self._records[(service_id, target)] = record.released(self.sequence)
        self._active.pop(service_id, None)
        self.revision += 1
        self._event(
            transaction_id,
            "released",
            spectrum_claims=spectrum_removed,
            regenerator_claims=regenerator_removed,
            ledger_revision=self.revision,
        )
        self._persist()
        return ReleaseReceipt(
            service_id,
            target,
            spectrum_removed,
            regenerator_removed,
            self.spectrum.revision,
            self.regenerators.revision,
            self.revision,
            False,
        )

    def replace_topology(self, topology: Topology) -> None:
        if topology.revision < self.topology.revision:
            raise ValidationError("cannot replace topology with an older revision")
        self.topology = topology

    def replace_budget(self, budget: BudgetPolicy) -> None:
        self.budget = budget

    def save(self) -> None:
        self._persist()

    @classmethod
    def open(
        cls,
        topology: Topology,
        budget: BudgetPolicy,
        spectrum: SpectrumState,
        regenerators: RegeneratorPool,
        state_dir: str | Path,
        *,
        failpoint: Failpoint | None = None,
    ) -> "ReservationLedger":
        store = ReservationStore(state_dir)
        loaded = store.load()
        if loaded is None:
            ledger = cls(
                topology,
                budget,
                spectrum,
                regenerators,
                state_dir=state_dir,
                failpoint=failpoint,
            )
            ledger._persist()
            return ledger
        spectrum_snapshot, regenerator_snapshot, records, revision, sequence, activation = loaded
        ledger = cls(
            topology,
            budget,
            SpectrumState.from_snapshot(spectrum_snapshot),
            RegeneratorPool.from_snapshot(regenerator_snapshot),
            state_dir=state_dir,
            failpoint=failpoint,
        )
        ledger.revision = revision
        ledger.sequence = sequence
        ledger.activation = activation
        for record in records:
            ledger._records[(record.service_id, record.generation)] = record
            if record.active:
                if record.service_id in ledger._active:
                    raise ReservationConflict(f"multiple active generations for {record.service_id}")
                ledger._active[record.service_id] = record.generation
        transaction_stages = store.summarize_transactions()
        for transaction_id, stages in transaction_stages.items():
            if "committed" in stages or "released" in stages or "aborted" in stages:
                continue
            if "protection_activated" in stages or "protection_cleared" in stages:
                continue
            ledger.spectrum.abort_transaction(transaction_id)
            ledger.regenerators.abort_transaction(transaction_id)
            ledger.revision += 1
            ledger._event(transaction_id, "recovered_abort", ledger_revision=ledger.revision)
        ledger._persist()
        return ledger
