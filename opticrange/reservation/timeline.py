"""Time-aware queries: future reservations vs currently active services.

The timeline is a read-only projection of the committed ledger.  Every active
reservation carries an absolute :class:`~opticrange.temporal.TimeWindow` (or
``None`` for a permanent legacy reservation).  At a query clock ``now`` each
entry is classified as ``future``, ``active`` or ``expired``, and the report
collects every resource clash together with the overlapping time segment and
both owners.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable

from ..impairment.inventory import explain_regenerator_conflicts
from ..temporal import (
    TimeConflict,
    TimeStatus,
    TimeWindow,
    peak_concurrent_units,
    resolve_now,
    window_intersection,
    window_overlaps,
)

if TYPE_CHECKING:
    from .ledger import ReservationLedger


@dataclass(frozen=True, slots=True)
class TimelineEntry:
    service_id: str
    generation: int
    time_window: TimeWindow | None
    status: str
    roles: tuple[str, ...]
    transaction_id: str
    record_status: str

    @property
    def window(self) -> TimeWindow | None:
        return self.time_window

    @property
    def is_future(self) -> bool:
        return self.status is TimeStatus.FUTURE.value

    @property
    def is_active(self) -> bool:
        return self.status in {TimeStatus.ACTIVE.value, TimeStatus.PERMANENT.value}

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "time_window": self.time_window.to_dict() if self.time_window is not None else None,
            "window": self.time_window.to_list() if self.time_window is not None else None,
            "status": self.status,
            "roles": list(self.roles),
            "transaction_id": self.transaction_id,
            "record_status": self.record_status,
            "future": self.is_future,
            "active": self.is_active,
        }

    def __getitem__(self, key: str) -> object:
        return self.to_dict()[key]


@dataclass(frozen=True, slots=True)
class TimelineReport:
    now: int
    entries: tuple[TimelineEntry, ...]
    future: tuple[TimelineEntry, ...]
    active: tuple[TimelineEntry, ...]
    expired: tuple[TimelineEntry, ...]
    conflicts: tuple[TimeConflict, ...]

    @property
    def future_reservations(self) -> tuple[TimelineEntry, ...]:
        return self.future

    @property
    def active_reservations(self) -> tuple[TimelineEntry, ...]:
        return self.active

    @property
    def conflict_count(self) -> int:
        return len(self.conflicts)

    def conflicts_for(self, service_id: str) -> tuple[TimeConflict, ...]:
        return tuple(
            conflict
            for conflict in self.conflicts
            if conflict.owner_a == service_id or conflict.owner_b == service_id
        )

    def to_dict(self) -> dict[str, object]:
        future_dicts = [item.to_dict() for item in self.future]
        active_dicts = [item.to_dict() for item in self.active]
        expired_dicts = [item.to_dict() for item in self.expired]
        return {
            "format": "opticrange-timeline-v1",
            "now": self.now,
            "future": future_dicts,
            "active": active_dicts,
            "expired": expired_dicts,
            # Descriptive aliases for callers that name the groups by role.
            "future_reservations": future_dicts,
            "active_reservations": active_dicts,
            "expired_reservations": expired_dicts,
            "entries": [item.to_dict() for item in self.entries],
            "conflicts": [item.to_dict() for item in self.conflicts],
            "future_count": len(self.future),
            "active_count": len(self.active),
            "expired_count": len(self.expired),
            "conflict_count": len(self.conflicts),
        }

    def __getitem__(self, key: str) -> object:
        return self.to_dict()[key]


def _spectrum_conflicts(ledger: "ReservationLedger") -> tuple[TimeConflict, ...]:
    claims = tuple(
        claim
        for claim in ledger.spectrum.snapshot().claims
        if claim.phase.value == "committed"
    )
    conflicts: list[TimeConflict] = []
    for index, left in enumerate(claims):
        for right in claims[index + 1 :]:
            if right.span_id != left.span_id:
                continue
            if not left.occupied.overlaps(right.occupied):
                continue
            if not window_overlaps(left.time_window, right.time_window):
                continue
            slot_overlap = left.occupied.intersection(right.occupied)
            time_overlap = window_intersection(left.time_window, right.time_window)
            if left.time_window is None and right.time_window is None:
                time_overlap = None
            message = (
                f"spectrum {left.span_id} slots {left.occupied} overlap between "
                f"{left.owner}@{left.generation} and {right.owner}@{right.generation}"
            )
            if time_overlap is not None:
                message += f" during {time_overlap}"
            conflicts.append(
                TimeConflict(
                    kind="spectrum",
                    resource=left.span_id,
                    channel=f"slots {left.occupied.start}:{left.occupied.end}",
                    owner_a=left.owner,
                    generation_a=left.generation,
                    role_a=left.role,
                    window_a=left.time_window,
                    owner_b=right.owner,
                    generation_b=right.generation,
                    role_b=right.role,
                    window_b=right.time_window,
                    time_overlap=time_overlap,
                    slot_overlap=slot_overlap,
                    message=message,
                )
            )
    return tuple(conflicts)


def _regenerator_conflicts(ledger: "ReservationLedger") -> tuple[TimeConflict, ...]:
    snapshot = ledger.regenerators.snapshot()
    claims = tuple(claim for claim in snapshot.claims if claim.phase.value == "committed")
    keys = {(claim.node_id, claim.capability) for claim in claims}
    conflicts: list[TimeConflict] = []
    for node_id, capability in sorted(keys):
        channel_claims = [
            claim for claim in claims if claim.node_id == node_id and claim.capability == capability
        ]
        capacity = int(snapshot.capacities.get(node_id, {}).get(capability, 0))
        peak = peak_concurrent_units((claim.time_window, claim.units) for claim in channel_claims)
        if peak <= capacity:
            continue
        conflicts.extend(
            explain_regenerator_conflicts(
                node_id,
                capability,
                channel_claims,
                capacity=capacity,
                concurrent=peak,
            )
        )
    return tuple(conflicts)


def scan_time_conflicts(ledger: "ReservationLedger") -> tuple[TimeConflict, ...]:
    """All temporal resource clashes currently committed in the ledger."""
    conflicts = [*_spectrum_conflicts(ledger), *_regenerator_conflicts(ledger)]
    conflicts.sort(
        key=lambda item: (
            item.kind,
            item.resource,
            item.owner_a,
            item.generation_a,
            item.owner_b,
            item.generation_b,
        )
    )
    return tuple(conflicts)


def build_timeline(ledger: "ReservationLedger", now: object = 0) -> TimelineReport:
    """Classify active reservations at absolute clock tick ``now``."""
    clock = resolve_now(now)
    if clock is None:
        clock = 0
    entries: list[TimelineEntry] = []
    for record in ledger.records:
        if not record.active:
            continue
        status = TimeStatus.classify(record.window, clock)
        entries.append(
            TimelineEntry(
                service_id=record.service_id,
                generation=record.generation,
                time_window=record.window,
                status=status.value,
                roles=tuple(plan.role for plan in record.plans),
                transaction_id=record.transaction_id,
                record_status=record.status.value,
            )
        )
    entries.sort(
        key=lambda item: (
            item.time_window.start if item.time_window is not None else -(10**30),
            item.service_id,
            item.generation,
        )
    )
    future = tuple(item for item in entries if item.status is TimeStatus.FUTURE.value)
    active = tuple(
        item
        for item in entries
        if item.status in {TimeStatus.ACTIVE.value, TimeStatus.PERMANENT.value}
    )
    expired = tuple(item for item in entries if item.status is TimeStatus.EXPIRED.value)
    conflicts = scan_time_conflicts(ledger)
    return TimelineReport(clock, tuple(entries), future, active, expired, conflicts)


def entries_for_service(
    report: TimelineReport, service_id: str
) -> tuple[TimelineEntry, ...]:
    return tuple(item for item in report.entries if item.service_id == service_id)


def format_conflict(conflict: TimeConflict) -> str:
    """Human-readable conflict description including the time segment and owners."""
    text = conflict.message
    if conflict.time_overlap is not None:
        text += f" (overlap {conflict.time_overlap})"
    return text
