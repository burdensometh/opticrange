from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest

from opticrange.cli import main as cli_main
from opticrange.errors import ResizeRejected
from opticrange.reservation import inspect_journal
from opticrange.resize import ResizeHistory, ResizeService, centered_payload
from opticrange.routing import Demand
from opticrange.scenario import ScenarioRunner
from opticrange.spectrum import Claim, ClaimPhase, SlotRange

from tests.fixtures import service


def _resize_doc(state_path: str) -> dict:
    return {
        "format": "opticrange-scenario-v1",
        "network": {
            "topology": {
                "name": "resize-demo",
                "revision": 1,
                "nodes": [{"id": "A"}, {"id": "B"}, {"id": "C"}, {"id": "D"}],
                "spans": [
                    {"id": "AB", "source": "A", "target": "B", "length_km": 45, "srlgs": ["north"], "slot_bands": [[0, 64]]},
                    {"id": "BD", "source": "B", "target": "D", "length_km": 45, "srlgs": ["north"], "slot_bands": [[0, 64]]},
                    {"id": "AC", "source": "A", "target": "C", "length_km": 50, "srlgs": ["south"], "slot_bands": [[0, 64]]},
                    {"id": "CD", "source": "C", "target": "D", "length_km": 50, "srlgs": ["south"], "slot_bands": [[0, 64]]},
                ],
            },
            "grid": {"slots": 64, "reserved": [[30, 34]]},
            "regenerators": {"capacities": {}, "claims": [], "revision": 1},
            "budget": {"version": "test-budget-v1", "max_section_loss_db": 26, "max_section_length_km": 110,
                       "launch_osnr_db": 32, "min_osnr_db": 12},
        },
        "steps": [],
    }


class CenterPreservationTests(unittest.TestCase):
    def test_centered_payload_keeps_center_for_even_delta(self) -> None:
        # [1,11) width 10 has center 6; width 4 centered there is [4,8).
        self.assertEqual(centered_payload(SlotRange(1, 11), 4), SlotRange(4, 8))
        self.assertEqual(centered_payload(SlotRange(4, 8), 10), SlotRange(1, 11))
        # [1,7) width 6 has center 4; width 4 centered there is [2,6).
        self.assertEqual(centered_payload(SlotRange(1, 7), 4), SlotRange(2, 6))

    def test_shrink_releases_only_surplus_and_keeps_guard(self) -> None:
        app = service()
        app.reserve(Demand("svc", "A", "D", 10, guard_slots=1))
        result = app.resize_bandwidth("svc", 4, request_id="down-1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual((result["old_generation"], result["new_generation"]), (1, 2))
        change = result["changes"]
        self.assertEqual(change["direction"], "scale_down")
        self.assertEqual(change["old_payload_slots"], 10)
        self.assertEqual(change["new_payload_slots"], 4)
        self.assertEqual(change["guard_slots"], 1)
        self.assertEqual(len(change["roles"]), 1)
        role = change["roles"][0]
        self.assertTrue(role["route_preserved"])
        self.assertTrue(role["center_preserved"])
        self.assertEqual(role["old_span_ids"], ["AB", "BD"])
        self.assertEqual(role["new_span_ids"], ["AB", "BD"])
        # One delta per span; both spans share the section interval.
        self.assertEqual([item["span_id"] for item in role["intervals"]], ["AB", "BD"])
        for item in role["intervals"]:
            self.assertEqual(item["old_occupied"], [0, 12])
            self.assertEqual(item["new_occupied"], [3, 9])
            self.assertEqual(item["old_payload"], [1, 11])
            self.assertEqual(item["new_payload"], [4, 8])
            # Only the outer surplus strips are returned.
            self.assertEqual(item["released"], [[0, 3], [9, 12]])
            # The retained guard sits immediately around the new payload.
            self.assertEqual(item["retained_guard"], [[3, 4], [8, 9]])
        active = app.ledger.active("svc")
        self.assertEqual(active.generation, 2)
        self.assertEqual(active.status.value, "committed")
        self.assertEqual(active.working.sections[0].occupied, SlotRange(3, 9))
        self.assertEqual(active.working.sections[0].payload, SlotRange(4, 8))
        # The old generation is recorded released, never silently deleted.
        old_record = app.ledger._records[("svc", 1)]
        self.assertEqual(old_record.status.value, "released")
        # Spectrum and audit reconcile with the new generation.
        self.assertEqual(
            sorted((c.generation, c.occupied.to_list()) for c in app.ledger.spectrum._claims),
            [(2, [3, 9]), (2, [3, 9])],
        )
        self.assertTrue(app.audit().healthy)

    def test_expand_after_shrink_restores_original_center_and_band(self) -> None:
        app = service()
        app.reserve(Demand("svc", "A", "D", 10))
        app.resize_bandwidth("svc", 4)
        up = app.resize_bandwidth("svc", 10)
        self.assertEqual((up["old_generation"], up["new_generation"]), (2, 3))
        self.assertEqual(up["changes"]["direction"], "scale_up")
        active = app.ledger.active("svc")
        self.assertEqual(active.generation, 3)
        self.assertEqual(active.working.sections[0].occupied, SlotRange(0, 12))
        self.assertEqual(active.working.sections[0].payload, SlotRange(1, 11))
        self.assertTrue(app.audit().healthy)


class RejectionTests(unittest.TestCase):
    def _block_reexpansion(self, app) -> None:
        # After svc shrank 10->4 its gen-2 band is [3,9); a payload-2 demand
        # (occupied width 4) packs into [9,13) on AB/BD and blocks [0,12).
        app.reserve(Demand("neighbor", "A", "D", 2, guard_slots=1))

    def test_expansion_conflict_is_rejected_and_original_stays_available(self) -> None:
        app = service()
        app.reserve(Demand("svc", "A", "D", 10))
        app.resize_bandwidth("svc", 4)
        self._block_reexpansion(app)

        result = app.resize_bandwidth("svc", 10)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["error"]["code"], "spectrum_unavailable")
        # The rejection still records old and the would-be new generation.
        self.assertEqual((result["old_generation"], result["new_generation"]), (2, 3))
        self.assertIsNotNone(result["change_id"])
        # Original service (generation 2) remains fully usable.
        active = app.ledger.active("svc")
        self.assertEqual(active.generation, 2)
        self.assertEqual(active.working.sections[0].occupied, SlotRange(3, 9))
        self.assertEqual(
            [c.generation for c in app.ledger.spectrum.claims_for_span("AB") if c.owner == "svc"],
            [2],
        )
        # No generation-3 claims or record were created.
        self.assertNotIn(("svc", 3), app.ledger._records)
        self.assertEqual(
            [c for c in app.ledger.spectrum._claims if c.owner == "svc" and c.generation == 3],
            [],
        )
        # Rejection is queryable through the history API.
        rejected = app.resize_changes("svc", status="rejected")
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["old_generation"], 2)
        self.assertEqual(rejected[0]["new_generation"], 3)
        self.assertIn("conflicts with neighbor@1", rejected[0]["error"]["message"])

    def test_strict_mode_raises_typed_resize_rejected(self) -> None:
        app = service()
        app.reserve(Demand("svc", "A", "D", 10))
        app.resize_bandwidth("svc", 4)
        self._block_reexpansion(app)
        with self.assertRaises(ResizeRejected) as caught:
            app.resize_bandwidth("svc", 10, strict=True)
        self.assertIsNotNone(caught.exception.change_id)
        self.assertEqual(app.ledger.active("svc").generation, 2)

    def test_missing_service_is_a_conflict(self) -> None:
        app = service()
        with self.assertRaises(Exception):
            app.resize_bandwidth("ghost", 4)


class GuardRetentionTests(unittest.TestCase):
    def test_retained_guard_cannot_be_taken_by_other_business(self) -> None:
        app = service()
        app.reserve(Demand("svc", "A", "D", 10))
        app.resize_bandwidth("svc", 4)
        state = app.ledger.spectrum
        # Intruder overlaps the retained left guard [3,4) of the shrunk service.
        intruder = Claim(
            "AB", SlotRange(2, 5), SlotRange(3, 4), "intruder", 1, "tx-intr", ClaimPhase.PREPARED
        )
        with self.assertRaises(Exception):
            state.prepare([intruder], expected_revision=state.revision)
        # The returned outer surplus [0,3) is legitimately reusable (touch only).
        free_claim = Claim(
            "AB", SlotRange(0, 3), SlotRange(1, 2), "freed", 1, "tx-free", ClaimPhase.PREPARED
        )
        state.prepare([free_claim], expected_revision=state.revision)
        state.commit_transaction("tx-free")
        owners = {(c.owner, c.generation) for c in state.claims_for_span("AB")}
        self.assertIn(("svc", 2), owners)
        self.assertIn(("freed", 1), owners)

    def test_new_generation_of_other_service_also_blocked_from_guard(self) -> None:
        app = service()
        app.reserve(Demand("svc", "A", "D", 10))
        app.resize_bandwidth("svc", 4)
        # A brand-new generation incarnation of another owner still sees the guard.
        claim = Claim(
            "BD", SlotRange(8, 11), SlotRange(9, 10), "other", 7, "tx-other-7", ClaimPhase.PREPARED
        )
        with self.assertRaises(Exception):
            app.ledger.spectrum.prepare([claim], expected_revision=app.ledger.spectrum.revision)


class ProtectedResizeTests(unittest.TestCase):
    def test_working_and_protection_resize_together_in_one_record(self) -> None:
        app = service()
        app.reserve(Demand("pair", "A", "D", 5, guard_slots=1, protection="srlg"))
        result = app.resize_bandwidth("pair", 1)
        self.assertTrue(result["ok"], result.get("error"))
        self.assertEqual((result["old_generation"], result["new_generation"]), (1, 2))
        roles = {role["role"]: role for role in result["changes"]["roles"]}
        self.assertEqual(set(roles), {"working", "protection"})
        self.assertEqual(roles["working"]["old_span_ids"], ["AB", "BD"])
        self.assertEqual(roles["protection"]["old_span_ids"], ["AC", "CD"])
        for role in roles.values():
            self.assertTrue(role["route_preserved"])
            self.assertEqual(len(role["intervals"]), 2)
            for item in role["intervals"]:
                self.assertEqual(item["new_occupied"], [2, 5])
        record = app.ledger.active("pair")
        self.assertIsNotNone(record.protection)
        self.assertEqual(record.generation, 2)
        self.assertEqual(record.working.sections[0].occupied, SlotRange(2, 5))
        self.assertEqual(record.protection.sections[0].occupied, SlotRange(2, 5))
        # SRLG separation is still satisfied by the preserved routes.
        working_risks = {r for s in record.working.span_ids for r in app.topology.spans[s].srlgs}
        protection_risks = {r for s in record.protection.span_ids for r in app.topology.spans[s].srlgs}
        self.assertFalse(working_risks & protection_risks)
        self.assertTrue(app.audit().healthy)

    def test_pair_resize_rejection_on_either_role_keeps_both_paths(self) -> None:
        app = service()
        app.reserve(Demand("pair", "A", "D", 5, protection="srlg"))
        app.resize_bandwidth("pair", 1)  # gen 2 bands [2,5) on all four spans
        # Park blockers just to the right of each preserved band on both routes.
        working_block = app.planner().plan(
            Demand("wb", "A", "D", 2), forbidden_spans={"AC", "CD"}
        )
        app.ledger.reserve(working_block)  # AB/BD -> [5,9)
        protection_block = app.planner().plan(
            Demand("pb", "A", "D", 2), forbidden_spans={"AB", "BD"}
        )
        app.ledger.reserve(protection_block)  # AC/CD -> [5,9)
        result = app.resize_bandwidth("pair", 5)
        self.assertEqual(result["status"], "rejected")
        self.assertEqual(result["error"]["code"], "spectrum_unavailable")
        record = app.ledger.active("pair")
        self.assertEqual(record.generation, 2)
        self.assertEqual(record.working.sections[0].occupied, SlotRange(2, 5))
        self.assertEqual(record.protection.sections[0].occupied, SlotRange(2, 5))
        self.assertEqual(len(app.resize_changes("pair", status="rejected")), 1)


class RegeneratedResizeTests(unittest.TestCase):
    def _reserve_regenerated(self, app) -> None:
        demand = Demand("regen", "A", "D", 6, allow_regeneration=True)
        plan = app.planner().plan_regenerated(demand, forbidden_spans={"AB", "AC", "AF"})
        app.ledger.reserve(plan)

    def test_regenerated_sections_and_same_generation_regenerators_swap(self) -> None:
        app = service()
        self._reserve_regenerated(app)
        record = app.ledger.active("regen")
        self.assertEqual(record.working.regeneration_nodes, ("E",))
        self.assertEqual([s.occupied for s in record.working.sections], [SlotRange(0, 8), SlotRange(0, 8)])
        result = app.resize_bandwidth("regen", 2)
        self.assertTrue(result["ok"], result.get("error"))
        record = app.ledger.active("regen")
        self.assertEqual(record.generation, 2)
        self.assertEqual(
            [(s.span_ids, s.occupied, s.payload) for s in record.working.sections],
            [(("AE",), SlotRange(2, 6), SlotRange(3, 5)),
             (("ED",), SlotRange(2, 6), SlotRange(3, 5))],
        )
        regen_claims = [c for c in app.ledger.regenerators._claims if c.owner == "regen"]
        self.assertEqual([(c.node_id, c.generation, c.units) for c in regen_claims], [("E", 2, 1)])
        self.assertEqual(app.ledger.regenerators.available("E", "default"), 1)
        # Expand back: intervals and regenerator generation advance again.
        back = app.resize_bandwidth("regen", 6)
        self.assertTrue(back["ok"], back.get("error"))
        record = app.ledger.active("regen")
        self.assertEqual(record.generation, 3)
        self.assertEqual([s.occupied for s in record.working.sections], [SlotRange(0, 8), SlotRange(0, 8)])
        self.assertEqual(
            [(c.node_id, c.generation) for c in app.ledger.regenerators._claims if c.owner == "regen"],
            [("E", 3)],
        )
        self.assertTrue(app.audit().healthy)


class DurabilityReopenTests(unittest.TestCase):
    def test_success_rejection_and_reopen_survive_state_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("persist", "A", "D", 10))
            down = app.resize_bandwidth("persist", 4, request_id="life-1")
            self.assertEqual(down["status"], "succeeded")
            app.reserve(Demand("blocker", "A", "D", 2))  # [9,13) on AB/BD
            rejected = app.resize_bandwidth("persist", 10, request_id="life-1")
            self.assertEqual(rejected["status"], "rejected")
            rejected_id = rejected["change_id"]
            app.release("blocker", 1)
            reopened = app.reopen_resize(service_id="persist")
            self.assertTrue(reopened["ok"], reopened.get("error"))
            self.assertTrue(reopened["reopened"])
            self.assertEqual(reopened["reopens_change_id"], rejected_id)
            self.assertEqual((reopened["old_generation"], reopened["new_generation"]), (2, 3))

            # Reopen the whole state directory, as the operator would.
            reopened_app = service(directory)
            records = reopened_app.resize_changes("persist")
            self.assertEqual(len(records), 3)
            self.assertEqual([r["status"] for r in records], ["succeeded", "rejected", "succeeded"])
            by_id = {r["change_id"]: r for r in records}
            self.assertEqual(by_id[rejected_id]["old_generation"], 2)
            self.assertEqual(by_id[rejected_id]["new_generation"], 3)
            self.assertEqual(by_id[reopened["change_id"]]["reopens_change_id"], rejected_id)
            # Actual changes of the successful attempts are persisted.
            self.assertEqual(
                records[0]["changes"]["roles"][0]["intervals"][0]["new_occupied"], [3, 9]
            )
            self.assertEqual(
                records[2]["changes"]["roles"][0]["intervals"][0]["new_occupied"], [0, 12]
            )
            active = reopened_app.ledger.active("persist")
            self.assertEqual(active.generation, 3)
            self.assertEqual(active.working.sections[0].occupied, SlotRange(0, 12))
            # The standalone history store reloads the same file.
            history = ResizeHistory(directory).reload()
            self.assertEqual(len(history.for_service("persist")), 3)
            requests = reopened_app.resize_requests("persist")
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0]["request_id"], "life-1")
            self.assertEqual(requests[0]["status"], "succeeded")
            self.assertEqual(len(requests[0]["attempts"]), 3)

    def test_reopen_unknown_request_raises(self) -> None:
        app = service()
        with self.assertRaises(Exception):
            app.reopen_resize(request_id="does-not-exist")


class ScenarioAndCliTests(unittest.TestCase):
    def test_scenario_runner_supports_resize_ops_and_history(self) -> None:
        doc = _resize_doc(None)
        doc["steps"] = [
            {"op": "reserve", "demand": {"id": "sc", "source": "A", "target": "D",
                                        "payload_slots": 10, "guard_slots": 1}},
            {"op": "resize", "service_id": "sc", "payload_slots": 4, "request_id": "sc-r1"},
            {"op": "resize_history", "service_id": "sc"},
        ]
        runner = ScenarioRunner(doc)
        results = runner.run()
        self.assertTrue(all(item.ok for item in results))
        resize_result = results[1].result
        self.assertEqual(resize_result["status"], "succeeded")
        self.assertEqual(resize_result["new_generation"], 2)
        history_result = results[2].result
        self.assertEqual(len(history_result["records"]), 1)
        self.assertEqual(history_result["records"][0]["request_id"], "sc-r1")

    def test_cli_inspect_and_resize_subcommand(self) -> None:
        with tempfile.TemporaryDirectory() as state_dir, tempfile.TemporaryDirectory() as work:
            app = service(state_dir)
            app.reserve(Demand("cli-svc", "A", "D", 8))
            app.resize_bandwidth("cli-svc", 3)
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                rc = cli_main(["inspect", state_dir])
            self.assertEqual(rc, 0)
            inspection = json.loads(stdout.getvalue())
            self.assertEqual(len(inspection["resize_changes"]), 1)
            self.assertEqual(inspection["resize_changes"][0]["status"], "succeeded")

            doc = _resize_doc(state_dir)
            doc["steps"] = [
                {"op": "reserve", "demand": {"id": "cli2", "source": "A", "target": "D",
                                            "payload_slots": 6}},
                {"op": "resize", "service_id": "cli2", "payload_slots": 2},
            ]
            path = f"{work}/resize-scenario.json"
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(doc, handle)
            stdout2 = io.StringIO()
            with contextlib.redirect_stdout(stdout2):
                rc2 = cli_main(["resize", path, "--state", f"{state_dir}-cli"])
            self.assertEqual(rc2, 0)
            report = json.loads(stdout2.getvalue())
            self.assertTrue(report["ok"])
            self.assertEqual(report["steps"][1]["result"]["status"], "succeeded")


class FailureInjectionResizeTests(unittest.TestCase):
    def test_failure_after_spectrum_swap_restores_old_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("atomic", "A", "D", 10))
            ledger = app.ledger

            def fail(stage: str, transaction_id: str) -> None:
                if stage == "spectrum_prepared":
                    raise RuntimeError("injected spectrum resize failure")

            ledger._failpoint = fail
            with self.assertRaises(RuntimeError):
                ledger.resize_bandwidth("atomic", 4)
            self.assertEqual(ledger.active("atomic").generation, 1)
            self.assertEqual(
                ledger.active("atomic").working.sections[0].occupied, SlotRange(0, 12)
            )
            self.assertEqual(
                sorted((c.owner, c.generation, c.occupied.to_list()) for c in ledger.spectrum._claims),
                [("atomic", 1, [0, 12]), ("atomic", 1, [0, 12])],
            )
            report = inspect_journal(ledger._store.events())
            self.assertTrue(report.valid, [issue.message for issue in report.issues])
            reopened = service(directory)
            self.assertEqual(reopened.ledger.active("atomic").generation, 1)
            self.assertEqual(
                reopened.ledger.active("atomic").working.sections[0].occupied, SlotRange(0, 12)
            )

    def test_failure_at_resources_stage_restores_both_stores(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            demand = Demand("atomic-regen", "A", "D", 6, allow_regeneration=True)
            plan = app.planner().plan_regenerated(demand, forbidden_spans={"AB", "AC", "AF"})
            app.ledger.reserve(plan)
            ledger = app.ledger

            def fail(stage: str, transaction_id: str) -> None:
                if stage == "resources_prepared":
                    raise RuntimeError("injected resources resize failure")

            ledger._failpoint = fail
            with self.assertRaises(RuntimeError):
                ledger.resize_bandwidth("atomic-regen", 2)
            self.assertEqual(ledger.active("atomic-regen").generation, 1)
            self.assertEqual(
                [c.generation for c in ledger.regenerators._claims if c.owner == "atomic-regen"],
                [1],
            )
            self.assertEqual(
                [c.occupied for c in ledger.active("atomic-regen").working.sections],
                [SlotRange(0, 8), SlotRange(0, 8)],
            )
            report = inspect_journal(ledger._store.events())
            self.assertTrue(report.valid, [issue.message for issue in report.issues])


class ResizeServiceFacadeTests(unittest.TestCase):
    def test_facade_submit_and_query(self) -> None:
        app = service()
        app.reserve(Demand("facade", "A", "D", 8))
        resize = ResizeService(app.ledger)
        outcome = resize.submit({"service_id": "facade", "payload_slots": 3, "request_id": "f1"})
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.new_generation, 2)
        self.assertEqual(len(resize.records("facade")), 1)
        self.assertEqual(tuple(resize.requests("facade"))[0]["request_id"], "f1")


if __name__ == "__main__":
    unittest.main()
