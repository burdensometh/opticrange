"""Finite regenerator inventory with transaction-aware ownership."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping

from ..codec import digest
from ..errors import RegeneratorUnavailable, ReservationConflict, ValidationError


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

    def __post_init__(self) -> None:
        if not self.node_id or not self.owner or not self.transaction_id or not self.capability:
            raise ValidationError("regenerator claim identifiers cannot be empty")
        if self.generation < 1 or self.units < 1:
            raise ValidationError("regenerator generation and units must be positive")

    def committed(self) -> "RegeneratorClaim":
        return RegeneratorClaim(
            self.node_id,
            self.owner,
            self.generation,
            self.transaction_id,
            self.capability,
            self.units,
            RegeneratorPhase.COMMITTED,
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
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RegeneratorClaim":
        return cls(
            str(raw["node_id"]),
            str(raw["owner"]),
            int(raw["generation"]),
            str(raw["transaction_id"]),
            str(raw.get("capability", "default")),
            int(raw.get("units", 1)),
            RegeneratorPhase(str(raw.get("phase", "prepared"))),
        )


@dataclass(frozen=True)
class RegeneratorSnapshot:
    capacities: Mapping[str, Mapping[str, int]]
    claims: tuple[RegeneratorClaim, ...]
    revision: int

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def used(self, node_id: str, capability: str = "default") -> int:
        return sum(
            item.units
            for item in self.claims
            if item.node_id == node_id and item.capability == capability
        )

    def available(self, node_id: str, capability: str = "default") -> int:
        capacity = int(self.capacities.get(node_id, {}).get(capability, 0))
        return capacity - self.used(node_id, capability)

    def capable_nodes(self, capability: str = "default") -> frozenset[str]:
        return frozenset(
            node for node in self.capacities if self.available(node, capability) > 0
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

    def _used(self, node_id: str, capability: str) -> int:
        return sum(
            item.units
            for item in self._claims
            if item.node_id == node_id and item.capability == capability
        )

    def available(self, node_id: str, capability: str = "default") -> int:
        return self.capacities.get(node_id, {}).get(capability, 0) - self._used(node_id, capability)

    def capable_nodes(self, capability: str = "default") -> frozenset[str]:
        return frozenset(
            node for node in self.capacities if self.available(node, capability) > 0
        )

    def _validate_capacity(self) -> None:
        for claim in self._claims:
            capacity = self.capacities.get(claim.node_id, {}).get(claim.capability, 0)
            if self._used(claim.node_id, claim.capability) > capacity:
                raise ValidationError(f"regenerator claims exceed capacity at {claim.node_id}")

    def prepare(self, claims: Iterable[RegeneratorClaim], *, expected_revision: int) -> int:
        batch = tuple(claims)
        if expected_revision != self.revision:
            raise ReservationConflict(
                f"regenerator revision changed: expected {expected_revision}, actual {self.revision}"
            )
        additions: dict[tuple[str, str], int] = {}
        for claim in batch:
            if claim.phase is not RegeneratorPhase.PREPARED:
                raise ValidationError("new regenerator claims must be prepared")
            key = (claim.node_id, claim.capability)
            additions[key] = additions.get(key, 0) + claim.units
        for (node, capability), units in additions.items():
            if self.available(node, capability) < units:
                raise RegeneratorUnavailable(
                    f"{node}/{capability}: needs {units}, available {self.available(node, capability)}"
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

    def claims_for_owner(self, owner: str, generation: int) -> tuple[RegeneratorClaim, ...]:
        return tuple(
            item
            for item in self._claims
            if item.owner == owner and item.generation == generation
        )

    def prepare_generation_swap(
        self,
        claims: Iterable[RegeneratorClaim],
        *,
        owner: str,
        old_generation: int,
        expected_revision: int,
    ) -> tuple[RegeneratorClaim, ...]:
        """Adjudicate the new generation's regenerator units against shared pools.

        The replaced generation's own claims are freed by the swap, so capacity is
        checked against usage by *other* generations plus the incoming batch.
        """
        batch = tuple(claims)
        if expected_revision != self.revision:
            raise ReservationConflict(
                f"regenerator revision changed: expected {expected_revision}, actual {self.revision}"
            )
        if any(item.phase is not RegeneratorPhase.PREPARED for item in batch):
            raise ValidationError("new regenerator claims must be prepared")
        old_claims = self.claims_for_owner(owner, old_generation)
        old_units: dict[tuple[str, str], int] = {}
        for claim in old_claims:
            key = (claim.node_id, claim.capability)
            old_units[key] = old_units.get(key, 0) + claim.units
        additions: dict[tuple[str, str], int] = {}
        for claim in batch:
            key = (claim.node_id, claim.capability)
            additions[key] = additions.get(key, 0) + claim.units
        for key, units in additions.items():
            node, capability = key
            used_by_others = self._used(node, capability) - old_units.get(key, 0)
            available_after_swap = self.capacities.get(node, {}).get(capability, 0) - used_by_others
            if available_after_swap < units:
                raise RegeneratorUnavailable(
                    f"{node}/{capability}: resize needs {units} units after releasing "
                    f"generation {old_generation}, available {available_after_swap}"
                )
        old_identities = {id(item) for item in old_claims}
        remaining = [item for item in self._claims if id(item) not in old_identities]
        remaining.extend(batch)
        self._claims = remaining
        self._validate_capacity()
        self.revision += 1
        return old_claims

    def rollback_generation_swap(
        self, transaction_id: str, old_claims: Iterable[RegeneratorClaim]
    ) -> int:
        old = tuple(old_claims)
        self._claims = [
            item
            for item in self._claims
            if not (
                item.transaction_id == transaction_id
                and item.phase is RegeneratorPhase.PREPARED
            )
        ]
        present = {
            (item.node_id, item.owner, item.generation, item.capability, item.transaction_id)
            for item in self._claims
        }
        for claim in old:
            marker = (claim.node_id, claim.owner, claim.generation, claim.capability, claim.transaction_id)
            if marker not in present:
                self._claims.append(claim)
        self._validate_capacity()
        self.revision += 1
        return self.revision

    @classmethod
    def from_snapshot(cls, snapshot: RegeneratorSnapshot) -> "RegeneratorPool":
        return cls(snapshot.capacities, snapshot.claims, snapshot.revision)
