"""Occupancy bookkeeping and parking-slot search for migration sequencing.

The engine keeps a mutable in-memory view of which service currently owns each
span/slot interval and how many regenerator units are committed at each node.
A move is *ready* when every lock it needs is free aside from claims held by
the moving service itself.  When no move is ready, a blocking cycle exists and
a service must be parked on an interval that no remaining target placement
will later need.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from ..errors import SpectrumUnavailable
from ..fiber import Topology
from ..routing import LightpathPlan, PlanPair
from ..spectrum import Claim, ClaimPhase, GridSpec, SlotRange, SpectrumState, first_fit


@dataclass(frozen=True, slots=True)
class Placement:
    """The resource footprint of one committed service generation."""

    service_id: str
    generation: int
    plans: tuple[LightpathPlan, ...]

    @property
    def protected(self) -> bool:
        return len(self.plans) == 2

    def locks(self) -> frozenset[tuple[str, int, int, str]]:
        items: set[tuple[str, int, int, str]] = set()
        for plan in self.plans:
            for section in plan.sections:
                for span_id in section.span_ids:
                    items.add((span_id, section.occupied.start, section.occupied.end, plan.role))
        return frozenset(items)

    def regenerators(self) -> frozenset[tuple[str, str, str]]:
        items: set[tuple[str, str, str]] = set()
        for plan in self.plans:
            for node in plan.regeneration_nodes:
                items.add((node, plan.demand.regenerator_capability, plan.role))
        return frozenset(items)

    def span_ids(self) -> frozenset[str]:
        return frozenset(span for plan in self.plans for span in plan.span_ids)


def placement_from_pair(
    service_id: str,
    generation: int,
    replacement: LightpathPlan | PlanPair,
) -> Placement:
    plans = (
        (replacement.working, replacement.protection)
        if isinstance(replacement, PlanPair)
        else (replacement,)
    )
    return Placement(service_id, generation, plans)


class OccupancyView:
    """Tracks current owners, regenerator usage and future target locks."""

    def __init__(
        self,
        topology: Topology,
        grid: GridSpec,
        placements: tuple[Placement, ...],
        regenerator_capacity: Mapping[str, Mapping[str, int]] | None = None,
    ) -> None:
        self.topology = topology
        self.grid = grid
        self._owners: dict[tuple[str, int, int], str] = {}
        self._placements: dict[str, Placement] = {}
        self._regen_capacity: dict[tuple[str, str], int] = {
            (node, capability): int(units)
            for node, capabilities in (regenerator_capacity or {}).items()
            for capability, units in capabilities.items()
        }
        for placement in placements:
            self._placements[placement.service_id] = placement
            for span_id, start, end, _role in placement.locks():
                key = (span_id, start, end)
                if key in self._owners:
                    raise SpectrumUnavailable(
                        f"{span_id} [{start},{end}) claimed by both "
                        f"{self._owners[key]} and {placement.service_id}"
                    )
                self._owners[key] = placement.service_id

    @property
    def service_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._placements))

    def placement(self, service_id: str) -> Placement:
        return self._placements[service_id]

    def _regen_usage(self, *, exclude: str | None = None) -> dict[tuple[str, str], int]:
        usage: dict[tuple[str, str], int] = {}
        for placement in self._placements.values():
            if exclude is not None and placement.service_id == exclude:
                continue
            for node, capability, _role in placement.regenerators():
                usage[(node, capability)] = usage.get((node, capability), 0) + 1
        return usage

    def blockers(self, placement: Placement) -> tuple[str, ...]:
        """Services holding a spectrum lock or regenerator unit the move needs."""

        blockers: set[str] = set()
        for span_id, start, end, _role in placement.locks():
            owner = self._owners.get((span_id, start, end))
            if owner is not None and owner != placement.service_id:
                blockers.add(owner)
        # Make-before-break briefly double-holds the mover's own regenerators,
        # so capacity must absorb old + new units while other services stay.
        usage = self._regen_usage(exclude=placement.service_id)
        for node, capability, _role in placement.regenerators():
            key = (node, capability)
            capacity = self._regen_capacity.get(key, 0)
            need = sum(
                1
                for item_node, item_cap, _ in placement.regenerators()
                if (item_node, item_cap) == key
            )
            if usage.get(key, 0) + need > capacity:
                for holder in self._placements.values():
                    if holder.service_id == placement.service_id:
                        continue
                    if any(
                        (holder_node, holder_cap) == key
                        for holder_node, holder_cap, _ in holder.regenerators()
                    ):
                        blockers.add(holder.service_id)
        return tuple(sorted(blockers))

    def apply(self, previous: Placement, current: Placement) -> None:
        for span_id, start, end, _role in previous.locks():
            if self._owners.get((span_id, start, end)) == previous.service_id:
                del self._owners[(span_id, start, end)]
        for span_id, start, end, _role in current.locks():
            self._owners[(span_id, start, end)] = current.service_id
        self._placements[current.service_id] = current

    def spectrum_state(self, *, exclude_service: str | None = None) -> SpectrumState:
        """A state mirroring current ownership, optionally hiding one service."""

        claims: list[Claim] = []
        for (span_id, start, end), owner in sorted(self._owners.items()):
            if owner == exclude_service:
                continue
            claims.append(
                Claim(
                    span_id,
                    SlotRange(start, end),
                    SlotRange(start, end),
                    owner,
                    self._placements[owner].generation,
                    f"view:{owner}",
                    ClaimPhase.COMMITTED,
                )
            )
        return SpectrumState(self.grid, claims)

    def free_ranges_for(
        self,
        span_ids: tuple[str, ...],
        *,
        exclude_service: str,
        extra_blocked: Iterable[tuple[int, int]] = (),
    ) -> tuple[SlotRange, ...]:
        state = self.spectrum_state(exclude_service=exclude_service)
        ranges = state.common_free_ranges(self.topology, span_ids)
        blocked = tuple(SlotRange(item[0], item[1]) for item in extra_blocked)
        if not blocked:
            return ranges
        from ..spectrum import subtract_ranges

        return subtract_ranges(ranges, blocked)

    def find_parking_interval(
        self,
        plan: LightpathPlan,
        *,
        target_reserved: frozenset[tuple[str, int, int]],
    ) -> SlotRange | None:
        """Find a common free interval no remaining target placement will need."""

        width = plan.demand.occupied_slots
        alignment = plan.demand.alignment
        extra = tuple(
            (start, end)
            for span, start, end in target_reserved
            if span in plan.span_ids
        )
        free = self.free_ranges_for(
            plan.span_ids,
            exclude_service=plan.demand.id,
            extra_blocked=extra,
        )
        return first_fit(free, width, alignment=alignment)

    def first_fit_on_path(self, plan: LightpathPlan, *, exclude_service: str) -> SlotRange | None:
        ranges = self.free_ranges_for(plan.span_ids, exclude_service=exclude_service)
        return first_fit(ranges, plan.demand.occupied_slots, alignment=plan.demand.alignment)
