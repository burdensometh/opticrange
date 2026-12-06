"""Deterministic simple-path enumeration for a directed multigraph."""

from __future__ import annotations

from dataclasses import dataclass
import heapq
from itertools import product
from typing import Callable, Iterable

from ..errors import NoRouteError, ValidationError
from .model import FiberSpan, Topology


@dataclass(frozen=True, slots=True)
class PathCandidate:
    source: str
    target: str
    spans: tuple[str, ...]
    nodes: tuple[str, ...]
    length_km: float
    raw_loss_db: float
    srlgs: frozenset[str]
    lineages: frozenset[str]
    ordinal: int = 0

    @property
    def stable_key(self) -> tuple[float, int, tuple[str, ...]]:
        return (round(self.length_km, 9), len(self.spans), self.spans)

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "target": self.target,
            "spans": list(self.spans),
            "nodes": list(self.nodes),
            "length_km": self.length_km,
            "raw_loss_db": self.raw_loss_db,
            "srlgs": sorted(self.srlgs),
            "lineages": sorted(self.lineages),
            "ordinal": self.ordinal,
        }


def _candidate(topology: Topology, source: str, target: str, span_ids: tuple[str, ...]) -> PathCandidate:
    spans = [topology.spans[item] for item in span_ids]
    nodes = topology.span_path_nodes(span_ids)
    srlgs: set[str] = set()
    lineages: set[str] = set()
    for span in spans:
        srlgs.update(span.srlgs)
        lineages.add(span.lineage)
    return PathCandidate(
        source=source,
        target=target,
        spans=span_ids,
        nodes=nodes,
        length_km=sum(span.length_km for span in spans),
        raw_loss_db=sum(span.raw_loss_db for span in spans),
        srlgs=frozenset(srlgs),
        lineages=frozenset(lineages),
    )


def enumerate_paths(
    topology: Topology,
    source: str,
    target: str,
    *,
    limit: int = 32,
    max_hops: int = 12,
    forbidden_spans: Iterable[str] = (),
    forbidden_srlgs: Iterable[str] = (),
    forbidden_lineages: Iterable[str] = (),
    span_filter: Callable[[FiberSpan], bool] | None = None,
) -> tuple[PathCandidate, ...]:
    """Return shortest deterministic loop-free paths without collapsing parallel spans."""

    if source not in topology.nodes or target not in topology.nodes:
        raise NoRouteError(f"unknown endpoint {source}->{target}")
    if limit < 1 or max_hops < 1:
        raise ValidationError("path limit and max_hops must be positive")
    if source == target:
        return (PathCandidate(source, target, (), (source,), 0, 0, frozenset(), frozenset(), 1),)
    blocked_spans = frozenset(forbidden_spans)
    blocked_srlgs = frozenset(forbidden_srlgs)
    blocked_lineages = frozenset(forbidden_lineages)
    queue: list[tuple[float, int, tuple[str, ...], str, tuple[str, ...], frozenset[str]]] = []
    heapq.heappush(queue, (0.0, 0, (), source, (), frozenset({source})))
    results: list[PathCandidate] = []
    while queue and len(results) < limit:
        length, hops, tie, node, span_ids, visited = heapq.heappop(queue)
        if node == target:
            results.append(_candidate(topology, source, target, span_ids))
            continue
        if hops >= max_hops:
            continue
        for span in topology.outgoing(node):
            if span.id in blocked_spans or span.lineage in blocked_lineages:
                continue
            if span.srlgs & blocked_srlgs:
                continue
            if span.target in visited:
                continue
            if span_filter is not None and not span_filter(span):
                continue
            next_ids = (*span_ids, span.id)
            heapq.heappush(
                queue,
                (
                    length + span.length_km,
                    hops + 1,
                    next_ids,
                    span.target,
                    next_ids,
                    visited | {span.target},
                ),
            )
    return tuple(
        PathCandidate(
            item.source,
            item.target,
            item.spans,
            item.nodes,
            item.length_km,
            item.raw_loss_db,
            item.srlgs,
            item.lineages,
            index,
        )
        for index, item in enumerate(results, 1)
    )


def require_path(*args: object, **kwargs: object) -> PathCandidate:
    candidates = enumerate_paths(*args, **kwargs)
    if not candidates:
        raise NoRouteError("no directed path satisfies the topology exclusions")
    return candidates[0]


def enumerate_waypoint_paths(
    topology: Topology,
    source: str,
    target: str,
    waypoints: Iterable[str],
    *,
    limit: int = 32,
    max_hops: int = 12,
    forbidden_spans: Iterable[str] = (),
    forbidden_srlgs: Iterable[str] = (),
    forbidden_lineages: Iterable[str] = (),
) -> tuple[PathCandidate, ...]:
    """Enumerate loop-free paths that visit ordered relay stations in sequence.

    The route is split into consecutive legs ``source -> w0 -> w1 -> ... ->
    target``. Each leg is a simple path; concatenated legs are retained only
    when the full route is loop-free, so a relay detour cannot silently revisit
    a node. Ordering is intrinsic: the second leg cannot start before the first
    relay station is reached.
    """

    checkpoints = (source, *waypoints, target)
    if any(node not in topology.nodes for node in checkpoints):
        raise NoRouteError(f"unknown endpoint or relay on route {source}->{target}")
    if limit < 1 or max_hops < 1:
        raise ValidationError("path limit and max_hops must be positive")
    if not waypoints:
        return enumerate_paths(
            topology,
            source,
            target,
            limit=limit,
            max_hops=max_hops,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
    # Enumerate a bounded number of simple paths per leg, then keep every
    # loop-free concatenation that fits the global hop budget.
    per_leg_limit = max(limit, 8)
    legs: list[tuple[PathCandidate, ...]] = []
    for leg_source, leg_target in zip(checkpoints, checkpoints[1:]):
        leg_paths = enumerate_paths(
            topology,
            leg_source,
            leg_target,
            limit=per_leg_limit,
            max_hops=max_hops,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        if not leg_paths:
            return ()
        legs.append(leg_paths)
    candidates: dict[tuple[str, ...], PathCandidate] = {}
    seen_nodes: set[str]
    for combination in product(*legs):
        span_ids: tuple[str, ...] = ()
        nodes: tuple[str, ...] = (source,)
        seen_nodes = {source}
        loop_free = True
        for leg in combination:
            # The shared checkpoint node is already present in nodes.
            for span_id in leg.spans:
                span = topology.spans[span_id]
                if span.target in seen_nodes:
                    loop_free = False
                    break
                seen_nodes.add(span.target)
                span_ids = (*span_ids, span_id)
                nodes = (*nodes, span.target)
            if not loop_free:
                break
        if not loop_free or len(span_ids) > max_hops:
            continue
        candidates[span_ids] = _candidate(topology, source, target, span_ids)
    ordered = sorted(candidates.values(), key=lambda item: item.stable_key)[:limit]
    return tuple(
        PathCandidate(
            item.source,
            item.target,
            item.spans,
            item.nodes,
            item.length_km,
            item.raw_loss_db,
            item.srlgs,
            item.lineages,
            index,
        )
        for index, item in enumerate(ordered, 1)
    )
