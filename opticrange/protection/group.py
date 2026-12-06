"""Atomic selection of actual standby occupiers after a failure."""

from __future__ import annotations

from typing import TYPE_CHECKING, Iterable

from ..codec import digest
from ..errors import ValidationError
from ..spectrum import Claim, SlotRange
from .model import (
    ActivatedStandby,
    ActivationState,
    ProtectionBlock,
    ProtectionActivation,
)

if TYPE_CHECKING:
    from ..reservation import ReservationLedger, ReservationRecord


class ProtectionGroupRegistry:
    """Read committed reservations and answer shared-protection questions."""

    def __init__(self, ledger: ReservationLedger) -> None:
        self.ledger = ledger

    @property
    def topology(self):
        return self.ledger.topology

    def active_protected(self) -> tuple[ReservationRecord, ...]:
        return tuple(
            record
            for record in self.ledger.records
            if record.active and record.protection is not None and record.trigger_risks
        )

    def known_risks(self) -> frozenset[str]:
        return frozenset(
            risk
            for record in self.active_protected()
            for risk in record.trigger_risks
        )

    def triggered(self, failure_risks: frozenset[str]) -> tuple[ReservationRecord, ...]:
        return tuple(
            record
            for record in self.active_protected()
            if record.trigger_risks & failure_risks
        )

    def standby_claims(self, record: ReservationRecord) -> tuple[Claim, ...]:
        assert record.protection is not None
        owner = (record.service_id, record.generation)
        return tuple(
            claim
            for claim in self.ledger.spectrum.snapshot().claims
            if (claim.owner, claim.generation) == owner and claim.role == "protection"
        )

    def validate_failure_risks(self, failure_risks: Iterable[str]) -> frozenset[str]:
        risks = frozenset(str(item) for item in failure_risks)
        if not risks:
            raise ValidationError("a failure activation requires at least one risk")
        if any(not item for item in risks):
            raise ValidationError("failure risk identifiers cannot be empty")
        unknown = sorted(risks - self._all_topology_risks())
        if unknown:
            raise ValidationError(f"unknown failure risks: {', '.join(unknown)}")
        return risks

    def _all_topology_risks(self) -> frozenset[str]:
        values: set[str] = set()
        for span in self.topology.spans.values():
            values.add("span:" + span.id)
            values.add("lineage:" + span.lineage)
            values.update("srlg:" + item for item in span.srlgs)
        return frozenset(values)

    def arbitrate(
        self,
        failure_risks: frozenset[str],
        candidates: tuple[ReservationRecord, ...],
    ) -> tuple[tuple[ActivatedStandby, ...], tuple[ProtectionBlock, ...]]:
        # Gather every contested (span, occupied interval) key among triggered standbys.
        claims_by_service: dict[tuple[str, int], tuple[Claim, ...]] = {}
        contenders: dict[tuple[str, SlotRange], list[tuple[str, int]]] = {}
        for record in candidates:
            owner = (record.service_id, record.generation)
            claims_by_service[owner] = self.standby_claims(record)
            for claim in claims_by_service[owner]:
                contenders.setdefault((claim.span_id, claim.occupied), []).append(owner)

        # Deterministic arbitration: the lexicographically smallest owner wins each key.
        winners: dict[tuple[str, SlotRange], tuple[str, int]] = {
            key: min(owners) for key, owners in contenders.items()
        }

        activated: list[ActivatedStandby] = []
        blocked: list[ProtectionBlock] = []
        for record in sorted(candidates, key=lambda item: (item.service_id, item.generation)):
            owner = (record.service_id, record.generation)
            blocks: list[ProtectionBlock] = []
            won_claims: list[tuple[str, SlotRange]] = []
            for claim in claims_by_service[owner]:
                key = (claim.span_id, claim.occupied)
                winner = winners[key]
                if winner == owner:
                    won_claims.append((claim.span_id, claim.occupied))
                    continue
                blocking_record = self._record_for(winner)
                blocks.append(
                    ProtectionBlock(
                        service_id=record.service_id,
                        generation=record.generation,
                        span_id=claim.span_id,
                        requested=claim.occupied,
                        blocking_service=winner[0],
                        blocking_generation=winner[1],
                        blocking_range=claim.occupied,
                        blocking_risks=blocking_record.trigger_risks,
                        failure_risks=failure_risks,
                        reason=(
                            "simultaneous_trigger_shares_slot: "
                            f"{record.service_id} and {winner[0]} both trigger under "
                            f"{sorted(failure_risks & (record.trigger_risks | blocking_record.trigger_risks))}"
                        ),
                    )
                )
            if blocks:
                blocked.extend(blocks)
            else:
                assert record.protection is not None
                activated.append(
                    ActivatedStandby(
                        record.service_id,
                        record.generation,
                        record.protection.span_ids,
                        tuple(won_claims),
                    )
                )
        return tuple(activated), tuple(blocked)

    def _record_for(self, owner: tuple[str, int]) -> ReservationRecord:
        record = self.ledger._records.get(owner)
        if record is None:  # pragma: no cover - defensive
            raise ValidationError(f"no reservation record for {owner}")
        return record


def activate_failure(
    ledger: ReservationLedger,
    failure_risks: Iterable[str],
) -> ProtectionActivation:
    """Atomically choose the actual occupier of every shared standby interval."""

    registry = ProtectionGroupRegistry(ledger)
    risks = registry.validate_failure_risks(failure_risks)

    existing = ledger.activation
    if existing is not None and existing.failure_risks == risks:
        return ProtectionActivation(
            existing.failure_risks,
            existing.transaction_id,
            existing.activated,
            existing.blocked,
            replayed=True,
        )
    if existing is not None:
        raise ValidationError(
            "a failure activation is already in effect; clear it before activating another"
        )

    candidates = registry.triggered(risks)
    activated, blocked = registry.arbitrate(risks, candidates)
    transaction_id = digest(
        {"protection_activation": sorted(risks), "sequence": ledger.sequence + 1}
    )[:24]
    ledger.sequence += 1
    state = ActivationState(
        failure_risks=risks,
        transaction_id=transaction_id,
        sequence=ledger.sequence,
        activated=activated,
        blocked=blocked,
    )
    ledger.activation = state
    ledger.revision += 1
    ledger._event(
        transaction_id,
        "protection_activated",
        failure_risks=sorted(risks),
        activated=sorted(item.service_id for item in activated),
        blocked=sorted({item.service_id for item in blocked}),
    )
    ledger.save()
    return ProtectionActivation(risks, transaction_id, activated, blocked, replayed=False)


def clear_failure(ledger: ReservationLedger) -> dict[str, object]:
    """Return the network to the standby state; idempotent when nothing is active."""

    existing = ledger.activation
    if existing is None:
        return {
            "cleared": False,
            "replayed": True,
            "failure_risks": [],
            "ledger_revision": ledger.revision,
        }
    ledger.sequence += 1
    ledger.activation = None
    ledger.revision += 1
    ledger._event(
        existing.transaction_id,
        "protection_cleared",
        failure_risks=sorted(existing.failure_risks),
    )
    ledger.save()
    return {
        "cleared": True,
        "replayed": False,
        "failure_risks": sorted(existing.failure_risks),
        "transaction_id": existing.transaction_id,
        "ledger_revision": ledger.revision,
    }
