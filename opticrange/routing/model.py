"""Planner inputs, outputs and pinned resource identities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError
from ..impairment import PathProof, SectionProof
from ..spectrum import SlotRange


@dataclass(frozen=True, slots=True)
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
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "Demand":
        metadata = raw.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise ValidationError("demand metadata must be an object")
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
        )


@dataclass(frozen=True, slots=True)
class BidirectionalDemand:
    """One service contract whose two directions are planned independently.

    Both directions share the demand id so that every spectrum and
    regenerator claim of the service belongs to one owner and one
    generation. The forward direction runs source->target; the reverse
    direction runs target->source and may select different spans and
    slot intervals.
    """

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

    def __post_init__(self) -> None:
        self.forward_demand()  # reuses Demand validation for every field

    def _direction(self, source: str, target: str) -> Demand:
        return Demand(
            id=self.id,
            source=source,
            target=target,
            payload_slots=self.payload_slots,
            guard_slots=self.guard_slots,
            alignment=self.alignment,
            allow_regeneration=self.allow_regeneration,
            regenerator_capability=self.regenerator_capability,
            protection=self.protection,
            max_hops=self.max_hops,
            candidate_limit=self.candidate_limit,
            metadata=self.metadata,
        )

    def forward_demand(self) -> Demand:
        return self._direction(self.source, self.target)

    def reverse_demand(self) -> Demand:
        return self._direction(self.target, self.source)

    @property
    def occupied_slots(self) -> int:
        return self.payload_slots + 2 * self.guard_slots

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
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
            "bidirectional": True,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "BidirectionalDemand":
        metadata = raw.get("metadata", {})
        if not isinstance(metadata, Mapping):
            raise ValidationError("demand metadata must be an object")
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
        )


def demand_from_dict(raw: Mapping[str, object]) -> Demand | BidirectionalDemand:
    """Parse a demand document, honoring the bidirectional flag."""

    if raw.get("bidirectional"):
        return BidirectionalDemand.from_dict(raw)
    return Demand.from_dict(raw)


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


@dataclass(frozen=True, slots=True)
class BidirectionalPlan:
    """Up to four lightpath plans forming one bidirectional service.

    The forward and reverse directions are planned independently and may
    use different spans and slot intervals, but they belong to one
    service: every plan carries the same demand id, so one generation
    and one receipt cover the whole bundle.
    """

    forward_working: LightpathPlan
    reverse_working: LightpathPlan
    forward_protection: LightpathPlan | None = None
    reverse_protection: LightpathPlan | None = None

    def __post_init__(self) -> None:
        if self.forward_working.role != "working" or self.reverse_working.role != "working":
            raise ValidationError("bidirectional working plans must have the working role")
        if (self.forward_protection is None) != (self.reverse_protection is None):
            raise ValidationError("bidirectional protection must be symmetric across directions")
        forward = self.forward_working.demand
        reverse = self.reverse_working.demand
        if forward.id != reverse.id:
            raise ValidationError("bidirectional plans must share one service id")
        mirrored = forward.to_dict()
        mirrored["source"], mirrored["target"] = mirrored["target"], mirrored["source"]
        if mirrored != reverse.to_dict():
            raise ValidationError("bidirectional directions must share one service contract")
        for direction, working, protection in (
            ("forward", self.forward_working, self.forward_protection),
            ("reverse", self.reverse_working, self.reverse_protection),
        ):
            if protection is None:
                if working.demand.protection != "none":
                    raise ValidationError(f"{direction} direction lacks its contracted protection path")
                continue
            if protection.role != "protection":
                raise ValidationError(f"{direction} protection plan must have the protection role")
            if protection.demand.to_dict() != working.demand.to_dict():
                raise ValidationError(f"{direction} protection plan does not match its working demand")

    @property
    def plans(self) -> tuple[LightpathPlan, ...]:
        plans = [self.forward_working]
        if self.forward_protection is not None:
            plans.append(self.forward_protection)
        plans.append(self.reverse_working)
        if self.reverse_protection is not None:
            plans.append(self.reverse_protection)
        return tuple(plans)

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "forward_working": self.forward_working.to_dict(),
            "forward_protection": (
                self.forward_protection.to_dict() if self.forward_protection is not None else None
            ),
            "reverse_working": self.reverse_working.to_dict(),
            "reverse_protection": (
                self.reverse_protection.to_dict() if self.reverse_protection is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "BidirectionalPlan":
        forward_protection = raw.get("forward_protection")
        reverse_protection = raw.get("reverse_protection")
        return cls(
            forward_working=LightpathPlan.from_dict(raw["forward_working"]),
            reverse_working=LightpathPlan.from_dict(raw["reverse_working"]),
            forward_protection=(
                LightpathPlan.from_dict(forward_protection)
                if isinstance(forward_protection, Mapping)
                else None
            ),
            reverse_protection=(
                LightpathPlan.from_dict(reverse_protection)
                if isinstance(reverse_protection, Mapping)
                else None
            ),
        )
