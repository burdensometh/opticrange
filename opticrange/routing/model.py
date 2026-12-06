"""Planner inputs, outputs and pinned resource identities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError
from ..impairment import PathProof, SectionProof
from ..spectrum import SlotRange
from ..temporal import TimeWindow


@dataclass(frozen=True, slots=True, init=False)
class Demand:
    id: str
    source: str
    target: str
    payload_slots: int
    guard_slots: int = 1
    alignment: int = 1
    allow_regeneration: bool = False
    regenerator_capability: str = "default"
    protection: str = "none"
    max_hops: int = 12
    candidate_limit: int = 32
    metadata: tuple[tuple[str, str], ...] = ()
    time_window: TimeWindow | None = None

    def __init__(
        self,
        id: str,
        source: str,
        target: str,
        payload_slots: int,
        guard_slots: int = 1,
        alignment: int = 1,
        allow_regeneration: bool = False,
        regenerator_capability: str = "default",
        protection: str = "none",
        max_hops: int = 12,
        candidate_limit: int = 32,
        metadata: tuple[tuple[str, str], ...] = (),
        time_window: TimeWindow | Mapping[str, object] | list[int] | tuple[int, ...] | None = None,
        window: TimeWindow | Mapping[str, object] | list[int] | tuple[int, ...] | None = None,
        time_range: TimeWindow | Mapping[str, object] | list[int] | tuple[int, ...] | None = None,
        time: TimeWindow | Mapping[str, object] | list[int] | tuple[int, ...] | None = None,
        schedule: TimeWindow | Mapping[str, object] | list[int] | tuple[int, ...] | None = None,
    ) -> None:
        resolved = time_window if time_window is not None else (
            window if window is not None else (
                time_range if time_range is not None else (time if time is not None else schedule)
            )
        )
        object.__setattr__(self, "id", id)
        object.__setattr__(self, "source", source)
        object.__setattr__(self, "target", target)
        object.__setattr__(self, "payload_slots", payload_slots)
        object.__setattr__(self, "guard_slots", guard_slots)
        object.__setattr__(self, "alignment", alignment)
        object.__setattr__(self, "allow_regeneration", allow_regeneration)
        object.__setattr__(self, "regenerator_capability", regenerator_capability)
        object.__setattr__(self, "protection", protection)
        object.__setattr__(self, "max_hops", max_hops)
        object.__setattr__(self, "candidate_limit", candidate_limit)
        object.__setattr__(self, "metadata", tuple(metadata))
        object.__setattr__(self, "time_window", TimeWindow.coerce(resolved))
        self.__post_init__()

    @property
    def window(self) -> TimeWindow | None:
        """Alias for :attr:`time_window`."""
        return self.time_window

    def __post_init__(self) -> None:
        if not self.id or not self.source or not self.target:
            raise ValidationError("demand id and endpoints cannot be empty")
        if self.source == self.target:
            raise ValidationError("demand endpoints must be distinct")
        if self.payload_slots < 1 or self.guard_slots < 0 or self.alignment < 1:
            raise ValidationError("invalid payload, guard or alignment")
        if self.protection not in {"none", "link", "srlg"}:
            raise ValidationError("protection must be none, link or srlg")
        if self.max_hops < 1 or self.candidate_limit < 1:
            raise ValidationError("path limits must be positive")
        keys = [key for key, _ in self.metadata]
        if keys != sorted(set(keys)):
            raise ValidationError("demand metadata keys must be sorted and unique")

    @property
    def occupied_slots(self) -> int:
        return self.payload_slots + 2 * self.guard_slots

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        window = self.time_window.to_dict() if self.time_window is not None else None
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "payload_slots": self.payload_slots,
            "guard_slots": self.guard_slots,
            "alignment": self.alignment,
            "allow_regeneration": self.allow_regeneration,
            "regenerator_capability": self.regenerator_capability,
            "protection": self.protection,
            "max_hops": self.max_hops,
            "candidate_limit": self.candidate_limit,
            "metadata": dict(self.metadata),
            "time_window": window,
            "window": window,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "Demand":
        metadata = raw.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise ValidationError("demand metadata must be an object")
        window_raw = raw.get("time_window", raw.get("window", raw.get("time_range")))
        return cls(
            id=str(raw.get("id", "")),
            source=str(raw.get("source", "")),
            target=str(raw.get("target", "")),
            payload_slots=int(raw.get("payload_slots", 0)),
            guard_slots=int(raw.get("guard_slots", 1)),
            alignment=int(raw.get("alignment", 1)),
            allow_regeneration=bool(raw.get("allow_regeneration", False)),
            regenerator_capability=str(raw.get("regenerator_capability", "default")),
            protection=str(raw.get("protection", "none")),
            max_hops=int(raw.get("max_hops", 12)),
            candidate_limit=int(raw.get("candidate_limit", 32)),
            metadata=tuple(sorted((str(key), str(value)) for key, value in metadata.items())),
            time_window=TimeWindow.coerce(window_raw),
        )


@dataclass(frozen=True, slots=True)
class PlanSection:
    index: int
    source: str
    target: str
    span_ids: tuple[str, ...]
    occupied: SlotRange
    payload: SlotRange
    proof: SectionProof
    regeneration_at_end: bool = False

    def __post_init__(self) -> None:
        if self.index < 0 or not self.span_ids:
            raise ValidationError("plan section requires a non-negative index and spans")
        if not self.occupied.contains(self.payload):
            raise ValidationError("section occupied range must contain payload")
        if tuple(self.proof.span_ids) != self.span_ids:
            raise ValidationError("section budget proof does not match span sequence")

    def to_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "source": self.source,
            "target": self.target,
            "span_ids": list(self.span_ids),
            "occupied": self.occupied.to_list(),
            "payload": self.payload.to_list(),
            "proof": self.proof.to_dict(),
            "regeneration_at_end": self.regeneration_at_end,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "PlanSection":
        return cls(
            index=int(raw["index"]),
            source=str(raw["source"]),
            target=str(raw["target"]),
            span_ids=tuple(str(item) for item in raw["span_ids"]),
            occupied=SlotRange.parse(raw["occupied"]),
            payload=SlotRange.parse(raw["payload"]),
            proof=SectionProof.from_dict(raw["proof"]),
            regeneration_at_end=bool(raw.get("regeneration_at_end", False)),
        )


@dataclass(frozen=True, slots=True)
class SearchStats:
    candidate_paths: int = 0
    rejected_topology: int = 0
    rejected_budget: int = 0
    rejected_spectrum: int = 0
    interval_scans: int = 0
    expanded_states: int = 0

    def merge(self, other: "SearchStats") -> "SearchStats":
        return SearchStats(
            self.candidate_paths + other.candidate_paths,
            self.rejected_topology + other.rejected_topology,
            self.rejected_budget + other.rejected_budget,
            self.rejected_spectrum + other.rejected_spectrum,
            self.interval_scans + other.interval_scans,
            self.expanded_states + other.expanded_states,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "candidate_paths": self.candidate_paths,
            "rejected_topology": self.rejected_topology,
            "rejected_budget": self.rejected_budget,
            "rejected_spectrum": self.rejected_spectrum,
            "interval_scans": self.interval_scans,
            "expanded_states": self.expanded_states,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SearchStats":
        return cls(
            int(raw.get("candidate_paths", 0)),
            int(raw.get("rejected_topology", 0)),
            int(raw.get("rejected_budget", 0)),
            int(raw.get("rejected_spectrum", 0)),
            int(raw.get("interval_scans", 0)),
            int(raw.get("expanded_states", 0)),
        )


@dataclass(frozen=True)
class LightpathPlan:
    demand: Demand
    role: str
    span_ids: tuple[str, ...]
    node_ids: tuple[str, ...]
    sections: tuple[PlanSection, ...]
    proof: PathProof
    topology_revision: int
    topology_identity: str
    spectrum_revision: int
    spectrum_identity: str
    regenerator_revision: int
    regenerator_identity: str
    budget_policy_identity: str
    stats: SearchStats
    explanation: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.role not in {"working", "protection"}:
            raise ValidationError("plan role must be working or protection")
        if not self.span_ids or not self.sections:
            raise ValidationError("lightpath plan cannot be empty")
        flattened = tuple(span for section in self.sections for span in section.span_ids)
        if flattened != self.span_ids:
            raise ValidationError("plan sections do not reconstruct the span path")
        if self.node_ids[0] != self.demand.source or self.node_ids[-1] != self.demand.target:
            raise ValidationError("plan endpoints do not match demand")
        if not self.proof.feasible:
            raise ValidationError("cannot construct a plan from an infeasible proof")

    @property
    def regeneration_nodes(self) -> tuple[str, ...]:
        return self.proof.regeneration_nodes

    @property
    def identity(self) -> str:
        return digest(self.to_dict(include_identity=False))

    @property
    def occupied_width(self) -> int:
        return self.demand.occupied_slots

    def all_claims(self) -> tuple[tuple[str, SlotRange, SlotRange], ...]:
        result: list[tuple[str, SlotRange, SlotRange]] = []
        for section in self.sections:
            result.extend((span, section.occupied, section.payload) for span in section.span_ids)
        return tuple(result)

    def to_dict(self, *, include_identity: bool = True) -> dict[str, object]:
        value: dict[str, object] = {
            "demand": self.demand.to_dict(),
            "role": self.role,
            "span_ids": list(self.span_ids),
            "node_ids": list(self.node_ids),
            "sections": [item.to_dict() for item in self.sections],
            "proof": self.proof.to_dict(),
            "topology_revision": self.topology_revision,
            "topology_identity": self.topology_identity,
            "spectrum_revision": self.spectrum_revision,
            "spectrum_identity": self.spectrum_identity,
            "regenerator_revision": self.regenerator_revision,
            "regenerator_identity": self.regenerator_identity,
            "budget_policy_identity": self.budget_policy_identity,
            "stats": self.stats.to_dict(),
            "explanation": list(self.explanation),
        }
        if include_identity:
            value["identity"] = digest(value)
        return value

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "LightpathPlan":
        return cls(
            demand=Demand.from_dict(raw["demand"]),
            role=str(raw["role"]),
            span_ids=tuple(str(item) for item in raw["span_ids"]),
            node_ids=tuple(str(item) for item in raw["node_ids"]),
            sections=tuple(PlanSection.from_dict(item) for item in raw["sections"]),
            proof=PathProof.from_dict(raw["proof"]),
            topology_revision=int(raw["topology_revision"]),
            topology_identity=str(raw["topology_identity"]),
            spectrum_revision=int(raw["spectrum_revision"]),
            spectrum_identity=str(raw["spectrum_identity"]),
            regenerator_revision=int(raw["regenerator_revision"]),
            regenerator_identity=str(raw["regenerator_identity"]),
            budget_policy_identity=str(raw["budget_policy_identity"]),
            stats=SearchStats.from_dict(raw.get("stats", {})),
            explanation=tuple(str(item) for item in raw.get("explanation", [])),
        )


@dataclass(frozen=True, slots=True)
class PlanPair:
    working: LightpathPlan
    protection: LightpathPlan
    separation: str

    def __post_init__(self) -> None:
        if self.working.demand.id != self.protection.demand.id:
            raise ValidationError("protected plans must belong to the same demand")
        if self.working.role != "working" or self.protection.role != "protection":
            raise ValidationError("protected pair roles are invalid")
        if self.separation not in {"link", "srlg"}:
            raise ValidationError("protected pair separation must be link or srlg")

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "working": self.working.to_dict(),
            "protection": self.protection.to_dict(),
            "separation": self.separation,
        }
