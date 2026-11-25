from __future__ import annotations

import tempfile
import unittest

from opticrange.audit import AuditEngine
from opticrange.errors import ReservationConflict, StalePlan
from opticrange.fiber import FiberSpan
from opticrange.routing import Demand

from tests.fixtures import service


class ReservationAuditTests(unittest.TestCase):
    def test_commit_replay_release_and_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            demand = Demand("svc", "A", "D", 4)
            first = app.reserve(demand)
            replay = app.ledger.reserve(app.ledger.active("svc").working)
            self.assertTrue(replay.replayed)
            self.assertEqual(first.generation, 1)
            released = app.release("svc", 1)
            self.assertFalse(released["replayed"])
            replay_release = app.release("svc", 1)
            self.assertTrue(replay_release["replayed"])
            second = app.reserve(demand)
            self.assertEqual(second.generation, 2)
            reopened = service(directory)
            self.assertEqual(reopened.ledger.active("svc").generation, 2)

    def test_stale_plan_rejected_after_spectrum_change(self) -> None:
        app = service()
        first = Demand("first", "A", "D", 4)
        second = Demand("second", "A", "D", 4)
        stale = app.plan(second)
        app.reserve(first)
        with self.assertRaises(StalePlan):
            app.ledger.reserve(stale)

    def test_pair_failure_leaves_no_partial_claims(self) -> None:
        app = service()
        pair = app.plan(Demand("pair", "A", "D", 5, protection="link"))
        # Consume a protection interval after planning so the whole pair becomes stale.
        app.reserve(Demand("other", "A", "D", 5))
        before = app.ledger.spectrum.snapshot()
        with self.assertRaises(StalePlan):
            app.ledger.reserve(pair)
        after = app.ledger.spectrum.snapshot()
        self.assertEqual(before.claims, after.claims)

    def test_topology_change_audit_marks_working_path(self) -> None:
        app = service()
        app.reserve(Demand("pair", "A", "D", 5, protection="srlg"))
        span = app.topology.spans["AB"]
        change = app.apply_topology_change(updates=(span.changed(enabled=False),))
        report = app.audit(change)
        codes = {item.code for item in report.findings if item.service_id == "pair"}
        self.assertIn("disabled_span", codes)
        self.assertIn("topology_change_impact", codes)
        self.assertFalse(report.healthy)

    def test_budget_model_change_is_recomputed(self) -> None:
        app = service()
        app.reserve(Demand("plain", "A", "D", 4))
        from dataclasses import replace

        app.change_budget(replace(app.budget, version="strict", max_section_length_km=80))
        report = app.audit()
        self.assertIn("budget_invalid", {item.code for item in report.findings})


if __name__ == "__main__":
    unittest.main()
