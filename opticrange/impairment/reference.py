"""Decimal reference evaluator used to detect float-boundary drift."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Iterable

from ..errors import TopologyError, ValidationError
from ..fiber import FiberSpan, Topology
from .budget import BudgetPolicy, PathProof, evaluate_path


def _decimal(value: float | int | str) -> Decimal:
    return Decimal(str(value))


@dataclass(frozen=True, slots=True)
class DecimalSection:
    source: str
    target: str
    span_ids: tuple[str, ...]
    length_km: str
    loss_db: str
    osnr_db: str
    feasible: bool
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "target": self.target,
            "span_ids": list(self.span_ids),
            "length_km": self.length_km,
            "loss_db": self.loss_db,
            "osnr_db": self.osnr_db,
            "feasible": self.feasible,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class BudgetComparison:
    production: PathProof
    reference: tuple[DecimalSection, ...]
    feasibility_matches: bool
    maximum_loss_delta: float
    maximum_osnr_delta: float

    def to_dict(self) -> dict[str, object]:
        return {
            "production": self.production.to_dict(),
            "reference": [item.to_dict() for item in self.reference],
            "feasibility_matches": self.feasibility_matches,
            "maximum_loss_delta": self.maximum_loss_delta,
            "maximum_osnr_delta": self.maximum_osnr_delta,
        }


def decimal_section(spans: Iterable[FiberSpan], policy: BudgetPolicy) -> DecimalSection:
    items = tuple(spans)
    if not items:
        raise ValidationError("decimal reference requires a non-empty section")
    for left, right in zip(items, items[1:]):
        if left.target != right.source:
            raise TopologyError(f"disconnected reference section at {left.id}/{right.id}")
    with localcontext() as context:
        context.prec = 40
        length = Decimal(0)
        loss = Decimal(0)
        noise = Decimal(0)
        for span in items:
            span_length = _decimal(span.length_km)
            length += span_length
            loss += (
                span_length * _decimal(span.attenuation_db_per_km)
                + _decimal(span.connector_loss_db)
                - _decimal(span.amplifier_gain_db)
            )
            noise += _decimal(span.amplifier_noise_db) + span_length * _decimal(policy.span_noise_factor)
        osnr = _decimal(policy.launch_osnr_db) - max(loss, Decimal(0)) * Decimal("0.18") - noise
        reasons: list[str] = []
        if length > _decimal(policy.max_section_length_km):
            reasons.append("section_length_exceeded")
        if loss > _decimal(policy.max_section_loss_db):
            reasons.append("section_loss_exceeded")
        if osnr < _decimal(policy.min_osnr_db):
            reasons.append("minimum_osnr_violated")
        quantum = Decimal(1).scaleb(-policy.rounding_digits)
        return DecimalSection(
            items[0].source,
            items[-1].target,
            tuple(item.id for item in items),
            format(length.quantize(quantum, rounding=ROUND_HALF_EVEN), "f"),
            format(loss.quantize(quantum, rounding=ROUND_HALF_EVEN), "f"),
            format(osnr.quantize(quantum, rounding=ROUND_HALF_EVEN), "f"),
            not reasons,
            tuple(reasons),
        )


def compare_budget_evaluators(
    topology: Topology,
    span_ids: Iterable[str],
    policy: BudgetPolicy,
    regeneration_nodes: Iterable[str] = (),
) -> BudgetComparison:
    identifiers = tuple(span_ids)
    production = evaluate_path(topology, identifiers, policy, regeneration_nodes)
    references: list[DecimalSection] = []
    for section in production.sections:
        references.append(decimal_section((topology.spans[item] for item in section.span_ids), policy))
    loss_delta = max(
        (
            abs(section.loss_db - float(reference.loss_db))
            for section, reference in zip(production.sections, references)
        ),
        default=0.0,
    )
    osnr_delta = max(
        (
            abs(section.estimated_osnr_db - float(reference.osnr_db))
            for section, reference in zip(production.sections, references)
        ),
        default=0.0,
    )
    matches = all(
        section.feasible == reference.feasible
        for section, reference in zip(production.sections, references)
    )
    return BudgetComparison(production, tuple(references), matches, loss_delta, osnr_delta)
