"""Versioned topology store and change journal."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping

from ..codec import atomic_write_json, read_json
from ..errors import StalePlan, TopologyError, ValidationError
from .model import FiberSpan, Topology, TopologyChange


@dataclass(frozen=True, slots=True)
class TopologyReceipt:
    before_revision: int
    after_revision: int
    changed_spans: tuple[str, ...]
    removed_spans: tuple[str, ...]
    identity: str


class TopologyStore:
    """Own one topology and preserve the exact revision transition for auditors."""

    def __init__(self, topology: Topology) -> None:
        self._topology = topology
        self._changes: list[TopologyChange] = []

    @property
    def current(self) -> Topology:
        return self._topology

    @property
    def changes(self) -> tuple[TopologyChange, ...]:
        return tuple(self._changes)

    def apply(
        self,
        *,
        expected_revision: int,
        updates: Iterable[FiberSpan] = (),
        removals: Iterable[str] = (),
    ) -> TopologyReceipt:
        if expected_revision != self._topology.revision:
            raise StalePlan(
                f"topology revision changed: expected {expected_revision}, actual {self._topology.revision}"
            )
        next_topology, change = self._topology.replace_spans(updates, removals)
        self._topology = next_topology
        self._changes.append(change)
        return TopologyReceipt(
            change.before_revision,
            change.after_revision,
            tuple(sorted(change.changed_spans)),
            tuple(sorted(change.removed_spans)),
            next_topology.identity,
        )

    def disable(self, span_id: str, *, expected_revision: int) -> TopologyReceipt:
        try:
            span = self._topology.spans[span_id]
        except KeyError as exc:
            raise TopologyError(f"unknown span {span_id}") from exc
        return self.apply(expected_revision=expected_revision, updates=[span.changed(enabled=False)])

    def enable(self, span_id: str, *, expected_revision: int) -> TopologyReceipt:
        try:
            span = self._topology.spans[span_id]
        except KeyError as exc:
            raise TopologyError(f"unknown span {span_id}") from exc
        return self.apply(expected_revision=expected_revision, updates=[span.changed(enabled=True)])

    def affected_since(self, revision: int) -> TopologyChange:
        if revision < 1 or revision > self._topology.revision:
            raise ValidationError("revision is outside topology history")
        if revision == self._topology.revision:
            return TopologyChange(revision, revision, frozenset())
        selected = [change for change in self._changes if change.after_revision > revision]
        if not selected or selected[0].before_revision > revision:
            raise ValidationError("requested topology history is not retained")
        return TopologyChange(
            before_revision=revision,
            after_revision=self._topology.revision,
            changed_spans=frozenset().union(*(item.changed_spans for item in selected)),
            removed_spans=frozenset().union(*(item.removed_spans for item in selected)),
            changed_lineages=frozenset().union(*(item.changed_lineages for item in selected)),
            changed_srlgs=frozenset().union(*(item.changed_srlgs for item in selected)),
        )

    def save(self, path: str | Path) -> None:
        atomic_write_json(
            path,
            {
                "format": "opticrange-topology-store-v1",
                "topology": self._topology.to_dict(),
                "changes": [
                    {
                        "before_revision": item.before_revision,
                        "after_revision": item.after_revision,
                        "changed_spans": sorted(item.changed_spans),
                        "removed_spans": sorted(item.removed_spans),
                        "changed_lineages": sorted(item.changed_lineages),
                        "changed_srlgs": sorted(item.changed_srlgs),
                    }
                    for item in self._changes
                ],
            },
        )

    @classmethod
    def load(cls, path: str | Path) -> "TopologyStore":
        raw = read_json(path)
        if not isinstance(raw, Mapping) or raw.get("format") != "opticrange-topology-store-v1":
            raise ValidationError("unsupported topology store format")
        topology_raw = raw.get("topology")
        if not isinstance(topology_raw, Mapping):
            raise ValidationError("topology store is missing topology")
        store = cls(Topology.from_dict(topology_raw))
        for item in raw.get("changes", []):
            store._changes.append(
                TopologyChange(
                    int(item["before_revision"]),
                    int(item["after_revision"]),
                    frozenset(str(value) for value in item.get("changed_spans", [])),
                    frozenset(str(value) for value in item.get("removed_spans", [])),
                    frozenset(str(value) for value in item.get("changed_lineages", [])),
                    frozenset(str(value) for value in item.get("changed_srlgs", [])),
                )
            )
        return store
