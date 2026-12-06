"""Mutable owner-aware spectrum state with transactional phases."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import ReservationConflict, SpectrumUnavailable, ValidationError
from ..fiber import FiberSpan, Topology
from .intervals import SlotRange, first_fit, intersect_many, subtract_ranges
from .model import Claim, ClaimPhase, GridSpec, SpectrumSnapshot


@dataclass(frozen=True, slots=True)
class Conflict:
    span_id: str
    requested: SlotRange
    blocking_owner: str
    blocking_generation: int
    blocking_range: SlotRange
    blocking_phase: ClaimPhase

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "requested": self.requested.to_list(),
            "blocking_owner": self.blocking_owner,
            "blocking_generation": self.blocking_generation,
            "blocking_range": self.blocking_range.to_list(),
            "blocking_phase": self.blocking_phase.value,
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
                if left.occupied.overlaps(right.occupied):
                    raise ValidationError(
                        f"overlapping claims on {left.span_id}: {left.owner}/{right.owner}"
                    )
        self._claims = ordered

    def snapshot(self) -> SpectrumSnapshot:
        return SpectrumSnapshot(self.grid, tuple(self._claims), self.revision)

    def claims_for_span(self, span_id: str) -> tuple[Claim, ...]:
        return tuple(item for item in self._claims if item.span_id == span_id)

    def conflicts(self, span_id: str, requested: SlotRange) -> tuple[Conflict, ...]:
        return tuple(
            Conflict(
                span_id,
                requested,
                item.owner,
                item.generation,
                item.occupied,
                item.phase,
            )
            for item in self._claims
            if item.span_id == span_id and item.occupied.overlaps(requested)
        )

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
            conflicts = self.conflicts(claim.span_id, claim.occupied)
            if conflicts:
                blocker = conflicts[0]
                raise SpectrumUnavailable(
                    f"{claim.span_id} {claim.occupied} conflicts with "
                    f"{blocker.blocking_owner}@{blocker.blocking_generation}"
                )
            if any(
                previous.span_id == claim.span_id and previous.occupied.overlaps(claim.occupied)
                for previous in seen
            ):
                raise SpectrumUnavailable("claims in one transaction overlap each other")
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

    def claims_for_owner(self, owner: str, generation: int) -> tuple[Claim, ...]:
        return tuple(
            item
            for item in self._claims
            if item.owner == owner and item.generation == generation
        )

    def prepare_generation_swap(
        self,
        claims: Iterable[Claim],
        *,
        owner: str,
        old_generation: int,
        expected_revision: int,
    ) -> tuple[Claim, ...]:
        """Validate a new generation and atomically replace the owner's old generation.

        Conflict checks ignore the replaced generation itself: the centered resize
        intervals may overlap the old allocation (scale-up contains it, scale-down
        is contained by it). The old claims are returned so the caller can restore
        them if a later resource stage fails.
        """
        batch = tuple(claims)
        if expected_revision != self.revision:
            raise ReservationConflict(
                f"spectrum revision changed: expected {expected_revision}, actual {self.revision}"
            )
        if not batch:
            raise ValidationError("cannot prepare an empty spectrum batch")
        if any(item.phase is not ClaimPhase.PREPARED for item in batch):
            raise ValidationError("new claims must be prepared")
        old_claims = self.claims_for_owner(owner, old_generation)
        old_keys = {(item.span_id, item.occupied) for item in old_claims}
        seen: list[Claim] = []
        for claim in batch:
            if claim.occupied.end > self.grid.slots:
                raise SpectrumUnavailable(f"claim for {claim.span_id} exceeds grid")
            if any(claim.occupied.overlaps(item) for item in self.grid.reserved):
                raise SpectrumUnavailable(f"claim for {claim.span_id} overlaps reserved grid")
            for blocker in self.conflicts(claim.span_id, claim.occupied):
                is_self_generation = (
                    blocker.blocking_owner == owner
                    and blocker.blocking_generation == old_generation
                    and (blocker.span_id, blocker.blocking_range) in old_keys
                )
                if is_self_generation:
                    continue
                raise SpectrumUnavailable(
                    f"{claim.span_id} {claim.occupied} conflicts with "
                    f"{blocker.blocking_owner}@{blocker.blocking_generation}"
                )
            if any(
                previous.span_id == claim.span_id and previous.occupied.overlaps(claim.occupied)
                for previous in seen
            ):
                raise SpectrumUnavailable("claims in one transaction overlap each other")
            seen.append(claim)
        old_identities = {id(item) for item in old_claims}
        remaining = [item for item in self._claims if id(item) not in old_identities]
        remaining.extend(batch)
        self._claims = remaining
        self._claims.sort(key=lambda item: item.key)
        self._validate_all()
        self.revision += 1
        return old_claims

    def rollback_generation_swap(
        self, transaction_id: str, old_claims: Iterable[Claim]
    ) -> int:
        """Remove a swapped-in prepared batch and restore the replaced generation."""
        old = tuple(old_claims)
        self._claims = [
            item
            for item in self._claims
            if not (
                item.transaction_id == transaction_id
                and item.phase is ClaimPhase.PREPARED
            )
        ]
        present = {item.key for item in self._claims}
        for claim in old:
            if claim.key not in present:
                self._claims.append(claim)
        self._claims.sort(key=lambda item: item.key)
        self._validate_all()
        self.revision += 1
        return self.revision

    @classmethod
    def from_snapshot(cls, snapshot: SpectrumSnapshot) -> "SpectrumState":
        return cls(snapshot.grid, snapshot.claims, snapshot.revision)
