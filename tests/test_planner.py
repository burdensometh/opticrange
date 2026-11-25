from __future__ import annotations

from dataclasses import replace
import unittest

from opticrange.errors import BudgetExceeded
from opticrange.routing import Demand, LightpathPlanner, exhaustive_continuous_plan

from tests.fixtures import budget, regenerators, service, topology


class PlannerTests(unittest.TestCase):
    def test_continuous_matches_independent_reference(self) -> None:
        app = service()
        demand = Demand("svc-cont", "A", "D", 6, guard_slots=1)
        planner = app.planner()
        plan = planner.plan_continuous(demand)
        reference = exhaustive_continuous_plan(
            app.topology,
            app.ledger.spectrum.snapshot(),
            app.ledger.regenerators.snapshot(),
            app.budget,
            demand,
        )
        self.assertEqual(plan.span_ids, reference.span_ids)
        self.assertEqual(plan.sections[0].occupied, reference.occupied)
        self.assertEqual(plan.span_ids, ("AB", "BD"))

    def test_regeneration_changes_frequency_by_section(self) -> None:
        app = service()
        # Exclude both short transparent alternatives to force A-E-D.
        demand = Demand("svc-regen", "A", "D", 6, allow_regeneration=True)
        planner = app.planner()
        plan = planner.plan_regenerated(
            demand,
            forbidden_spans={"AB", "AC", "AF"},
        )
        self.assertEqual(plan.span_ids, ("AE", "ED"))
        self.assertEqual(plan.regeneration_nodes, ("E",))
        self.assertEqual(len(plan.sections), 2)
        self.assertTrue(all(section.proof.feasible for section in plan.sections))

    def test_transparent_plan_rejects_long_path(self) -> None:
        app = service()
        demand = Demand("svc-long", "A", "D", 4)
        with self.assertRaises(BudgetExceeded):
            app.planner().plan_continuous(
                demand,
                forbidden_spans={"AB", "AC", "AF"},
            )

    def test_protected_pair_is_srlg_disjoint(self) -> None:
        app = service()
        demand = Demand("svc-protected", "A", "D", 5, protection="srlg")
        pair = app.planner().plan_protected(demand)
        working_risks = {
            risk for span in pair.working.span_ids for risk in app.topology.spans[span].srlgs
        }
        protection_risks = {
            risk for span in pair.protection.span_ids for risk in app.topology.spans[span].srlgs
        }
        self.assertFalse(working_risks & protection_risks)
        self.assertEqual(pair.working.span_ids, ("AB", "BD"))
        self.assertEqual(pair.protection.span_ids, ("AC", "CD"))


if __name__ == "__main__":
    unittest.main()
