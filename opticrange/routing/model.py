"""Planner inputs, outputs and pinned resource identities."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError
from ..impairment import PathProof, SectionProof
from ..spectrum import SlotRange


@dataclass(frozen=True, slots=True)
class RegeneratorAssignment:
    """The concrete regenerator resource consumed at one boundary."""

    node_id: str
    capability: str
    incoming: SlotRange
    outgoing: SlotRange
    channel_id: str | None = None
    input_band: SlotRange | None = None
    output_band: SlotRange | None = None

    def __post_init__(self) -> None:
        if not self.node_id or not self.capability:
            raise ValidationError("regenerator assignment identifiers cannot be empty")
        band_pair = (self.input_band is None, self.output_band is None, self.channel_id is None)
        if len(set(band_pair)) != 1:
            raise ValidationError(
                "conversion assignments require input band, output band and channel id together"
            )

    @property
    def converts(self) -> bool:
        return self.channel_id is not None

    def to_dict(self) -> dict[str, object]:
        value = {
            "node_id": self.node_id,
            "capability": self.capability,
            "incoming": self.incoming.to_list(),
            "outgoing": self.outgoing.to_list(),
            "channel_id": self.channel_id,
        }
        if self.input_band is not None:
            value["input_band"] = self.input_band.to_list()
            value["output_band"] = self.output_band.to_list()
        return value

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RegeneratorAssignment":
        channel_id = raw.get("channel_id")
        return cls(
            node_id=str(raw["node_id"]),
            capability=str(raw["capability"]),
            incoming=SlotRange.parse(raw["incoming"]),
            outgoing=SlotRange.parse(raw["outgoing"]),
            channel_id=str(channel_id) if channel_id is not None else None,
            input_band=SlotRange.parse(raw["input_band"]) if "input_band" in raw else None,
            output_band=SlotRange.parse(raw["output_band"]) if "output_band" in raw else None,
        )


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
    rejected_band: int = 0
    rejected_regenerator_capacity: int = 0
    interval_scans: int = 0
    expanded_states: int = 0

    def merge(self, other: "SearchStats") -> "SearchStats":
        return SearchStats(
            self.candidate_paths + other.candidate_paths,
            self.rejected_topology + other.rejected_topology,
            self.rejected_budget + other.rejected_budget,
            self.rejected_spectrum + other.rejected_spectrum,
            self.rejected_band + other.rejected_band,
            self.rejected_regenerator_capacity + other.rejected_regenerator_capacity,
            self.interval_scans + other.interval_scans,
            self.expanded_states + other.expanded_states,
        )

    def to_dict(self) -> dict[str, int]:
        return {
            "candidate_paths": self.candidate_paths,
            "rejected_topology": self.rejected_topology,
            "rejected_budget": self.rejected_budget,
            "rejected_spectrum": self.rejected_spectrum,
            "rejected_band": self.rejected_band,
            "rejected_regenerator_capacity": self.rejected_regenerator_capacity,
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
            int(raw.get("rejected_band", 0)),
            int(raw.get("rejected_regenerator_capacity", 0)),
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
    regenerator_assignments: tuple[RegeneratorAssignment, ...] = ()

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
        assignment_nodes = tuple(item.node_id for item in self.regenerator_assignments)
        if assignment_nodes != self.proof.regeneration_nodes:
            raise ValidationError(
                "regenerator assignments must match the proof regeneration nodes in order"
            )
        for assignment in self.regenerator_assignments:
            if assignment.capability != self.demand.regenerator_capability:
                raise ValidationError("regenerator assignment capability does not match demand")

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
            "regenerator_assignments": [item.to_dict() for item in self.regenerator_assignments],
        }
        if include_identity:
            value["identity"] = digest(value)
        return value

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "LightpathPlan":
        sections = tuple(PlanSection.from_dict(item) for item in raw["sections"])
        proof = PathProof.from_dict(raw["proof"])
        demand = Demand.from_dict(raw["demand"])
        assignments_raw = raw.get("regenerator_assignments")
        if isinstance(assignments_raw, list) and assignments_raw:
            assignments = tuple(
                RegeneratorAssignment.from_dict(item)
                for item in assignments_raw
                if isinstance(item, Mapping)
            )
        else:
            # Plans persisted before conversion channels were modelled treated
            # every boundary as a generic same-band unit.
            assignments = tuple(
                RegeneratorAssignment(
                    node,
                    demand.regenerator_capability,
                    sections[index].occupied,
                    sections[index + 1].occupied,
                )
                for index, node in enumerate(proof.regeneration_nodes)
            )
        return cls(
            demand=demand,
            role=str(raw["role"]),
            span_ids=tuple(str(item) for item in raw["span_ids"]),
            node_ids=tuple(str(item) for item in raw["node_ids"]),
            sections=sections,
            proof=proof,
            topology_revision=int(raw["topology_revision"]),
            topology_identity=str(raw["topology_identity"]),
            spectrum_revision=int(raw["spectrum_revision"]),
            spectrum_identity=str(raw["spectrum_identity"]),
            regenerator_revision=int(raw["regenerator_revision"]),
            regenerator_identity=str(raw["regenerator_identity"]),
            budget_policy_identity=str(raw["budget_policy_identity"]),
            stats=SearchStats.from_dict(raw.get("stats", {})),
            explanation=tuple(str(item) for item in raw.get("explanation", [])),
            regenerator_assignments=assignments,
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
