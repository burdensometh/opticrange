"""Deterministic simple-path enumeration for a directed multigraph."""

from __future__ import annotations

from dataclasses import dataclass
import heapq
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
