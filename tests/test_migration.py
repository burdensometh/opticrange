from __future__ import annotations

import unittest

from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy
from opticrange.migration import (
    build_migration_plan,
    execute_migration_plan,
    reconcile,
)
from opticrange.migration.scenario import SeededService, build_seeded_ledger
from opticrange.spectrum import GridSpec, SlotRange, SpectrumMaskIndex


def diamond_topology() -> Topology:
    nodes = {item.id: item for item in (Node("A"), Node("B"), Node("C"), Node("D"))}
    spans = [
        FiberSpan(span_id, source, target, 40, slot_bands=((0, 64),))
        for span_id, source, target in (
            ("AB", "A", "B"),
            ("BD", "B", "D"),
            ("AC", "A", "C"),
            ("CD", "C", "D"),
        )
    ]
    return Topology(nodes, {item.id: item for item in spans}, 1, "defrag")


def budget() -> BudgetPolicy:
    return BudgetPolicy(
        version="test-budget-v1",
        max_section_loss_db=26,
        max_section_length_km=110,
        launch_osnr_db=32,
        min_osnr_db=12,
    )


def grid() -> GridSpec:
    return GridSpec(slots=64, reserved=(SlotRange(30, 34),))


class DefragmentationTests(unittest.TestCase):
    def _ledger(self, layout):
        services = tuple(
            SeededService(
                service_id=service_id,
                span_ids=span_ids,
                node_ids=node_ids,
                occupied=occupied,
                payload_slots=4,
                guard_slots=1,
            )
            for service_id, span_ids, node_ids, occupied in layout
        )
        return build_seeded_ledger(
            topology=diamond_topology(),
            grid=grid(),
            budget=budget(),
            services=services,
        )

    def test_compaction_frees_contiguous_run_and_matches_reference(self) -> None:
        layout = tuple(
            (sid, ("AB", "BD"), ("A", "B", "D"), occ)
            for sid, occ in (
                ("n1", (0, 6)),
                ("n2", (10, 16)),
                ("n3", (20, 26)),
                ("n4", (34, 40)),
                ("n5", (44, 50)),
                ("n6", (54, 60)),
            )
        ) + tuple(
            (sid, ("AC", "CD"), ("A", "C", "D"), occ)
            for sid, occ in (
                ("u1", (0, 6)),
                ("u2", (10, 16)),
                ("u3", (20, 26)),
                ("u4", (34, 40)),
                ("u5", (44, 50)),
                ("u6", (54, 60)),
            )
        )
        ledger = self._ledger(layout)
        plan = build_migration_plan(ledger)
        self.assertTrue(plan.feasible)
        execution = execute_migration_plan(ledger, plan)
        self.assertTrue(execution.ok)
        report = reconcile(ledger, plan)
        self.assertTrue(report.ok)
        self.assertTrue(report.reference_matches)
        index = SpectrumMaskIndex(ledger.topology, ledger.spectrum.snapshot())
        largest = max(run.width for run in index.span("AB").free_ranges)
        self.assertGreaterEqual(largest, 12)

    def test_routes_are_preserved(self) -> None:
        layout = (
            ("n1", ("AB", "BD"), ("A", "B", "D"), (0, 6)),
            ("n2", ("AB", "BD"), ("A", "B", "D"), (12, 18)),
            ("u1", ("AC", "CD"), ("A", "C", "D"), (0, 6)),
            ("u2", ("AC", "CD"), ("A", "C", "D"), (12, 18)),
        )
        ledger = self._ledger(layout)
        plan = build_migration_plan(ledger)
        for step in plan.steps:
            for plan_item in step.plans:
                if step.service_id.startswith("n"):
                    self.assertEqual(plan_item.span_ids, ("AB", "BD"))
                else:
                    self.assertEqual(plan_item.span_ids, ("AC", "CD"))

    def test_step_ordering_has_no_forward_blocking(self) -> None:
        layout = tuple(
            (f"s{index}", ("AB", "BD"), ("A", "B", "D"), (start, start + 6))
            for index, start in enumerate((0, 10, 20, 34, 44, 54))
        )
        ledger = self._ledger(layout)
        plan = build_migration_plan(ledger)
        positions = {step.service_id: step.index for step in plan.steps}
        for step in plan.steps:
            for blocker in step.blocked_by:
                # A blocker either does not move or appears strictly earlier.
                if blocker in positions:
                    self.assertLess(positions[blocker], step.index)

    def test_engine_target_matches_independent_reference_on_many_layouts(self) -> None:
        from opticrange.migration.reference import verify_target_against_reference
        from opticrange.migration.target import compute_target_state

        scattered = (0, 8, 16, 34, 42, 50, 58)
        layouts = (
            tuple(
                (f"a{i}", ("AB", "BD"), ("A", "B", "D"), (start, start + 6))
                for i, start in enumerate(scattered)
            ),
            tuple(
                (f"b{i}", ("AC", "CD"), ("A", "C", "D"), (start, start + 6))
                for i, start in enumerate(scattered)
            ),
        )
        for layout in layouts:
            ledger = self._ledger(layout)
            target = compute_target_state(ledger)
            ok, mismatches = verify_target_against_reference(ledger, target)
            self.assertTrue(ok, mismatches)

    def test_scoped_reference_includes_background_occupancy(self) -> None:
        from opticrange.migration.reference import verify_target_against_reference
        from opticrange.migration.target import compute_target_state

        layout = tuple(
            (f"s{index}", ("AB", "BD"), ("A", "B", "D"), (start, start + 6))
            for index, start in enumerate((0, 10, 20, 34))
        )
        ledger = self._ledger(layout)
        target = compute_target_state(ledger, service_ids=("s1", "s3"))
        self.assertEqual(
            sorted(item.service_id for item in target.placements), ["s1", "s3"]
        )
        ok, mismatches = verify_target_against_reference(
            ledger, target
        )
        self.assertTrue(ok, mismatches)


if __name__ == "__main__":
    unittest.main()
