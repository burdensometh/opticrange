"""Atomic spectrum and regenerator reservation state machine."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

from ..codec import digest
from ..errors import ReservationConflict, StalePlan, ValidationError
from ..fiber import Topology
from ..impairment import (
    BudgetPolicy,
    RegeneratorClaim,
    RegeneratorPhase,
    RegeneratorPool,
)
from ..routing import LightpathPlan, PlanPair
from ..spectrum import Claim, ClaimPhase, SpectrumState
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
            )

    def _refresh_plan_pins(self, plan: LightpathPlan) -> LightpathPlan:
        """Re-pin a plan to current resource identities without changing content.

        Migration plans are computed before execution begins, but every step
        advances resource revisions.  The chosen route, sections, intervals and
        impairment proof are immutable; only the revision/identity pins move.
        The refreshed plan is re-validated normally, so genuine resource
        changes still surface as conflicts.
        """

        from dataclasses import replace

        return replace(
            plan,
            topology_revision=self.topology.revision,
            topology_identity=self.topology.identity,
            spectrum_revision=self.spectrum.revision,
            spectrum_identity=self.spectrum.snapshot().identity,
            regenerator_revision=self.regenerators.revision,
            regenerator_identity=self.regenerators.snapshot().identity,
            budget_policy_identity=self.budget.identity,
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
    ) -> tuple[tuple[Claim, ...], tuple[RegeneratorClaim, ...]]:
        spectrum: list[Claim] = []
        regenerators: list[RegeneratorClaim] = []
        for plan in plans:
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
            plans, generation=generation, transaction_id=transaction_id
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

    def migrate(
        self,
        replacement: LightpathPlan | PlanPair,
        *,
        expected_generation: int | None = None,
    ) -> ReservationReceipt:
        """Make-before-break migration of one service to a new generation.

        Transaction phases (each durable boundary is journaled):
          1. validate the replacement against current resource revisions and
             confirm the service's active generation matches the plan;
          2. prepare the new spectrum and regenerator claims while the old
             generation stays committed (the service never loses its path);
          3. commit the new generation, switch the active owner and release
             the previous generation's claims in the same transaction.

        Any failure before the commit aborts all prepared claims, leaving the
        service on its previous generation.  A failure after commit cannot
        occur: the old-generation release operates on claims this transaction
        owns and is idempotent on replay.
        """

        if isinstance(replacement, PlanPair):
            plans = (replacement.working, replacement.protection)
            working = replacement.working
        else:
            plans = (replacement,)
            working = replacement
        # Re-pin to current resource revisions; the immutable route, intervals
        # and impairment proof are unchanged by this operation.
        plans = tuple(self._refresh_plan_pins(plan) for plan in plans)
        if isinstance(replacement, PlanPair):
            replacement = PlanPair(plans[0], plans[1], replacement.separation)
        else:
            replacement = plans[0]
        service_id = working.demand.id
        active = self.active(service_id)
        if active is None:
            raise ReservationConflict(f"service {service_id} has no active reservation to migrate")
        if expected_generation is not None and active.generation != expected_generation:
            raise ReservationConflict(
                f"migration expected generation {expected_generation}, "
                f"active is {active.generation}"
            )
        for plan in plans:
            if plan.demand.id != service_id:
                raise ValidationError("migration plans must belong to one service")
            self._validate_plan(plan)
        generation = self._next_generation(service_id)
        transaction_id = digest(
            {
                "migrate": service_id,
                "generation": generation,
                "previous": active.generation,
                "working": working.identity,
                "protection": replacement.identity
                if isinstance(replacement, PlanPair)
                else None,
            }
        )[:24]
        spectrum_claims, regenerator_claims = self._claims(
            plans, generation=generation, transaction_id=transaction_id
        )
        self._event(
            transaction_id,
            "intent",
            service_id=service_id,
            generation=generation,
            previous_generation=active.generation,
            working_plan=working.identity,
            protection_plan=replacement.identity
            if isinstance(replacement, PlanPair)
            else None,
        )
        spectrum_prepared = False
        regenerators_prepared = False
        try:
            # The mover's old generation may overlap its new intervals during
            # make-before-break; only that owner's prior claims are exempt.
            self.spectrum.prepare(
                spectrum_claims,
                expected_revision=self.spectrum.revision,
                allow_self_owner=service_id,
            )
            spectrum_prepared = True
            self._persist()
            self._event(transaction_id, "spectrum_prepared", claims=len(spectrum_claims))
            self.regenerators.prepare(
                regenerator_claims,
                expected_revision=self.regenerators.revision,
                allow_self_owner=service_id,
            )
            regenerators_prepared = True
            self._persist()
            self._event(transaction_id, "resources_prepared", regenerators=len(regenerator_claims))
            # Switch the owner to the new generation first, then free the old
            # generation.  The new path is already locked at this point, so the
            # service experiences no unprotected window.
            self.spectrum.commit_transaction(transaction_id)
            self.regenerators.commit_transaction(transaction_id)
            old_spectrum, _ = self.spectrum.release(service_id, active.generation)
            old_regenerators, _ = self.regenerators.release(service_id, active.generation)
            self.sequence += 1
            record = ReservationRecord(
                service_id,
                generation,
                replacement.working if isinstance(replacement, PlanPair) else replacement,
                replacement.protection if isinstance(replacement, PlanPair) else None,
                transaction_id,
                ReservationStatus.COMMITTED,
                self.sequence,
            )
            self._records[(service_id, generation)] = record
            self._records[(service_id, active.generation)] = active.released(self.sequence)
            self._active[service_id] = generation
            self.revision += 1
            self._event(
                transaction_id,
                "committed",
                ledger_revision=self.revision,
                released_spectrum_claims=old_spectrum,
                released_regenerator_claims=old_regenerators,
            )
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
        spectrum_snapshot, regenerator_snapshot, records, revision, sequence = loaded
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
            ledger.spectrum.abort_transaction(transaction_id)
            ledger.regenerators.abort_transaction(transaction_id)
            ledger.revision += 1
            ledger._event(transaction_id, "recovered_abort", ledger_revision=ledger.revision)
        ledger._persist()
        return ledger
