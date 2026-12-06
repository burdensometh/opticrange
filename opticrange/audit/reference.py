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
    channel_id: str | None = None
    input_band: tuple[int, int] | None = None
    output_band: tuple[int, int] | None = None

    @property
    def key(self) -> tuple[object, ...]:
        # The role is retained for reporting but is not part of the inventory
        # identity: RegeneratorClaim carries no role dimension.
        return (
            self.node_id,
            self.owner,
            self.generation,
            self.capability,
            self.channel_id or "",
            self.input_band or (),
            self.output_band or (),
        )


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
            if plan.regenerator_assignments:
                for assignment in plan.regenerator_assignments:
                    regenerators.append(
                        ExpectedRegenerator(
                            assignment.node_id,
                            record.service_id,
                            record.generation,
                            assignment.capability,
                            plan.role,
                            assignment.channel_id,
                            (
                                (assignment.input_band.start, assignment.input_band.end)
                                if assignment.input_band is not None
                                else None
                            ),
                            (
                                (assignment.output_band.start, assignment.output_band.end)
                                if assignment.output_band is not None
                                else None
                            ),
                        )
                    )
            else:
                # Legacy plans: generic units with no band-level conversion.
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
