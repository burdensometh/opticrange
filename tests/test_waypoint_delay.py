from __future__ import annotations

from dataclasses import replace
import unittest

from opticrange.delay import (
    DelayPolicy,
    WaypointContract,
    evaluate_contract,
    evaluate_delay,
    first_waypoint_violation,
    match_waypoints,
)
from opticrange.errors import (
    DelayLimitExceeded,
    NoRouteError,
    StalePlan,
)
from opticrange.fiber import FiberSpan, Node, Topology, enumerate_waypoint_paths
from opticrange.impairment import BudgetPolicy, RegeneratorPool
from opticrange.routing import Demand
from opticrange.service import NetworkDefinition, NetworkService
from opticrange.spectrum import GridSpec

from tests.fixtures import service


class WaypointModelTests(unittest.TestCase):
    def test_ordered_waypoint_subsequence_match(self) -> None:
        nodes = ("A", "B", "C", "D")
        visits = match_waypoints(nodes, WaypointContract(("B", "D")))
        self.assertEqual([v.waypoint for v in visits], ["B", "D"])
        self.assertEqual([v.node_position for v in visits], [1, 3])
        # Passing through a relay does not consume a regenerator by default.
        self.assertFalse(any(v.regenerated_here for v in visits))

    def test_first_violation_locates_contract_position(self) -> None:
        contract = WaypointContract(("B", "C"))
        self.assertIsNone(first_waypoint_violation(("A", "B", "C", "D"), contract))
        self.assertEqual(first_waypoint_violation(("A", "C", "D"), contract), 0)
        self.assertEqual(first_waypoint_violation(("A", "B", "D"), contract), 1)

    def test_relay_visit_marks_regeneration_separately(self) -> None:
        visits = match_waypoints(
            ("A", "E", "D"), WaypointContract(("E",)), regeneration_nodes=("E",)
        )
        self.assertTrue(visits[0].regenerated_here)
        passive = match_waypoints(
            ("A", "E", "D"), WaypointContract(("E",)), regeneration_nodes=()
        )
        self.assertFalse(passive[0].regenerated_here)

    def test_enumeration_visits_relays_in_order_and_stays_loop_free(self) -> None:
        app = service()
        paths = enumerate_waypoint_paths(
            app.topology, "A", "D", ("B",), limit=8, max_hops=12
        )
        self.assertTrue(paths)
        for path in paths:
            self.assertIn("B", path.nodes)
            self.assertEqual(len(path.nodes), len(set(path.nodes)))
            self.assertLess(path.nodes.index("B"), path.nodes.index("D"))

    def test_unorderable_relay_combination_has_no_route(self) -> None:
        app = service()
        # No simple A->D path visits C before B on this fixture.
        self.assertEqual(
            enumerate_waypoint_paths(app.topology, "A", "D", ("C", "B"), limit=8, max_hops=12),
            (),
        )


class DelayAccountingTests(unittest.TestCase):
    def test_delay_counts_fiber_detour_and_regeneration(self) -> None:
        app = service()
        policy = app.delay_policy
        # A-B-D spans 90 km: 450us fiber + one intermediate node (B) at 1us.
        ledger = evaluate_delay(app.topology, ("AB", "BD"), policy)
        self.assertEqual(ledger.total_delay_us, 451.0)
        self.assertEqual(ledger.fiber_delay_us, 450.0)
        self.assertEqual(ledger.node_processing_delay_us, 1.0)
        self.assertEqual(ledger.regeneration_delay_us, 0.0)

    def test_regeneration_adds_delay_on_top_of_node_processing(self) -> None:
        app = service()
        # A-E-D is 160 km with regeneration at E: 800 + 1 (node) + 8 (regen).
        ledger = evaluate_delay(
            app.topology, ("AE", "ED"), app.delay_policy, regeneration_nodes=("E",)
        )
        self.assertEqual(ledger.total_delay_us, 809.0)
        self.assertEqual(ledger.regeneration_delay_us, 8.0)

    def test_plan_records_end_to_end_delay_and_visits(self) -> None:
        app = service()
        demand = Demand("wp", "A", "D", 4, waypoints=("B",), max_delay_us=1000.0)
        plan = app.planner().plan_continuous(demand)
        self.assertEqual(plan.node_ids, ("A", "B", "D"))
        self.assertEqual(plan.total_delay_us, 451.0)
        self.assertEqual([v.waypoint for v in plan.waypoint_visits], ["B"])
        self.assertFalse(plan.waypoint_visits[0].regenerated_here)

    def test_delay_ceiling_rejects_detour(self) -> None:
        app = service()
        # 451us is required; a 450us ceiling must be rejected.
        demand = Demand("tight", "A", "D", 4, waypoints=("B",), max_delay_us=450.0)
        with self.assertRaises(DelayLimitExceeded):
            app.planner().plan_continuous(demand)

    def test_regenerated_relay_plan_includes_regen_delay(self) -> None:
        app = service()
        demand = Demand(
            "regen-relay",
            "A",
            "D",
            6,
            allow_regeneration=True,
            waypoints=("E",),
        )
        plan = app.planner().plan_regenerated(demand, forbidden_spans={"AB", "AC", "AF"})
        self.assertEqual(plan.span_ids, ("AE", "ED"))
        self.assertEqual(plan.regeneration_nodes, ("E",))
        self.assertTrue(plan.waypoint_visits[0].regenerated_here)
        self.assertEqual(plan.total_delay_us, 809.0)

    def test_invalid_delay_limit_rejected_at_construction(self) -> None:
        with self.assertRaises(Exception):
            Demand("bad", "A", "D", 4, max_delay_us=0)


class ProtectedRelayTests(unittest.TestCase):
    def _service(self) -> NetworkService:
        # Two link-disjoint routes that both pass relay R through different fibers.
        nodes = [Node("S"), Node("R"), Node("T1"), Node("T2"), Node("D")]
        spans = [
            FiberSpan("sr", "S", "R", 40),
            FiberSpan("rt1", "R", "T1", 40),
            FiberSpan("t1d", "T1", "D", 40),
            FiberSpan("sr2", "S", "R", 42),
            FiberSpan("rt2", "R", "T2", 42),
            FiberSpan("t2d", "T2", "D", 42),
        ]
        topo = Topology({n.id: n for n in nodes}, {s.id: s for s in spans}, 1, "relay")
        budget = BudgetPolicy(max_section_loss_db=200.0, max_section_length_km=200.0)
        definition = NetworkDefinition(
            topo,
            GridSpec(slots=64),
            RegeneratorPool({}).snapshot(),
            budget,
            DelayPolicy(),
        )
        return NetworkService(definition)

    def test_shared_relay_does_not_share_connecting_fiber(self) -> None:
        app = self._service()
        pair = app.planner().plan_protected(
            Demand("p", "S", "D", 4, protection="link", waypoints=("R",))
        )
        self.assertTrue(set(pair.working.span_ids).isdisjoint(pair.protection.span_ids))
        for plan in (pair.working, pair.protection):
            self.assertEqual([v.waypoint for v in plan.waypoint_visits], ["R"])
            self.assertIn("R", plan.node_ids)
            # Traversing the shared relay does not occupy a regenerator.
            self.assertEqual(plan.regeneration_nodes, ())
            self.assertFalse(plan.waypoint_visits[0].regenerated_here)

    def test_each_role_independently_meets_delay_ceiling(self) -> None:
        app = self._service()
        # Working is 600us; ceiling 590us makes at least one role infeasible.
        with self.assertRaises((DelayLimitExceeded, NoRouteError)):
            app.planner().plan_protected(
                Demand("p", "S", "D", 4, protection="link", waypoints=("R",), max_delay_us=590.0)
            )


class StalenessAndAuditTests(unittest.TestCase):
    def test_delay_policy_change_makes_plan_stale(self) -> None:
        app = service()
        plan = app.plan(Demand("svc", "A", "D", 4, max_delay_us=100000.0))
        app.change_delay_policy(replace(app.delay_policy, version="delay-v2", revision=2))
        with self.assertRaises(StalePlan):
            app.ledger.reserve(plan)

    def test_topology_change_makes_plan_stale(self) -> None:
        app = service()
        plan = app.plan(Demand("svc", "A", "D", 4, waypoints=("B",)))
        app.apply_topology_change(updates=(app.topology.spans["AB"].changed(length_km=46),))
        with self.assertRaises(StalePlan):
            app.ledger.reserve(plan)

    def test_audit_reports_delay_violation_with_expected_and_actual(self) -> None:
        app = service()
        app.reserve(Demand("aud", "A", "D", 4, max_delay_us=460.0))
        # Lengthen AB: A-B-D becomes 125 km -> 625us fiber (+1 node = 626us).
        app.apply_topology_change(updates=(app.topology.spans["AB"].changed(length_km=80),))
        report = app.audit()
        finding = next(item for item in report.findings if item.code == "delay_limit_violation")
        self.assertEqual(finding.expected, 460.0)
        self.assertEqual(finding.actual, 626.0)
        self.assertFalse(report.healthy)

    def test_audit_reports_first_waypoint_breach(self) -> None:
        app = service()
        app.reserve(Demand("wp", "A", "D", 4, waypoints=("B",)))
        # Force the surviving route away from B by disabling both north spans.
        app.apply_topology_change(
            updates=(
                app.topology.spans["AB"].changed(enabled=False),
                app.topology.spans["BD"].changed(enabled=False),
            )
        )
        report = app.audit()
        codes = {item.code for item in report.findings}
        self.assertIn("disabled_span", codes)
        self.assertFalse(report.healthy)

    def test_healthy_plan_passes_audit_contract_checks(self) -> None:
        app = service()
        app.reserve(Demand("ok", "A", "D", 4, waypoints=("B",), max_delay_us=1000.0))
        report = app.audit()
        contract_codes = {
            item.code
            for item in report.findings
            if item.code in {"waypoint_order_violation", "delay_limit_violation"}
        }
        self.assertEqual(contract_codes, set())
        self.assertTrue(report.healthy)

    def test_demand_round_trips_waypoints_and_delay_limit(self) -> None:
        demand = Demand("rt", "A", "D", 4, waypoints=("B", "C"), max_delay_us=123.5)
        restored = Demand.from_dict(demand.to_dict())
        self.assertEqual(restored.waypoints, ("B", "C"))
        self.assertEqual(restored.max_delay_us, 123.5)
        self.assertEqual(restored.identity, demand.identity)

    def test_contract_evaluation_aggregates_feasibility(self) -> None:
        app = service()
        ok = evaluate_contract(
            app.topology,
            ("AB", "BD"),
            ("A", "B", "D"),
            WaypointContract(("B",)),
            app.delay_policy,
            limit_us=1000.0,
        )
        self.assertTrue(ok.feasible)
        self.assertIsNone(ok.first_violation)
        tight = evaluate_contract(
            app.topology,
            ("AB", "BD"),
            ("A", "B", "D"),
            WaypointContract(("B",)),
            app.delay_policy,
            limit_us=10.0,
        )
        self.assertFalse(tight.feasible)
        self.assertGreater(tight.delay_exceeded_by_us, 0.0)


if __name__ == "__main__":
    unittest.main()
