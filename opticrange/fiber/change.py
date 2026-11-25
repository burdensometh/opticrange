"""Semantic topology diffs that preserve physical lineage."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .model import FiberSpan, Topology, TopologyChange


class SpanChangeKind(str, Enum):
    ADDED = "added"
    REMOVED = "removed"
    ENDPOINT = "endpoint_changed"
    AVAILABILITY = "availability_changed"
    SPECTRUM = "spectrum_changed"
    IMPAIRMENT = "impairment_changed"
    RISK = "risk_changed"
    METADATA = "metadata_changed"


@dataclass(frozen=True, slots=True)
class SpanDifference:
    span_id: str
    kinds: frozenset[SpanChangeKind]
    before_lineage: str | None
    after_lineage: str | None
    before_srlgs: frozenset[str]
    after_srlgs: frozenset[str]

    @property
    def affects_routing(self) -> bool:
        return bool(
            self.kinds
            & {
                SpanChangeKind.ADDED,
                SpanChangeKind.REMOVED,
                SpanChangeKind.ENDPOINT,
                SpanChangeKind.AVAILABILITY,
                SpanChangeKind.SPECTRUM,
            }
        )

    @property
    def affects_budget(self) -> bool:
        return bool(
            self.kinds
            & {
                SpanChangeKind.ADDED,
                SpanChangeKind.REMOVED,
                SpanChangeKind.ENDPOINT,
                SpanChangeKind.AVAILABILITY,
                SpanChangeKind.IMPAIRMENT,
            }
        )

    @property
    def affects_protection(self) -> bool:
        return self.affects_routing or SpanChangeKind.RISK in self.kinds

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "kinds": sorted(item.value for item in self.kinds),
            "before_lineage": self.before_lineage,
            "after_lineage": self.after_lineage,
            "before_srlgs": sorted(self.before_srlgs),
            "after_srlgs": sorted(self.after_srlgs),
            "affects_routing": self.affects_routing,
            "affects_budget": self.affects_budget,
            "affects_protection": self.affects_protection,
        }


@dataclass(frozen=True, slots=True)
class LineageTransition:
    lineage: str
    before_spans: tuple[str, ...]
    after_spans: tuple[str, ...]

    @property
    def kind(self) -> str:
        if not self.before_spans:
            return "introduced"
        if not self.after_spans:
            return "retired"
        if len(self.before_spans) == 1 and len(self.after_spans) > 1:
            return "split"
        if len(self.before_spans) > 1 and len(self.after_spans) == 1:
            return "merged"
        if self.before_spans != self.after_spans:
            return "remapped"
        return "stable"

    def to_dict(self) -> dict[str, object]:
        return {
            "lineage": self.lineage,
            "before_spans": list(self.before_spans),
            "after_spans": list(self.after_spans),
            "kind": self.kind,
        }


@dataclass(frozen=True)
class TopologyDifference:
    before_revision: int
    after_revision: int
    spans: tuple[SpanDifference, ...]
    lineages: tuple[LineageTransition, ...]

    def as_change(self) -> TopologyChange:
        changed = frozenset(item.span_id for item in self.spans if SpanChangeKind.REMOVED not in item.kinds)
        removed = frozenset(item.span_id for item in self.spans if SpanChangeKind.REMOVED in item.kinds)
        lineages = frozenset(
            value
            for item in self.spans
            for value in (item.before_lineage, item.after_lineage)
            if value is not None
        )
        srlgs = frozenset(
            value for item in self.spans for value in item.before_srlgs | item.after_srlgs
        )
        return TopologyChange(
            self.before_revision,
            self.after_revision,
            changed,
            removed,
            lineages,
            srlgs,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "before_revision": self.before_revision,
            "after_revision": self.after_revision,
            "spans": [item.to_dict() for item in self.spans],
            "lineages": [item.to_dict() for item in self.lineages],
        }


def _kinds(before: FiberSpan, after: FiberSpan) -> frozenset[SpanChangeKind]:
    kinds: set[SpanChangeKind] = set()
    if (before.source, before.target) != (after.source, after.target):
        kinds.add(SpanChangeKind.ENDPOINT)
    if before.enabled != after.enabled:
        kinds.add(SpanChangeKind.AVAILABILITY)
    if before.slot_bands != after.slot_bands:
        kinds.add(SpanChangeKind.SPECTRUM)
    if (
        before.length_km,
        before.attenuation_db_per_km,
        before.connector_loss_db,
        before.amplifier_gain_db,
        before.amplifier_noise_db,
    ) != (
        after.length_km,
        after.attenuation_db_per_km,
        after.connector_loss_db,
        after.amplifier_gain_db,
        after.amplifier_noise_db,
    ):
        kinds.add(SpanChangeKind.IMPAIRMENT)
    if before.srlgs != after.srlgs or before.lineage != after.lineage:
        kinds.add(SpanChangeKind.RISK)
    if before.revision != after.revision and not kinds:
        kinds.add(SpanChangeKind.METADATA)
    return frozenset(kinds)


def compare_topologies(before: Topology, after: Topology) -> TopologyDifference:
    differences: list[SpanDifference] = []
    for span_id in sorted(set(before.spans) | set(after.spans)):
        left = before.spans.get(span_id)
        right = after.spans.get(span_id)
        if left is None:
            differences.append(
                SpanDifference(
                    span_id,
                    frozenset({SpanChangeKind.ADDED}),
                    None,
                    right.lineage,
                    frozenset(),
                    right.srlgs,
                )
            )
        elif right is None:
            differences.append(
                SpanDifference(
                    span_id,
                    frozenset({SpanChangeKind.REMOVED}),
                    left.lineage,
                    None,
                    left.srlgs,
                    frozenset(),
                )
            )
        else:
            kinds = _kinds(left, right)
            if kinds:
                differences.append(
                    SpanDifference(
                        span_id,
                        kinds,
                        left.lineage,
                        right.lineage,
                        left.srlgs,
                        right.srlgs,
                    )
                )
    before_lineages: dict[str, list[str]] = {}
    after_lineages: dict[str, list[str]] = {}
    for span in before.spans.values():
        before_lineages.setdefault(span.lineage, []).append(span.id)
    for span in after.spans.values():
        after_lineages.setdefault(span.lineage, []).append(span.id)
    transitions = tuple(
        LineageTransition(
            lineage,
            tuple(sorted(before_lineages.get(lineage, []))),
            tuple(sorted(after_lineages.get(lineage, []))),
        )
        for lineage in sorted(set(before_lineages) | set(after_lineages))
        if sorted(before_lineages.get(lineage, [])) != sorted(after_lineages.get(lineage, []))
    )
    return TopologyDifference(before.revision, after.revision, tuple(differences), transitions)
