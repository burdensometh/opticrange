"""Budget- and regeneration-aware ordered candidate search.

The historical planner first materialised every canonical simple path with
:func:`opticrange.fiber.paths.enumerate_paths` and only then discarded paths
whose transparent budget was exceeded.  On dense graphs that enumeration is
the dominant cost: a large share of candidates already overflow the section
budget halfway along the route.

This module streams the same canonical candidate order
``(total length_km, hop count, stable span-id tuple)`` while carrying the
accumulated loss/distance/noise of the *current transparent section* inside
each search state.  Regeneration-capable nodes are explicit state transitions
that close a feasible section and reset the accumulators, so a branch is only
cut when its current section can no longer be repaired -- either by extending
it or by placing a later regeneration boundary.

Pruning safety
--------------
* Section length is strictly monotone (every span has positive ``length_km``),
  so a section past ``max_section_length_km`` can never become feasible again;
  this prune is sound for every topology.
* When every enabled span has non-negative net loss (the normal case), loss
  and accumulated noise are monotone as well and the estimated OSNR is
  non-increasing.  Under that certificate any prefix section violating any
  budget predicate can never be closed at the current node or extended into a
  feasible section, and no regeneration boundary can be inserted inside the
  overflowing prefix at a still-feasible point.
* If a topology contains spans with large amplifier gain (negative net loss),
  the monotone certificate does not hold and only the unconditional length
  prune is applied; the search then degrades to the exact canonical stream.

Spectrum is deliberately absent from pruning: every emitted path still goes
through the unchanged per-path budget split and first-fit assignment, so no
solution with a later regeneration or a better frequency gap can be lost.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import heapq
from typing import Callable, Iterator, Iterable

from ..errors import NoRouteError, ValidationError
from ..impairment.budget import BudgetPolicy, _span_contribution
from ..fiber.model import FiberSpan, Topology
from ..fiber.paths import PathCandidate, _candidate


@dataclass(slots=True)
class SearchCounters:
    """Mutable accounting for one fused search run."""

    expanded_states: int = 0
    candidates_emitted: int = 0
    budget_pruned: int = 0
    length_pruned: int = 0
    monotone_budget: bool = True


@dataclass(frozen=True, slots=True)
class _SearchState:
    node: str
    visited: frozenset[str]
    # Accumulated metrics of the open transparent section since the last
    # regeneration boundary (the source is the initial boundary).  After a
    # regeneration at the current node these are reset to zero.
    section_length_km: float
    section_loss_db: float
    section_noise_db: float


def section_feasible(length_km: float, loss_db: float, noise_db: float, policy: BudgetPolicy) -> bool:
    """Mirror :func:`opticrange.impairment.budget.evaluate_section` checks."""

    osnr = policy.launch_osnr_db - max(loss_db, 0.0) * 0.18 - noise_db
    if length_km > policy.max_section_length_km + 1e-9:
        return False
    if loss_db > policy.max_section_loss_db + 1e-9:
        return False
    if osnr + 1e-9 < policy.min_osnr_db:
        return False
    return True


def has_route(
    topology: Topology,
    source: str,
    target: str,
    *,
    max_hops: int,
    forbidden_spans: Iterable[str] = (),
    forbidden_srlgs: Iterable[str] = (),
    forbidden_lineages: Iterable[str] = (),
) -> bool:
    """Hop-limited reachability under the same exclusions as path enumeration."""

    if source not in topology.nodes or target not in topology.nodes:
        raise NoRouteError(f"unknown endpoint {source}->{target}")
    blocked_spans = frozenset(forbidden_spans)
    blocked_srlgs = frozenset(forbidden_srlgs)
    blocked_lineages = frozenset(forbidden_lineages)
    best_hops: dict[str, int] = {source: 0}
    queue: list[str] = [source]
    head = 0
    while head < len(queue):
        node = queue[head]
        head += 1
        hops = best_hops[node]
        if node == target:
            return True
        if hops >= max_hops:
            continue
        for span in topology.outgoing(node):
            if span.id in blocked_spans or span.lineage in blocked_lineages:
                continue
            if span.srlgs & blocked_srlgs:
                continue
            next_hops = hops + 1
            if next_hops < best_hops.get(span.target, max_hops + 1):
                best_hops[span.target] = next_hops
                queue.append(span.target)
    return False


def _monotone_budget_certificate(topology: Topology, policy: BudgetPolicy) -> bool:
    """True when every traversable span worsens all section budget metrics."""

    for span in topology.spans.values():
        if not span.enabled:
            continue
        _fiber_loss, net_loss, _noise = _span_contribution(span, policy)
        if net_loss < -1e-12:
            return False
    return True


def budget_aware_candidates(
    topology: Topology,
    source: str,
    target: str,
    *,
    limit: int,
    max_hops: int,
    policy: BudgetPolicy,
    forbidden_spans: Iterable[str] = (),
    forbidden_srlgs: Iterable[str] = (),
    forbidden_lineages: Iterable[str] = (),
    capable_nodes: Iterable[str] = (),
    allow_regeneration: bool = False,
    span_filter: Callable[[FiberSpan], bool] | None = None,
    counters: SearchCounters | None = None,
) -> Iterator[PathCandidate]:
    """Yield canonical-order candidate paths with budget-safe branch pruning.

    The ordering key of every heap entry is exactly the one used by
    :func:`enumerate_paths`: ``(cumulative length, hop count, span id tuple)``.
    Each prefix carries the open section's accumulated budget metrics; branches
    that cannot recover are pruned before they are expanded further.  The
    generator is lazy: callers stop consuming as soon as a candidate is
    accepted.
    """

    if limit < 1 or max_hops < 1:
        raise ValidationError("path limit and max_hops must be positive")
    if source not in topology.nodes or target not in topology.nodes:
        raise NoRouteError(f"unknown endpoint {source}->{target}")

    if counters is None:
        counters = SearchCounters()
    blocked_spans = frozenset(forbidden_spans)
    blocked_srlgs = frozenset(forbidden_srlgs)
    blocked_lineages = frozenset(forbidden_lineages)
    capable = frozenset(capable_nodes)
    monotone = _monotone_budget_certificate(topology, policy)
    counters.monotone_budget = monotone

    sequence = 0
    initial = _SearchState(source, frozenset({source}), 0.0, 0.0, 0.0)
    # Heap tuple mirrors enumerate_paths ordering; ``sequence`` only breaks
    # ties for the impossible case of two entries with identical path keys.
    heap: list[tuple[float, int, tuple[str, ...], int, _SearchState]] = [
        (0.0, 0, (), sequence, initial)
    ]
    sequence += 1
    emitted = 0

    while heap:
        path_length, hops, span_ids, _order, state = heapq.heappop(heap)
        counters.expanded_states += 1

        if state.node == target:
            candidate = _candidate(topology, source, target, span_ids)
            counters.candidates_emitted += 1
            emitted += 1
            yield candidate
            if emitted >= limit:
                return
            continue

        if hops >= max_hops:
            continue

        for span in topology.outgoing(state.node):
            if span.id in blocked_spans or span.lineage in blocked_lineages:
                continue
            if span.srlgs & blocked_srlgs:
                continue
            if span.target in state.visited:
                continue
            if span_filter is not None and not span_filter(span):
                continue

            next_ids = (*span_ids, span.id)
            section_length = state.section_length_km + span.length_km
            _fiber_loss, net_loss, noise_added = _span_contribution(span, policy)
            section_loss = state.section_loss_db + net_loss
            section_noise = state.section_noise_db + noise_added
            feasible = section_feasible(section_length, section_loss, section_noise, policy)

            # Length is monotone for every legal span: an overflowing open
            # section can never be closed (at the current node or later).
            if section_length > policy.max_section_length_km + 1e-9:
                counters.length_pruned += 1
                counters.budget_pruned += 1
                continue

            # Under the monotone certificate the other predicates only worsen
            # as the section grows, so this specific section history is dead.
            if monotone and not feasible:
                counters.budget_pruned += 1
                continue

            child = _SearchState(
                span.target,
                state.visited | {span.target},
                section_length,
                section_loss,
                section_noise,
            )
            if allow_regeneration and feasible and span.target in capable:
                # Regenerate at this capable node: the section just traversed
                # is feasible, so close it and start a fresh transparent
                # section.  The alternative "keep extending without a
                # regenerator" history is unnecessary for discovery: the
                # authoritative minimum-regenerator split is recomputed for
                # every emitted complete path.
                child = replace(child, section_length_km=0.0, section_loss_db=0.0,
                                section_noise_db=0.0)

            heapq.heappush(
                heap,
                (path_length + span.length_km, hops + 1, next_ids, sequence, child),
            )
            sequence += 1
