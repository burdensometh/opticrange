"""Pure adjudication for a bandwidth change that preserves route and center."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..errors import (
    BudgetExceeded,
    ReservationConflict,
    SpectrumUnavailable,
    TopologyError,
    ValidationError,
)
from ..impairment import evaluate_path
from ..routing import Demand, LightpathPlan, LightpathPlanner, PlanSection
from ..spectrum import SlotRange
from .model import (
    STRATEGY_PRESERVE_ROUTE_CENTER,
    IntervalChange,
    ResizeDirection,
    RoleResizeChange,
    centered_payload,
    interval_delta,
)

if TYPE_CHECKING:
    from ..reservation.model import ReservationRecord
    from ..reservation.ledger import ReservationLedger
    from .model import ResizeRequest


@dataclass(frozen=True, slots=True)
class PlannedRole:
    old_plan: LightpathPlan
    new_plan: LightpathPlan
    change: RoleResizeChange
    interval_changes: tuple[IntervalChange, ...]


@dataclass(frozen=True, slots=True)
class PlannedResize:
    request: "ResizeRequest"
    new_demand: Demand
    direction: ResizeDirection
    roles: tuple[PlannedRole, ...]

    @property
    def plans(self) -> tuple[LightpathPlan, ...]:
        return tuple(role.new_plan for role in self.roles)

    def role_changes(self) -> tuple[RoleResizeChange, ...]:
        return tuple(role.change for role in self.roles)


def direction_for(old_payload: int, new_payload: int) -> ResizeDirection:
    if new_payload > old_payload:
        return ResizeDirection.SCALE_UP
    if new_payload < old_payload:
        return ResizeDirection.SCALE_DOWN
    return ResizeDirection.UNCHANGED


def _check_pair_separation(record: "ReservationRecord", topology) -> None:
    if record.protection is None:
        return
    working = record.working
    protection = record.protection
    separation = working.demand.protection
    working_spans = tuple(topology.spans[item] for item in working.span_ids)
    protection_spans = tuple(topology.spans[item] for item in protection.span_ids)
    shared_spans = {span.id for span in working_spans} & {span.id for span in protection_spans}
    shared_lineages = {span.lineage for span in working_spans} & {
        span.lineage for span in protection_spans
    }
    if separation == "link":
        if shared_spans or shared_lineages:
            raise ReservationConflict(
                "resize adjudication: working and protection no longer satisfy link separation"
            )
    else:
        working_risks = {value for span in working_spans for value in span.srlgs}
        protection_risks = {value for span in protection_spans for value in span.srlgs}
        if shared_lineages or (working_risks & protection_risks):
            raise ReservationConflict(
                "resize adjudication: working and protection no longer satisfy SRLG separation"
            )


def adjudicate_preserved_resize(
    ledger: "ReservationLedger",
    record: "ReservationRecord",
    request: "ResizeRequest",
    *,
    new_payload_slots: int,
    new_guard_slots: int,
    new_generation: int,
) -> PlannedResize:
    """Build the replacement generation without mutating any resource.

    Every widened/narrowed interval is checked on every span against the current
    spectrum (the service's own active generation is the one being replaced and is
    therefore excluded), the grid reserved bands and the span slot bands. The
    regenerator adjudication happens later in the ledger swap together with the
    commit; route/budget/separation are adjudicated here alongside both roles.
    """
    if request.strategy != STRATEGY_PRESERVE_ROUTE_CENTER:
        raise ValidationError(f"unsupported resize strategy {request.strategy!r}")
    old_demand = record.working.demand
    new_demand = Demand(
        id=old_demand.id,
        source=old_demand.source,
        target=old_demand.target,
        payload_slots=new_payload_slots,
        guard_slots=new_guard_slots,
        alignment=old_demand.alignment,
        allow_regeneration=old_demand.allow_regeneration,
        regenerator_capability=old_demand.regenerator_capability,
        protection=old_demand.protection,
        max_hops=old_demand.max_hops,
        candidate_limit=old_demand.candidate_limit,
        metadata=old_demand.metadata,
    )
    direction = direction_for(old_demand.payload_slots, new_payload_slots)
    _check_pair_separation(record, ledger.topology)

    planner = LightpathPlanner(
        ledger.topology,
        ledger.spectrum.snapshot(),
        ledger.regenerators.snapshot(),
        ledger.budget,
    )
    planned_roles: list[PlannedRole] = []
    for old_plan in record.plans:
        # The preserved route must still exist, be enabled and connect the ends.
        ledger.topology.verify_path(old_plan.span_ids, new_demand.source, new_demand.target)
        proof = evaluate_path(
            ledger.topology,
            old_plan.span_ids,
            ledger.budget,
            old_plan.regeneration_nodes,
        )
        if not proof.feasible:
            reasons = sorted({reason for section in proof.sections for reason in section.reasons})
            raise BudgetExceeded(
                f"preserved route {old_plan.role} fails {ledger.budget.version}: "
                + ", ".join(reasons)
            )
        if len(proof.sections) != len(old_plan.sections):
            raise BudgetExceeded("preserved route section structure changed under current budget")

        new_sections: list[PlanSection] = []
        interval_changes: list[IntervalChange] = []
        for section_index, old_section in enumerate(old_plan.sections):
            section_proof = proof.sections[section_index]
            if tuple(section_proof.span_ids) != tuple(old_section.span_ids):
                raise BudgetExceeded(
                    f"section {section_index} span partition changed while preserving route"
                )
            new_payload = centered_payload(old_section.payload, new_payload_slots)
            new_occupied = new_payload.expand(new_guard_slots)
            if new_occupied.end > ledger.spectrum.grid.slots:
                raise SpectrumUnavailable(
                    f"{old_section.span_ids[0]} widened band {new_occupied} exceeds grid "
                    f"of {ledger.spectrum.grid.slots} slots"
                )
            for span_id in old_section.span_ids:
                span = ledger.topology.spans[span_id]
                if not span.supports(new_occupied.start, new_occupied.end):
                    raise SpectrumUnavailable(
                        f"{span_id} slot band does not support resize interval {new_occupied}"
                    )
                if any(new_occupied.overlaps(reserved) for reserved in ledger.spectrum.grid.reserved):
                    raise SpectrumUnavailable(
                        f"{span_id} resize interval {new_occupied} overlaps a reserved grid band"
                    )
                for conflict in ledger.spectrum.conflicts(span_id, new_occupied):
                    if (
                        conflict.blocking_owner == record.service_id
                        and conflict.blocking_generation == record.generation
                    ):
                        # This is the generation being replaced by the resize.
                        continue
                    raise SpectrumUnavailable(
                        f"{span_id} resize interval {new_occupied} conflicts with "
                        f"{conflict.blocking_owner}@{conflict.blocking_generation} "
                        f"on {conflict.blocking_range}"
                    )
            # Every span of a transparent section shares the section interval, so
            # record one actual interval delta per span.
            for span_id in old_section.span_ids:
                interval_changes.append(
                    interval_delta(
                        old_occupied=old_section.occupied,
                        new_occupied=new_occupied,
                        old_payload=old_section.payload,
                        new_payload=new_payload,
                        span_id=span_id,
                        role=old_plan.role,
                        section_index=section_index,
                    )
                )
            new_sections.append(
                PlanSection(
                    index=old_section.index,
                    source=section_proof.source,
                    target=section_proof.target,
                    span_ids=old_section.span_ids,
                    occupied=new_occupied,
                    payload=new_payload,
                    proof=section_proof,
                    regeneration_at_end=old_section.regeneration_at_end,
                )
            )

        route_preserved = old_plan.span_ids == tuple(
            span for section in new_sections for span in section.span_ids
        )
        center_preserved = all(
            (change.old_payload.start + change.old_payload.end)
            == (change.new_payload.start + change.new_payload.end)
            or abs(
                (change.old_payload.start + change.old_payload.end)
                - (change.new_payload.start + change.new_payload.end)
            ) == 1
            for change in interval_changes
        )
        role_change = RoleResizeChange(
            role=old_plan.role,
            route_preserved=route_preserved,
            center_preserved=center_preserved,
            old_span_ids=old_plan.span_ids,
            new_span_ids=old_plan.span_ids,
            old_regeneration_nodes=old_plan.regeneration_nodes,
            new_regeneration_nodes=old_plan.regeneration_nodes,
            intervals=tuple(interval_changes),
        )
        explanation = (
            f"resize preserves the {old_plan.role} route {list(old_plan.span_ids)}",
            f"band center preserved per section with payload {new_payload_slots} and guard {new_guard_slots}",
            "widened payload and guard checked against current spectrum, reserved bands and span bands",
            "working, protection and same-generation regenerator resources adjudicated together",
        )
        new_plan = planner.assemble_preserved_resize(
            old_plan,
            new_demand,
            tuple(new_sections),
            proof,
            explanation=explanation,
        )
        planned_roles.append(
            PlannedRole(
                old_plan=old_plan,
                new_plan=new_plan,
                change=role_change,
                interval_changes=tuple(interval_changes),
            )
        )
    return PlannedResize(
        request=request,
        new_demand=new_demand,
        direction=direction,
        roles=tuple(planned_roles),
    )
