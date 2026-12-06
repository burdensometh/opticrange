from __future__ import annotations

import tempfile
import unittest

from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy
from opticrange.migration import (
    build_migration_plan,
    execute_migration_plan,
    reconcile,
)
from opticrange.migration.scenario import SeededService, build_seeded_ledger
from opticrange.spectrum import ClaimPhase, GridSpec, SlotRange


class InjectedFailure(RuntimeError):
    pass


def chain_topology(slots: int = 40) -> Topology:
    nodes = {item.id: item for item in (Node("A"), Node("B"), Node("D"))}
    spans = [
        FiberSpan("AB", "A", "B", 40, slot_bands=((0, slots),)),
        FiberSpan("BD", "B", "D", 40, slot_bands=((0, slots),)),
    ]
    return Topology(nodes, {item.id: item for item in spans}, 1, "chain")


def budget() -> BudgetPolicy:
    return BudgetPolicy(
        version="test-budget-v1",
        max_section_loss_db=26,
        max_section_length_km=110,
        launch_osnr_db=32,
        min_osnr_db=12,
    )


def seeded(layout, topology, grid):
    services = tuple(
        SeededService(sid, spans, nodes, occ, 4, 1)
        for sid, spans, nodes, occ in layout
    )
    return build_seeded_ledger(
        topology=topology, grid=grid, budget=budget(), services=services
    )


class MigrationFailureTests(unittest.TestCase):
    def test_failed_step_rolls_back_while_switched_service_stays(self) -> None:
        topology = chain_topology(40)
        grid = GridSpec(slots=40)
        layout = tuple(
            (f"s{i}", ("AB", "BD"), ("A", "B", "D"), (start, start + 6))
            for i, start in enumerate((0, 10, 20, 30))
        )
        ledger = seeded(layout, topology, grid)
        plan = build_migration_plan(ledger, verify=False)

        first = plan.steps[0]
        ledger.migrate(first.replacement, expected_generation=first.from_generation)
        switched_id = first.service_id

        calls = {"n": 0}

        def fail(stage: str, transaction_id: str) -> None:
            del transaction_id
            if stage == "spectrum_prepared":
                calls["n"] += 1
                if calls["n"] == 1:
                    raise InjectedFailure(stage)

        ledger._failpoint = fail
        second = plan.steps[1]
        with self.assertRaises(InjectedFailure):
            ledger.migrate(
                second.replacement, expected_generation=second.from_generation
            )
        # No prepared claims survive the aborted transaction.
        self.assertFalse(
            [
                claim
                for claim in ledger.spectrum.snapshot().claims
                if claim.phase is ClaimPhase.PREPARED
            ]
        )
        # Switched service keeps its new generation; the failed service keeps
        # its old generation.
        self.assertEqual(ledger.active(switched_id).generation, first.to_generation)
        self.assertEqual(
            ledger.active(second.service_id).generation, second.from_generation
        )

        # Removing the failpoint and resuming completes the plan.
        ledger._failpoint = None
        execution = execute_migration_plan(ledger, plan)
        self.assertTrue(execution.ok)
        report = reconcile(ledger, plan)
        self.assertTrue(report.ok)
        self.assertTrue(report.reference_matches)

    def test_parking_breaks_cycle_and_compacts(self) -> None:
        topology = chain_topology(30)
        grid = GridSpec(slots=30)
        layout = (
            ("s1", ("AB", "BD"), ("A", "B", "D"), (12, 18)),
            ("s2", ("AB", "BD"), ("A", "B", "D"), (0, 6)),
            ("s3", ("AB", "BD"), ("A", "B", "D"), (6, 12)),
        )
        ledger = seeded(layout, topology, grid)
        plan = build_migration_plan(ledger, verify=False)
        self.assertTrue(plan.feasible)
        self.assertTrue(any(step.cycle_breaker for step in plan.steps))
        self.assertTrue(plan.cycles)
        execution = execute_migration_plan(ledger, plan)
        self.assertTrue(execution.ok)
        # Re-running is idempotent: no step is migrated twice.
        rerun = execute_migration_plan(ledger, plan)
        self.assertTrue(rerun.ok)
        self.assertNotIn("migrated", {item.status for item in rerun.completed})
        report = reconcile(ledger, plan)
        self.assertTrue(report.ok)

    def test_fully_packed_swap_is_reported_unbreakable(self) -> None:
        topology = chain_topology(24)
        grid = GridSpec(slots=24)
        layout = (
            ("s1", ("AB", "BD"), ("A", "B", "D"), (18, 24)),
            ("s2", ("AB", "BD"), ("A", "B", "D"), (12, 18)),
            ("s3", ("AB", "BD"), ("A", "B", "D"), (6, 12)),
            ("s4", ("AB", "BD"), ("A", "B", "D"), (0, 6)),
        )
        ledger = seeded(layout, topology, grid)
        plan = build_migration_plan(ledger, verify=False)
        self.assertFalse(plan.feasible)
        self.assertTrue(plan.infeasible_services)
        with self.assertRaises(Exception):
            execute_migration_plan(ledger, plan)

    def test_durable_state_recovers_and_reconciles(self) -> None:
        topology = chain_topology(40)
        grid = GridSpec(slots=40)
        layout = tuple(
            (f"s{i}", ("AB", "BD"), ("A", "B", "D"), (start, start + 6))
            for i, start in enumerate((0, 10, 20, 30))
        )
        services = tuple(
            SeededService(sid, spans, nodes, occ, 4, 1)
            for sid, spans, nodes, occ in layout
        )
        with tempfile.TemporaryDirectory() as directory:
            ledger = build_seeded_ledger(
                topology=topology,
                grid=grid,
                budget=budget(),
                services=services,
                state_dir=directory,
            )
            plan = build_migration_plan(ledger, verify=False)
            execution = execute_migration_plan(ledger, plan)
            self.assertTrue(execution.ok)
            from opticrange.reservation import ReservationLedger
            from opticrange.impairment import RegeneratorPool

            reopened = ReservationLedger.open(
                topology,
                budget(),
                ledger.spectrum,
                RegeneratorPool({}),
                directory,
            )
            self.assertEqual(
                {
                    record.service_id: record.generation
                    for record in reopened.records
                    if record.active
                },
                {
                    record.service_id: record.generation
                    for record in ledger.records
                    if record.active
                },
            )


if __name__ == "__main__":
    unittest.main()
