"""Transparent reach and OSNR-style deterministic budget proofs."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable, Mapping, Sequence

from ..codec import digest
from ..errors import BudgetExceeded, TopologyError, ValidationError
from ..fiber import FiberSpan, Topology


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    version: str = "budget-v1"
    max_section_loss_db: float = 28.0
    max_section_length_km: float = 140.0
    launch_osnr_db: float = 32.0
    min_osnr_db: float = 14.0
    span_noise_factor: float = 0.015
    regeneration_penalty_db: float = 0.3
    rounding_digits: int = 6

    def __post_init__(self) -> None:
        if not self.version:
            raise ValidationError("budget policy version cannot be empty")
        if self.max_section_loss_db <= 0 or self.max_section_length_km <= 0:
            raise ValidationError("section limits must be positive")
        if self.launch_osnr_db <= self.min_osnr_db:
            raise ValidationError("launch OSNR must exceed minimum OSNR")
        if self.span_noise_factor < 0 or self.regeneration_penalty_db < 0:
            raise ValidationError("budget penalties cannot be negative")
        if not 0 <= self.rounding_digits <= 12:
            raise ValidationError("rounding_digits outside supported range")

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "max_section_loss_db": self.max_section_loss_db,
            "max_section_length_km": self.max_section_length_km,
            "launch_osnr_db": self.launch_osnr_db,
            "min_osnr_db": self.min_osnr_db,
            "span_noise_factor": self.span_noise_factor,
            "regeneration_penalty_db": self.regeneration_penalty_db,
            "rounding_digits": self.rounding_digits,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "BudgetPolicy":
        return cls(
            version=str(raw.get("version", "budget-v1")),
            max_section_loss_db=float(raw.get("max_section_loss_db", 28.0)),
            max_section_length_km=float(raw.get("max_section_length_km", 140.0)),
            launch_osnr_db=float(raw.get("launch_osnr_db", 32.0)),
            min_osnr_db=float(raw.get("min_osnr_db", 14.0)),
            span_noise_factor=float(raw.get("span_noise_factor", 0.015)),
            regeneration_penalty_db=float(raw.get("regeneration_penalty_db", 0.3)),
            rounding_digits=int(raw.get("rounding_digits", 6)),
        )


@dataclass(frozen=True, slots=True)
class SpanBudget:
    span_id: str
    length_km: float
    fiber_loss_db: float
    connector_loss_db: float
    amplifier_gain_db: float
    amplifier_noise_db: float
    accumulated_loss_db: float
    estimated_osnr_db: float

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "length_km": self.length_km,
            "fiber_loss_db": self.fiber_loss_db,
            "connector_loss_db": self.connector_loss_db,
            "amplifier_gain_db": self.amplifier_gain_db,
            "amplifier_noise_db": self.amplifier_noise_db,
            "accumulated_loss_db": self.accumulated_loss_db,
            "estimated_osnr_db": self.estimated_osnr_db,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SpanBudget":
        return cls(
            span_id=str(raw["span_id"]),
            length_km=float(raw["length_km"]),
            fiber_loss_db=float(raw["fiber_loss_db"]),
            connector_loss_db=float(raw["connector_loss_db"]),
            amplifier_gain_db=float(raw["amplifier_gain_db"]),
            amplifier_noise_db=float(raw["amplifier_noise_db"]),
            accumulated_loss_db=float(raw["accumulated_loss_db"]),
            estimated_osnr_db=float(raw["estimated_osnr_db"]),
        )


@dataclass(frozen=True, slots=True)
class SectionProof:
    source: str
    target: str
    span_ids: tuple[str, ...]
    length_km: float
    loss_db: float
    estimated_osnr_db: float
    feasible: bool
    reasons: tuple[str, ...]
    span_budgets: tuple[SpanBudget, ...]
    policy_version: str

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "target": self.target,
            "span_ids": list(self.span_ids),
            "length_km": self.length_km,
            "loss_db": self.loss_db,
            "estimated_osnr_db": self.estimated_osnr_db,
            "feasible": self.feasible,
            "reasons": list(self.reasons),
            "span_budgets": [item.to_dict() for item in self.span_budgets],
            "policy_version": self.policy_version,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SectionProof":
        return cls(
            source=str(raw["source"]),
            target=str(raw["target"]),
            span_ids=tuple(str(item) for item in raw["span_ids"]),
            length_km=float(raw["length_km"]),
            loss_db=float(raw["loss_db"]),
            estimated_osnr_db=float(raw["estimated_osnr_db"]),
            feasible=bool(raw["feasible"]),
            reasons=tuple(str(item) for item in raw.get("reasons", [])),
            span_budgets=tuple(SpanBudget.from_dict(item) for item in raw.get("span_budgets", [])),
            policy_version=str(raw["policy_version"]),
        )


@dataclass(frozen=True, slots=True)
class PathProof:
    sections: tuple[SectionProof, ...]
    regeneration_nodes: tuple[str, ...]
    feasible: bool
    policy_version: str

    @property
    def total_length_km(self) -> float:
        return sum(item.length_km for item in self.sections)

    @property
    def worst_osnr_db(self) -> float:
        return min((item.estimated_osnr_db for item in self.sections), default=math.inf)

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "sections": [item.to_dict() for item in self.sections],
            "regeneration_nodes": list(self.regeneration_nodes),
            "feasible": self.feasible,
            "policy_version": self.policy_version,
            "total_length_km": self.total_length_km,
            "worst_osnr_db": self.worst_osnr_db,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "PathProof":
        return cls(
            sections=tuple(SectionProof.from_dict(item) for item in raw.get("sections", [])),
            regeneration_nodes=tuple(str(item) for item in raw.get("regeneration_nodes", [])),
            feasible=bool(raw.get("feasible", False)),
            policy_version=str(raw.get("policy_version", "")),
        )


def _span_contribution(span: FiberSpan, policy: BudgetPolicy) -> tuple[float, float, float]:
    fiber_loss = span.length_km * span.attenuation_db_per_km
    net_loss = fiber_loss + span.connector_loss_db - span.amplifier_gain_db
    noise = span.amplifier_noise_db + span.length_km * policy.span_noise_factor
    return fiber_loss, net_loss, noise


def evaluate_section(spans: Sequence[FiberSpan], policy: BudgetPolicy) -> SectionProof:
    if not spans:
        raise ValidationError("transparent section requires at least one span")
    for left, right in zip(spans, spans[1:]):
        if left.target != right.source:
            raise TopologyError(f"disconnected transparent section at {left.id}/{right.id}")
    length = 0.0
    loss = 0.0
    noise = 0.0
    budgets: list[SpanBudget] = []
    digits = policy.rounding_digits
    for span in spans:
        fiber_loss, net_loss, span_noise = _span_contribution(span, policy)
        length += span.length_km
        loss += net_loss
        noise += span_noise
        osnr = policy.launch_osnr_db - max(loss, 0.0) * 0.18 - noise
        budgets.append(
            SpanBudget(
                span.id,
                round(span.length_km, digits),
                round(fiber_loss, digits),
                round(span.connector_loss_db, digits),
                round(span.amplifier_gain_db, digits),
                round(span.amplifier_noise_db, digits),
                round(loss, digits),
                round(osnr, digits),
            )
        )
    estimated_osnr = policy.launch_osnr_db - max(loss, 0.0) * 0.18 - noise
    reasons: list[str] = []
    if length > policy.max_section_length_km + 1e-9:
        reasons.append("section_length_exceeded")
    if loss > policy.max_section_loss_db + 1e-9:
        reasons.append("section_loss_exceeded")
    if estimated_osnr + 1e-9 < policy.min_osnr_db:
        reasons.append("minimum_osnr_violated")
    return SectionProof(
        source=spans[0].source,
        target=spans[-1].target,
        span_ids=tuple(span.id for span in spans),
        length_km=round(length, digits),
        loss_db=round(loss, digits),
        estimated_osnr_db=round(estimated_osnr, digits),
        feasible=not reasons,
        reasons=tuple(reasons),
        span_budgets=tuple(budgets),
        policy_version=policy.version,
    )


def evaluate_path(
    topology: Topology,
    span_ids: Iterable[str],
    policy: BudgetPolicy,
    regeneration_nodes: Iterable[str] = (),
) -> PathProof:
    identifiers = tuple(span_ids)
    spans = topology.verify_path(
        identifiers,
        topology.spans[identifiers[0]].source if identifiers else "",
        topology.spans[identifiers[-1]].target if identifiers else "",
    )
    if not spans:
        return PathProof((), (), True, policy.version)
    regenerators = tuple(regeneration_nodes)
    node_positions = {node: index for index, node in enumerate(topology.span_path_nodes(identifiers))}
    previous = 0
    sections: list[SectionProof] = []
    for node in regenerators:
        if node not in node_positions:
            raise ValidationError(f"regenerator node {node} is not on the path")
        position = node_positions[node]
        if position <= previous or position >= len(spans):
            raise ValidationError("regenerator nodes must be internal and path ordered")
        sections.append(evaluate_section(spans[previous:position], policy))
        previous = position
    sections.append(evaluate_section(spans[previous:], policy))
    return PathProof(tuple(sections), regenerators, all(item.feasible for item in sections), policy.version)


def split_feasible_sections(
    topology: Topology,
    span_ids: Iterable[str],
    policy: BudgetPolicy,
    capable_nodes: Iterable[str],
) -> PathProof | None:
    """Find a minimum-regenerator feasible split with deterministic tie breaking."""

    options = enumerate_feasible_splits(topology, span_ids, policy, capable_nodes, limit=1)
    return options[0] if options else None


def enumerate_feasible_splits(
    topology: Topology,
    span_ids: Iterable[str],
    policy: BudgetPolicy,
    capable_nodes: Iterable[str],
    *,
    limit: int = 16,
) -> tuple[PathProof, ...]:
    """Enumerate feasible ordered section splits, minimum regenerators first.

    Two splits are ordered by (regenerator count, boundary node tuple). At each
    path position only non-dominated states are retained: a state with the same
    boundary prefix is dominated by another carrying no more regenerators, so
    the per-position state table stays bounded on long paths.
    """

    identifiers = tuple(span_ids)
    if not identifiers:
        return (PathProof((), (), True, policy.version),)
    spans = tuple(topology.spans[item] for item in identifiers)
    nodes = topology.span_path_nodes(identifiers)
    capable = frozenset(capable_nodes)
    size = len(nodes)
    width = max(limit, 1)

    @dataclass(frozen=True, slots=True)
    class _State:
        count: int
        regens: tuple[str, ...]
        proofs: tuple[SectionProof, ...]

    states: list[dict[tuple[str, ...], _State]] = [dict() for _ in range(size)]
    states[0][()] = _State(0, (), ())
    for start in range(size - 1):
        bucket = sorted(states[start].values(), key=lambda item: (item.count, item.regens))[:width]
        for state in bucket:
            for end in range(start + 1, size):
                proof = evaluate_section(spans[start:end], policy)
                if not proof.feasible:
                    continue
                if end < size - 1 and nodes[end] not in capable:
                    continue
                extra = 0 if end == size - 1 else 1
                regens = state.regens + (() if extra == 0 else (nodes[end],))
                candidate = _State(state.count + extra, regens, state.proofs + (proof,))
                existing = states[end].get(regens)
                if existing is None or candidate.count < existing.count:
                    states[end][regens] = candidate
    final = sorted(states[-1].values(), key=lambda item: (item.count, item.regens))[:width]
    return tuple(
        PathProof(item.proofs, item.regens, True, policy.version) for item in final
    )


def require_transparent(topology: Topology, span_ids: Iterable[str], policy: BudgetPolicy) -> PathProof:
    proof = evaluate_path(topology, span_ids, policy)
    if not proof.feasible:
        reasons = sorted({reason for section in proof.sections for reason in section.reasons})
        raise BudgetExceeded("transparent path violates " + ", ".join(reasons))
    return proof
