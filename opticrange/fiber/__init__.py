"""Directed optical topology."""

from .model import FiberSpan, Node, Topology, TopologyChange
from .paths import PathCandidate, enumerate_paths
from .store import TopologyStore
from .change import SpanChangeKind, SpanDifference, TopologyDifference, compare_topologies
from .split import SpanSplit, SpanSplitResult, apply_span_split, build_split_spans, split_identity

__all__ = [
    "FiberSpan", "Node", "Topology", "TopologyChange", "PathCandidate", "enumerate_paths",
    "TopologyStore", "SpanChangeKind", "SpanDifference", "TopologyDifference", "compare_topologies",
    "SpanSplit", "SpanSplitResult", "apply_span_split", "build_split_spans", "split_identity",
]
