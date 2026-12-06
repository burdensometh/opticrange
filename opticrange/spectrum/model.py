"""Spectrum grid, claims and immutable snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping

from ..codec import digest
from ..errors import ValidationError
from .intervals import SlotRange, normalize_ranges


class ClaimPhase(str, Enum):
    PREPARED = "prepared"
    COMMITTED = "committed"


@dataclass(frozen=True, slots=True)
class GridSpec:
    slots: int = 320
    spacing_ghz: float = 6.25
    base_frequency_thz: float = 191.3
    reserved: tuple[SlotRange, ...] = ()
    version: str = "flex-grid-v1"

    def __post_init__(self) -> None:
        if self.slots < 1:
            raise ValidationError("grid slots must be positive")
        if self.spacing_ghz <= 0:
            raise ValidationError("grid spacing must be positive")
        if self.base_frequency_thz <= 0:
            raise ValidationError("base frequency must be positive")
        normalized = normalize_ranges(self.reserved)
        if any(item.end > self.slots for item in normalized):
            raise ValidationError("reserved range exceeds grid")
        object.__setattr__(self, "reserved", normalized)

    @property
    def full_range(self) -> SlotRange:
        return SlotRange(0, self.slots)

    def frequency_for_boundary(self, slot: int) -> float:
        if not 0 <= slot <= self.slots:
            raise ValidationError("slot boundary outside grid")
        return self.base_frequency_thz + (slot * self.spacing_ghz / 1000.0)

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "slots": self.slots,
            "spacing_ghz": self.spacing_ghz,
            "base_frequency_thz": self.base_frequency_thz,
            "reserved": [item.to_list() for item in self.reserved],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "GridSpec":
        return cls(
            slots=int(raw.get("slots", 320)),
            spacing_ghz=float(raw.get("spacing_ghz", 6.25)),
            base_frequency_thz=float(raw.get("base_frequency_thz", 191.3)),
            reserved=tuple(SlotRange.parse(item) for item in raw.get("reserved", [])),
            version=str(raw.get("version", "flex-grid-v1")),
        )


@dataclass(frozen=True, slots=True)
class Claim:
    span_id: str
    occupied: SlotRange
    payload: SlotRange
    owner: str
    generation: int
    transaction_id: str
    phase: ClaimPhase
    role: str = "working"
    trigger_risks: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not self.span_id or not self.owner or not self.transaction_id:
            raise ValidationError("claim identifiers cannot be empty")
        if self.generation < 1:
            raise ValidationError("claim generation must be positive")
        if not self.occupied.contains(self.payload):
            raise ValidationError("occupied interval must contain payload")
        if self.role not in {"working", "protection"}:
            raise ValidationError("claim role must be working or protection")
        if any(not item for item in self.trigger_risks):
            raise ValidationError("trigger risk identifiers cannot be empty")

    @property
    def shareable(self) -> bool:
        """Only standby protection claims carrying a trigger risk set can share slot capacity."""

        return self.role == "protection" and bool(self.trigger_risks)

    @property
    def key(self) -> tuple[str, int, int, str, int]:
        return (self.span_id, self.occupied.start, self.occupied.end, self.owner, self.generation)

    def committed(self) -> "Claim":
        return Claim(
            self.span_id,
            self.occupied,
            self.payload,
            self.owner,
            self.generation,
            self.transaction_id,
            ClaimPhase.COMMITTED,
            self.role,
            self.trigger_risks,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "occupied": self.occupied.to_list(),
            "payload": self.payload.to_list(),
            "owner": self.owner,
            "generation": self.generation,
            "transaction_id": self.transaction_id,
            "phase": self.phase.value,
            "role": self.role,
            "trigger_risks": sorted(self.trigger_risks),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "Claim":
        return cls(
            span_id=str(raw["span_id"]),
            occupied=SlotRange.parse(raw["occupied"]),
            payload=SlotRange.parse(raw["payload"]),
            owner=str(raw["owner"]),
            generation=int(raw["generation"]),
            transaction_id=str(raw["transaction_id"]),
            phase=ClaimPhase(str(raw["phase"])),
            role=str(raw.get("role", "working")),
            trigger_risks=frozenset(str(item) for item in raw.get("trigger_risks", [])),
        )


@dataclass(frozen=True)
class SpectrumSnapshot:
    grid: GridSpec
    claims: tuple[Claim, ...]
    revision: int

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise ValidationError("spectrum revision must be positive")
        ordered = tuple(sorted(self.claims, key=lambda item: item.key))
        object.__setattr__(self, "claims", ordered)

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def for_span(self, span_id: str, *, include_prepared: bool = True) -> tuple[Claim, ...]:
        return tuple(
            claim
            for claim in self.claims
            if claim.span_id == span_id and (include_prepared or claim.phase is ClaimPhase.COMMITTED)
        )

    def owners(self) -> frozenset[tuple[str, int]]:
        return frozenset((claim.owner, claim.generation) for claim in self.claims)

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-spectrum-v1",
            "grid": self.grid.to_dict(),
            "revision": self.revision,
            "claims": [item.to_dict() for item in self.claims],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SpectrumSnapshot":
        grid_raw = raw.get("grid", {})
        if not isinstance(grid_raw, Mapping):
            raise ValidationError("spectrum grid must be an object")
        return cls(
            GridSpec.from_dict(grid_raw),
            tuple(Claim.from_dict(item) for item in raw.get("claims", [])),
            int(raw.get("revision", 1)),
        )
