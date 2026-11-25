"""Slow independent correctness references for small fixtures."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import NoRouteError, SpectrumUnavailable
from ..fiber import Topology
from ..impairment import BudgetPolicy, RegeneratorSnapshot, evaluate_path
from ..spectrum import SlotRange, SpectrumSnapshot
from .model import Demand


@dataclass(frozen=True, slots=True)
class ReferenceChoice:
    span_ids: tuple[str, ...]
    occupied: SlotRange
    checked_paths: int
    checked_windows: int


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
) -> ReferenceChoice:
    del regenerators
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
    checked = 0
    windows = 0
    for path in ordered:
        checked += 1
        proof = evaluate_path(topology, path, budget)
        if not proof.feasible:
            continue
        for start in range(0, spectrum.grid.slots - demand.occupied_slots + 1):
            if start % demand.alignment:
                continue
            windows += 1
            candidate = SlotRange(start, start + demand.occupied_slots)
            if _window_free(topology, spectrum, path, candidate):
                return ReferenceChoice(path, candidate, checked, windows)
    raise SpectrumUnavailable("reference found no feasible continuous interval")
