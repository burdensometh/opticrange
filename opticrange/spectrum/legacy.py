"""Real legacy ownerless bitmap format and conservative v1 migration."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable, Mapping

from ..errors import ValidationError
from .intervals import SlotRange, ranges_from_bitmap
from .model import Claim, ClaimPhase, GridSpec, SpectrumSnapshot


@dataclass(frozen=True, slots=True)
class LegacySpanBitmap:
    span_id: str
    bits: str

    def __post_init__(self) -> None:
        if not self.span_id or not self.bits or set(self.bits) - {"0", "1"}:
            raise ValidationError("legacy bitmap must contain a span id and binary string")

    @property
    def occupied(self) -> tuple[SlotRange, ...]:
        return ranges_from_bitmap(value == "1" for value in self.bits)

    def to_dict(self) -> dict[str, object]:
        return {"span_id": self.span_id, "bits": self.bits}


@dataclass(frozen=True)
class LegacySpectrumV1:
    slots: int
    spans: tuple[LegacySpanBitmap, ...]
    reserved: tuple[SlotRange, ...] = ()

    def __post_init__(self) -> None:
        if self.slots < 1:
            raise ValidationError("legacy slots must be positive")
        if any(len(item.bits) != self.slots for item in self.spans):
            raise ValidationError("legacy bitmap width does not match slots")
        identifiers = [item.span_id for item in self.spans]
        if len(identifiers) != len(set(identifiers)):
            raise ValidationError("legacy spectrum contains duplicate spans")

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-spectrum-ownerless-v1",
            "slots": self.slots,
            "reserved": [item.to_list() for item in self.reserved],
            "spans": [item.to_dict() for item in self.spans],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "LegacySpectrumV1":
        if raw.get("format") != "opticrange-spectrum-ownerless-v1":
            raise ValidationError("unsupported legacy spectrum format")
        return cls(
            int(raw["slots"]),
            tuple(
                LegacySpanBitmap(str(item["span_id"]), str(item["bits"]))
                for item in raw.get("spans", [])
            ),
            tuple(SlotRange.parse(item) for item in raw.get("reserved", [])),
        )


@dataclass(frozen=True, slots=True)
class MigrationOwner:
    owner: str
    generation: int
    payload: SlotRange
    role: str = "working"


@dataclass(frozen=True, slots=True)
class UnresolvedLegacyRange:
    span_id: str
    occupied: SlotRange
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "occupied": self.occupied.to_list(),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LegacyMigrationResult:
    snapshot: SpectrumSnapshot
    unresolved: tuple[UnresolvedLegacyRange, ...]
    source_ranges: int

    @property
    def complete(self) -> bool:
        return not self.unresolved

    def to_dict(self) -> dict[str, object]:
        return {
            "snapshot": self.snapshot.to_dict(),
            "unresolved": [item.to_dict() for item in self.unresolved],
            "source_ranges": self.source_ranges,
            "complete": self.complete,
        }


OwnerResolver = Callable[[str, SlotRange], MigrationOwner | None]


def migrate_ownerless_v1(
    legacy: LegacySpectrumV1,
    resolver: OwnerResolver,
    *,
    revision: int = 1,
) -> LegacyMigrationResult:
    """Migrate only ranges whose owner and payload can be proved by a caller."""

    grid = GridSpec(slots=legacy.slots, reserved=legacy.reserved)
    claims: list[Claim] = []
    unresolved: list[UnresolvedLegacyRange] = []
    source_ranges = 0
    for span in legacy.spans:
        for occupied in span.occupied:
            source_ranges += 1
            owner = resolver(span.span_id, occupied)
            if owner is None:
                unresolved.append(
                    UnresolvedLegacyRange(span.span_id, occupied, "no authoritative owner mapping")
                )
                continue
            if not occupied.contains(owner.payload):
                unresolved.append(
                    UnresolvedLegacyRange(span.span_id, occupied, "resolved payload is outside occupied range")
                )
                continue
            transaction = f"legacy:{owner.owner}:{owner.generation}"
            claims.append(
                Claim(
                    span.span_id,
                    occupied,
                    owner.payload,
                    owner.owner,
                    owner.generation,
                    transaction,
                    ClaimPhase.COMMITTED,
                    owner.role,
                )
            )
    return LegacyMigrationResult(
        SpectrumSnapshot(grid, tuple(claims), revision),
        tuple(unresolved),
        source_ranges,
    )


def export_ownerless_v1(snapshot: SpectrumSnapshot, span_ids: Iterable[str]) -> LegacySpectrumV1:
    """Use the historical writer semantics to produce representative v1 material."""

    spans: list[LegacySpanBitmap] = []
    for span_id in sorted(set(span_ids)):
        bits = ["0"] * snapshot.grid.slots
        for claim in snapshot.for_span(span_id):
            bits[claim.occupied.start:claim.occupied.end] = ["1"] * claim.occupied.width
        spans.append(LegacySpanBitmap(span_id, "".join(bits)))
    return LegacySpectrumV1(snapshot.grid.slots, tuple(spans), snapshot.grid.reserved)
