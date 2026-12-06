"""Fiber maintenance split: one occupied span becomes two serial spans.

A maintenance event divides a single physical fiber into two serial
segments without changing the physical lineage.  Both replacement spans
therefore carry the same ``physical_lineage`` as the original, which keeps
primary/backup isolation semantics lineage-based after the cut.

The split is accepted only when every replacement span:

* connects end-to-end through the new maintenance node (endpoint continuity);
* exposes slot bands that cover every band the original span offered
  (spectrum/band coverage);
* recomputes to a loss model whose two pieces remain a valid transparent
  replacement for the original segment (loss recomputation feasibility).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..codec import digest
from ..errors import SplitPreconditionFailed, ValidationError
from .model import FiberSpan, Node, Topology, TopologyChange


@dataclass(frozen=True, slots=True)
class SpanSplit:
    """Authoritative description of a one-into-two maintenance split."""

    span_id: str
    maintenance_node: str
    first_span_id: str
    second_span_id: str
    first_length_km: float
    second_length_km: float
    first_connector_loss_db: float = 0.0
    second_connector_loss_db: float = 0.0
    first_amplifier_gain_db: float | None = None
    second_amplifier_gain_db: float | None = None
    first_amplifier_noise_db: float = 0.0
    second_amplifier_noise_db: float = 0.0
    regeneration_capable: bool = False

    def __post_init__(self) -> None:
        identifiers = (self.span_id, self.maintenance_node, self.first_span_id, self.second_span_id)
        if any(not item or item.strip() != item for item in identifiers):
            raise ValidationError("split identifiers must be non-empty trimmed strings")
        if self.first_span_id == self.second_span_id:
            raise ValidationError("the two replacement spans must have distinct ids")
        if self.first_length_km <= 0 or self.second_length_km <= 0:
            raise ValidationError("replacement span lengths must be positive")
        if self.first_connector_loss_db < 0 or self.second_connector_loss_db < 0:
            raise ValidationError("replacement connector losses cannot be negative")
        if self.first_amplifier_noise_db < 0 or self.second_amplifier_noise_db < 0:
            raise ValidationError("replacement amplifier noise cannot be negative")

    @property
    def new_span_ids(self) -> tuple[str, str]:
        return (self.first_span_id, self.second_span_id)

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "maintenance_node": self.maintenance_node,
            "first_span_id": self.first_span_id,
            "second_span_id": self.second_span_id,
            "first_length_km": self.first_length_km,
            "second_length_km": self.second_length_km,
            "first_connector_loss_db": self.first_connector_loss_db,
            "second_connector_loss_db": self.second_connector_loss_db,
            "first_amplifier_gain_db": self.first_amplifier_gain_db,
            "second_amplifier_gain_db": self.second_amplifier_gain_db,
            "first_amplifier_noise_db": self.first_amplifier_noise_db,
            "second_amplifier_noise_db": self.second_amplifier_noise_db,
            "regeneration_capable": self.regeneration_capable,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SpanSplit":
        def gain(key: str) -> float | None:
            value = raw.get(key)
            return None if value is None else float(value)

        return cls(
            span_id=str(raw["span_id"]),
            maintenance_node=str(raw["maintenance_node"]),
            first_span_id=str(raw["first_span_id"]),
            second_span_id=str(raw["second_span_id"]),
            first_length_km=float(raw["first_length_km"]),
            second_length_km=float(raw["second_length_km"]),
            first_connector_loss_db=float(raw.get("first_connector_loss_db", 0.0)),
            second_connector_loss_db=float(raw.get("second_connector_loss_db", 0.0)),
            first_amplifier_gain_db=gain("first_amplifier_gain_db"),
            second_amplifier_gain_db=gain("second_amplifier_gain_db"),
            first_amplifier_noise_db=float(raw.get("first_amplifier_noise_db", 0.0)),
            second_amplifier_noise_db=float(raw.get("second_amplifier_noise_db", 0.0)),
            regeneration_capable=bool(raw.get("regeneration_capable", False)),
        )


@dataclass(frozen=True, slots=True)
class SpanSplitResult:
    split: SpanSplit
    before_topology: Topology
    after_topology: Topology
    change: TopologyChange
    first_span: FiberSpan
    second_span: FiberSpan

    @property
    def lineage(self) -> str:
        return self.first_span.lineage

    def to_dict(self) -> dict[str, object]:
        return {
            "split": self.split.to_dict(),
            "lineage": self.lineage,
            "before_revision": self.change.before_revision,
            "after_revision": self.change.after_revision,
            "removed_spans": sorted(self.change.removed_spans),
            "changed_spans": sorted(self.change.changed_spans),
            "first_span": self.first_span.to_dict(),
            "second_span": self.second_span.to_dict(),
        }


def _band_covers(
    outer: tuple[tuple[int, int], ...], inner: tuple[tuple[int, int], ...]
) -> bool:
    covered = tuple(sorted(inner))
    for start, end in covered:
        if not any(band_start <= start and end <= band_end for band_start, band_end in outer):
            return False
    return True


def build_split_spans(topology: Topology, split: SpanSplit) -> tuple[FiberSpan, FiberSpan]:
    """Validate preconditions and construct the two lineage-preserving spans."""

    original = topology.spans.get(split.span_id)
    if original is None:
        raise SplitPreconditionFailed(f"cannot split unknown span {split.span_id}")
    if not original.enabled:
        raise SplitPreconditionFailed(f"cannot split disabled span {split.span_id}")
    if split.maintenance_node in topology.nodes:
        existing = topology.nodes[split.maintenance_node]
        if existing.id in {original.source, original.target}:
            raise SplitPreconditionFailed("maintenance node must be internal to the split span")
    for identifier in split.new_span_ids:
        if identifier in topology.spans:
            raise SplitPreconditionFailed(f"replacement span id {identifier} already exists")
        if identifier == split.span_id:
            raise SplitPreconditionFailed("replacement span ids must differ from the retired span id")

    lineage = original.lineage
    common = dict(
        attenuation_db_per_km=original.attenuation_db_per_km,
        srlgs=original.srlgs,
        enabled=True,
        slot_bands=original.slot_bands,
        physical_lineage=lineage,
    )
    first = FiberSpan(
        id=split.first_span_id,
        source=original.source,
        target=split.maintenance_node,
        length_km=split.first_length_km,
        connector_loss_db=split.first_connector_loss_db,
        amplifier_gain_db=(
            original.amplifier_gain_db
            if split.first_amplifier_gain_db is None
            else split.first_amplifier_gain_db
        ),
        amplifier_noise_db=split.first_amplifier_noise_db,
        revision=1,
        **common,
    )
    second = FiberSpan(
        id=split.second_span_id,
        source=split.maintenance_node,
        target=original.target,
        length_km=split.second_length_km,
        connector_loss_db=split.second_connector_loss_db,
        amplifier_gain_db=(
            original.amplifier_gain_db
            if split.second_amplifier_gain_db is None
            else split.second_amplifier_gain_db
        ),
        amplifier_noise_db=split.second_amplifier_noise_db,
        revision=1,
        **common,
    )

    # Endpoint continuity: the pieces must chain source -> node -> target.
    if first.source != original.source or first.target != split.maintenance_node:
        raise SplitPreconditionFailed("first replacement span is not endpoint-continuous")
    if second.source != split.maintenance_node or second.target != original.target:
        raise SplitPreconditionFailed("second replacement span is not endpoint-continuous")

    # Band coverage: every original band must remain available on both pieces.
    if not _band_covers(first.slot_bands, original.slot_bands):
        raise SplitPreconditionFailed("first replacement span does not cover the original slot bands")
    if not _band_covers(second.slot_bands, original.slot_bands):
        raise SplitPreconditionFailed("second replacement span does not cover the original slot bands")

    # Loss recomputation feasibility: the serial pieces must not make the
    # transparent segment worse than the original under its own raw-loss model.
    combined_length = first.length_km + second.length_km
    if combined_length <= 0:
        raise SplitPreconditionFailed("combined replacement length must be positive")
    if first.raw_loss_db + second.raw_loss_db > original.raw_loss_db + 1e-9:
        raise SplitPreconditionFailed(
            "replacement spans recompute to a higher raw loss than the original span"
        )
    return first, second


def apply_span_split(topology: Topology, split: SpanSplit) -> SpanSplitResult:
    """Return a single-revision topology where the span is split in two."""

    # Validates every precondition (unknown span, continuity, bands, loss)
    # before constructing the replacement topology.
    first, second = build_split_spans(topology, split)
    original = topology.spans[split.span_id]
    nodes = dict(topology.nodes)
    if split.maintenance_node not in nodes:
        nodes[split.maintenance_node] = Node(
            split.maintenance_node,
            regeneration_capable=split.regeneration_capable,
        )
    spans = dict(topology.spans)
    del spans[split.span_id]
    spans[first.id] = first
    spans[second.id] = second
    after = Topology(nodes, spans, topology.revision + 1, topology.name)
    change = TopologyChange(
        before_revision=topology.revision,
        after_revision=after.revision,
        changed_spans=frozenset((first.id, second.id)),
        removed_spans=frozenset((split.span_id,)),
        changed_lineages=frozenset((original.lineage,)),
        changed_srlgs=frozenset(original.srlgs),
    )
    return SpanSplitResult(split, topology, after, change, first, second)


def split_identity(split: SpanSplit) -> str:
    """Deterministic identifier for a split request, used for idempotency."""

    return digest(split.to_dict())[:24]
