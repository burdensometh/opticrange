"""Immutable node and fiber-span models."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Iterable, Mapping

from ..codec import digest
from ..errors import TopologyError, ValidationError


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    regeneration_capable: bool = False
    metadata: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not self.id or self.id.strip() != self.id:
            raise ValidationError("node id must be a non-empty trimmed string")
        keys = [key for key, _ in self.metadata]
        if keys != sorted(set(keys)):
            raise ValidationError(f"node {self.id}: metadata keys must be sorted and unique")

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "Node":
        metadata = raw.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise ValidationError("node metadata must be an object")
        return cls(
            id=str(raw.get("id", "")),
            regeneration_capable=bool(raw.get("regeneration_capable", False)),
            metadata=tuple(sorted((str(key), str(value)) for key, value in metadata.items())),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "regeneration_capable": self.regeneration_capable,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class FiberSpan:
    id: str
    source: str
    target: str
    length_km: float
    attenuation_db_per_km: float = 0.22
    connector_loss_db: float = 0.0
    amplifier_gain_db: float = 0.0
    amplifier_noise_db: float = 0.0
    srlgs: frozenset[str] = frozenset()
    enabled: bool = True
    slot_bands: tuple[tuple[int, int], ...] = ((0, 320),)
    physical_lineage: str = ""
    revision: int = 1

    def __post_init__(self) -> None:
        if not self.id or self.id.strip() != self.id:
            raise ValidationError("span id must be a non-empty trimmed string")
        if not self.source or not self.target or self.source == self.target:
            raise ValidationError(f"span {self.id}: endpoints must be distinct")
        if self.length_km <= 0:
            raise ValidationError(f"span {self.id}: length_km must be positive")
        if self.attenuation_db_per_km < 0 or self.connector_loss_db < 0:
            raise ValidationError(f"span {self.id}: losses cannot be negative")
        if self.amplifier_noise_db < 0:
            raise ValidationError(f"span {self.id}: amplifier noise cannot be negative")
        if self.revision < 1:
            raise ValidationError(f"span {self.id}: revision must be positive")
        previous = -1
        for start, end in self.slot_bands:
            if start < 0 or end <= start or start < previous:
                raise ValidationError(f"span {self.id}: slot bands must be ordered, disjoint half-open ranges")
            previous = end

    @property
    def lineage(self) -> str:
        return self.physical_lineage or self.id

    @property
    def raw_loss_db(self) -> float:
        return self.length_km * self.attenuation_db_per_km + self.connector_loss_db - self.amplifier_gain_db

    def supports(self, start: int, end: int) -> bool:
        return any(band_start <= start and end <= band_end for band_start, band_end in self.slot_bands)

    def changed(self, **values: object) -> "FiberSpan":
        values.setdefault("revision", self.revision + 1)
        return replace(self, **values)

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "FiberSpan":
        bands = raw.get("slot_bands", [[0, 320]])
        if not isinstance(bands, list):
            raise ValidationError("slot_bands must be an array")
        return cls(
            id=str(raw.get("id", "")),
            source=str(raw.get("source", "")),
            target=str(raw.get("target", "")),
            length_km=float(raw.get("length_km", 0)),
            attenuation_db_per_km=float(raw.get("attenuation_db_per_km", 0.22)),
            connector_loss_db=float(raw.get("connector_loss_db", 0)),
            amplifier_gain_db=float(raw.get("amplifier_gain_db", 0)),
            amplifier_noise_db=float(raw.get("amplifier_noise_db", 0)),
            srlgs=frozenset(str(value) for value in raw.get("srlgs", [])),
            enabled=bool(raw.get("enabled", True)),
            slot_bands=tuple((int(item[0]), int(item[1])) for item in bands),
            physical_lineage=str(raw.get("physical_lineage", "")),
            revision=int(raw.get("revision", 1)),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "length_km": self.length_km,
            "attenuation_db_per_km": self.attenuation_db_per_km,
            "connector_loss_db": self.connector_loss_db,
            "amplifier_gain_db": self.amplifier_gain_db,
            "amplifier_noise_db": self.amplifier_noise_db,
            "srlgs": sorted(self.srlgs),
            "enabled": self.enabled,
            "slot_bands": [list(item) for item in self.slot_bands],
            "physical_lineage": self.lineage,
            "revision": self.revision,
        }


@dataclass(frozen=True, slots=True)
class TopologyChange:
    before_revision: int
    after_revision: int
    changed_spans: frozenset[str]
    removed_spans: frozenset[str] = frozenset()
    changed_lineages: frozenset[str] = frozenset()
    changed_srlgs: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Topology:
    nodes: Mapping[str, Node]
    spans: Mapping[str, FiberSpan]
    revision: int = 1
    name: str = "network"
    _outgoing: Mapping[str, tuple[str, ...]] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise ValidationError("topology revision must be positive")
        node_map = dict(self.nodes)
        span_map = dict(self.spans)
        if not node_map:
            raise ValidationError("topology requires at least one node")
        for key, node in node_map.items():
            if key != node.id:
                raise ValidationError("node map key must match node id")
        outgoing: dict[str, list[str]] = {node: [] for node in node_map}
        for key, span in span_map.items():
            if key != span.id:
                raise ValidationError("span map key must match span id")
            if span.source not in node_map or span.target not in node_map:
                raise ValidationError(f"span {span.id}: unknown endpoint")
            outgoing[span.source].append(span.id)
        normalized = {key: tuple(sorted(values)) for key, values in outgoing.items()}
        object.__setattr__(self, "nodes", node_map)
        object.__setattr__(self, "spans", span_map)
        object.__setattr__(self, "_outgoing", normalized)

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def outgoing(self, node_id: str, *, enabled_only: bool = True) -> tuple[FiberSpan, ...]:
        if node_id not in self.nodes:
            raise TopologyError(f"unknown node {node_id}")
        spans = tuple(self.spans[item] for item in self._outgoing[node_id])
        if enabled_only:
            spans = tuple(span for span in spans if span.enabled)
        return spans

    def span_path_nodes(self, span_ids: Iterable[str]) -> tuple[str, ...]:
        identifiers = tuple(span_ids)
        if not identifiers:
            return ()
        try:
            spans = [self.spans[item] for item in identifiers]
        except KeyError as exc:
            raise TopologyError(f"unknown span {exc.args[0]}") from exc
        for left, right in zip(spans, spans[1:]):
            if left.target != right.source:
                raise TopologyError(f"disconnected span sequence at {left.id}/{right.id}")
        return (spans[0].source, *(span.target for span in spans))

    def verify_path(self, span_ids: Iterable[str], source: str, target: str) -> tuple[FiberSpan, ...]:
        identifiers = tuple(span_ids)
        if not identifiers:
            if source == target:
                return ()
            raise TopologyError("non-local path cannot be empty")
        nodes = self.span_path_nodes(identifiers)
        if nodes[0] != source or nodes[-1] != target:
            raise TopologyError(f"path endpoints {nodes[0]}->{nodes[-1]} do not match {source}->{target}")
        spans = tuple(self.spans[item] for item in identifiers)
        disabled = [span.id for span in spans if not span.enabled]
        if disabled:
            raise TopologyError(f"path uses disabled spans: {', '.join(disabled)}")
        return spans

    def risk_set(self, span_ids: Iterable[str]) -> frozenset[str]:
        values: set[str] = set()
        for identifier in span_ids:
            span = self.spans[identifier]
            values.add("span:" + span.id)
            values.add("lineage:" + span.lineage)
            values.update("srlg:" + item for item in span.srlgs)
        return frozenset(values)

    def replace_spans(
        self,
        updates: Iterable[FiberSpan] = (),
        removals: Iterable[str] = (),
    ) -> tuple["Topology", TopologyChange]:
        spans = dict(self.spans)
        changed: set[str] = set()
        removed: set[str] = set()
        lineages: set[str] = set()
        srlgs: set[str] = set()
        for identifier in removals:
            if identifier not in spans:
                raise TopologyError(f"cannot remove unknown span {identifier}")
            previous = spans.pop(identifier)
            removed.add(identifier)
            lineages.add(previous.lineage)
            srlgs.update(previous.srlgs)
        for span in updates:
            previous = spans.get(span.id)
            if previous is not None:
                lineages.add(previous.lineage)
                srlgs.update(previous.srlgs)
            if span.source not in self.nodes or span.target not in self.nodes:
                raise TopologyError(f"span {span.id}: unknown endpoint")
            spans[span.id] = span
            changed.add(span.id)
            lineages.add(span.lineage)
            srlgs.update(span.srlgs)
        next_topology = Topology(self.nodes, spans, self.revision + 1, self.name)
        change = TopologyChange(
            before_revision=self.revision,
            after_revision=next_topology.revision,
            changed_spans=frozenset(changed),
            removed_spans=frozenset(removed),
            changed_lineages=frozenset(lineages),
            changed_srlgs=frozenset(srlgs),
        )
        return next_topology, change

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "Topology":
        node_values = raw.get("nodes", [])
        span_values = raw.get("spans", [])
        if not isinstance(node_values, list) or not isinstance(span_values, list):
            raise ValidationError("topology nodes and spans must be arrays")
        nodes = [Node.from_dict(item) for item in node_values]
        spans = [FiberSpan.from_dict(item) for item in span_values]
        if len({node.id for node in nodes}) != len(nodes):
            raise ValidationError("duplicate node id")
        if len({span.id for span in spans}) != len(spans):
            raise ValidationError("duplicate span id")
        return cls(
            {node.id: node for node in nodes},
            {span.id: span for span in spans},
            int(raw.get("revision", 1)),
            str(raw.get("name", "network")),
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-topology-v1",
            "name": self.name,
            "revision": self.revision,
            "nodes": [self.nodes[key].to_dict() for key in sorted(self.nodes)],
            "spans": [self.spans[key].to_dict() for key in sorted(self.spans)],
        }
