"""Mutable owner-aware spectrum state with transactional phases."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import ReservationConflict, SpectrumUnavailable, TemporalConflict, ValidationError
from ..fiber import FiberSpan, Topology
from ..temporal import TimeConflict, TimeWindow, window_intersection, window_overlaps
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
    requested_window: TimeWindow | None = None
    blocking_window: TimeWindow | None = None
    time_overlap: TimeWindow | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "requested": self.requested.to_list(),
            "blocking_owner": self.blocking_owner,
            "blocking_generation": self.blocking_generation,
            "blocking_range": self.blocking_range.to_list(),
            "blocking_phase": self.blocking_phase.value,
            "requested_window": self.requested_window.to_dict() if self.requested_window else None,
            "blocking_window": self.blocking_window.to_dict() if self.blocking_window else None,
            "time_overlap": self.time_overlap.to_dict() if self.time_overlap else None,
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
                if left.occupied.overlaps(right.occupied) and window_overlaps(
                    left.time_window, right.time_window
                ):
                    raise ValidationError(
                        f"overlapping claims on {left.span_id}: {left.owner}/{right.owner}"
                    )
        self._claims = ordered

    def snapshot(self) -> SpectrumSnapshot:
        return SpectrumSnapshot(self.grid, tuple(self._claims), self.revision)

    def claims_for_span(self, span_id: str) -> tuple[Claim, ...]:
        return tuple(item for item in self._claims if item.span_id == span_id)

    def conflicts(
        self,
        span_id: str,
        requested: SlotRange,
        *,
        window: TimeWindow | None = None,
    ) -> tuple[Conflict, ...]:
        result: list[Conflict] = []
        for item in self._claims:
            if item.span_id != span_id or not item.occupied.overlaps(requested):
                continue
            if not window_overlaps(item.time_window, window):
                continue
            overlap = window_intersection(item.time_window, window)
            if item.time_window is None and window is None:
                overlap = None
            result.append(
                Conflict(
                    span_id,
                    requested,
                    item.owner,
                    item.generation,
                    item.occupied,
                    item.phase,
                    requested_window=window,
                    blocking_window=item.time_window,
                    time_overlap=overlap,
                )
            )
        return tuple(result)

    def temporal_conflicts(
        self,
        span_id: str,
        requested: SlotRange,
        window: TimeWindow | None,
        *,
        owner: str = "",
        generation: int = 0,
        role: str = "working",
    ) -> tuple[TimeConflict, ...]:
        """Rich pairwise clash explanations for a prospective claim."""
        explanations: list[TimeConflict] = []
        for conflict in self.conflicts(span_id, requested, window=window):
            blocker = next(
                (
                    item
                    for item in self._claims
                    if item.span_id == span_id
                    and item.owner == conflict.blocking_owner
                    and item.generation == conflict.blocking_generation
                    and item.occupied == conflict.blocking_range
                ),
                None,
            )
            blocker_role = blocker.role if blocker is not None else "working"
            slot_overlap = requested.intersection(conflict.blocking_range)
            message = (
                f"spectrum {span_id} slot {requested} conflicts with "
                f"{conflict.blocking_owner}@{conflict.blocking_generation} "
                f"slot {conflict.blocking_range}"
            )
            if conflict.time_overlap is not None:
                message += f" during {conflict.time_overlap}"
            elif window is None and conflict.blocking_window is None:
                message += " (all time)"
            explanations.append(
                TimeConflict(
                    kind="spectrum",
                    resource=span_id,
                    channel=f"slots {requested.start}:{requested.end}",
                    owner_a=owner or conflict.blocking_owner,
                    generation_a=generation or conflict.blocking_generation,
                    role_a=role,
                    window_a=window,
                    owner_b=conflict.blocking_owner,
                    generation_b=conflict.blocking_generation,
                    role_b=blocker_role,
                    window_b=conflict.blocking_window,
                    time_overlap=conflict.time_overlap,
                    slot_overlap=slot_overlap,
                    message=message,
                )
            )
        return tuple(explanations)

    def free_ranges(self, span: FiberSpan, window: TimeWindow | None = None) -> tuple[SlotRange, ...]:
        supported = tuple(SlotRange(start, end) for start, end in span.slot_bands)
        blocked = [*self.grid.reserved]
        blocked.extend(
            item.occupied
            for item in self.claims_for_span(span.id)
            if window_overlaps(item.time_window, window)
        )
        return subtract_ranges(supported, blocked)

    def common_free_ranges(
        self,
        topology: Topology,
        span_ids: Iterable[str],
        *,
        window: TimeWindow | None = None,
    ) -> tuple[SlotRange, ...]:
        identifiers = tuple(span_ids)
        if not identifiers:
            return (self.grid.full_range,)
        groups = []
        for identifier in identifiers:
            try:
                span = topology.spans[identifier]
            except KeyError as exc:
                raise ValidationError(f"unknown span {identifier}") from exc
            groups.append(self.free_ranges(span, window))
        return intersect_many(groups)

    def first_common_fit(
        self,
        topology: Topology,
        span_ids: Iterable[str],
        *,
        payload_width: int,
        guard: int,
        alignment: int = 1,
        window: TimeWindow | None = None,
    ) -> tuple[SlotRange, SlotRange] | None:
        if payload_width < 1 or guard < 0:
            raise ValidationError("payload width must be positive and guard cannot be negative")
        occupied = first_fit(
            self.common_free_ranges(topology, span_ids, window=window),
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
            conflicts = self.conflicts(claim.span_id, claim.occupied, window=claim.time_window)
            if conflicts:
                timed = any(
                    conflict.requested_window is not None
                    or conflict.blocking_window is not None
                    for conflict in conflicts
                )
                explanations = self.temporal_conflicts(
                    claim.span_id,
                    claim.occupied,
                    claim.time_window,
                    owner=claim.owner,
                    generation=claim.generation,
                    role=claim.role,
                )
                blocker = conflicts[0]
                if timed:
                    overlap_text = ""
                    if blocker.time_overlap is not None:
                        overlap_text = f" during {blocker.time_overlap}"
                    raise TemporalConflict(
                        f"{claim.span_id} {claim.occupied} for {claim.owner}@{claim.generation} "
                        f"window {claim.time_window} conflicts{overlap_text} with "
                        f"{blocker.blocking_owner}@{blocker.blocking_generation} "
                        f"{blocker.blocking_range}",
                        tuple(explanations),
                    )
                raise SpectrumUnavailable(
                    f"{claim.span_id} {claim.occupied} conflicts with "
                    f"{blocker.blocking_owner}@{blocker.blocking_generation}"
                )
            batch_clash = [
                previous
                for previous in seen
                if previous.span_id == claim.span_id
                and previous.occupied.overlaps(claim.occupied)
                and window_overlaps(previous.time_window, claim.time_window)
            ]
            if batch_clash:
                previous = batch_clash[0]
                if claim.time_window is not None or previous.time_window is not None:
                    raise TemporalConflict(
                        "claims in one transaction overlap each other in both spectrum and time",
                        (),
                    )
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

    @classmethod
    def from_snapshot(cls, snapshot: SpectrumSnapshot) -> "SpectrumState":
        return cls(snapshot.grid, snapshot.claims, snapshot.revision)
