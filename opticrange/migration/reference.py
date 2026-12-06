"""Independent target-state recomputation for cross-checking the engine.

This module deliberately avoids :class:`LightpathPlanner` and the production
routing helpers.  It re-enumerates every simple path with a private DFS,
recomputes every transparent section with the impairment primitives directly,
and scans every aligned slot window explicitly.  If the production target
computation and this enumerator agree on (path, per-section occupied interval,
regeneration nodes) for every service role, the migration target has been
validated by two genuinely independent code paths.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import SpectrumUnavailable
from ..fiber import Topology
from ..impairment import BudgetPolicy, RegeneratorPool, evaluate_path, split_feasible_sections
from ..routing import Demand
from ..reservation import ReservationLedger
from ..spectrum import GridSpec, SlotRange
from .target import TargetState, TargetPlacement


@dataclass(frozen=True, slots=True)
class ReferencePlacement:
    service_id: str
    role: str
    span_ids: tuple[str, ...]
    occupied: tuple[tuple[int, int], ...]
    regeneration_nodes: tuple[str, ...]

    def key(self) -> tuple[object, ...]:
        return (
            self.service_id,
            self.role,
            self.span_ids,
            tuple(tuple(item) for item in self.occupied),
            self.regeneration_nodes,
        )


def _simple_paths(
    topology: Topology,
    source: str,
    target: str,
    max_hops: int,
) -> tuple[tuple[str, ...], ...]:
    found: list[tuple[str, ...]] = []

    def walk(node: str, visited: frozenset[str], path: tuple[str, ...]) -> None:
        if node == target:
            found.append(path)
            return
        if len(path) >= max_hops:
            return
        for span in topology.outgoing(node):
            if span.target in visited:
                continue
            walk(span.target, visited | {span.target}, (*path, span.id))

    walk(source, frozenset({source}), ())
    return tuple(found)


def _ordered_paths(
    topology: Topology,
    demand: Demand,
    *,
    forbidden_spans: Iterable[str] = (),
    forbidden_srlgs: Iterable[str] = (),
    forbidden_lineages: Iterable[str] = (),
) -> tuple[tuple[str, ...], ...]:
    blocked_spans = frozenset(forbidden_spans)
    blocked_srlgs = frozenset(forbidden_srlgs)
    blocked_lineages = frozenset(forbidden_lineages)
    paths = _simple_paths(topology, demand.source, demand.target, demand.max_hops)
    eligible = [
        spans
        for spans in paths
        if not (set(spans) & blocked_spans)
        and not any(topology.spans[item].lineage in blocked_lineages for item in spans)
        and not any(topology.spans[item].srlgs & blocked_srlgs for item in spans)
    ]
    ordered = sorted(
        eligible,
        key=lambda spans: (
            round(sum(topology.spans[item].length_km for item in spans), 9),
            len(spans),
            spans,
        ),
    )
    return tuple(ordered)[: demand.candidate_limit]


def _window_free(
    topology: Topology,
    grid: GridSpec,
    owners: dict[tuple[str, int, int], str],
    span_ids: tuple[str, ...],
    window: SlotRange,
) -> bool:
    for span_id in span_ids:
        span = topology.spans[span_id]
        if not span.supports(window.start, window.end):
            return False
        if any(window.overlaps(item) for item in grid.reserved):
            return False
        for (owner_span, start, end), _owner in owners.items():
            if owner_span == span_id and window.overlaps(SlotRange(start, end)):
                return False
    return True


def _first_window(
    topology: Topology,
    grid: GridSpec,
    owners: dict[tuple[str, int, int], str],
    demand: Demand,
    span_ids: tuple[str, ...],
) -> SlotRange | None:
    for start in range(0, grid.slots - demand.occupied_slots + 1):
        if start % demand.alignment:
            continue
        window = SlotRange(start, start + demand.occupied_slots)
        if _window_free(topology, grid, owners, span_ids, window):
            return window
    return None


def _place_continuous(
    topology: Topology,
    grid: GridSpec,
    budget: BudgetPolicy,
    owners: dict[tuple[str, int, int], str],
    demand: Demand,
    exclusions: tuple[set[str], frozenset[str], frozenset[str]] | None,
) -> tuple[tuple[str, ...], tuple[SlotRange, ...], tuple[str, ...]]:
    if exclusions is None:
        paths = _ordered_paths(topology, demand)
    else:
        forbidden_spans, forbidden_srlgs, forbidden_lineages = exclusions
        paths = _ordered_paths(
            topology,
            demand,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
    if not paths:
        raise SpectrumUnavailable("reference: no path after exclusions")
    for spans in paths:
        proof = evaluate_path(topology, spans, budget)
        if not proof.feasible:
            continue
        window = _first_window(topology, grid, owners, demand, spans)
        if window is not None:
            return spans, (window,), ()
    raise SpectrumUnavailable("reference: no continuous placement")


def _place_regenerated(
    topology: Topology,
    grid: GridSpec,
    budget: BudgetPolicy,
    pool: RegeneratorPool,
    owners: dict[tuple[str, int, int], str],
    demand: Demand,
    exclusions: tuple[set[str], frozenset[str], frozenset[str]] | None,
) -> tuple[tuple[str, ...], tuple[SlotRange, ...], tuple[str, ...]]:
    if exclusions is None:
        paths = _ordered_paths(topology, demand)
    else:
        forbidden_spans, forbidden_srlgs, forbidden_lineages = exclusions
        paths = _ordered_paths(
            topology,
            demand,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
    if not paths:
        raise SpectrumUnavailable("reference: no path after exclusions")
    capable = pool.capable_nodes(demand.regenerator_capability)
    for spans in paths:
        proof = split_feasible_sections(topology, spans, budget, capable)
        if proof is None:
            continue
        windows: list[SlotRange] = []
        for section in proof.sections:
            window = _first_window(topology, grid, owners, demand, section.span_ids)
            if window is None:
                break
            windows.append(window)
        else:
            return spans, tuple(windows), proof.regeneration_nodes
    raise SpectrumUnavailable("reference: no regenerated placement")


def _place_demand(
    topology: Topology,
    grid: GridSpec,
    budget: BudgetPolicy,
    pool: RegeneratorPool,
    owners: dict[tuple[str, int, int], str],
    demand: Demand,
    *,
    exclusions: tuple[set[str], frozenset[str], frozenset[str]] | None = None,
) -> tuple[tuple[str, ...], tuple[SlotRange, ...], tuple[str, ...]]:
    if demand.allow_regeneration:
        return _place_regenerated(topology, grid, budget, pool, owners, demand, exclusions)
    return _place_continuous(topology, grid, budget, owners, demand, exclusions)


def _exclusions_for(
    topology: Topology,
    protection: str,
    working_spans: tuple[str, ...],
) -> tuple[set[str], frozenset[str], frozenset[str]]:
    forbidden_spans = set(working_spans)
    forbidden_lineages = frozenset(topology.spans[item].lineage for item in working_spans)
    if protection == "link":
        return forbidden_spans, frozenset(), forbidden_lineages
    forbidden_srlgs = frozenset(
        value for item in working_spans for value in topology.spans[item].srlgs
    )
    return forbidden_spans, forbidden_srlgs, forbidden_lineages


def _sections_for(
    topology: Topology,
    spans: tuple[str, ...],
    regens: tuple[str, ...],
    section_count: int,
) -> tuple[tuple[str, ...], ...]:
    if section_count == 1:
        return (spans,)
    nodes = topology.span_path_nodes(spans)
    positions = [nodes.index(node) for node in regens]
    cuts = [0, *positions, len(spans)]
    return tuple(spans[cuts[i]:cuts[i + 1]] for i in range(len(cuts) - 1))


def _first_window_on_spans(
    topology: Topology,
    grid: GridSpec,
    owners: dict[tuple[str, int, int], str],
    demand: Demand,
    span_ids: tuple[str, ...],
) -> SlotRange | None:
    return _first_window(topology, grid, owners, demand, span_ids)


def _fixed_route_placement(
    topology: Topology,
    grid: GridSpec,
    budget: BudgetPolicy,
    owners: dict[tuple[str, int, int], str],
    plan,
) -> tuple[tuple[str, ...], tuple[SlotRange, ...], tuple[str, ...]]:
    """Independent first-fit re-pack on an already-committed fixed route."""

    # Re-derive section span groups from the committed regeneration nodes.
    spans = plan.span_ids
    regens = plan.regeneration_nodes
    section_groups = _sections_for(topology, spans, regens, len(plan.sections))
    windows: list[SlotRange] = []
    for section_spans in section_groups:
        proof = evaluate_path(topology, section_spans, budget)
        if not proof.feasible:
            raise SpectrumUnavailable("reference: fixed route lost budget feasibility")
        window = _first_window_on_spans(topology, grid, owners, plan.demand, section_spans)
        if window is None:
            raise SpectrumUnavailable("reference: no interval on fixed route")
        windows.append(window)
    return spans, tuple(windows), regens


def reference_target_state(
    ledger: ReservationLedger,
    *,
    service_ids: tuple[str, ...] | None = None,
    keep_routes: bool = True,
) -> tuple[ReferencePlacement, ...]:
    """Recompute target placements with an independent exhaustive enumerator."""

    records = [record for record in ledger.records if record.active]
    in_scope = (
        frozenset(service_ids)
        if service_ids is not None
        else frozenset(record.service_id for record in records)
    )
    records = [record for record in records if record.service_id in in_scope]
    records.sort(key=lambda record: record.service_id)

    grid = ledger.spectrum.grid
    pool = type(ledger.regenerators)(ledger.regenerators.capacities)
    owners: dict[tuple[str, int, int], str] = {}
    # Seed out-of-scope committed claims as fixed background occupancy.
    for record in ledger.records:
        if not record.active or record.service_id in in_scope:
            continue
        for plan in record.plans:
            for section in plan.sections:
                for span_id in section.span_ids:
                    owners[
                        (span_id, section.occupied.start, section.occupied.end)
                    ] = f"background:{record.service_id}:{plan.role}"
    results: list[ReferencePlacement] = []
    for record in records:
        if keep_routes:
            # Fixed-route mode: independently re-fit each committed role on its
            # own path, never consulting the production planner's choices.
            chosen: list[tuple[str, tuple[str, ...], tuple[SlotRange, ...], tuple[str, ...]]] = []
            for plan in record.plans:
                spans, windows, regens = _fixed_route_placement(
                    ledger.topology, grid, ledger.budget, owners, plan
                )
                chosen.append((plan.role, spans, windows, regens))
        else:
            demands: list[
                tuple[str, Demand, tuple[set[str], frozenset[str], frozenset[str]] | None]
            ] = [("working", record.working.demand, None)]
            if record.protection is not None:
                working_spans = record.working.span_ids
                demands.append(
                    (
                        "protection",
                        record.protection.demand,
                        _exclusions_for(
                            ledger.topology,
                            record.protection.demand.protection,
                            working_spans,
                        ),
                    )
                )
            chosen = []
            for role, demand, exclusions in demands:
                spans, windows, regens = _place_demand(
                    ledger.topology,
                    grid,
                    ledger.budget,
                    pool,
                    owners,
                    demand,
                    exclusions=exclusions,
                )
                chosen.append((role, spans, windows, regens))
        # Publish the chosen intervals only after the whole pair is selected,
        # mirroring one-transaction pair reservation semantics.
        for role, spans, windows, regens in chosen:
            section_spans = _sections_for(ledger.topology, spans, regens, len(windows))
            for window, section_span_ids in zip(windows, section_spans):
                for span_id in section_span_ids:
                    owners[(span_id, window.start, window.end)] = (
                        f"{record.service_id}:{role}"
                    )
            results.append(
                ReferencePlacement(
                    record.service_id,
                    role,
                    spans,
                    tuple((window.start, window.end) for window in windows),
                    regens,
                )
            )
    return tuple(results)


def _plan_keys(placement: TargetPlacement) -> tuple[ReferencePlacement, ...]:
    replacement = placement.replacement
    if hasattr(replacement, "working"):
        plans = (replacement.working, replacement.protection)
    else:
        plans = (replacement,)
    result: list[ReferencePlacement] = []
    for plan in plans:
        result.append(
            ReferencePlacement(
                placement.service_id,
                plan.role,
                plan.span_ids,
                tuple(
                    (section.occupied.start, section.occupied.end)
                    for section in plan.sections
                ),
                plan.regeneration_nodes,
            )
        )
    return tuple(result)


def verify_target_against_reference(
    ledger: ReservationLedger,
    target: TargetState,
    *,
    keep_routes: bool = True,
) -> tuple[bool, tuple[dict[str, object], ...]]:
    """Compare engine target placements with the independent enumerator."""

    reference = {
        item.key(): item
        for item in reference_target_state(
            ledger,
            service_ids=tuple(item.service_id for item in target.placements),
            keep_routes=keep_routes,
        )
    }
    mismatches: list[dict[str, object]] = []
    engine_keys: set[tuple[object, ...]] = set()
    for placement in target.placements:
        if not placement.feasible:
            continue
        for engine in _plan_keys(placement):
            engine_keys.add(engine.key())
            if engine.key() not in reference:
                mismatches.append(
                    {
                        "service_id": placement.service_id,
                        "role": engine.role,
                        "engine": {
                            "spans": list(engine.span_ids),
                            "intervals": [list(item) for item in engine.occupied],
                            "regenerators": list(engine.regeneration_nodes),
                        },
                        "reference": None,
                    }
                )
    for key, item in reference.items():
        if key not in engine_keys:
            mismatches.append(
                {
                    "service_id": item.service_id,
                    "role": item.role,
                    "engine": None,
                    "reference": {
                        "spans": list(item.span_ids),
                        "intervals": [list(interval) for interval in item.occupied],
                        "regenerators": list(item.regeneration_nodes),
                    },
                }
            )
    return not mismatches, tuple(mismatches)
