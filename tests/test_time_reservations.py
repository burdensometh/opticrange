"""Tests for absolute future time-window reservations.

Covers the time-multiplexing contract:

* future absolute windows are booked and classified against a query clock;
* the same slot / regenerator channel is reused by time-disjoint services and
  touching half-open endpoints never conflict;
* protected services hold the full window on both paths;
* early release removes only the named generation and leaves adjacent windows;
* reopen keeps the original absolute deadline (including across state reload);
* queries and audits separate future reservations from active ones and explain
  the conflicting time segment and both owners.
"""

from __future__ import annotations

import tempfile
import unittest

from opticrange.errors import ReservationConflict, TemporalConflict
from opticrange.impairment import RegeneratorClaim, RegeneratorPhase, RegeneratorPool
from opticrange.routing import Demand
from opticrange.service import NetworkDefinition, NetworkService
from opticrange.scenario import ScenarioRunner
from opticrange.spectrum import Claim, ClaimPhase, SlotRange, SpectrumState
from opticrange.temporal import TimeStatus, TimeWindow

from tests.fixtures import budget, grid, regenerators, service, topology

TW = TimeWindow


class TimeWindowAlgebraTests(unittest.TestCase):
    def test_half_open_overlap_and_touch(self) -> None:
        left = TW(0, 10)
        right = TW(5, 15)
        self.assertTrue(left.overlaps(right))
        self.assertEqual(left.intersection(right), TW(5, 10))
        touching = TW(10, 20)
        self.assertFalse(left.overlaps(touching))
        self.assertTrue(left.touches(touching))
        self.assertIsNone(left.intersection(touching))
        self.assertEqual(left.duration, 10)

    def test_status_classification_is_half_open(self) -> None:
        window = TW(100, 200)
        self.assertIs(window.status_at(99), TimeStatus.FUTURE)
        self.assertIs(window.status_at(100), TimeStatus.ACTIVE)
        self.assertIs(window.status_at(199), TimeStatus.ACTIVE)
        self.assertIs(window.status_at(200), TimeStatus.EXPIRED)
        self.assertEqual(TimeStatus.classify(None, 150), TimeStatus.PERMANENT)

    def test_invalid_window_rejected(self) -> None:
        with self.assertRaises(Exception):
            TW(10, 10)
        with self.assertRaises(Exception):
            TW(20, 10)

    def test_coerce_accepts_all_forms(self) -> None:
        self.assertEqual(TimeWindow.coerce([1, 2]), TW(1, 2))
        self.assertEqual(TimeWindow.coerce({"start": 3, "end": 4}), TW(3, 4))
        self.assertEqual(TimeWindow.coerce({"start_time": 5, "end_time": 6}), TW(5, 6))
        existing = TW(7, 8)
        self.assertIs(TimeWindow.coerce(existing), existing)
        self.assertIsNone(TimeWindow.coerce(None))

    def test_constructor_accepts_alternative_keywords(self) -> None:
        self.assertEqual(TW(start_time=1, end_time=2), TW(1, 2))
        self.assertEqual(TW(begin=1, finish=2), TW(1, 2))

    def test_facade_repeat_of_identical_demand_replays(self) -> None:
        app = service()
        demand = Demand("repeat", "A", "D", 4, window=TW(100, 200))
        first = app.reserve(demand)
        second = app.reserve(Demand("repeat", "A", "D", 4, window=TW(100, 200)))
        self.assertEqual(second.generation, first.generation)
        self.assertTrue(second.replayed)
        # Same service id with a different window is still a conflict.
        with self.assertRaises(ReservationConflict):
            app.reserve(Demand("repeat", "A", "D", 4, window=TW(300, 400)))
        # Direct query aliases expose the classified groups.
        self.assertEqual([e.service_id for e in app.future_reservations(now=50)], ["repeat"])
        self.assertEqual([e.service_id for e in app.active_reservations(now=150)], ["repeat"])
        self.assertEqual(app.conflicts(now=150), ())


class FutureBookingAndReuseTests(unittest.TestCase):
    def test_future_window_is_stored_and_classified(self) -> None:
        app = service()
        window = TW(100, 200)
        receipt = app.reserve(Demand("future-svc", "A", "D", 4, time_window=window))
        self.assertEqual(receipt.generation, 1)
        self.assertEqual(receipt.time_window, window)
        record = app.ledger.active("future-svc")
        self.assertIsNotNone(record)
        self.assertEqual(record.window, window)
        for claim in app.ledger.spectrum.snapshot().claims:
            self.assertEqual(claim.time_window, window)
        self.assertEqual(
            {claim.span_id for claim in app.ledger.spectrum.snapshot().claims}, {"AB", "BD"}
        )

        future = app.timeline(now=50)
        self.assertEqual([e.service_id for e in future.future], ["future-svc"])
        self.assertEqual([e.service_id for e in future.active], [])
        active = app.timeline(now=150)
        self.assertEqual([e.service_id for e in active.active], ["future-svc"])
        expired = app.timeline(now=200)
        self.assertEqual([e.service_id for e in expired.expired], ["future-svc"])
        self.assertEqual(future.to_dict()["future_count"], 1)

    def test_same_slot_reused_by_time_disjoint_services_touching_endpoints(self) -> None:
        app = service()
        first_window = TW(100, 200)
        second_window = TW(200, 300)
        third_window = TW(300, 400)
        first = app.reserve(Demand("alpha", "A", "D", 4, window=first_window))
        second = app.reserve(Demand("beta", "A", "D", 4, time_window=second_window))
        third = app.reserve(Demand("gamma", "A", "D", 4, time_range=third_window))
        self.assertEqual(first.generation, 1)
        self.assertEqual(second.generation, 1)
        self.assertEqual(third.generation, 1)

        ab_claims = app.ledger.spectrum.claims_for_span("AB")
        self.assertEqual(len(ab_claims), 3)
        occupied = {claim.occupied for claim in ab_claims}
        self.assertEqual(len(occupied), 1, "time-disjoint services may share the same slot")
        self.assertEqual(
            {claim.time_window for claim in ab_claims},
            {first_window, second_window, third_window},
        )

        report = app.timeline(now=250)
        self.assertEqual({e.service_id for e in report.active}, {"beta"})
        self.assertEqual({e.service_id for e in report.future}, {"gamma"})
        self.assertEqual({e.service_id for e in report.expired}, {"alpha"})
        self.assertEqual(report.conflicts, ())

    def test_overlapping_windows_relocate_to_other_free_slots(self) -> None:
        app = service()
        app.reserve(Demand("alpha", "A", "D", 4, window=TW(100, 200)))
        # Overlaps alpha in time, but the planner picks a different free slot.
        app.reserve(Demand("beta", "A", "D", 4, window=TW(150, 250)))
        ab = app.ledger.spectrum.claims_for_span("AB")
        self.assertEqual(len(ab), 2)
        self.assertNotEqual(ab[0].occupied, ab[1].occupied)

    def test_state_level_same_slot_overlap_explains_interval_and_owner(self) -> None:
        state = SpectrumState(grid())
        first = Claim(
            "AB",
            SlotRange(0, 6),
            SlotRange(1, 5),
            "owner-a",
            1,
            "tx-a",
            ClaimPhase.PREPARED,
            "working",
            TW(100, 200),
        )
        state.prepare([first], expected_revision=1)
        state.commit_transaction("tx-a")

        overlapping = Claim(
            "AB",
            SlotRange(0, 6),
            SlotRange(1, 5),
            "owner-b",
            1,
            "tx-b",
            ClaimPhase.PREPARED,
            "working",
            TW(150, 250),
        )
        with self.assertRaises(ReservationConflict) as caught:
            state.prepare([overlapping], expected_revision=state.revision)
        self.assertIsInstance(caught.exception, TemporalConflict)
        conflicts = caught.exception.conflicts
        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual(conflict.kind, "spectrum")
        self.assertEqual(conflict.resource, "AB")
        self.assertEqual(conflict.time_overlap, TW(150, 200))
        self.assertEqual(conflict.owner_b, "owner-a")
        self.assertEqual(conflict.generation_b, 1)
        payload = conflict.to_dict()
        self.assertEqual(payload["time_overlap"], {"start": 150, "end": 200})
        self.assertIn("owner-a", str(payload))

        # Endpoint-touching windows are allowed on the identical slot.
        touching = Claim(
            "AB",
            SlotRange(0, 6),
            SlotRange(1, 5),
            "owner-c",
            1,
            "tx-c",
            ClaimPhase.PREPARED,
            "working",
            TW(200, 300),
        )
        state.prepare([touching], expected_revision=state.revision)
        self.assertEqual(len(state.claims_for_span("AB")), 2)


class ProtectedWindowTests(unittest.TestCase):
    def test_protected_pair_holds_full_window_on_both_paths(self) -> None:
        app = service()
        window = TW(100, 200)
        demand = Demand("pair", "A", "D", 5, protection="srlg", time_window=window)
        receipt = app.reserve(demand)
        self.assertIsNotNone(receipt.protection_plan_identity)
        record = app.ledger.active("pair")
        self.assertIsNotNone(record.protection)
        self.assertEqual(record.working.span_ids, ("AB", "BD"))
        self.assertEqual(record.protection.span_ids, ("AC", "CD"))

        claims = app.ledger.spectrum.snapshot().claims
        self.assertEqual({claim.span_id for claim in claims}, {"AB", "BD", "AC", "CD"})
        self.assertTrue(all(claim.time_window == window for claim in claims))
        self.assertEqual({claim.role for claim in claims}, {"working", "protection"})
        # Both paths reserve the whole window, not a trimmed sub-interval.
        self.assertTrue(all(claim.time_window == window for claim in claims))

        report = app.timeline(now=150)
        entry = report.active[0]
        self.assertEqual(entry.service_id, "pair")
        self.assertEqual(entry.roles, ("working", "protection"))
        self.assertEqual(report.conflicts, ())

    def test_conflict_on_protection_path_names_protected_owner(self) -> None:
        app = service()
        window = TW(100, 200)
        app.reserve(Demand("pair", "A", "D", 5, protection="srlg", time_window=window))
        revision_before = app.ledger.spectrum.revision
        intruder = Claim(
            "AC",
            SlotRange(0, 7),
            SlotRange(1, 6),
            "intruder",
            1,
            "tx-intruder",
            ClaimPhase.PREPARED,
            "working",
            TW(150, 180),
        )
        with self.assertRaises(TemporalConflict) as caught:
            app.ledger.spectrum.prepare(
                [intruder], expected_revision=app.ledger.spectrum.revision
            )
        conflict = caught.exception.conflicts[0]
        self.assertEqual(conflict.resource, "AC")
        self.assertEqual(conflict.owner_b, "pair")
        self.assertEqual(conflict.time_overlap, TW(150, 180))
        # Failed prepare leaves the state untouched.
        self.assertEqual(app.ledger.spectrum.revision, revision_before)
        self.assertEqual(
            [c.owner for c in app.ledger.spectrum.claims_for_span("AC")], ["pair"]
        )


class EarlyReleaseTests(unittest.TestCase):
    def test_release_only_named_generation_and_preserves_adjacent_windows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            alpha_window = TW(100, 200)
            beta_window = TW(200, 300)
            gamma_window = TW(0, 100)
            app.reserve(Demand("alpha", "A", "D", 4, window=alpha_window))
            app.reserve(Demand("beta", "A", "D", 4, window=beta_window))
            app.reserve(Demand("gamma", "A", "D", 4, window=gamma_window))

            beta_before = [c.to_dict() for c in app.ledger.spectrum.claims_for_span("AB")
                           if c.owner == "beta"]
            gamma_before = [c.to_dict() for c in app.ledger.spectrum.claims_for_span("AB")
                           if c.owner == "gamma"]
            self.assertEqual(len(beta_before), 1)
            self.assertEqual(len(gamma_before), 1)

            released = app.release("alpha", 1)
            self.assertFalse(released["replayed"])
            self.assertEqual(released["removed_spectrum_claims"], 2)
            self.assertIsNone(app.ledger.active("alpha"))
            self.assertEqual(app.ledger.active("beta").window, beta_window)
            self.assertEqual(app.ledger.active("gamma").window, gamma_window)

            ab_owners = {(c.owner, c.generation) for c in app.ledger.spectrum.claims_for_span("AB")}
            self.assertNotIn(("alpha", 1), ab_owners)
            self.assertIn(("beta", 1), ab_owners)
            self.assertIn(("gamma", 1), ab_owners)

            beta_after = [c.to_dict() for c in app.ledger.spectrum.claims_for_span("AB")
                          if c.owner == "beta"]
            gamma_after = [c.to_dict() for c in app.ledger.spectrum.claims_for_span("AB")
                           if c.owner == "gamma"]
            self.assertEqual(beta_after, beta_before, "adjacent beta reservation was modified")
            self.assertEqual(gamma_after, gamma_before, "adjacent gamma reservation was modified")

            # Replaying the release is idempotent and removes nothing new.
            replay = app.release("alpha", 1)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["removed_spectrum_claims"], 0)

            # The freed window can be re-booked as a new generation.
            second = app.reserve(Demand("alpha", "A", "D", 4, window=alpha_window))
            self.assertEqual(second.generation, 2)
            self.assertEqual(second.time_window, alpha_window)
            self.assertEqual(
                app.ledger.active("alpha").window, alpha_window
            )


class ReopenDeadlineTests(unittest.TestCase):
    def test_reopen_and_reload_keep_absolute_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            deadline = TW(1000, 2000)
            app.reserve(Demand("revive", "A", "D", 4, time_window=deadline))
            app.release("revive", 1)

            receipt = app.reopen("revive")
            self.assertEqual(receipt.generation, 2)
            self.assertEqual(receipt.time_window, deadline)
            record = app.ledger.active("revive")
            self.assertEqual(record.generation, 2)
            self.assertEqual(record.window, deadline)

            # Reopening the state directory (process restart) must not recompute
            # or extend the absolute term.
            reopened = service(directory)
            reloaded = reopened.ledger.active("revive")
            self.assertIsNotNone(reloaded)
            self.assertEqual(reloaded.generation, 2)
            self.assertEqual(reloaded.window, deadline)

            future = reopened.timeline(now=500)
            self.assertEqual([e.service_id for e in future.future], ["revive"])
            active = reopened.timeline(now=1500)
            self.assertEqual([e.service_id for e in active.active], ["revive"])
            expired = reopened.timeline(now=2000)
            self.assertEqual([e.service_id for e in expired.expired], ["revive"])


class QueryAndAuditTests(unittest.TestCase):
    def test_audit_separates_future_and_active_reservations(self) -> None:
        app = service()
        active_window = TW(100, 200)
        future_window = TW(200, 300)  # touches the active window at 200
        app.reserve(Demand("active-svc", "A", "D", 4, window=active_window))
        app.reserve(Demand("future-svc", "A", "D", 4, window=future_window))

        report = app.audit(now=150)
        timeline = report.timeline
        self.assertEqual({e.service_id for e in timeline.active}, {"active-svc"})
        self.assertEqual({e.service_id for e in timeline.future}, {"future-svc"})
        self.assertEqual(timeline.conflicts, ())
        codes = {finding.code for finding in report.findings}
        self.assertIn("future_reservation", codes)
        self.assertIn("active_reservation", codes)
        self.assertNotIn("temporal_conflict", codes)
        self.assertTrue(report.healthy)

        future_finding = next(f for f in report.findings if f.code == "future_reservation")
        self.assertEqual(future_finding.service_id, "future-svc")
        self.assertIn("time:200-300", future_finding.resources)
        serialized = report.to_dict()
        self.assertEqual(serialized["timeline"]["future_count"], 1)
        self.assertEqual(serialized["timeline"]["active_count"], 1)

    def test_audit_reports_temporal_conflict_with_segment_and_owners(self) -> None:
        app = service()
        app.reserve(Demand("svc-a", "A", "D", 4, window=TW(100, 200)))
        rogue = Claim(
            "AB",
            SlotRange(0, 6),
            SlotRange(1, 5),
            "svc-b",
            1,
            "tx-rogue",
            ClaimPhase.COMMITTED,
            "working",
            TW(150, 250),
        )
        app.ledger.spectrum._claims.append(rogue)

        report = app.audit(now=180)
        temporal = [f for f in report.findings if f.code == "temporal_conflict"]
        self.assertTrue(temporal)
        self.assertFalse(report.healthy)
        conflict = report.timeline.conflicts[0]
        self.assertEqual(conflict.kind, "spectrum")
        self.assertEqual(conflict.resource, "AB")
        self.assertEqual(conflict.time_overlap, TW(150, 200))
        self.assertEqual({conflict.owner_a, conflict.owner_b}, {"svc-a", "svc-b"})
        details = conflict.to_dict()
        self.assertEqual(details["time_overlap"], {"start": 150, "end": 200})
        self.assertIn("svc-a", details["message"])
        self.assertIn("svc-b", details["message"])
        # Both owners are represented as findings.
        anchored = {f.service_id for f in temporal}
        self.assertEqual(anchored, {"svc-a", "svc-b"})

    def test_audit_without_clock_defaults_to_logical_origin(self) -> None:
        app = service()
        app.reserve(Demand("later", "A", "D", 4, window=TW(100, 200)))
        report = app.audit()
        self.assertEqual(report.timeline.now, 0)
        self.assertEqual([e.service_id for e in report.timeline.future], ["later"])


class RegeneratorTimeReuseTests(unittest.TestCase):
    def _single_e_pool_service(self) -> NetworkService:
        pool = RegeneratorPool({"E": {"default": 1}})
        definition = NetworkDefinition(topology(), grid(), pool.snapshot(), budget())
        return NetworkService(definition)

    def test_regenerator_channel_reused_by_sequential_windows(self) -> None:
        app = self._single_e_pool_service()
        forbidden = {"AB", "AC", "AF"}
        first_demand = Demand(
            "regen-a", "A", "D", 4, allow_regeneration=True, time_window=TW(100, 200)
        )
        first_plan = app.planner().plan_regenerated(first_demand, forbidden_spans=forbidden)
        self.assertEqual(first_plan.regeneration_nodes, ("E",))
        app.ledger.reserve(first_plan)

        second_demand = Demand(
            "regen-b", "A", "D", 4, allow_regeneration=True, time_window=TW(200, 300)
        )
        second_plan = app.planner().plan_regenerated(second_demand, forbidden_spans=forbidden)
        self.assertEqual(second_plan.regeneration_nodes, ("E",))
        app.ledger.reserve(second_plan)

        e_claims = [c for c in app.ledger.regenerators.snapshot().claims if c.node_id == "E"]
        self.assertEqual(len(e_claims), 2)
        self.assertEqual(
            {c.time_window for c in e_claims}, {TW(100, 200), TW(200, 300)}
        )
        # Time-aware availability: the touching window reuses the single channel.
        self.assertEqual(
            app.ledger.regenerators.available("E", "default", TW(300, 400)), 1
        )
        self.assertEqual(
            app.ledger.regenerators.available("E", "default", TW(150, 180)), 0
        )
        self.assertEqual(app.timeline(now=250).conflicts, ())

    def test_regenerator_overlap_conflict_explains_owners(self) -> None:
        pool = RegeneratorPool({"E": {"default": 1}})
        first = RegeneratorClaim(
            "E", "regen-a", 1, "tx-a", "default", 1,
            RegeneratorPhase.PREPARED, TW(100, 200), "working",
        )
        pool.prepare([first], expected_revision=1)
        pool.commit_transaction("tx-a")

        overlapping = RegeneratorClaim(
            "E", "regen-b", 1, "tx-b", "default", 1,
            RegeneratorPhase.PREPARED, TW(150, 250), "working",
        )
        with self.assertRaises(TemporalConflict) as caught:
            pool.prepare([overlapping], expected_revision=pool.revision)
        conflicts = caught.exception.conflicts
        self.assertTrue(any(c.kind == "regenerator" for c in conflicts))
        clash = next(c for c in conflicts if c.kind == "regenerator")
        self.assertEqual(clash.resource, "E")
        self.assertEqual(clash.time_overlap, TW(150, 200))
        self.assertEqual({clash.owner_a, clash.owner_b}, {"regen-a", "regen-b"})

        touching = RegeneratorClaim(
            "E", "regen-c", 1, "tx-c", "default", 1,
            RegeneratorPhase.PREPARED, TW(200, 300), "working",
        )
        pool.prepare([touching], expected_revision=pool.revision)
        self.assertEqual(len(pool.snapshot().claims), 2)


class ScenarioTimelineTests(unittest.TestCase):
    def test_scenario_reserve_timeline_release_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pool = regenerators()
            definition = NetworkDefinition(topology(), grid(), pool.snapshot(), budget())
            document = {
                "network": definition.to_dict(),
                "steps": [
                    {
                        "op": "reserve",
                        "demand": {
                            "id": "scn", "source": "A", "target": "D",
                            "payload_slots": 4, "time_window": [100, 200],
                        },
                    },
                    {"op": "timeline", "now": 150},
                    {"op": "release", "service_id": "scn", "generation": 1},
                    {"op": "reopen", "service_id": "scn"},
                    {"op": "timeline", "now": 150},
                ],
            }
            runner = ScenarioRunner(document, state_dir=directory)
            results = runner.run()
            failures = [(r.index, r.error) for r in results if not r.ok]
            self.assertEqual(failures, [])

            first_timeline = results[1].result
            self.assertEqual(first_timeline["active_count"], 1)
            self.assertEqual(first_timeline["active"][0]["service_id"], "scn")

            reopen_receipt = results[3].result
            self.assertEqual(reopen_receipt["generation"], 2)
            self.assertEqual(reopen_receipt["time_window"], {"start": 100, "end": 200})

            second_timeline = results[4].result
            self.assertEqual(second_timeline["active_count"], 1)
            self.assertEqual(second_timeline["active"][0]["generation"], 2)


if __name__ == "__main__":
    unittest.main()
