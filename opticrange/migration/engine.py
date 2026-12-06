"""Deadlock-free make-before-break migration sequencing.

The sequencer turns a validated target state into an ordered list of
:class:`MigrationStep` objects.  At every iteration it schedules a service
whose target placement conflicts with no *other* currently-committed service.
If none is ready, the blocking graph contains a cycle; one service on a cycle
is parked on a free interval that no target placement will later need, which
breaks the cycle without disturbing any other service.

Failure semantics are enforced by the ledger at execution time: each step is
one atomic transaction (prepare new -> commit new generation -> release old
generation).  A failed step rolls back entirely, so switched services stay on
their new generation and unswitched services keep their old generation.
"""

from __future__ import annotations

from dataclasses import replace

from ..codec import digest
from ..errors import ValidationError
from ..fiber import Topology
from ..impairment import evaluate_path
from ..routing import LightpathPlan, PlanPair
from ..reservation import ReservationLedger, ReservationRecord
from ..spectrum import SlotRange
from .model import (
    BudgetEvidence,
    CycleEvidence,
    MigrationPlan,
    MigrationStep,
    ProtectionEvidence,
    ResourceLock,
)
from .occupancy import OccupancyView, Placement, placement_from_pair
from .pin import pin_plan
from .reference import verify_target_against_reference
from .target import compute_target_state


def _locks_for(replacement: LightpathPlan | PlanPair) -> tuple[ResourceLock, ...]:
    plans = (
        (replacement.working, replacement.protection)
        if isinstance(replacement, PlanPair)
        else (replacement,)
    )
    locks: list[ResourceLock] = []
    for plan in plans:
        regen_nodes = set(plan.regeneration_nodes)
        for section in plan.sections:
            for span_id in section.span_ids:
                node = section.target if section.target in regen_nodes else None
                locks.append(
                    ResourceLock(
                        span_id,
                        (section.occupied.start, section.occupied.end),
                        plan.role,
                        node,
                    )
                )
    return tuple(sorted(locks, key=lambda item: (item.span_id, item.occupied, item.role)))


def _release_locks_for(placement: Placement) -> tuple[ResourceLock, ...]:
    locks: list[ResourceLock] = []
    for plan in placement.plans:
        regen_nodes = set(plan.regeneration_nodes)
        for section in plan.sections:
            for span_id in section.span_ids:
                node = section.target if section.target in regen_nodes else None
                locks.append(
                    ResourceLock(
                        span_id,
                        (section.occupied.start, section.occupied.end),
                        plan.role,
                        node,
                    )
                )
    return tuple(sorted(locks, key=lambda item: (item.span_id, item.occupied, item.role)))


def _budget_evidence(replacement: LightpathPlan | PlanPair) -> tuple[BudgetEvidence, ...]:
    plans = (
        (replacement.working, replacement.protection)
        if isinstance(replacement, PlanPair)
        else (replacement,)
    )
    return tuple(BudgetEvidence.from_plan(plan) for plan in plans)


def _protection_evidence(
    topology: Topology,
    replacement: LightpathPlan | PlanPair,
) -> ProtectionEvidence | None:
    if not isinstance(replacement, PlanPair):
        return None
    working = set(replacement.working.span_ids)
    protection = set(replacement.protection.span_ids)
    shared = tuple(sorted(working & protection))
    disjoint = not shared
    if replacement.separation == "srlg":
        working_risks = {
            value for item in replacement.working.span_ids
            for value in topology.spans[item].srlgs
        }
        protection_risks = {
            value for item in replacement.protection.span_ids
            for value in topology.spans[item].srlgs
        }
        disjoint = disjoint and not (working_risks & protection_risks)
    working_lineages = {topology.spans[item].lineage for item in replacement.working.span_ids}
    protection_lineages = {
        topology.spans[item].lineage for item in replacement.protection.span_ids
    }
    disjoint = disjoint and not (working_lineages & protection_lineages)
    return ProtectionEvidence(
        replacement.separation,
        replacement.working.span_ids,
        replacement.protection.span_ids,
        shared,
        disjoint,
    )


def _same_placement(left: Placement, right: Placement) -> bool:
    return sorted(lock[:3] for lock in left.locks()) == sorted(
        lock[:3] for lock in right.locks()
    ) and left.regenerators() == right.regenerators() and tuple(
        plan.span_ids for plan in left.plans
    ) == tuple(plan.span_ids for plan in right.plans)


def _blocking_cycle(
    service: str,
    view: OccupancyView,
    targets: dict[str, Placement],
    eligible: frozenset[str],
) -> list[str]:
    """Follow blocker edges from ``service`` until the first repeated node.

    Only services in ``eligible`` (the migration scope) are followed.  Claims
    held by out-of-scope services are fixed obstacles and appear as spectrum
    conflicts, but they cannot participate in a movable dependency chain.
    """

    path: list[str] = []
    seen: set[str] = set()
    current = service
    while current not in seen:
        seen.add(current)
        path.append(current)
        blockers = tuple(
            blocker
            for blocker in view.blockers(targets[current])
            if blocker in eligible
        )
        if not blockers:
            return []
        current = blockers[0]
    start = path.index(current)
    return path[start:] + [current]


def _retarget_with_interval(
    ledger: ReservationLedger,
    record: ReservationRecord,
    interval: SlotRange,
) -> LightpathPlan | PlanPair:
    """Build a plan pinned to a specific occupied interval on the current path.

    The route is unchanged, so the transparent-section proof is recomputed
    against the live impairment policy and then the slot interval is replaced.
    Protected pairs pin both roles independently.
    """

    def pin(plan: LightpathPlan) -> LightpathPlan:
        if interval.width != plan.demand.occupied_slots:
            raise ValidationError("parking interval width does not match the service demand")
        proof = evaluate_path(
            ledger.topology,
            plan.span_ids,
            ledger.budget,
            plan.regeneration_nodes,
        )
        if not proof.feasible:
            raise ValidationError("parking path lost budget feasibility")
        pinned = pin_plan(
            plan,
            interval,
            ledger.spectrum.snapshot(),
            ledger.regenerators.snapshot(),
        )
        return replace(pinned, proof=proof)

    if record.protection is None:
        return pin(record.working)
    return PlanPair(
        pin(record.working),
        pin(record.protection),
        record.protection.demand.protection,
    )


def build_migration_plan(
    ledger: ReservationLedger,
    *,
    service_ids: tuple[str, ...] | None = None,
    verify: bool = True,
    keep_routes: bool = True,
) -> MigrationPlan:
    """Compute a target state and sequence it into deadlock-free steps."""

    topology = ledger.topology
    target = compute_target_state(
        ledger, service_ids=service_ids, keep_routes=keep_routes
    )
    mismatches: tuple[dict[str, object], ...] = ()
    if verify:
        ok, mismatches = verify_target_against_reference(
            ledger, target, keep_routes=keep_routes
        )
        if not ok:
            raise ValidationError(
                "target state disagrees with the independent reference: "
                + digest(mismatches)[:12]
            )

    active = {record.service_id: record for record in ledger.records if record.active}
    current_placements: dict[str, Placement] = {}
    for service_id, record in active.items():
        replacement = (
            PlanPair(record.working, record.protection, record.protection.demand.protection)
            if record.protection is not None
            else record.working
        )
        current_placements[service_id] = placement_from_pair(
            service_id, record.generation, replacement
        )

    target_placements: dict[str, Placement] = {}
    infeasible: list[tuple[str, str]] = []
    for item in target.placements:
        if item.feasible:
            target_placements[item.service_id] = item.placement()
        else:
            message = str(item.error.get("message", "")) if item.error else "no placement"
            infeasible.append((item.service_id, message))

    view = OccupancyView(
        topology,
        ledger.spectrum.grid,
        tuple(current_placements.values()),
        ledger.regenerators.capacities,
    )

    # Intervals every target placement will occupy; parking must avoid these.
    target_reserved: set[tuple[str, int, int]] = set()
    for placement in target_placements.values():
        for span_id, start, end, _role in placement.locks():
            target_reserved.add((span_id, start, end))

    steps: list[MigrationStep] = []
    cycles: list[CycleEvidence] = []
    unchanged: list[str] = []
    pending = set(target_placements)
    eligible = frozenset(target_placements)
    # Services currently parked (target not yet reached).
    parked: set[str] = set()
    notes: list[str] = []
    if mismatches:
        notes.append("reference verification recorded mismatches")
    next_index = 0

    def add_step(
        service_id: str,
        kind: str,
        replacement: LightpathPlan | PlanPair,
        blocked_by: tuple[str, ...],
        *,
        cycle_breaker: bool = False,
        note: str = "",
    ) -> MigrationStep:
        nonlocal next_index
        record = active[service_id]
        current = view.placement(service_id)
        target_placement = placement_from_pair(
            service_id, current.generation + 1, replacement
        )
        step = MigrationStep(
            index=next_index,
            service_id=service_id,
            kind=kind,
            from_generation=current.generation,
            to_generation=current.generation + 1,
            replacement=replacement,
            locks=_locks_for(replacement),
            budget=_budget_evidence(replacement),
            protection=_protection_evidence(topology, replacement),
            blocked_by=blocked_by,
            releases_after_switch=_release_locks_for(current),
            cycle_breaker=cycle_breaker,
            note=note,
        )
        view.apply(current, target_placement)
        next_index += 1
        steps.append(step)
        return step

    while pending:
        ready = sorted(
            service_id
            for service_id in pending
            if not tuple(
                blocker
                for blocker in view.blockers(target_placements[service_id])
                if blocker in eligible
            )
        )
        if ready:
            service_id = ready[0]
            record = active[service_id]
            current = view.placement(service_id)
            target_placement = target_placements[service_id]
            if _same_placement(current, target_placement):
                unchanged.append(service_id)
                pending.remove(service_id)
                continue
            kind = "parked_to_target" if service_id in parked else "direct"
            replacement = next(
                item.replacement
                for item in target.placements
                if item.service_id == service_id
            )
            add_step(service_id, kind, replacement, ())
            pending.remove(service_id)
            parked.discard(service_id)
            continue

        # Deadlock: follow blocker edges to extract a concrete cycle.
        cycle_seed = sorted(pending)[0]
        cycle_nodes = _blocking_cycle(
            cycle_seed, view, target_placements, eligible
        )
        if not cycle_nodes:
            # Defensive: seed had a blocker chain that drained; retry the loop.
            continue
        cycle_services = tuple(dict.fromkeys(cycle_nodes[:-1]))
        edges = tuple(
            (cycle_nodes[i], cycle_nodes[i + 1]) for i in range(len(cycle_nodes) - 1)
        )
        victim = cycle_services[0]
        victim_record = active[victim]
        # Choose a parking interval on the victim's *current* path that avoids
        # every future target interval.
        victim_plan = view.placement(victim).plans[0]
        interval = view.find_parking_interval(
            victim_plan,
            target_reserved=frozenset(target_reserved),
        )
        if interval is None:
            infeasible.append(
                (victim, "deadlock cycle cannot be broken: no parking interval")
            )
            pending.remove(victim)
            cycles.append(
                CycleEvidence(cycle_services, edges, victim, ())
            )
            continue
        parking_replacement = _retarget_with_interval(ledger, victim_record, interval)
        parking_locks = _locks_for(parking_replacement)
        blockers = view.blockers(
            placement_from_pair(victim, view.placement(victim).generation + 1, parking_replacement)
        )
        if blockers:
            infeasible.append(
                (
                    victim,
                    "deadlock cycle cannot be broken: parking placement still blocked",
                )
            )
            pending.remove(victim)
            cycles.append(CycleEvidence(cycle_services, edges, victim, parking_locks))
            continue
        add_step(
            victim,
            "parking",
            parking_replacement,
            (),
            cycle_breaker=True,
            note="breaks blocking cycle: " + " -> ".join(cycle_nodes),
        )
        parked.add(victim)
        cycles.append(CycleEvidence(cycle_services, edges, victim, parking_locks))

    target_identity = digest(
        [
            placement.locks()
            for placement in sorted(target_placements.values(), key=lambda item: item.service_id)
        ]
        + [list(item) for item in infeasible]
    )[:24]
    return MigrationPlan(
        format="opticrange-migration-plan-v1",
        topology_revision=topology.revision,
        topology_identity=topology.identity,
        spectrum_revision=ledger.spectrum.revision,
        spectrum_identity=ledger.spectrum.snapshot().identity,
        regenerator_revision=ledger.regenerators.revision,
        regenerator_identity=ledger.regenerators.snapshot().identity,
        budget_policy_identity=ledger.budget.identity,
        steps=tuple(steps),
        cycles=tuple(cycles),
        unchanged_services=tuple(sorted(unchanged)),
        infeasible_services=tuple(infeasible),
        target_identity=target_identity,
        notes=tuple(notes),
    )
