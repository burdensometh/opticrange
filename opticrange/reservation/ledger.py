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
from ..resize.history import ResizeHistory
from ..resize.model import ResizeOutcome, ResizeRequest, ResizeRecord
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
        self.resize_history = ResizeHistory(state_dir)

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

    def replace_topology(self, topology: Topology) -> None:
        if topology.revision < self.topology.revision:
            raise ValidationError("cannot replace topology with an older revision")
        self.topology = topology

    def resize_bandwidth(
        self,
        service_id: str,
        payload_slots: int | None = None,
        *,
        guard_slots: int | None = None,
        request_id: str | None = None,
        strategy: str = "preserve_route_center",
        reason: str = "",
        strict: bool = False,
    ) -> ResizeOutcome:
        """Change only the bandwidth of an active service, preserving route/center.

        Business adjudication failures are recorded as rejected resize records and
        returned as an outcome with ``status == "rejected"``; pass ``strict=True``
        to raise :class:`ResizeRejected` instead. Resource transactions are atomic:
        any failure restores the previous generation and keeps the service usable.
        """
        request = ResizeRequest(
            service_id=service_id,
            payload_slots=payload_slots,
            guard_slots=guard_slots,
            request_id=request_id,
            strategy=strategy,
            reason=reason,
        )
        from ..resize.engine import execute_resize

        return execute_resize(self, request, strict=strict)

    #: Short alias for callers that name the workflow after the operation.
    resize = resize_bandwidth

    def reopen_resize(
        self,
        *,
        change_id: str | None = None,
        request_id: str | None = None,
        service_id: str | None = None,
        payload_slots: int | None = None,
        guard_slots: int | None = None,
        strict: bool = False,
    ) -> ResizeOutcome:
        """Re-run a previously rejected resize attempt under current resources.

        The reopened attempt is a new immutable record linked to the rejected one;
        the original rejection and every generation/change remain queryable.
        """
        source: ResizeRecord | None = None
        if change_id is not None:
            source = self.resize_history.get(change_id)
            if source is None:
                raise ValidationError(f"unknown resize change id {change_id}")
        elif request_id is not None:
            attempts = self.resize_history.by_request(request_id)
            rejected = [item for item in attempts if not item.ok]
            source = rejected[-1] if rejected else (attempts[-1] if attempts else None)
            if source is None:
                raise ValidationError(f"unknown resize request id {request_id}")
        elif service_id is not None:
            attempts = [
                item
                for item in self.resize_history.for_service(service_id)
                if not item.ok
            ]
            source = attempts[-1] if attempts else None
            if source is None:
                raise ValidationError(f"no rejected resize for service {service_id}")
        else:
            raise ValidationError("reopen_resize requires change_id, request_id or service_id")
        request = ResizeRequest(
            service_id=source.service_id,
            payload_slots=(
                payload_slots
                if payload_slots is not None
                else (
                    source.requested_payload_slots
                    if source.requested_payload_slots is not None
                    else source.effective_payload_slots
                )
            ),
            guard_slots=(
                guard_slots
                if guard_slots is not None
                else (
                    source.requested_guard_slots
                    if source.requested_guard_slots is not None
                    else source.effective_guard_slots
                )
            ),
            request_id=source.request_id,
            strategy=source.strategy,
            reason=f"reopened from {source.change_id}",
        )
        from ..resize.engine import execute_resize

        return execute_resize(
            self,
            request,
            strict=strict,
            reopened=True,
            reopens_change_id=source.change_id,
        )

    def resize_records(
        self,
        service_id: str | None = None,
        *,
        status: str | None = None,
    ) -> tuple[ResizeRecord, ...]:
        records = self.resize_history.records
        if service_id is not None:
            records = tuple(item for item in records if item.service_id == service_id)
        if status is not None:
            records = tuple(item for item in records if item.status.value == status)
        return records

    @property
    def change_history(self) -> ResizeHistory:
        """Alias for the durable bandwidth-change history registry."""
        return self.resize_history

    def resize_requests(self, service_id: str | None = None) -> tuple[dict[str, object], ...]:
        """Group attempts by client request id with latest status and generations."""
        groups: dict[str, list[ResizeRecord]] = {}
        for record in self.resize_records(service_id):
            groups.setdefault(record.request_id or record.change_id, []).append(record)
        result: list[dict[str, object]] = []
        for request_id, attempts in groups.items():
            ordered = tuple(sorted(attempts, key=lambda item: (item.attempt, item.sequence)))
            latest = ordered[-1]
            result.append(
                {
                    "request_id": request_id,
                    "service_id": latest.service_id,
                    "status": latest.status.value,
                    "reopened_count": sum(1 for item in ordered if item.reopened),
                    "attempts": [item.to_dict() for item in ordered],
                    "old_generation": latest.old_generation,
                    "new_generation": latest.new_generation,
                    "latest_change_id": latest.change_id,
                }
            )
        return tuple(sorted(result, key=lambda item: str(item["request_id"])))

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
        ledger.resize_history.reload()
        ledger._persist()
        return ledger
