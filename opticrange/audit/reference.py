"""Independent expected-resource expansion from committed plans."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..reservation import ReservationRecord
from ..spectrum import SlotRange


@dataclass(frozen=True, order=True, slots=True)
class ExpectedClaim:
    span_id: str
    occupied: SlotRange
    payload: SlotRange
    owner: str
    generation: int
    role: str

    @property
    def key(self) -> tuple[object, ...]:
        return (
            self.span_id,
            self.occupied.start,
            self.occupied.end,
            self.payload.start,
            self.payload.end,
            self.owner,
            self.generation,
            self.role,
        )


@dataclass(frozen=True, order=True, slots=True)
class ExpectedRegenerator:
    node_id: str
    owner: str
    generation: int
    capability: str
    role: str


def reference_claims_for_records(
    records: Iterable[ReservationRecord],
) -> tuple[tuple[ExpectedClaim, ...], tuple[ExpectedRegenerator, ...]]:
    spectrum: list[ExpectedClaim] = []
    regenerators: list[ExpectedRegenerator] = []
    for record in records:
        if not record.active:
            continue
        for plan in record.plans:
            for section in plan.sections:
                for span_id in section.span_ids:
                    spectrum.append(
                        ExpectedClaim(
                            span_id,
                            section.occupied,
                            section.payload,
                            record.service_id,
                            record.generation,
                            plan.role,
                        )
                    )
            for node_id in plan.regeneration_nodes:
                regenerators.append(
                    ExpectedRegenerator(
                        node_id,
                        record.service_id,
                        record.generation,
                        plan.demand.regenerator_capability,
                        plan.role,
                    )
                )
    return (
        tuple(sorted(spectrum, key=lambda item: item.key)),
        tuple(sorted(regenerators)),
    )
