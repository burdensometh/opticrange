"""Slow independent correctness references for small fixtures."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import NoRouteError, SpectrumUnavailable
from ..fiber import Topology
from ..impairment import (
    BudgetPolicy,
    ModulationCatalog,
    RegeneratorSnapshot,
    default_catalog,
    evaluate_section,
)
from ..spectrum import SlotRange, SpectrumSnapshot
from .model import Demand


@dataclass(frozen=True, slots=True)
class ReferenceChoice:
    span_ids: tuple[str, ...]
    occupied: SlotRange
    checked_paths: int
    checked_windows: int
    modulation_format_id: str = "qpsk"


def _all_simple_paths(
    topology: Topology,
    source: str,
    target: str,
    max_hops: int,
) -> tuple[tuple[str, ...], ...]:
    result: list[tuple[str, ...]] = []

    def visit(node: str, visited: frozenset[str], spans: tuple[str, ...]) -> None:
        if node == target:
            result.append(spans)
            return
        if len(spans) >= max_hops:
            return
        for span in topology.outgoing(node):
            if span.target in visited:
                continue
            visit(span.target, visited | {span.target}, (*spans, span.id))

    visit(source, frozenset({source}), ())
    return tuple(result)


def _window_free(
    topology: Topology,
    spectrum: SpectrumSnapshot,
    span_ids: Iterable[str],
    window: SlotRange,
) -> bool:
    for identifier in span_ids:
        span = topology.spans[identifier]
        if not span.supports(window.start, window.end):
            return False
        if any(window.overlaps(item) for item in spectrum.grid.reserved):
            return False
        if any(window.overlaps(claim.occupied) for claim in spectrum.for_span(identifier)):
            return False
    return True


def exhaustive_continuous_plan(
    topology: Topology,
    spectrum: SpectrumSnapshot,
    regenerators: RegeneratorSnapshot,
    budget: BudgetPolicy,
    demand: Demand,
    modulations: ModulationCatalog | None = None,
) -> ReferenceChoice:
    """Independent brute-force continuous search, modulation-aware.

    For bandwidth-driven demands every allowed format is evaluated on each
    path (fewest slots first, then catalog order); fixed-width demands keep
    their single payload width and only the feasibility format changes.
    """

    del regenerators
    if modulations is None:
        modulations = default_catalog()
    paths = _all_simple_paths(topology, demand.source, demand.target, demand.max_hops)
    if not paths:
        raise NoRouteError("reference found no path")
    ordered = sorted(
        paths,
        key=lambda items: (
            sum(topology.spans[item].length_km for item in items),
            len(items),
            items,
        ),
    )
    formats = modulations.selectable(demand.modulation_formats or None)
    checked = 0
    windows = 0
    for path in ordered:
        checked += 1
        if demand.is_bandwidth_driven:
            # Fewest payload slots first, then catalog order, mirroring the DP.
            ranked = sorted(
                formats,
                key=lambda f: (f.payload_slots_for(demand.bandwidth_gbps), formats.index(f)),
            )
        else:
            ranked = formats
        for modulation in ranked:
            if demand.is_bandwidth_driven:
                payload = modulation.payload_slots_for(demand.bandwidth_gbps)
            else:
                payload = demand.payload_slots
            proof = evaluate_section(
                tuple(topology.spans[item] for item in path), budget, modulation
            )
            if not proof.feasible:
                continue
            occupied_width = payload + 2 * demand.guard_slots
            for start in range(0, spectrum.grid.slots - occupied_width + 1):
                if start % demand.alignment:
                    continue
                windows += 1
                candidate = SlotRange(start, start + occupied_width)
                if _window_free(topology, spectrum, path, candidate):
                    return ReferenceChoice(path, candidate, checked, windows, modulation.id)
    raise SpectrumUnavailable("reference found no feasible continuous interval")
