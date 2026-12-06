"""Transparent reach and OSNR-style deterministic budget proofs."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable, Mapping, Sequence, TYPE_CHECKING

from ..codec import digest
from ..errors import BudgetExceeded, TopologyError, ValidationError
from ..fiber import FiberSpan, Topology
from .modulation import DEFAULT_FORMAT_ID, ModulationFormat

if TYPE_CHECKING:
    from .modulation import ModulationCatalog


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
    format_id: str = DEFAULT_FORMAT_ID
    max_section_length_km: float = 0.0
    max_section_loss_db: float = 0.0
    min_osnr_db: float = 0.0
    payload_slots: int = 0
    bandwidth_gbps: float = 0.0

    def __post_init__(self) -> None:
        if self.payload_slots < 0 or self.bandwidth_gbps < 0:
            raise ValidationError("section proof widths cannot be negative")

    def applied_limits(self) -> dict[str, object]:
        """The exact per-format budget applied to this transparent section."""

        return {
            "format_id": self.format_id,
            "max_section_length_km": self.max_section_length_km,
            "max_section_loss_db": self.max_section_loss_db,
            "min_osnr_db": self.min_osnr_db,
            "payload_slots": self.payload_slots,
            "bandwidth_gbps": self.bandwidth_gbps,
        }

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
            "format_id": self.format_id,
            "max_section_length_km": self.max_section_length_km,
            "max_section_loss_db": self.max_section_loss_db,
            "min_osnr_db": self.min_osnr_db,
            "payload_slots": self.payload_slots,
            "bandwidth_gbps": self.bandwidth_gbps,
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
            format_id=str(raw.get("format_id", DEFAULT_FORMAT_ID)),
            max_section_length_km=float(raw.get("max_section_length_km", 0.0)),
            max_section_loss_db=float(raw.get("max_section_loss_db", 0.0)),
            min_osnr_db=float(raw.get("min_osnr_db", 0.0)),
            payload_slots=int(raw.get("payload_slots", 0)),
            bandwidth_gbps=float(raw.get("bandwidth_gbps", 0.0)),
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
    def format_ids(self) -> tuple[str, ...]:
        return tuple(item.format_id for item in self.sections)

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
            "format_ids": list(self.format_ids),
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


def evaluate_section(
    spans: Sequence[FiberSpan],
    policy: BudgetPolicy,
    modulation: ModulationFormat | None = None,
    *,
    payload_slots: int = 0,
    bandwidth_gbps: float = 0.0,
) -> SectionProof:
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
                float(round(span.length_km, digits)),
                float(round(fiber_loss, digits)),
                float(round(span.connector_loss_db, digits)),
                float(round(span.amplifier_gain_db, digits)),
                float(round(span.amplifier_noise_db, digits)),
                float(round(loss, digits)),
                float(round(osnr, digits)),
            )
        )
    estimated_osnr = policy.launch_osnr_db - max(loss, 0.0) * 0.18 - noise
    # The global policy is the network-wide physical safety cap; a modulation
    # format may carry tighter limits but never looser ones.  Without an
    # explicit format the legacy policy limits apply and the section is
    # recorded against the catalog default format id.
    if modulation is None:
        format_id = DEFAULT_FORMAT_ID
        max_length = policy.max_section_length_km
        max_loss = policy.max_section_loss_db
        min_osnr = policy.min_osnr_db
    else:
        format_id = modulation.id
        max_length = min(policy.max_section_length_km, modulation.max_section_length_km)
        max_loss = min(policy.max_section_loss_db, modulation.max_section_loss_db)
        min_osnr = max(policy.min_osnr_db, modulation.min_osnr_db)
    reasons: list[str] = []
    if length > max_length + 1e-9:
        reasons.append("section_length_exceeded")
    if loss > max_loss + 1e-9:
        reasons.append("section_loss_exceeded")
    if estimated_osnr + 1e-9 < min_osnr:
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
        format_id=format_id,
        max_section_length_km=round(max_length, digits),
        max_section_loss_db=round(max_loss, digits),
        min_osnr_db=round(min_osnr, digits),
        payload_slots=payload_slots,
        bandwidth_gbps=round(bandwidth_gbps, digits),
    )


def evaluate_path(
    topology: Topology,
    span_ids: Iterable[str],
    policy: BudgetPolicy,
    regeneration_nodes: Iterable[str] = (),
    section_modulations: Iterable[ModulationFormat | None] | None = None,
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
    modulation_list = tuple(section_modulations) if section_modulations is not None else ()
    previous = 0
    sections: list[SectionProof] = []
    for section_index, node in enumerate(regenerators):
        if node not in node_positions:
            raise ValidationError(f"regenerator node {node} is not on the path")
        position = node_positions[node]
        if position <= previous or position >= len(spans):
            raise ValidationError("regenerator nodes must be internal and path ordered")
        modulation = modulation_list[section_index] if section_index < len(modulation_list) else None
        sections.append(evaluate_section(spans[previous:position], policy, modulation))
        previous = position
    modulation = (
        modulation_list[len(regenerators)] if len(regenerators) < len(modulation_list) else None
    )
    sections.append(evaluate_section(spans[previous:], policy, modulation))
    return PathProof(tuple(sections), regenerators, all(item.feasible for item in sections), policy.version)


@dataclass(frozen=True, slots=True)
class SectionChoice:
    """One transparent section of a joint path/format/slot solution."""

    source: str
    target: str
    span_ids: tuple[str, ...]
    modulation: ModulationFormat
    proof: SectionProof
    payload_slots: int
    bandwidth_gbps: float

    @property
    def regenerator_at_end(self) -> bool:
        return False


@dataclass(frozen=True, slots=True)
class SplitSolution:
    """Minimum-regeneration feasible section split with per-section formats."""

    sections: tuple[SectionChoice, ...]
    regeneration_nodes: tuple[str, ...]
    proof: PathProof

    @property
    def regeneration_count(self) -> int:
        return len(self.regeneration_nodes)

    @property
    def total_payload_slots(self) -> int:
        return sum(item.payload_slots for item in self.sections)


def split_feasible_sections_modulated(
    topology: Topology,
    span_ids: Iterable[str],
    policy: BudgetPolicy,
    capable_nodes: Iterable[str],
    modulations: Sequence[ModulationFormat],
    *,
    bandwidth_gbps: float = 0.0,
    fixed_payload_slots: int = 0,
) -> SplitSolution | None:
    """DP over path positions and modulation formats.

    Each transparent section picks one catalog format whose per-format limits
    satisfy the section budget.  Regeneration boundaries are the only place a
    format may change; the service bandwidth (and therefore the carried Gbit/s)
    stays constant across the whole lightpath.

    A DP state is ranked by ``(regenerator count, total payload slots,
    regeneration node tuple)`` so the minimum-regeneration split wins first and
    ties inside one path prefer the format ladder occupying fewer slots, with
    catalog order (most robust format first) as the final stable tie breaker.
    """

    identifiers = tuple(span_ids)
    if not identifiers:
        empty_proof = PathProof((), (), True, policy.version)
        return SplitSolution((), (), empty_proof)
    spans = tuple(topology.spans[item] for item in identifiers)
    nodes = topology.span_path_nodes(identifiers)
    capable = frozenset(capable_nodes)
    size = len(nodes)

    def _payload_for(modulation: ModulationFormat) -> int:
        return fixed_payload_slots if fixed_payload_slots else modulation.payload_slots_for(bandwidth_gbps)

    # best[end] = (regen count, total payload slots, regen tuple, section choices)
    best: list[
        tuple[int, int, tuple[str, ...], tuple[SectionChoice, ...]] | None
    ] = [None] * size
    best[0] = (0, 0, (), ())
    # Cache proofs per (start, end, format) because several DP states revisit
    # the same section/format pair.
    proof_cache: dict[tuple[int, int, str], SectionProof] = {}
    for start in range(size - 1):
        state = best[start]
        if state is None:
            continue
        for end in range(start + 1, size):
            if end < size - 1 and nodes[end] not in capable:
                continue
            # Pick the best feasible format for *this* section: fewest payload
            # slots first, then catalog order (stable, robustness-decreasing).
            best_choice: SectionChoice | None = None
            best_format_index = -1
            for format_index, modulation in enumerate(modulations):
                cache_key = (start, end, modulation.id)
                proof = proof_cache.get(cache_key)
                if proof is None:
                    payload_slots = _payload_for(modulation)
                    proof = evaluate_section(
                        spans[start:end],
                        policy,
                        modulation,
                        payload_slots=payload_slots,
                        bandwidth_gbps=bandwidth_gbps,
                    )
                    proof_cache[cache_key] = proof
                if not proof.feasible:
                    continue
                payload_slots = proof.payload_slots or _payload_for(modulation)
                candidate_choice = SectionChoice(
                    source=nodes[start],
                    target=nodes[end],
                    span_ids=tuple(item.id for item in spans[start:end]),
                    modulation=modulation,
                    proof=proof,
                    payload_slots=payload_slots,
                    bandwidth_gbps=bandwidth_gbps,
                )
                if best_choice is None or (
                    candidate_choice.payload_slots,
                    format_index,
                ) < (best_choice.payload_slots, best_format_index):
                    best_choice = candidate_choice
                    best_format_index = format_index
            if best_choice is None:
                continue
            extra = 0 if end == size - 1 else 1
            regens = state[2] + (() if extra == 0 else (nodes[end],))
            candidate = (
                state[0] + extra,
                state[1] + best_choice.payload_slots,
                regens,
                state[3] + (best_choice,),
            )
            existing = best[end]
            if existing is None or (candidate[0], candidate[1], candidate[2]) < (
                existing[0],
                existing[1],
                existing[2],
            ):
                best[end] = candidate
    result = best[-1]
    if result is None:
        return None
    sections = result[3]
    proof = PathProof(
        tuple(item.proof for item in sections),
        result[2],
        True,
        policy.version,
    )
    return SplitSolution(sections, result[2], proof)


def split_feasible_sections(
    topology: Topology,
    span_ids: Iterable[str],
    policy: BudgetPolicy,
    capable_nodes: Iterable[str],
) -> PathProof | None:
    """Find a minimum-regenerator feasible split with deterministic tie breaking."""

    identifiers = tuple(span_ids)
    if not identifiers:
        return PathProof((), (), True, policy.version)
    spans = tuple(topology.spans[item] for item in identifiers)
    nodes = topology.span_path_nodes(identifiers)
    capable = frozenset(capable_nodes)
    size = len(nodes)
    best: list[tuple[int, tuple[str, ...], tuple[SectionProof, ...]] | None] = [None] * size
    best[0] = (0, (), ())
    for start in range(size - 1):
        state = best[start]
        if state is None:
            continue
        for end in range(start + 1, size):
            proof = evaluate_section(spans[start:end], policy)
            if not proof.feasible:
                continue
            if end < size - 1 and nodes[end] not in capable:
                continue
            extra = 0 if end == size - 1 else 1
            regens = state[1] + (() if extra == 0 else (nodes[end],))
            candidate = (state[0] + extra, regens, state[2] + (proof,))
            existing = best[end]
            if existing is None or (candidate[0], candidate[1]) < (existing[0], existing[1]):
                best[end] = candidate
    result = best[-1]
    if result is None:
        return None
    return PathProof(result[2], result[1], True, policy.version)


def require_transparent(topology: Topology, span_ids: Iterable[str], policy: BudgetPolicy) -> PathProof:
    proof = evaluate_path(topology, span_ids, policy)
    if not proof.feasible:
        reasons = sorted({reason for section in proof.sections for reason in section.reasons})
        raise BudgetExceeded("transparent path violates " + ", ".join(reasons))
    return proof


def reevaluate_plan_sections(
    topology: Topology,
    plan_sections: Iterable["SectionProof | object"],
    policy: BudgetPolicy,
    catalog: "ModulationCatalog | None" = None,
) -> PathProof:
    """Recompute a committed plan against the pinned topology and per-section formats.

    Each stored section carries the exact modulation format (and therefore the
    distance, loss and minimum-OSNR limits) under which it was admitted.  The
    physical loss/OSNR figures are always recomputed from the pinned topology;
    the saved limits only decide feasibility, exactly as the original plan did.
    """

    from .modulation import ModulationCatalog, default_catalog  # local import avoids a cycle at module load

    catalog = catalog or default_catalog()
    proofs: list[SectionProof] = []
    regen_nodes: list[str] = []
    sections_tuple = tuple(plan_sections)
    for index, section in enumerate(sections_tuple):
        spans = tuple(topology.spans[item] for item in section.span_ids)
        try:
            modulation = catalog.get(section.format_id)
        except ValidationError:
            # A format missing from the current catalog (or a legacy section
            # whose limits were never persisted): reconstruct it from the
            # recorded limits, falling back to the global policy when a stored
            # value is zero/absent so legacy plans keep their original semantics.
            modulation = ModulationFormat(
                id=section.format_id,
                label=section.format_id,
                bits_per_symbol=1.0,
                slots_per_gbps=1.0,
                max_section_length_km=(
                    section.max_section_length_km or policy.max_section_length_km
                ),
                max_section_loss_db=(
                    section.max_section_loss_db or policy.max_section_loss_db
                ),
                min_osnr_db=section.min_osnr_db or policy.min_osnr_db,
            )
        proof = evaluate_section(
            spans,
            policy,
            modulation,
            payload_slots=section.payload_slots,
            bandwidth_gbps=section.bandwidth_gbps,
        )
        proofs.append(proof)
        if index < len(sections_tuple) - 1:
            regen_nodes.append(section.target)
    return PathProof(
        tuple(proofs),
        tuple(regen_nodes),
        all(item.feasible for item in proofs),
        policy.version,
    )
