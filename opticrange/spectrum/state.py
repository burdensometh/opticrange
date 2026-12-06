"""Mutable owner-aware spectrum state with transactional phases."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import ReservationConflict, SharedProtectionConflict, SpectrumUnavailable, ValidationError
from ..fiber import FiberSpan, Topology
from .intervals import SlotRange, first_fit, intersect_many, subtract_ranges
from .model import Claim, ClaimPhase, GridSpec, SpectrumSnapshot


def can_share(left: Claim, right: Claim) -> bool:
    """Two overlapping claims coexist only on mutually exclusive backup triggers.

    Working paths, and any protection path that could activate simultaneously,
    must keep an exclusive interval. Sharing further requires identical occupied
    intervals and identical payload widths (path-budget compatibility).
    """

    if not (left.shareable and right.shareable):
        return False
    if left.occupied != right.occupied:
        return False
    if left.payload.width != right.payload.width:
        return False
    return not (left.trigger_risks & right.trigger_risks)


@dataclass(frozen=True, slots=True)
class Conflict:
    span_id: str
    requested: SlotRange
    blocking_owner: str
    blocking_generation: int
    blocking_range: SlotRange
    blocking_phase: ClaimPhase
    blocking_role: str = "working"
    blocking_risks: frozenset[str] = frozenset()
    reason: str = "exclusive_claim"

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "requested": self.requested.to_list(),
            "blocking_owner": self.blocking_owner,
            "blocking_generation": self.blocking_generation,
            "blocking_range": self.blocking_range.to_list(),
            "blocking_phase": self.blocking_phase.value,
            "blocking_role": self.blocking_role,
            "blocking_risks": sorted(self.blocking_risks),
            "reason": self.reason,
        }


class SpectrumState:
    def __init__(self, grid: GridSpec, claims: Iterable[Claim] = (), revision: int = 1) -> None:
        self.grid = grid
        self._claims: list[Claim] = list(claims)
        self.revision = revision
        self._validate_all()

    def _validate_all(self) -> None:
        if self.revision < 1:
            raise ValidationError("spectrum revision must be positive")
        for claim in self._claims:
            if claim.occupied.end > self.grid.slots:
                raise ValidationError(f"claim for {claim.span_id} exceeds grid")
            if any(claim.occupied.overlaps(item) for item in self.grid.reserved):
                raise ValidationError(f"claim for {claim.span_id} overlaps a reserved band")
        ordered = sorted(self._claims, key=lambda item: item.key)
        for index, left in enumerate(ordered):
            for right in ordered[index + 1:]:
                if right.span_id != left.span_id:
                    continue
                if left.occupied.overlaps(right.occupied) and not can_share(left, right):
                    raise ValidationError(
                        f"overlapping claims on {left.span_id}: {left.owner}/{right.owner}"
                    )
        self._claims = ordered

    def snapshot(self) -> SpectrumSnapshot:
        return SpectrumSnapshot(self.grid, tuple(self._claims), self.revision)

    def claims_for_span(self, span_id: str) -> tuple[Claim, ...]:
        return tuple(item for item in self._claims if item.span_id == span_id)

    def conflicts(self, span_id: str, requested: SlotRange, candidate: Claim | None = None) -> tuple[Conflict, ...]:
        result: list[Conflict] = []
        for item in self._claims:
            if item.span_id != span_id or not item.occupied.overlaps(requested):
                continue
            if candidate is not None and can_share(candidate, item):
                continue
            reason = self._conflict_reason(candidate, item) if candidate is not None else "exclusive_claim"
            result.append(
                Conflict(
                    span_id,
                    requested,
                    item.owner,
                    item.generation,
                    item.occupied,
                    item.phase,
                    item.role,
                    item.trigger_risks,
                    reason,
                )
            )
        return tuple(result)

    @staticmethod
    def _conflict_reason(candidate: Claim, blocker: Claim) -> str:
        if candidate.role != "protection" or not candidate.trigger_risks:
            return "working_or_unprotected_claim_requires_exclusive_capacity"
        if blocker.role != "protection" or not blocker.trigger_risks:
            return "overlap_with_working_claim"
        if candidate.trigger_risks & blocker.trigger_risks:
            return "trigger_risks_intersect"
        if candidate.occupied != blocker.occupied:
            return "occupied_intervals_differ"
        if candidate.payload.width != blocker.payload.width:
            return "payload_widths_differ"
        return "exclusive_claim"

    def free_ranges(self, span: FiberSpan) -> tuple[SlotRange, ...]:
        supported = tuple(SlotRange(start, end) for start, end in span.slot_bands)
        blocked = [*self.grid.reserved, *(item.occupied for item in self.claims_for_span(span.id))]
        return subtract_ranges(supported, blocked)

    def common_free_ranges(self, topology: Topology, span_ids: Iterable[str]) -> tuple[SlotRange, ...]:
        identifiers = tuple(span_ids)
        if not identifiers:
            return (self.grid.full_range,)
        groups = []
        for identifier in identifiers:
            try:
                span = topology.spans[identifier]
            except KeyError as exc:
                raise ValidationError(f"unknown span {identifier}") from exc
            groups.append(self.free_ranges(span))
        return intersect_many(groups)

    def reusable_protection_ranges(
        self,
        topology: Topology,
        span_ids: Iterable[str],
        *,
        trigger_risks: frozenset[str],
        occupied_width: int,
    ) -> tuple[SlotRange, ...]:
        """Intervals already reserved by backups whose triggers cannot coincide with ours.

        Every span of the candidate path must carry a committed protection claim on
        the exact same occupied interval, with a mutually exclusive trigger set and
        matching occupied width (path-budget compatibility).
        """

        if not trigger_risks or occupied_width < 1:
            return ()
        identifiers = tuple(span_ids)
        if not identifiers:
            return ()
        shared: set[SlotRange] | None = None
        for identifier in identifiers:
            try:
                topology.spans[identifier]
            except KeyError as exc:
                raise ValidationError(f"unknown span {identifier}") from exc
            reusable = {
                item.occupied
                for item in self.claims_for_span(identifier)
                if item.phase is ClaimPhase.COMMITTED
                and item.role == "protection"
                and item.occupied.width == occupied_width
                and not (item.trigger_risks & trigger_risks)
            }
            shared = reusable if shared is None else (shared & reusable)
            if not shared:
                return ()
        return tuple(sorted(shared or ()))

    def sharing_aware_ranges(
        self,
        topology: Topology,
        span_ids: Iterable[str],
        *,
        trigger_risks: frozenset[str],
        occupied_width: int,
    ) -> tuple[SlotRange, ...]:
        """Free ranges plus exact reusable standby intervals for a new backup."""

        exclusive = self.common_free_ranges(topology, span_ids)
        reusable = self.reusable_protection_ranges(
            topology,
            span_ids,
            trigger_risks=trigger_risks,
            occupied_width=occupied_width,
        )
        return tuple(sorted(set(exclusive) | set(reusable)))

    def first_common_fit(
        self,
        topology: Topology,
        span_ids: Iterable[str],
        *,
        payload_width: int,
        guard: int,
        alignment: int = 1,
    ) -> tuple[SlotRange, SlotRange] | None:
        if payload_width < 1 or guard < 0:
            raise ValidationError("payload width must be positive and guard cannot be negative")
        occupied = first_fit(
            self.common_free_ranges(topology, span_ids),
            payload_width + 2 * guard,
            alignment=alignment,
        )
        if occupied is None:
            return None
        return occupied, SlotRange(occupied.start + guard, occupied.end - guard)

    def prepare(self, claims: Iterable[Claim], *, expected_revision: int) -> int:
        batch = tuple(claims)
        if expected_revision != self.revision:
            raise ReservationConflict(
                f"spectrum revision changed: expected {expected_revision}, actual {self.revision}"
            )
        if not batch:
            raise ValidationError("cannot prepare an empty spectrum batch")
        if any(item.phase is not ClaimPhase.PREPARED for item in batch):
            raise ValidationError("new claims must be prepared")
        seen: list[Claim] = []
        for claim in batch:
            if claim.occupied.end > self.grid.slots:
                raise SpectrumUnavailable(f"claim for {claim.span_id} exceeds grid")
            if any(claim.occupied.overlaps(item) for item in self.grid.reserved):
                raise SpectrumUnavailable(f"claim for {claim.span_id} overlaps reserved grid")
            conflicts = self.conflicts(claim.span_id, claim.occupied, claim)
            if conflicts:
                blocker = conflicts[0]
                raise SharedProtectionConflict(
                    f"{claim.span_id} {claim.occupied} cannot be shared with "
                    f"{blocker.blocking_owner}@{blocker.blocking_generation}: {blocker.reason}",
                    evidence={
                        "rejected_owner": claim.owner,
                        "rejected_generation": claim.generation,
                        "rejected_role": claim.role,
                        "rejected_trigger_risks": sorted(claim.trigger_risks),
                        "conflict": blocker.to_dict(),
                    },
                )
            overlapper = next(
                (
                    previous
                    for previous in seen
                    if previous.span_id == claim.span_id
                    and previous.occupied.overlaps(claim.occupied)
                    and not can_share(previous, claim)
                ),
                None,
            )
            if overlapper is not None:
                raise SharedProtectionConflict(
                    "claims in one transaction overlap without mutually exclusive trigger risks",
                    evidence={
                        "rejected_owner": claim.owner,
                        "rejected_generation": claim.generation,
                        "blocking_owner": overlapper.owner,
                        "blocking_generation": overlapper.generation,
                        "span_id": claim.span_id,
                        "reason": self._conflict_reason(claim, overlapper),
                    },
                )
            seen.append(claim)
        self._claims.extend(batch)
        self._claims.sort(key=lambda item: item.key)
        self.revision += 1
        return self.revision

    def commit_transaction(self, transaction_id: str) -> int:
        changed = False
        next_claims: list[Claim] = []
        for claim in self._claims:
            if claim.transaction_id == transaction_id and claim.phase is ClaimPhase.PREPARED:
                next_claims.append(claim.committed())
                changed = True
            else:
                next_claims.append(claim)
        if not changed:
            existing = [item for item in self._claims if item.transaction_id == transaction_id]
            if existing and all(item.phase is ClaimPhase.COMMITTED for item in existing):
                return self.revision
            raise ReservationConflict(f"transaction {transaction_id} has no prepared spectrum claims")
        self._claims = next_claims
        self.revision += 1
        return self.revision

    def abort_transaction(self, transaction_id: str) -> int:
        prepared = [
            item
            for item in self._claims
            if item.transaction_id == transaction_id and item.phase is ClaimPhase.PREPARED
        ]
        if not prepared:
            return self.revision
        self._claims = [
            item
            for item in self._claims
            if not (item.transaction_id == transaction_id and item.phase is ClaimPhase.PREPARED)
        ]
        self.revision += 1
        return self.revision

    def release(self, owner: str, generation: int) -> tuple[int, int]:
        before = len(self._claims)
        self._claims = [
            item
            for item in self._claims
            if not (item.owner == owner and item.generation == generation)
        ]
        removed = before - len(self._claims)
        if removed:
            self.revision += 1
        return removed, self.revision

    @classmethod
    def from_snapshot(cls, snapshot: SpectrumSnapshot) -> "SpectrumState":
        return cls(snapshot.grid, snapshot.claims, snapshot.revision)
