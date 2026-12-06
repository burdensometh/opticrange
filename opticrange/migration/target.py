"""Canonical target-state computation for defragmentation.

Two recomputation policies are supported:

* ``keep_routes=True`` (the default and the safe make-before-break semantics):
  every service keeps its committed route and regeneration boundaries; only
  its slot intervals are re-packed to the lowest first-fit position on that
  fixed route.  This is pure spectrum defragmentation and never re-routes live
  traffic onto different fibers.
* ``keep_routes=False``: full reoptimization, where each service is replanned
  from scratch on a clean grid.  Both modes are cross-checked against the
  independent enumerator in :mod:`opticrange.migration.reference`.

Services are processed in one deterministic order (sorted service id, matching
the audit layer's stable ordering), each packing around the services already
placed, which yields the compact deterministic target an operator expects
from an independent recompute.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from ..errors import OpticRangeError
from ..impairment import RegeneratorClaim, RegeneratorPhase
from ..routing import LightpathPlan, LightpathPlanner, PlanPair
from ..reservation import ReservationLedger, ReservationRecord
from ..spectrum import (
    Claim,
    ClaimPhase,
    SlotRange,
    SpectrumState,
    first_fit,
)
from .occupancy import Placement, placement_from_pair


@dataclass(frozen=True, slots=True)
class TargetPlacement:
    service_id: str
    generation: int
    replacement: LightpathPlan | PlanPair
    feasible: bool
    error: dict[str, object] | None = None

    def placement(self) -> Placement:
        return placement_from_pair(self.service_id, self.generation, self.replacement)


@dataclass(frozen=True)
class TargetState:
    placements: tuple[TargetPlacement, ...]
    spectrum_revision: int
    regenerator_revision: int

    @property
    def feasible_placements(self) -> tuple[TargetPlacement, ...]:
        return tuple(item for item in self.placements if item.feasible)

    def as_placements(self) -> tuple[Placement, ...]:
        return tuple(item.placement() for item in self.feasible_placements)


def _commit_placement(
    spectrum: SpectrumState,
    regenerators: type,
    record: ReservationRecord,
    plans: tuple[LightpathPlan, ...],
    generation: int,
) -> None:
    transaction = f"target:{record.service_id}:{generation}"
    claims: list[Claim] = []
    regen_claims: list[RegeneratorClaim] = []
    for plan in plans:
        for span_id, occupied, payload in plan.all_claims():
            claims.append(
                Claim(
                    span_id,
                    occupied,
                    payload,
                    record.service_id,
                    generation,
                    transaction,
                    ClaimPhase.PREPARED,
                    plan.role,
                )
            )
        for node in plan.regeneration_nodes:
            regen_claims.append(
                RegeneratorClaim(
                    node,
                    record.service_id,
                    generation,
                    transaction,
                    plan.demand.regenerator_capability,
                    1,
                    RegeneratorPhase.PREPARED,
                )
            )
    spectrum.prepare(claims, expected_revision=spectrum.revision)
    spectrum.commit_transaction(transaction)
    if regen_claims:
        regenerators.prepare(regen_claims, expected_revision=regenerators.revision)
        regenerators.commit_transaction(transaction)


def _repin_on_route(
    ledger: ReservationLedger,
    plan: LightpathPlan,
    spectrum: SpectrumState,
) -> LightpathPlan:
    """First-fit re-pack of one plan onto its fixed route and sections.

    Continuous plans have one section spanning the whole route.  Regenerated
    plans re-fit each transparent section independently, exactly as the
    production regenerated planner does; the route and regeneration nodes are
    preserved.
    """

    from ..errors import SpectrumUnavailable

    sections: list = []
    for section in plan.sections:
        ranges = spectrum.common_free_ranges(ledger.topology, section.span_ids)
        occupied = first_fit(
            ranges,
            plan.demand.occupied_slots,
            alignment=plan.demand.alignment,
        )
        if occupied is None:
            raise SpectrumUnavailable(
                f"defragmentation target has no interval for "
                f"{plan.demand.id} section {section.index}"
            )
        sections.append((section, occupied))
    repinned = plan
    for section, occupied in sections:
        payload = SlotRange(
            occupied.start + plan.demand.guard_slots,
            occupied.end - plan.demand.guard_slots,
        )
        repinned = replace(
            repinned,
            sections=tuple(
                replace(item, occupied=occupied, payload=payload)
                if item.index == section.index
                else item
                for item in repinned.sections
            ),
        )
    return replace(
        repinned,
        spectrum_revision=spectrum.revision,
        spectrum_identity=spectrum.snapshot().identity,
        regenerator_revision=ledger.regenerators.revision,
        regenerator_identity=ledger.regenerators.snapshot().identity,
    )


def compute_target_state(
    ledger: ReservationLedger,
    *,
    service_ids: tuple[str, ...] | None = None,
    keep_routes: bool = True,
) -> TargetState:
    """Replan every active service on a clean grid in deterministic order."""

    from ..errors import SpectrumUnavailable

    records = [record for record in ledger.records if record.active]
    in_scope = (
        frozenset(service_ids)
        if service_ids is not None
        else frozenset(record.service_id for record in records)
    )
    records = [record for record in records if record.service_id in in_scope]
    records.sort(key=lambda record: record.service_id)

    grid = ledger.spectrum.grid
    spectrum = SpectrumState(grid)
    regenerators = type(ledger.regenerators)(ledger.regenerators.capacities)

    # Out-of-scope services stay on their committed placement and act as fixed
    # background occupancy, so scoped targets never seize their intervals.
    background_transaction = "background-occupancy"
    background_claims: list[Claim] = []
    background_regen: list[RegeneratorClaim] = []
    for record in ledger.records:
        if not record.active or record.service_id in in_scope:
            continue
        for plan in record.plans:
            for span_id, occupied, payload in plan.all_claims():
                background_claims.append(
                    Claim(
                        span_id,
                        occupied,
                        payload,
                        record.service_id,
                        record.generation,
                        background_transaction,
                        ClaimPhase.PREPARED,
                        plan.role,
                    )
                )
            for node in plan.regeneration_nodes:
                background_regen.append(
                    RegeneratorClaim(
                        node,
                        record.service_id,
                        record.generation,
                        background_transaction,
                        plan.demand.regenerator_capability,
                        1,
                        RegeneratorPhase.PREPARED,
                    )
                )
    if background_claims:
        spectrum.prepare(
            background_claims, expected_revision=spectrum.revision
        )
        spectrum.commit_transaction(background_transaction)
    if background_regen:
        regenerators.prepare(
            background_regen, expected_revision=regenerators.revision
        )
        regenerators.commit_transaction(background_transaction)
    results: list[TargetPlacement] = []
    for record in records:
        try:
            if keep_routes:
                if record.protection is None:
                    replacement: LightpathPlan | PlanPair = _repin_on_route(
                        ledger, record.working, spectrum
                    )
                else:
                    replacement = PlanPair(
                        _repin_on_route(ledger, record.working, spectrum),
                        _repin_on_route(ledger, record.protection, spectrum),
                        record.protection.demand.protection,
                    )
            else:
                planner = LightpathPlanner(
                    ledger.topology,
                    spectrum.snapshot(),
                    regenerators.snapshot(),
                    ledger.budget,
                )
                if record.protection is None:
                    replacement = planner.plan(record.working.demand)
                else:
                    replacement = planner.plan_protected(record.working.demand)
        except OpticRangeError as exc:
            fallback = record.working
            results.append(
                TargetPlacement(
                    record.service_id,
                    record.generation,
                    fallback,
                    False,
                    exc.as_dict(),
                )
            )
            continue
        plans = (
            (replacement.working, replacement.protection)
            if isinstance(replacement, PlanPair)
            else (replacement,)
        )
        _commit_placement(spectrum, regenerators, record, plans, record.generation)
        results.append(
            TargetPlacement(record.service_id, record.generation, replacement, True)
        )
    return TargetState(
        tuple(results),
        ledger.spectrum.revision,
        ledger.regenerators.revision,
    )
