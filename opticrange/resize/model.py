"""Bandwidth-change (resize) workflow for committed services.

A resize changes only the payload width (and optionally the guard width) of an
existing reservation. The preferred strategy keeps the exact route and the center
of every section's band; scale-up is adjudicated against the widened
payload+guard intervals together with the same-generation regenerator inventory
and both working and protection plans. Every attempt -- success, rejection and
reopen -- is recorded with the old/new generations and the actual slot changes.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError
from ..spectrum import SlotRange


class ResizeDirection(str, Enum):
    SCALE_UP = "scale_up"
    SCALE_DOWN = "scale_down"
    UNCHANGED = "unchanged"


class ResizeStatus(str, Enum):
    SUCCEEDED = "succeeded"
    REJECTED = "rejected"


STRATEGY_PRESERVE_ROUTE_CENTER = "preserve_route_center"


def centered_payload(old_payload: SlotRange, width: int) -> SlotRange:
    """Return the width-``width`` payload with the same deterministic center.

    Slot coordinates are half-open integer boundaries. The new start is the floor
    of the old center minus half the new width, so even-width changes around an
    integer center are exact and odd parity changes move by at most half a slot.
    """
    if width < 1:
        raise ValidationError("payload width must be positive")
    start = (old_payload.start + old_payload.end - width) // 2
    return SlotRange(start, start + width)


def interval_delta(
    *,
    old_occupied: SlotRange,
    new_occupied: SlotRange,
    old_payload: SlotRange,
    new_payload: SlotRange,
    span_id: str,
    role: str,
    section_index: int,
) -> "IntervalChange":
    released = tuple(
        item
        for item in _subtract_one(old_occupied, new_occupied)
        if item.width > 0
    )
    added = tuple(
        item
        for item in _subtract_one(new_occupied, old_occupied)
        if item.width > 0
    )
    left_guard = SlotRange(new_occupied.start, new_payload.start) if new_payload.start > new_occupied.start else None
    right_guard = SlotRange(new_payload.end, new_occupied.end) if new_occupied.end > new_payload.end else None
    retained_guard = tuple(item for item in (left_guard, right_guard) if item is not None)
    return IntervalChange(
        span_id=span_id,
        role=role,
        section_index=section_index,
        old_occupied=old_occupied,
        new_occupied=new_occupied,
        old_payload=old_payload,
        new_payload=new_payload,
        released=released,
        added=added,
        retained_guard=retained_guard,
    )


def _subtract_one(available: SlotRange, blocked: SlotRange) -> tuple[SlotRange, ...]:
    """Subtract one range from another without importing the range algebra cycle."""
    result: list[SlotRange] = []
    if not available.overlaps(blocked):
        return (available,)
    if available.start < blocked.start:
        result.append(SlotRange(available.start, blocked.start))
    if blocked.end < available.end:
        result.append(SlotRange(blocked.end, available.end))
    return tuple(result)


@dataclass(frozen=True, slots=True)
class IntervalChange:
    span_id: str
    role: str
    section_index: int
    old_occupied: SlotRange
    new_occupied: SlotRange
    old_payload: SlotRange
    new_payload: SlotRange
    released: tuple[SlotRange, ...]
    added: tuple[SlotRange, ...]
    retained_guard: tuple[SlotRange, ...]

    @property
    def released_slots(self) -> int:
        return sum(item.width for item in self.released)

    @property
    def added_slots(self) -> int:
        return sum(item.width for item in self.added)

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "role": self.role,
            "section_index": self.section_index,
            "old_occupied": self.old_occupied.to_list(),
            "new_occupied": self.new_occupied.to_list(),
            "old_payload": self.old_payload.to_list(),
            "new_payload": self.new_payload.to_list(),
            "released": [item.to_list() for item in self.released],
            "added": [item.to_list() for item in self.added],
            "retained_guard": [item.to_list() for item in self.retained_guard],
            "released_slots": self.released_slots,
            "added_slots": self.added_slots,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "IntervalChange":
        return cls(
            span_id=str(raw["span_id"]),
            role=str(raw["role"]),
            section_index=int(raw["section_index"]),
            old_occupied=SlotRange.parse(raw["old_occupied"]),
            new_occupied=SlotRange.parse(raw["new_occupied"]),
            old_payload=SlotRange.parse(raw["old_payload"]),
            new_payload=SlotRange.parse(raw["new_payload"]),
            released=tuple(SlotRange.parse(item) for item in raw.get("released", [])),
            added=tuple(SlotRange.parse(item) for item in raw.get("added", [])),
            retained_guard=tuple(SlotRange.parse(item) for item in raw.get("retained_guard", [])),
        )


@dataclass(frozen=True, slots=True)
class RoleResizeChange:
    role: str
    route_preserved: bool
    center_preserved: bool
    old_span_ids: tuple[str, ...]
    new_span_ids: tuple[str, ...]
    old_regeneration_nodes: tuple[str, ...]
    new_regeneration_nodes: tuple[str, ...]
    intervals: tuple[IntervalChange, ...]

    @property
    def released_slots(self) -> int:
        return sum(item.released_slots for item in self.intervals)

    @property
    def added_slots(self) -> int:
        return sum(item.added_slots for item in self.intervals)

    def to_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "route_preserved": self.route_preserved,
            "center_preserved": self.center_preserved,
            "old_span_ids": list(self.old_span_ids),
            "new_span_ids": list(self.new_span_ids),
            "old_regeneration_nodes": list(self.old_regeneration_nodes),
            "new_regeneration_nodes": list(self.new_regeneration_nodes),
            "intervals": [item.to_dict() for item in self.intervals],
            "released_slots": self.released_slots,
            "added_slots": self.added_slots,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RoleResizeChange":
        return cls(
            role=str(raw["role"]),
            route_preserved=bool(raw.get("route_preserved", True)),
            center_preserved=bool(raw.get("center_preserved", True)),
            old_span_ids=tuple(str(item) for item in raw.get("old_span_ids", [])),
            new_span_ids=tuple(str(item) for item in raw.get("new_span_ids", [])),
            old_regeneration_nodes=tuple(str(item) for item in raw.get("old_regeneration_nodes", [])),
            new_regeneration_nodes=tuple(str(item) for item in raw.get("new_regeneration_nodes", [])),
            intervals=tuple(IntervalChange.from_dict(item) for item in raw.get("intervals", [])),
        )


@dataclass(frozen=True, slots=True)
class ResizeChangeSet:
    service_id: str
    old_generation: int
    new_generation: int
    direction: ResizeDirection
    old_payload_slots: int
    new_payload_slots: int
    guard_slots: int
    roles: tuple[RoleResizeChange, ...]

    @property
    def released_slots(self) -> int:
        return sum(role.released_slots for role in self.roles)

    @property
    def added_slots(self) -> int:
        return sum(role.added_slots for role in self.roles)

    @property
    def released_ranges(self) -> tuple[tuple[str, SlotRange], ...]:
        result: list[tuple[str, SlotRange]] = []
        for role in self.roles:
            for change in role.intervals:
                for item in change.released:
                    result.append((change.span_id, item))
        return tuple(result)

    @property
    def retained_guard_ranges(self) -> tuple[tuple[str, SlotRange], ...]:
        result: list[tuple[str, SlotRange]] = []
        for role in self.roles:
            for change in role.intervals:
                for item in change.retained_guard:
                    result.append((change.span_id, item))
        return tuple(result)

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "old_generation": self.old_generation,
            "new_generation": self.new_generation,
            "direction": self.direction.value,
            "old_payload_slots": self.old_payload_slots,
            "new_payload_slots": self.new_payload_slots,
            "guard_slots": self.guard_slots,
            "roles": [item.to_dict() for item in self.roles],
            "released_slots": self.released_slots,
            "added_slots": self.added_slots,
            "released_ranges": [
                {"span_id": span_id, "range": value.to_list()}
                for span_id, value in self.released_ranges
            ],
            "retained_guard_ranges": [
                {"span_id": span_id, "range": value.to_list()}
                for span_id, value in self.retained_guard_ranges
            ],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ResizeChangeSet":
        direction = ResizeDirection(str(raw.get("direction", "unchanged")))
        return cls(
            service_id=str(raw["service_id"]),
            old_generation=int(raw["old_generation"]),
            new_generation=int(raw["new_generation"]),
            direction=direction,
            old_payload_slots=int(raw["old_payload_slots"]),
            new_payload_slots=int(raw["new_payload_slots"]),
            guard_slots=int(raw["guard_slots"]),
            roles=tuple(RoleResizeChange.from_dict(item) for item in raw.get("roles", [])),
        )


@dataclass(frozen=True, slots=True)
class ResizeRequest:
    service_id: str
    payload_slots: int | None = None
    guard_slots: int | None = None
    request_id: str | None = None
    strategy: str = STRATEGY_PRESERVE_ROUTE_CENTER
    reason: str = ""

    def __post_init__(self) -> None:
        if not self.service_id:
            raise ValidationError("resize request requires service_id")
        if self.payload_slots is not None and self.payload_slots < 1:
            raise ValidationError("payload_slots must be positive")
        if self.guard_slots is not None and self.guard_slots < 0:
            raise ValidationError("guard_slots cannot be negative")
        if self.strategy != STRATEGY_PRESERVE_ROUTE_CENTER:
            raise ValidationError(f"unsupported resize strategy {self.strategy!r}")

    @property
    def key(self) -> str:
        return digest(self.to_dict())[:24]

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "payload_slots": self.payload_slots,
            "guard_slots": self.guard_slots,
            "request_id": self.request_id,
            "strategy": self.strategy,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ResizeRequest":
        payload = raw.get(
            "payload_slots",
            raw.get(
                "new_payload_slots",
                raw.get(
                    "payload",
                    raw.get(
                        "bandwidth_slots",
                        raw.get("bandwidth", raw.get("payload_width", raw.get("new_payload"))),
                    ),
                ),
            ),
        )
        guard = raw.get(
            "guard_slots",
            raw.get("new_guard_slots", raw.get("guard", raw.get("guard_width"))),
        )
        request_id = raw.get("request_id", raw.get("change_id", raw.get("id")))
        return cls(
            service_id=str(raw.get("service_id", raw.get("service", ""))),
            payload_slots=int(payload) if payload is not None else None,
            guard_slots=int(guard) if guard is not None else None,
            request_id=str(request_id) if request_id is not None else None,
            strategy=str(raw.get("strategy", STRATEGY_PRESERVE_ROUTE_CENTER)),
            reason=str(raw.get("reason", "")),
        )


@dataclass(frozen=True, slots=True)
class ResizeRecord:
    """One durable attempt at a bandwidth change, including rejections and reopens."""

    change_id: str
    request_id: str
    service_id: str
    attempt: int
    status: ResizeStatus
    direction: ResizeDirection
    strategy: str
    requested_payload_slots: int | None
    requested_guard_slots: int | None
    effective_payload_slots: int
    effective_guard_slots: int
    old_generation: int
    new_generation: int
    transaction_id: str | None
    changes: ResizeChangeSet | None
    planned_changes: ResizeChangeSet | None
    error: dict[str, object] | None
    reopened: bool = False
    reopens_change_id: str | None = None
    ledger_revision: int = 1
    sequence: int = 0

    @property
    def ok(self) -> bool:
        return self.status is ResizeStatus.SUCCEEDED

    @property
    def applied(self) -> bool:
        return self.ok and self.changes is not None

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-resize-record-v1",
            "change_id": self.change_id,
            "request_id": self.request_id,
            "service_id": self.service_id,
            "attempt": self.attempt,
            "status": self.status.value,
            "direction": self.direction.value,
            "strategy": self.strategy,
            "requested_payload_slots": self.requested_payload_slots,
            "requested_guard_slots": self.requested_guard_slots,
            "effective_payload_slots": self.effective_payload_slots,
            "effective_guard_slots": self.effective_guard_slots,
            "old_generation": self.old_generation,
            "new_generation": self.new_generation,
            "transaction_id": self.transaction_id,
            "applied": self.applied,
            "reopened": self.reopened,
            "reopens_change_id": self.reopens_change_id,
            "changes": self.changes.to_dict() if self.changes is not None else None,
            "planned_changes": self.planned_changes.to_dict() if self.planned_changes is not None else None,
            "error": self.error,
            "ledger_revision": self.ledger_revision,
            "sequence": self.sequence,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ResizeRecord":
        changes = raw.get("changes")
        planned = raw.get("planned_changes")
        error = raw.get("error")
        return cls(
            change_id=str(raw["change_id"]),
            request_id=str(raw.get("request_id", "")),
            service_id=str(raw["service_id"]),
            attempt=int(raw.get("attempt", 1)),
            status=ResizeStatus(str(raw["status"])),
            direction=ResizeDirection(str(raw.get("direction", "unchanged"))),
            strategy=str(raw.get("strategy", STRATEGY_PRESERVE_ROUTE_CENTER)),
            requested_payload_slots=(
                int(raw["requested_payload_slots"])
                if raw.get("requested_payload_slots") is not None else None
            ),
            requested_guard_slots=(
                int(raw["requested_guard_slots"])
                if raw.get("requested_guard_slots") is not None else None
            ),
            effective_payload_slots=int(raw.get("effective_payload_slots", 0)),
            effective_guard_slots=int(raw.get("effective_guard_slots", 0)),
            old_generation=int(raw["old_generation"]),
            new_generation=int(raw["new_generation"]),
            transaction_id=(str(raw["transaction_id"]) if raw.get("transaction_id") is not None else None),
            changes=ResizeChangeSet.from_dict(changes) if isinstance(changes, Mapping) else None,
            planned_changes=ResizeChangeSet.from_dict(planned) if isinstance(planned, Mapping) else None,
            error=dict(error) if isinstance(error, Mapping) else None,
            reopened=bool(raw.get("reopened", False)),
            reopens_change_id=(
                str(raw["reopens_change_id"]) if raw.get("reopens_change_id") is not None else None
            ),
            ledger_revision=int(raw.get("ledger_revision", 1)),
            sequence=int(raw.get("sequence", 0)),
        )


@dataclass(frozen=True, slots=True)
class ResizeOutcome:
    record: ResizeRecord
    receipt: object | None = None

    @property
    def ok(self) -> bool:
        return self.record.ok

    @property
    def status(self) -> str:
        return self.record.status.value

    @property
    def service_id(self) -> str:
        return self.record.service_id

    @property
    def generation(self) -> int:
        """The generation now active after a successful resize (the new gen)."""
        return self.record.new_generation

    @property
    def old_generation(self) -> int:
        return self.record.old_generation

    @property
    def new_generation(self) -> int:
        return self.record.new_generation

    @property
    def changes(self) -> ResizeChangeSet | None:
        return self.record.changes

    def to_dict(self) -> dict[str, object]:
        record_dict = self.record.to_dict()
        value: dict[str, object] = {
            "format": "opticrange-resize-result-v1",
            "ok": self.ok,
            "status": self.status,
            "service_id": self.service_id,
            "generation": self.generation,
            "receipt": self.receipt.to_dict() if hasattr(self.receipt, "to_dict") else self.receipt,
            # Convenience aliases for callers using short generation vocabulary.
            "old_gen": self.old_generation,
            "new_gen": self.new_generation,
            "old_generation_id": self.old_generation,
            "new_generation_id": self.new_generation,
            "actual_changes": record_dict.get("changes"),
            "change": record_dict.get("changes"),
        }
        value.update(record_dict)
        # Re-assert aliases after flattening (record dict uses the long names).
        value["service_id"] = self.service_id
        value["generation"] = self.generation
        value["old_gen"] = self.old_generation
        value["new_gen"] = self.new_generation
        return value
