"""Reverse indexes from physical resources to active services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..fiber import TopologyChange
from ..reservation import ReservationRecord


@dataclass(frozen=True, slots=True)
class ImpactReason:
    service_id: str
    generation: int
    role: str
    kind: str
    resource: str

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "role": self.role,
            "kind": self.kind,
            "resource": self.resource,
        }


class ImpactIndex:
    def __init__(self, records: Iterable[ReservationRecord]) -> None:
        self._spans: dict[str, set[tuple[str, int, str]]] = {}
        self._lineages: dict[str, set[tuple[str, int, str]]] = {}
        self._srlgs: dict[str, set[tuple[str, int, str]]] = {}
        self._regenerators: dict[str, set[tuple[str, int, str]]] = {}
        for record in records:
            if not record.active:
                continue
            for label, plan in record.labeled_plans():
                key = (record.service_id, record.generation, label)
                for span_id in plan.span_ids:
                    self._spans.setdefault(span_id, set()).add(key)
                for section in plan.sections:
                    for span_budget in section.proof.span_budgets:
                        self._spans.setdefault(span_budget.span_id, set()).add(key)
                for node in plan.regeneration_nodes:
                    self._regenerators.setdefault(node, set()).add(key)

    def add_topology_semantics(self, records: Iterable[ReservationRecord], topology: object) -> None:
        spans = getattr(topology, "spans")
        for record in records:
            if not record.active:
                continue
            for label, plan in record.labeled_plans():
                key = (record.service_id, record.generation, label)
                for span_id in plan.span_ids:
                    span = spans.get(span_id)
                    if span is None:
                        continue
                    self._lineages.setdefault(span.lineage, set()).add(key)
                    for srlg in span.srlgs:
                        self._srlgs.setdefault(srlg, set()).add(key)

    def topology_change(self, change: TopologyChange) -> tuple[ImpactReason, ...]:
        reasons: set[ImpactReason] = set()
        for resource in sorted(change.changed_spans | change.removed_spans):
            for service, generation, role in self._spans.get(resource, set()):
                reasons.add(ImpactReason(service, generation, role, "span", resource))
        for resource in sorted(change.changed_lineages):
            for service, generation, role in self._lineages.get(resource, set()):
                reasons.add(ImpactReason(service, generation, role, "lineage", resource))
        for resource in sorted(change.changed_srlgs):
            for service, generation, role in self._srlgs.get(resource, set()):
                reasons.add(ImpactReason(service, generation, role, "srlg", resource))
        return tuple(sorted(reasons, key=lambda item: (item.service_id, item.generation, item.role, item.kind, item.resource)))

    def regenerator_change(self, nodes: Iterable[str]) -> tuple[ImpactReason, ...]:
        reasons: list[ImpactReason] = []
        for resource in sorted(set(nodes)):
            for service, generation, role in sorted(self._regenerators.get(resource, set())):
                reasons.append(ImpactReason(service, generation, role, "regenerator", resource))
        return tuple(reasons)
