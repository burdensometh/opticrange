"""Deterministic fragmented-scenario fixtures for migration demonstrations.

Real fragmentation is created by *seizing* non-first-fit intervals: narrow
services are placed at deliberately scattered positions so the free space is
split into runs shorter than a wide lightpath's occupied width.  The seeder
constructs the spectrum claims and the matching reservation records together,
so the ledger is internally consistent (every committed claim has an owner
record and vice versa).
"""

from __future__ import annotations

from dataclasses import dataclass

from ..impairment import BudgetPolicy, RegeneratorPool, evaluate_path
from ..reservation import ReservationLedger, ReservationRecord, ReservationStatus
from ..routing import Demand, LightpathPlan, PlanSection, SearchStats
from ..spectrum import Claim, ClaimPhase, GridSpec, SlotRange, SpectrumState


@dataclass(frozen=True, slots=True)
class SeededService:
    service_id: str
    span_ids: tuple[str, ...]
    node_ids: tuple[str, ...]
    occupied: tuple[int, int]
    payload_slots: int
    guard_slots: int


def build_seeded_ledger(
    *,
    topology: "object",
    grid: GridSpec,
    budget: BudgetPolicy,
    services: tuple[SeededService, ...],
    state_dir: "object | None" = None,
) -> ReservationLedger:
    """Create a ledger whose claims and records both reflect the seed layout."""

    state = SpectrumState(grid)
    prepared: list[Claim] = []
    for service in services:
        start, end = service.occupied
        payload = SlotRange(start + service.guard_slots, end - service.guard_slots)
        for span_id in service.span_ids:
            prepared.append(
                Claim(
                    span_id,
                    SlotRange(start, end),
                    payload,
                    service.service_id,
                    1,
                    f"seed:{service.service_id}",
                    ClaimPhase.PREPARED,
                )
            )
    if prepared:
        state.prepare(prepared, expected_revision=state.revision)
        for service in services:
            state.commit_transaction(f"seed:{service.service_id}")

    pool = RegeneratorPool({})
    ledger = ReservationLedger(
        topology, budget, state, pool, state_dir=state_dir
    )
    for service in services:
        demand = Demand(
            service.service_id,
            service.node_ids[0],
            service.node_ids[-1],
            service.payload_slots,
            guard_slots=service.guard_slots,
        )
        proof = evaluate_path(topology, service.span_ids, budget)
        start, end = service.occupied
        section = PlanSection(
            0,
            service.node_ids[0],
            service.node_ids[-1],
            service.span_ids,
            SlotRange(start, end),
            SlotRange(start + service.guard_slots, end - service.guard_slots),
            proof.sections[0],
            False,
        )
        plan = LightpathPlan(
            demand=demand,
            role="working",
            span_ids=service.span_ids,
            node_ids=service.node_ids,
            sections=(section,),
            proof=proof,
            topology_revision=topology.revision,
            topology_identity=topology.identity,
            spectrum_revision=state.revision,
            spectrum_identity=state.snapshot().identity,
            regenerator_revision=1,
            regenerator_identity=pool.snapshot().identity,
            budget_policy_identity=budget.identity,
            stats=SearchStats(),
            explanation=("seeded fragmented placement",),
        )
        ledger.sequence += 1
        ledger._records[(service.service_id, 1)] = ReservationRecord(
            service.service_id,
            1,
            plan,
            None,
            f"seed:{service.service_id}",
            ReservationStatus.COMMITTED,
            ledger.sequence,
        )
        ledger._active[service.service_id] = 1
    ledger.revision += 1
    if state_dir is not None:
        ledger.save()
    return ledger
