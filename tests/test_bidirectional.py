from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from opticrange.codec import read_json
from opticrange.errors import BudgetExceeded, NoRouteError, ReservationConflict, StalePlan, ValidationError
from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import RegeneratorPool
from opticrange.reservation import ReservationLedger
from opticrange.routing import BidirectionalDemand, BidirectionalPlan, Demand
from opticrange.scenario import ScenarioRunner
from opticrange.service import NetworkDefinition, NetworkService
from opticrange.spectrum import SpectrumState

from tests.fixtures import budget, grid, regenerators, service, topology


class InjectedFailure(RuntimeError):
    pass


def shared_span_service() -> NetworkService:
    """Both directions are forced over the same directed span XB."""
    nodes = {item: Node(item) for item in ("A", "B", "X", "D")}
    spans = [
        FiberSpan("AX", "A", "X", 35),
        FiberSpan("XB", "X", "B", 35),
        FiberSpan("BD", "B", "D", 35),
        FiberSpan("DX", "D", "X", 35),
        FiberSpan("BA", "B", "A", 35),
    ]
    topo = Topology(nodes, {item.id: item for item in spans}, 1, "shared-span")
    definition = NetworkDefinition(topo, grid(), regenerators().snapshot(), budget())
    return NetworkService(definition)


def regenerating_service(capacity: int) -> NetworkService:
    """Both directions must regenerate at E to reach the other endpoint."""
    nodes = {
        "A": Node("A"),
        "D": Node("D"),
        "E": Node("E", regeneration_capable=True),
    }
    spans = [
        FiberSpan("AE", "A", "E", 80),
        FiberSpan("ED", "E", "D", 80),
        FiberSpan("DE", "D", "E", 80),
        FiberSpan("EA", "E", "A", 80),
    ]
    topo = Topology(nodes, {item.id: item for item in spans}, 1, "regen-bidi")
    pool = RegeneratorPool({"E": {"default": capacity}})
    definition = NetworkDefinition(topo, grid(), pool.snapshot(), budget())
    return NetworkService(definition)


class BidirectionalReservationTests(unittest.TestCase):
    def test_protected_directions_share_one_generation_and_receipt(self) -> None:
        app = service()
        receipt = app.reserve(BidirectionalDemand("bidi", "A", "D", 5, protection="srlg"))
        self.assertEqual(receipt.generation, 1)
        self.assertFalse(receipt.replayed)
        self.assertIsNotNone(receipt.working_plan_identity)
        self.assertIsNotNone(receipt.protection_plan_identity)
        self.assertIsNotNone(receipt.reverse_working_plan_identity)
        self.assertIsNotNone(receipt.reverse_protection_plan_identity)
        record = app.ledger.active("bidi")
        self.assertIsNotNone(record)
        self.assertTrue(record.bidirectional)
        self.assertEqual(len(record.plans), 4)
        self.assertEqual(record.working.span_ids, ("AB", "BD"))
        self.assertEqual(record.protection.span_ids, ("AC", "CD"))
        self.assertEqual(record.reverse_working.span_ids, ("DB", "BA"))
        self.assertEqual(record.reverse_protection.span_ids, ("DC", "CA"))
        claims = app.ledger.spectrum.snapshot().claims
        self.assertEqual(len(claims), 8)
        self.assertTrue(all(item.owner == "bidi" and item.generation == 1 for item in claims))
        self.assertTrue(all(item.phase.value == "committed" for item in claims))

    def test_unprotected_bidirectional_reserves_two_paths(self) -> None:
        app = service()
        receipt = app.reserve(BidirectionalDemand("plain-bidi", "A", "D", 4))
        self.assertIsNone(receipt.protection_plan_identity)
        self.assertIsNotNone(receipt.reverse_working_plan_identity)
        self.assertIsNone(receipt.reverse_protection_plan_identity)
        record = app.ledger.active("plain-bidi")
        self.assertEqual(len(record.plans), 2)
        self.assertIsNone(record.protection)
        self.assertIsNone(record.reverse_protection)
        self.assertEqual(record.reverse_working.span_ids, ("DB", "BA"))

    def test_each_direction_satisfies_continuity_and_loss_independently(self) -> None:
        app = service()
        plan = app.plan(BidirectionalDemand("bidi", "A", "D", 5, protection="srlg"))
        self.assertIsInstance(plan, BidirectionalPlan)
        for item in plan.plans:
            self.assertTrue(item.proof.feasible)
            for section in item.sections:
                self.assertTrue(section.occupied.contains(section.payload))
        # Directions may pick different spans and slot intervals.
        self.assertNotEqual(plan.forward_working.span_ids, plan.reverse_working.span_ids)

    def test_replay_returns_same_receipt_and_conflicting_content_is_rejected(self) -> None:
        app = service()
        demand = BidirectionalDemand("bidi", "A", "D", 5, protection="link")
        plan = app.plan(demand)
        first = app.ledger.reserve(plan)
        replay = app.ledger.reserve(plan)
        self.assertTrue(replay.replayed)
        self.assertEqual(first.transaction_id, replay.transaction_id)
        self.assertEqual(first.generation, replay.generation)
        self.assertEqual(first.reverse_working_plan_identity, replay.reverse_working_plan_identity)
        other = app.plan(BidirectionalDemand("bidi", "A", "D", 6, protection="link"))
        with self.assertRaises(ReservationConflict):
            app.ledger.reserve(other)

    def test_stale_bidirectional_plan_leaves_no_partial_claims(self) -> None:
        app = service()
        plan = app.plan(BidirectionalDemand("bidi", "A", "D", 5, protection="srlg"))
        app.reserve(Demand("other", "A", "D", 5))
        before = app.ledger.spectrum.snapshot()
        with self.assertRaises(StalePlan):
            app.ledger.reserve(plan)
        after = app.ledger.spectrum.snapshot()
        self.assertEqual(before.claims, after.claims)
        self.assertIsNone(app.ledger.active("bidi"))

    def test_prepare_failure_rolls_back_every_direction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = service()
            plan = base.plan(BidirectionalDemand("atomic-bidi", "A", "D", 5, protection="srlg"))

            def fail(stage: str, transaction_id: str) -> None:
                del transaction_id
                if stage == "resources_prepared":
                    raise InjectedFailure(stage)

            ledger = ReservationLedger(
                topology(),
                budget(),
                SpectrumState(grid()),
                regenerators(),
                state_dir=directory,
                failpoint=fail,
            )
            with self.assertRaises(InjectedFailure):
                ledger.reserve(plan)
            self.assertEqual(ledger.spectrum.snapshot().claims, ())
            self.assertEqual(ledger.regenerators.snapshot().claims, ())
            self.assertIsNone(ledger.active("atomic-bidi"))
            reopened = ReservationLedger.open(
                topology(),
                budget(),
                SpectrumState(grid()),
                regenerators(),
                directory,
            )
            self.assertEqual(reopened.spectrum.snapshot().claims, ())
            self.assertIsNone(reopened.active("atomic-bidi"))

    def test_release_removes_all_four_paths_as_a_whole(self) -> None:
        app = service()
        app.reserve(BidirectionalDemand("bidi", "A", "D", 5, protection="srlg"))
        self.assertEqual(len(app.ledger.spectrum.snapshot().claims), 8)
        released = app.release("bidi")
        self.assertEqual(released["removed_spectrum_claims"], 8)
        self.assertEqual(app.ledger.spectrum.snapshot().claims, ())
        self.assertIsNone(app.ledger.active("bidi"))
        replay = app.release("bidi", 1)
        self.assertTrue(replay["replayed"])
        second = app.reserve(BidirectionalDemand("bidi", "A", "D", 5, protection="srlg"))
        self.assertEqual(second.generation, 2)
        self.assertEqual(len(app.ledger.spectrum.snapshot().claims), 8)

    def test_recovery_restores_and_releases_the_whole_service(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(BidirectionalDemand("bidi", "A", "D", 5, protection="srlg"))
            reopened = service(directory)
            record = reopened.ledger.active("bidi")
            self.assertIsNotNone(record)
            self.assertEqual(len(record.plans), 4)
            self.assertEqual(len(reopened.ledger.spectrum.snapshot().claims), 8)
            reopened.release("bidi")
            self.assertEqual(reopened.ledger.spectrum.snapshot().claims, ())
            self.assertIsNone(reopened.ledger.active("bidi"))

    def test_audit_marks_reverse_direction_and_repairs_one_service(self) -> None:
        app = service()
        app.reserve(BidirectionalDemand("bidi", "A", "D", 5, protection="srlg"))
        healthy = app.audit()
        self.assertTrue(healthy.healthy)
        self.assertEqual(healthy.checked_claims, 8)
        span = app.topology.spans["DB"]
        change = app.apply_topology_change(updates=(span.changed(enabled=False),))
        report = app.audit(change)
        findings = [item for item in report.findings if item.service_id == "bidi"]
        disabled_roles = {item.role for item in findings if item.code == "disabled_span"}
        self.assertEqual(disabled_roles, {"reverse:working"})
        impact_roles = {item.role for item in findings if item.code == "topology_change_impact"}
        self.assertIn("reverse:working", impact_roles)
        self.assertIn("bidi", report.affected_services)
        replans = [item for item in report.repair_plan.actions if item.action == "replan_service"]
        self.assertEqual(len(replans), 1)
        self.assertEqual(replans[0].service_id, "bidi")
        self.assertFalse(report.healthy)

    def test_shared_span_directions_never_claim_the_same_slots(self) -> None:
        app = shared_span_service()
        receipt = app.reserve(BidirectionalDemand("shared", "A", "D", 4))
        self.assertEqual(receipt.generation, 1)
        record = app.ledger.active("shared")
        self.assertIn("XB", record.working.span_ids)
        self.assertIn("XB", record.reverse_working.span_ids)
        forward_interval = record.working.sections[0].occupied
        reverse_interval = record.reverse_working.sections[0].occupied
        self.assertFalse(forward_interval.overlaps(reverse_interval))
        xb_claims = [
            item for item in app.ledger.spectrum.snapshot().claims if item.span_id == "XB"
        ]
        self.assertEqual(len(xb_claims), 2)

    def test_directions_share_regenerator_pool(self) -> None:
        app = regenerating_service(2)
        receipt = app.reserve(BidirectionalDemand("bidi", "A", "D", 4, allow_regeneration=True))
        self.assertEqual(receipt.generation, 1)
        record = app.ledger.active("bidi")
        self.assertEqual(record.working.regeneration_nodes, ("E",))
        self.assertEqual(record.reverse_working.regeneration_nodes, ("E",))
        claims = app.ledger.regenerators.snapshot().claims
        self.assertEqual(len(claims), 2)
        self.assertTrue(
            all(item.node_id == "E" and item.owner == "bidi" and item.generation == 1 for item in claims)
        )

    def test_exhausted_pool_fails_before_anything_is_reserved(self) -> None:
        app = regenerating_service(1)
        with self.assertRaises(BudgetExceeded):
            app.plan(BidirectionalDemand("bidi", "A", "D", 4, allow_regeneration=True))
        self.assertEqual(app.ledger.spectrum.snapshot().claims, ())
        self.assertEqual(app.ledger.regenerators.snapshot().claims, ())
        self.assertIsNone(app.ledger.active("bidi"))

    def test_missing_reverse_route_fails_without_reserving(self) -> None:
        nodes = {item: Node(item) for item in ("A", "B", "D")}
        spans = [FiberSpan("AB", "A", "B", 40), FiberSpan("BD", "B", "D", 40)]
        topo = Topology(nodes, {item.id: item for item in spans}, 1, "one-way")
        definition = NetworkDefinition(topo, grid(), regenerators().snapshot(), budget())
        app = NetworkService(definition)
        with self.assertRaises(NoRouteError):
            app.plan(BidirectionalDemand("bidi", "A", "D", 4))
        self.assertEqual(app.ledger.spectrum.snapshot().claims, ())
        self.assertIsNone(app.ledger.active("bidi"))


class BidirectionalModelTests(unittest.TestCase):
    def test_demand_round_trip_and_validation(self) -> None:
        demand = BidirectionalDemand("bidi", "A", "D", 5, protection="srlg")
        self.assertTrue(demand.to_dict()["bidirectional"])
        forward = demand.forward_demand()
        reverse = demand.reverse_demand()
        self.assertEqual((forward.source, forward.target), ("A", "D"))
        self.assertEqual((reverse.source, reverse.target), ("D", "A"))
        self.assertEqual(forward.id, reverse.id)
        with self.assertRaises(ValidationError):
            BidirectionalDemand("bad", "A", "A", 4)
        with self.assertRaises(ValidationError):
            BidirectionalDemand("bad", "A", "D", 0)

    def test_plan_rejects_mismatched_directions(self) -> None:
        app = service()
        forward = app.plan(Demand("x", "A", "D", 4))
        reverse = app.plan(Demand("x", "D", "A", 4))
        plan = BidirectionalPlan(forward_working=forward, reverse_working=reverse)
        self.assertEqual(len(plan.plans), 2)
        restored = BidirectionalPlan.from_dict(plan.to_dict())
        self.assertEqual(restored.identity, plan.identity)
        other_service = app.plan(Demand("y", "D", "A", 4))
        with self.assertRaises(ValidationError):
            BidirectionalPlan(forward_working=forward, reverse_working=other_service)
        with self.assertRaises(ValidationError):
            BidirectionalPlan(forward_working=forward, reverse_working=forward)
        pair = app.plan(Demand("x", "A", "D", 4, protection="link"))
        with self.assertRaises(ValidationError):
            BidirectionalPlan(
                forward_working=pair.working,
                forward_protection=pair.protection,
                reverse_working=reverse,
            )


class BidirectionalScenarioTests(unittest.TestCase):
    def test_example_scenario_runs_end_to_end(self) -> None:
        example = Path(__file__).resolve().parent.parent / "examples" / "bidirectional-v1.json"
        document = read_json(example)
        with tempfile.TemporaryDirectory() as directory:
            runner = ScenarioRunner(document, state_dir=directory)
            results = runner.run()
            self.assertTrue(all(item.ok for item in results))
            self.assertEqual([item.operation for item in results], ["reserve", "audit", "inspect"])
            receipt = results[0].result
            self.assertIsNotNone(receipt["reverse_working_plan_identity"])
            self.assertIsNotNone(receipt["reverse_protection_plan_identity"])
            audit = results[1].result
            self.assertTrue(audit["healthy"])
            snapshot = results[2].result
            self.assertEqual(len(snapshot["records"]), 1)
            record = snapshot["records"][0]
            self.assertIsNotNone(record["reverse_working"])
            self.assertIsNotNone(record["reverse_protection"])
            self.assertEqual(len(snapshot["spectrum"]["claims"]), 8)


if __name__ == "__main__":
    unittest.main()
