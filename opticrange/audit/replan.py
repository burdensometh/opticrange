"""Non-mutating replan proposals for impacted committed services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..errors import OpticRangeError
from ..reservation import ReservationLedger, ReservationRecord
from ..routing import LightpathPlan, LightpathPlanner, PlanPair


@dataclass(frozen=True, slots=True)
class PlanDifference:
    role: str
    old_spans: tuple[str, ...]
    new_spans: tuple[str, ...]
    old_sections: tuple[tuple[int, int], ...]
    new_sections: tuple[tuple[int, int], ...]
    old_regenerators: tuple[str, ...]
    new_regenerators: tuple[str, ...]

    @property
    def route_changed(self) -> bool:
        return self.old_spans != self.new_spans

    @property
    def spectrum_changed(self) -> bool:
        return self.old_sections != self.new_sections

    @property
    def regenerators_changed(self) -> bool:
        return self.old_regenerators != self.new_regenerators

    def to_dict(self) -> dict[str, object]:
        return {
            "role": self.role,
            "old_spans": list(self.old_spans),
            "new_spans": list(self.new_spans),
            "old_sections": [list(item) for item in self.old_sections],
            "new_sections": [list(item) for item in self.new_sections],
            "old_regenerators": list(self.old_regenerators),
            "new_regenerators": list(self.new_regenerators),
            "route_changed": self.route_changed,
            "spectrum_changed": self.spectrum_changed,
            "regenerators_changed": self.regenerators_changed,
        }


@dataclass(frozen=True)
class ReplanProposal:
    service_id: str
    generation: int
    source_record_identity: str
    topology_revision: int
    spectrum_revision: int
    regenerator_revision: int
    feasible: bool
    differences: tuple[PlanDifference, ...]
    replacement: LightpathPlan | PlanPair | None
    error: dict[str, object] | None

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "source_record_identity": self.source_record_identity,
            "topology_revision": self.topology_revision,
            "spectrum_revision": self.spectrum_revision,
            "regenerator_revision": self.regenerator_revision,
            "feasible": self.feasible,
            "differences": [item.to_dict() for item in self.differences],
            "replacement": self.replacement.to_dict() if self.replacement else None,
            "error": self.error,
        }


def _difference(old: LightpathPlan, new: LightpathPlan) -> PlanDifference:
    return PlanDifference(
        old.role,
        old.span_ids,
        new.span_ids,
        tuple((section.occupied.start, section.occupied.end) for section in old.sections),
        tuple((section.occupied.start, section.occupied.end) for section in new.sections),
        old.regeneration_nodes,
        new.regeneration_nodes,
    )


def propose_replan(ledger: ReservationLedger, record: ReservationRecord) -> ReplanProposal:
    spectrum = ledger.spectrum.snapshot()
    regenerators = ledger.regenerators.snapshot()
    planner = LightpathPlanner(
        ledger.topology,
        spectrum,
        regenerators,
        ledger.budget,
        getattr(ledger, "modulations", None),
    )
    try:
        if record.protection is None:
            replacement: LightpathPlan | PlanPair = planner.plan(record.working.demand)
            differences = (_difference(record.working, replacement),)
        else:
            replacement = planner.plan_protected(record.working.demand)
            differences = (
                _difference(record.working, replacement.working),
                _difference(record.protection, replacement.protection),
            )
        return ReplanProposal(
            record.service_id,
            record.generation,
            record.identity,
            ledger.topology.revision,
            spectrum.revision,
            regenerators.revision,
            True,
            differences,
            replacement,
            None,
        )
    except OpticRangeError as exc:
        return ReplanProposal(
            record.service_id,
            record.generation,
            record.identity,
            ledger.topology.revision,
            spectrum.revision,
            regenerators.revision,
            False,
            (),
            None,
            exc.as_dict(),
        )


def propose_for_services(
    ledger: ReservationLedger,
    service_ids: Iterable[str],
) -> tuple[ReplanProposal, ...]:
    proposals: list[ReplanProposal] = []
    for service_id in sorted(set(service_ids)):
        record = ledger.active(service_id)
        if record is not None:
            proposals.append(propose_replan(ledger, record))
    return tuple(proposals)
