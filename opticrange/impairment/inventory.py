"""Finite regenerator inventory with transaction-aware ownership."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping

from ..codec import digest
from ..errors import RegeneratorUnavailable, ReservationConflict, TemporalConflict, ValidationError
from ..temporal import (
    TimeConflict,
    TimeWindow,
    peak_concurrent_units,
    window_intersection,
    window_overlaps,
)


class RegeneratorPhase(str, Enum):
    PREPARED = "prepared"
    COMMITTED = "committed"


@dataclass(frozen=True, slots=True)
class RegeneratorClaim:
    node_id: str
    owner: str
    generation: int
    transaction_id: str
    capability: str = "default"
    units: int = 1
    phase: RegeneratorPhase = RegeneratorPhase.PREPARED
    time_window: TimeWindow | None = None
    role: str = "working"

    def __post_init__(self) -> None:
        if not self.node_id or not self.owner or not self.transaction_id or not self.capability:
            raise ValidationError("regenerator claim identifiers cannot be empty")
        if self.generation < 1 or self.units < 1:
            raise ValidationError("regenerator generation and units must be positive")
        if self.role not in {"working", "protection", "regenerator"}:
            raise ValidationError("regenerator claim role is invalid")

    @property
    def window(self) -> TimeWindow | None:
        """Alias for :attr:`time_window`."""
        return self.time_window

    def committed(self) -> "RegeneratorClaim":
        return RegeneratorClaim(
            self.node_id,
            self.owner,
            self.generation,
            self.transaction_id,
            self.capability,
            self.units,
            RegeneratorPhase.COMMITTED,
            self.time_window,
            self.role,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "owner": self.owner,
            "generation": self.generation,
            "transaction_id": self.transaction_id,
            "capability": self.capability,
            "units": self.units,
            "phase": self.phase.value,
            "role": self.role,
            "time_window": self.time_window.to_dict() if self.time_window is not None else None,
            "window": self.time_window.to_list() if self.time_window is not None else None,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RegeneratorClaim":
        window_raw = raw.get("time_window", raw.get("window"))
        return cls(
            str(raw["node_id"]),
            str(raw["owner"]),
            int(raw["generation"]),
            str(raw["transaction_id"]),
            str(raw.get("capability", "default")),
            int(raw.get("units", 1)),
            RegeneratorPhase(str(raw.get("phase", "prepared"))),
            TimeWindow.coerce(window_raw),
            str(raw.get("role", "working")),
        )


@dataclass(frozen=True)
class RegeneratorSnapshot:
    capacities: Mapping[str, Mapping[str, int]]
    claims: tuple[RegeneratorClaim, ...]
    revision: int

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def used(self, node_id: str, capability: str = "default", window: TimeWindow | None = None) -> int:
        return sum(
            item.units
            for item in self.claims
            if item.node_id == node_id
            and item.capability == capability
            and window_overlaps(item.time_window, window)
        )

    def available(self, node_id: str, capability: str = "default", window: TimeWindow | None = None) -> int:
        capacity = int(self.capacities.get(node_id, {}).get(capability, 0))
        return capacity - self.used(node_id, capability, window)

    def capable_nodes(self, capability: str = "default", window: TimeWindow | None = None) -> frozenset[str]:
        return frozenset(
            node for node in self.capacities if self.available(node, capability, window) > 0
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-regenerators-v1",
            "capacities": {
                node: {capability: int(value) for capability, value in sorted(items.items())}
                for node, items in sorted(self.capacities.items())
            },
            "claims": [item.to_dict() for item in self.claims],
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RegeneratorSnapshot":
        capacities = raw.get("capacities", {})
        if not isinstance(capacities, Mapping):
            raise ValidationError("regenerator capacities must be an object")
        normalized = {
            str(node): {str(cap): int(value) for cap, value in items.items()}
            for node, items in capacities.items()
        }
        return cls(
            normalized,
            tuple(RegeneratorClaim.from_dict(item) for item in raw.get("claims", [])),
            int(raw.get("revision", 1)),
        )


class RegeneratorPool:
    def __init__(
        self,
        capacities: Mapping[str, Mapping[str, int]],
        claims: Iterable[RegeneratorClaim] = (),
        revision: int = 1,
    ) -> None:
        self.capacities = {
            str(node): {str(capability): int(value) for capability, value in values.items()}
            for node, values in capacities.items()
        }
        self._claims = list(claims)
        self.revision = revision
        if revision < 1:
            raise ValidationError("regenerator revision must be positive")
        for node, values in self.capacities.items():
            if not node or any(value < 0 for value in values.values()):
                raise ValidationError("regenerator capacities cannot be negative")
        self._validate_capacity()

    def snapshot(self) -> RegeneratorSnapshot:
        return RegeneratorSnapshot(self.capacities, tuple(self._claims), self.revision)

    def _used(self, node_id: str, capability: str, window: TimeWindow | None = None) -> int:
        return sum(
            item.units
            for item in self._claims
            if item.node_id == node_id
            and item.capability == capability
            and window_overlaps(item.time_window, window)
        )

    def available(self, node_id: str, capability: str = "default", window: TimeWindow | None = None) -> int:
        return self.capacities.get(node_id, {}).get(capability, 0) - self._used(
            node_id, capability, window
        )

    def capable_nodes(self, capability: str = "default", window: TimeWindow | None = None) -> frozenset[str]:
        return frozenset(
            node
            for node in self.capacities
            if self.available(node, capability, window) > 0
        )

    def _validate_capacity(self) -> None:
        keys = {(claim.node_id, claim.capability) for claim in self._claims}
        for node_id, capability in sorted(keys):
            capacity = self.capacities.get(node_id, {}).get(capability, 0)
            claims = [
                item
                for item in self._claims
                if item.node_id == node_id and item.capability == capability
            ]
            peak = peak_concurrent_units(
                (item.time_window, item.units) for item in claims
            )
            if peak > capacity:
                raise ValidationError(
                    f"regenerator claims exceed capacity at {node_id}/{capability}: "
                    f"peak {peak} > capacity {capacity}"
                )

    def prepare(self, claims: Iterable[RegeneratorClaim], *, expected_revision: int) -> int:
        batch = tuple(claims)
        if expected_revision != self.revision:
            raise ReservationConflict(
                f"regenerator revision changed: expected {expected_revision}, actual {self.revision}"
            )
        for claim in batch:
            if claim.phase is not RegeneratorPhase.PREPARED:
                raise ValidationError("new regenerator claims must be prepared")
        touched = {(claim.node_id, claim.capability) for claim in batch}
        for node_id, capability in sorted(touched):
            capacity = self.capacities.get(node_id, {}).get(capability, 0)
            combined = [
                item
                for item in (*self._claims, *batch)
                if item.node_id == node_id and item.capability == capability
            ]
            peak = peak_concurrent_units(
                (item.time_window, item.units) for item in combined
            )
            if peak <= capacity:
                continue
            conflicts = explain_regenerator_conflicts(
                node_id, capability, combined, capacity=capacity, concurrent=peak
            )
            timed = [
                conflict
                for conflict in conflicts
                if conflict.time_overlap is not None
                or conflict.window_a is not None
                or conflict.window_b is not None
            ]
            if capacity <= 0 or not timed:
                raise RegeneratorUnavailable(
                    f"{node_id}/{capability}: needs capacity at "
                    f"peak {peak}, available {capacity}"
                )
            first = conflicts[0] if conflicts else None
            detail = ""
            if first is not None and first.time_overlap is not None:
                detail = (
                    f" during {first.time_overlap} with "
                    f"{first.owner_b}@{first.generation_b}"
                )
            raise TemporalConflict(
                f"regenerator channel {node_id}/{capability} is over capacity "
                f"at overlapping time{detail} (peak {peak} > capacity {capacity})",
                tuple(conflicts),
            )
        if batch:
            self._claims.extend(batch)
            self.revision += 1
        return self.revision

    def commit_transaction(self, transaction_id: str) -> int:
        changed = False
        next_claims: list[RegeneratorClaim] = []
        for claim in self._claims:
            if claim.transaction_id == transaction_id and claim.phase is RegeneratorPhase.PREPARED:
                next_claims.append(claim.committed())
                changed = True
            else:
                next_claims.append(claim)
        if changed:
            self._claims = next_claims
            self.revision += 1
            return self.revision
        existing = [item for item in self._claims if item.transaction_id == transaction_id]
        if existing and all(item.phase is RegeneratorPhase.COMMITTED for item in existing):
            return self.revision
        if existing:
            raise ReservationConflict(f"regenerator transaction {transaction_id} has no prepared claims")
        return self.revision

    def abort_transaction(self, transaction_id: str) -> int:
        before = len(self._claims)
        self._claims = [
            item
            for item in self._claims
            if not (item.transaction_id == transaction_id and item.phase is RegeneratorPhase.PREPARED)
        ]
        if len(self._claims) != before:
            self.revision += 1
        return self.revision

    def release(self, owner: str, generation: int) -> tuple[int, int]:
        before = len(self._claims)
        self._claims = [
            item for item in self._claims if not (item.owner == owner and item.generation == generation)
        ]
        removed = before - len(self._claims)
        if removed:
            self.revision += 1
        return removed, self.revision

    @classmethod
    def from_snapshot(cls, snapshot: RegeneratorSnapshot) -> "RegeneratorPool":
        return cls(snapshot.capacities, snapshot.claims, snapshot.revision)


def explain_regenerator_conflicts(
    node_id: str,
    capability: str,
    claims: Iterable[RegeneratorClaim],
    *,
    capacity: int | None = None,
    concurrent: int | None = None,
) -> tuple[TimeConflict, ...]:
    """Pairwise time-overlap explanations for one regenerator channel."""
    items = tuple(
        claim
        for claim in claims
        if claim.node_id == node_id and claim.capability == capability
    )
    result: list[TimeConflict] = []
    for index, left in enumerate(items):
        for right in items[index + 1 :]:
            if not window_overlaps(left.time_window, right.time_window):
                continue
            overlap = window_intersection(left.time_window, right.time_window)
            if left.time_window is None and right.time_window is None:
                overlap = None
            message = (
                f"regenerator {node_id}/{capability} claimed by "
                f"{left.owner}@{left.generation} ({left.role}) and "
                f"{right.owner}@{right.generation} ({right.role})"
            )
            if overlap is not None:
                message += f" during {overlap}"
            result.append(
                TimeConflict(
                    kind="regenerator",
                    resource=node_id,
                    channel=capability,
                    owner_a=left.owner,
                    generation_a=left.generation,
                    role_a=left.role,
                    window_a=left.time_window,
                    owner_b=right.owner,
                    generation_b=right.generation,
                    role_b=right.role,
                    window_b=right.time_window,
                    time_overlap=overlap,
                    capacity=capacity,
                    concurrent=concurrent,
                    message=message,
                )
            )
    return tuple(result)
