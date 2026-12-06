"""Transactional execution of a bandwidth-change request."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..codec import digest
from ..errors import OpticRangeError, ReservationConflict, ResizeRejected
from ..reservation.model import ReservationRecord, ReservationStatus
from .model import (
    ResizeDirection,
    ResizeOutcome,
    ResizeRecord,
    ResizeStatus,
    ResizeChangeSet,
    ResizeRequest,
)
from .planner import adjudicate_preserved_resize

if TYPE_CHECKING:
    from ..reservation.ledger import ReservationLedger


def _change_id(**fields: object) -> str:
    return digest(fields)[:24]


def _build_change_set(
    *,
    service_id: str,
    old_generation: int,
    new_generation: int,
    direction: ResizeDirection,
    old_payload: int,
    new_payload: int,
    guard: int,
    role_changes,
) -> ResizeChangeSet:
    return ResizeChangeSet(
        service_id=service_id,
        old_generation=old_generation,
        new_generation=new_generation,
        direction=direction,
        old_payload_slots=old_payload,
        new_payload_slots=new_payload,
        guard_slots=guard,
        roles=tuple(role_changes),
    )


def _record(
    *,
    request: ResizeRequest,
    attempt: int,
    request_id: str,
    status: ResizeStatus,
    direction: ResizeDirection,
    requested_payload: int | None,
    requested_guard: int | None,
    effective_payload: int,
    effective_guard: int,
    old_generation: int,
    new_generation: int,
    transaction_id: str | None,
    changes: ResizeChangeSet | None,
    planned_changes: ResizeChangeSet | None,
    error: dict[str, object] | None,
    reopened: bool,
    reopens_change_id: str | None,
    ledger_revision: int,
    sequence: int,
) -> ResizeRecord:
    change_id = _change_id(
        kind="opticrange-resize-record-v1",
        service_id=request.service_id,
        attempt=attempt,
        request_id=request_id,
        status=status.value,
        old_generation=old_generation,
        new_generation=new_generation,
        effective_payload=effective_payload,
        effective_guard=effective_guard,
        transaction_id=transaction_id,
        reopened=reopened,
        reopens_change_id=reopens_change_id,
        sequence=sequence,
    )
    return ResizeRecord(
        change_id=change_id,
        request_id=request_id,
        service_id=request.service_id,
        attempt=attempt,
        status=status,
        direction=direction,
        strategy=request.strategy,
        requested_payload_slots=requested_payload,
        requested_guard_slots=requested_guard,
        effective_payload_slots=effective_payload,
        effective_guard_slots=effective_guard,
        old_generation=old_generation,
        new_generation=new_generation,
        transaction_id=transaction_id,
        changes=changes,
        planned_changes=planned_changes,
        error=error,
        reopened=reopened,
        reopens_change_id=reopens_change_id,
        ledger_revision=ledger_revision,
        sequence=sequence,
    )


def execute_resize(
    ledger: "ReservationLedger",
    request: ResizeRequest,
    *,
    strict: bool = False,
    reopened: bool = False,
    reopens_change_id: str | None = None,
) -> ResizeOutcome:
    """Adjudicate and commit one resize; rejected adjudications become records."""
    history = ledger.resize_history
    old_record = ledger.active(request.service_id)
    if old_record is None:
        raise ReservationConflict(
            f"service {request.service_id} has no active reservation; "
            "a bandwidth change requires an existing service"
        )
    old_demand = old_record.working.demand
    new_payload = (
        request.payload_slots if request.payload_slots is not None else old_demand.payload_slots
    )
    new_guard = (
        request.guard_slots if request.guard_slots is not None else old_demand.guard_slots
    )
    attempt = history.next_attempt(request.service_id)
    request_id = request.request_id or f"resize-{request.service_id}-g{old_record.generation}-a{attempt}"
    new_generation = ledger._next_generation(request.service_id)

    # Idempotent no-op: identical bandwidth returns the active generation receipt.
    if new_payload == old_demand.payload_slots and new_guard == old_demand.guard_slots:
        change_set = _build_change_set(
            service_id=request.service_id,
            old_generation=old_record.generation,
            new_generation=old_record.generation,
            direction=ResizeDirection.UNCHANGED,
            old_payload=old_demand.payload_slots,
            new_payload=old_demand.payload_slots,
            guard=new_guard,
            role_changes=(),
        )
        record = _record(
            request=request,
            attempt=attempt,
            request_id=request_id,
            status=ResizeStatus.SUCCEEDED,
            direction=ResizeDirection.UNCHANGED,
            requested_payload=request.payload_slots,
            requested_guard=request.guard_slots,
            effective_payload=new_payload,
            effective_guard=new_guard,
            old_generation=old_record.generation,
            new_generation=old_record.generation,
            transaction_id=None,
            changes=change_set,
            planned_changes=None,
            error=None,
            reopened=reopened,
            reopens_change_id=reopens_change_id,
            ledger_revision=ledger.revision,
            sequence=ledger.sequence,
        )
        history.add(record)
        return ResizeOutcome(record, ledger._receipt(old_record, replayed=True))

    try:
        planned = adjudicate_preserved_resize(
            ledger,
            old_record,
            request,
            new_payload_slots=new_payload,
            new_guard_slots=new_guard,
            new_generation=new_generation,
        )
    except OpticRangeError as exc:
        record = _record(
            request=request,
            attempt=attempt,
            request_id=request_id,
            status=ResizeStatus.REJECTED,
            direction=_direction_safe(old_demand.payload_slots, new_payload),
            requested_payload=request.payload_slots,
            requested_guard=request.guard_slots,
            effective_payload=new_payload,
            effective_guard=new_guard,
            old_generation=old_record.generation,
            new_generation=new_generation,
            transaction_id=None,
            changes=None,
            planned_changes=None,
            error=exc.as_dict(),
            reopened=reopened,
            reopens_change_id=reopens_change_id,
            ledger_revision=ledger.revision,
            sequence=ledger.sequence,
        )
        history.add(record)
        if strict:
            raise ResizeRejected(str(exc), change_id=record.change_id) from exc
        return ResizeOutcome(record, None)

    change_set = _build_change_set(
        service_id=request.service_id,
        old_generation=old_record.generation,
        new_generation=new_generation,
        direction=planned.direction,
        old_payload=old_demand.payload_slots,
        new_payload=new_payload,
        guard=new_guard,
        role_changes=planned.role_changes(),
    )
    transaction_id = digest(
        {
            "kind": "opticrange-resize-transaction-v1",
            "service_id": request.service_id,
            "request_id": request_id,
            "old_generation": old_record.generation,
            "new_generation": new_generation,
            "payload_slots": new_payload,
            "guard_slots": new_guard,
            "plans": [plan.identity for plan in planned.plans],
        }
    )[:24]
    spectrum_claims, regenerator_claims = ledger._claims(
        planned.plans,
        generation=new_generation,
        transaction_id=transaction_id,
    )
    ledger._event(
        transaction_id,
        "intent",
        kind="resize",
        service_id=request.service_id,
        request_id=request_id,
        attempt=attempt,
        old_generation=old_record.generation,
        generation=new_generation,
        working_plan=next(
            role.new_plan.identity for role in planned.roles if role.new_plan.role == "working"
        ),
        protection_plan=(
            next(
                role.new_plan.identity
                for role in planned.roles
                if role.new_plan.role == "protection"
            )
            if old_record.protection is not None
            else None
        ),
    )

    spectrum_swapped = False
    regenerators_swapped = False
    old_spectrum_claims = ()
    old_regenerator_claims = ()
    try:
        old_spectrum_claims = ledger.spectrum.prepare_generation_swap(
            spectrum_claims,
            owner=request.service_id,
            old_generation=old_record.generation,
            expected_revision=ledger.spectrum.revision,
        )
        spectrum_swapped = True
        ledger._persist()
        ledger._event(
            transaction_id,
            "spectrum_prepared",
            claims=len(spectrum_claims),
            replaced_claims=len(old_spectrum_claims),
        )
        old_regenerator_claims = ledger.regenerators.prepare_generation_swap(
            regenerator_claims,
            owner=request.service_id,
            old_generation=old_record.generation,
            expected_revision=ledger.regenerators.revision,
        )
        regenerators_swapped = True
        ledger._persist()
        ledger._event(
            transaction_id,
            "resources_prepared",
            regenerators=len(regenerator_claims),
            replaced_regenerators=len(old_regenerator_claims),
        )
        ledger.spectrum.commit_transaction(transaction_id)
        ledger.regenerators.commit_transaction(transaction_id)

        ledger.sequence += 1
        working_plan = next(role.new_plan for role in planned.roles if role.new_plan.role == "working")
        protection_plan = next(
            (role.new_plan for role in planned.roles if role.new_plan.role == "protection"),
            None,
        )
        new_record = ReservationRecord(
            request.service_id,
            new_generation,
            working_plan,
            protection_plan,
            transaction_id,
            ReservationStatus.COMMITTED,
            ledger.sequence,
        )
        released_old = old_record.released(ledger.sequence)
        ledger._records[(request.service_id, old_record.generation)] = released_old
        ledger._records[(request.service_id, new_generation)] = new_record
        ledger._active[request.service_id] = new_generation
        ledger.revision += 1
        ledger._event(transaction_id, "committed", ledger_revision=ledger.revision)

        record = _record(
            request=request,
            attempt=attempt,
            request_id=request_id,
            status=ResizeStatus.SUCCEEDED,
            direction=planned.direction,
            requested_payload=request.payload_slots,
            requested_guard=request.guard_slots,
            effective_payload=new_payload,
            effective_guard=new_guard,
            old_generation=old_record.generation,
            new_generation=new_generation,
            transaction_id=transaction_id,
            changes=change_set,
            planned_changes=None,
            error=None,
            reopened=reopened,
            reopens_change_id=reopens_change_id,
            ledger_revision=ledger.revision,
            sequence=ledger.sequence,
        )
        history.add(record)
        ledger._persist()
        return ResizeOutcome(record, ledger._receipt(new_record, replayed=False))
    except BaseException:
        if regenerators_swapped:
            ledger.regenerators.rollback_generation_swap(transaction_id, old_regenerator_claims)
        if spectrum_swapped:
            ledger.spectrum.rollback_generation_swap(transaction_id, old_spectrum_claims)
        ledger.revision += 1
        try:
            ledger._event(transaction_id, "aborted", ledger_revision=ledger.revision)
            ledger._persist()
        except BaseException:
            pass
        raise


def _direction_safe(old_payload: int, new_payload: int) -> ResizeDirection:
    if new_payload > old_payload:
        return ResizeDirection.SCALE_UP
    if new_payload < old_payload:
        return ResizeDirection.SCALE_DOWN
    return ResizeDirection.UNCHANGED


def resize_bandwidth(
    ledger: "ReservationLedger",
    service_id: str,
    payload_slots: int | None = None,
    *,
    guard_slots: int | None = None,
    request_id: str | None = None,
    strategy: str = "preserve_route_center",
    reason: str = "",
    strict: bool = False,
) -> ResizeOutcome:
    """Module-level convenience wrapper around :meth:`ReservationLedger.resize_bandwidth`."""
    return ledger.resize_bandwidth(
        service_id,
        payload_slots,
        guard_slots=guard_slots,
        request_id=request_id,
        strategy=strategy,
        reason=reason,
        strict=strict,
    )
