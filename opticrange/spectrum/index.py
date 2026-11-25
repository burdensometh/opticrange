"""Integer-bitset spectrum index for large fragmented grids."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import ValidationError
from ..fiber import Topology
from .intervals import SlotRange, ranges_from_bitmap
from .model import SpectrumSnapshot


def _range_mask(interval: SlotRange) -> int:
    return ((1 << interval.width) - 1) << interval.start


def _mask_ranges(mask: int, slots: int) -> tuple[SlotRange, ...]:
    return ranges_from_bitmap(bool(mask & (1 << index)) for index in range(slots))


@dataclass(frozen=True, slots=True)
class SpanMask:
    span_id: str
    slots: int
    supported_mask: int
    blocked_mask: int

    @property
    def full_mask(self) -> int:
        return (1 << self.slots) - 1

    @property
    def free_mask(self) -> int:
        return self.supported_mask & ~self.blocked_mask & self.full_mask

    @property
    def supported_ranges(self) -> tuple[SlotRange, ...]:
        return _mask_ranges(self.supported_mask, self.slots)

    @property
    def blocked_ranges(self) -> tuple[SlotRange, ...]:
        return _mask_ranges(self.blocked_mask, self.slots)

    @property
    def free_ranges(self) -> tuple[SlotRange, ...]:
        return _mask_ranges(self.free_mask, self.slots)

    def contains(self, interval: SlotRange) -> bool:
        return interval.end <= self.slots and self.free_mask & _range_mask(interval) == _range_mask(interval)

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "slots": self.slots,
            "supported_ranges": [item.to_list() for item in self.supported_ranges],
            "blocked_ranges": [item.to_list() for item in self.blocked_ranges],
            "free_ranges": [item.to_list() for item in self.free_ranges],
        }


@dataclass(frozen=True, slots=True)
class MaskFit:
    occupied: SlotRange
    payload: SlotRange
    spans: tuple[str, ...]
    common_free_ranges: tuple[SlotRange, ...]
    inspected_runs: int

    def to_dict(self) -> dict[str, object]:
        return {
            "occupied": self.occupied.to_list(),
            "payload": self.payload.to_list(),
            "spans": list(self.spans),
            "common_free_ranges": [item.to_list() for item in self.common_free_ranges],
            "inspected_runs": self.inspected_runs,
        }


class SpectrumMaskIndex:
    """Precompute one exact free-slot bitset per span for repeated path checks."""

    def __init__(self, topology: Topology, spectrum: SpectrumSnapshot) -> None:
        self.topology_revision = topology.revision
        self.topology_identity = topology.identity
        self.spectrum_revision = spectrum.revision
        self.spectrum_identity = spectrum.identity
        self.slots = spectrum.grid.slots
        reserved_mask = 0
        for interval in spectrum.grid.reserved:
            reserved_mask |= _range_mask(interval)
        claims_by_span: dict[str, int] = {}
        for claim in spectrum.claims:
            claims_by_span[claim.span_id] = claims_by_span.get(claim.span_id, 0) | _range_mask(claim.occupied)
        self._spans: dict[str, SpanMask] = {}
        for span in topology.spans.values():
            supported = 0
            for start, end in span.slot_bands:
                if end > self.slots:
                    raise ValidationError(f"span {span.id} band exceeds grid")
                supported |= _range_mask(SlotRange(start, end))
            blocked = reserved_mask | claims_by_span.get(span.id, 0)
            self._spans[span.id] = SpanMask(span.id, self.slots, supported, blocked)

    def span(self, span_id: str) -> SpanMask:
        try:
            return self._spans[span_id]
        except KeyError as exc:
            raise ValidationError(f"mask index has no span {span_id}") from exc

    def common_mask(self, span_ids: Iterable[str]) -> int:
        identifiers = tuple(span_ids)
        if not identifiers:
            return (1 << self.slots) - 1
        mask = (1 << self.slots) - 1
        for span_id in identifiers:
            mask &= self.span(span_id).free_mask
            if mask == 0:
                break
        return mask

    def common_ranges(self, span_ids: Iterable[str]) -> tuple[SlotRange, ...]:
        return _mask_ranges(self.common_mask(span_ids), self.slots)

    def first_fit(
        self,
        span_ids: Iterable[str],
        *,
        payload_width: int,
        guard: int,
        alignment: int = 1,
    ) -> MaskFit | None:
        if payload_width < 1 or guard < 0 or alignment < 1:
            raise ValidationError("invalid mask fit width, guard or alignment")
        identifiers = tuple(span_ids)
        ranges = self.common_ranges(identifiers)
        occupied_width = payload_width + guard * 2
        inspected = 0
        for interval in ranges:
            inspected += 1
            start = ((interval.start + alignment - 1) // alignment) * alignment
            if start + occupied_width > interval.end:
                continue
            occupied = SlotRange(start, start + occupied_width)
            payload = SlotRange(start + guard, start + guard + payload_width)
            return MaskFit(occupied, payload, identifiers, ranges, inspected)
        return None

    def explain_path(self, span_ids: Iterable[str]) -> dict[str, object]:
        identifiers = tuple(span_ids)
        common = self.common_ranges(identifiers)
        return {
            "topology_revision": self.topology_revision,
            "spectrum_revision": self.spectrum_revision,
            "spans": [self.span(item).to_dict() for item in identifiers],
            "common_free_ranges": [item.to_list() for item in common],
            "common_free_slots": sum(item.width for item in common),
        }
