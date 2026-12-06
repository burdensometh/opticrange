from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace

from opticrange.errors import (
    ReservationConflict,
    SharedProtectionConflict,
    ValidationError,
)
from opticrange.protection import activate_failure, clear_failure
from opticrange.reservation import ReservationStore, inspect_journal
from opticrange.routing import Demand, PlanPair

from tests.fixtures import service


def _relaxed_budget(app):
    app.change_budget(
        replace(app.budget, max_section_length_km=200, max_section_loss_db=40)
    )


def _reserve_forced(app, service_id, working_forbidden):
    demand = Demand(service_id, "A", "D", 5, protection="srlg")
    planner = app.planner()
    working = planner.plan_continuous(demand, forbidden_spans=working_forbidden)
    risks = app.topology.risk_set(working.span_ids)
    protection = planner.plan(
        demand,
        role="protection",
        share_risks=risks,
        forbidden_spans=working.span_ids,
        forbidden_lineages={
            app.topology.spans[item].lineage for item in working.span_ids
        },
        forbidden_srlgs={
            value
            for item in working.span_ids
            for value in app.topology.spans[item].srlgs
        },
    )
    app.ledger.reserve(PlanPair(working, protection, "srlg"))
    return working, protection


class SharedProtectionCommitTests(unittest.TestCase):
    def _two_service_app(self, app):
        _relaxed_budget(app)
        north_work, north_backup = _reserve_forced(
            app, "svc-north", ("AC", "CD", "AE", "ED", "AF", "FD")
        )
        west_work, west_backup = _reserve_forced(
            app, "svc-west", ("AB", "BD", "AC", "CD", "AF", "FD")
        )
        return north_work, north_backup, west_work, west_backup

    def test_backups_share_interval_when_triggers_disjoint(self) -> None:
        app = service()
        _, north_backup, _, west_backup = self._two_service_app(app)
        # Both standbys land on the identical south corridor interval.
        self.assertEqual(north_backup.span_ids, ("AC", "CD"))
        self.assertEqual(west_backup.span_ids, ("AC", "CD"))
        self.assertEqual(
            north_backup.sections[0].occupied, west_backup.sections[0].occupied
        )
        north = app.ledger.active("svc-north")
        west = app.ledger.active("svc-west")
        self.assertTrue(north.trigger_risks)
        self.assertFalse(north.trigger_risks & west.trigger_risks)
        # The shared span carries two overlapping committed protection claims.
        ac_claims = app.ledger.spectrum.claims_for_span("AC")
        protection = [item for item in ac_claims if item.role == "protection"]
        self.assertEqual(len(protection), 2)
        self.assertEqual(protection[0].occupied, protection[1].occupied)

    def test_working_paths_remain_exclusive(self) -> None:
        app = service()
        self._two_service_app(app)
        # No two working claims ever overlap.
        working = [
            item
            for item in app.ledger.spectrum.snapshot().claims
            if item.role == "working"
        ]
        by_span: dict[str, list] = {}
        for claim in working:
            by_span.setdefault(claim.span_id, []).append(claim)
        for claims in by_span.values():
            for index, left in enumerate(claims):
                for right in claims[index + 1:]:
                    self.assertFalse(left.occupied.overlaps(right.occupied))

    def test_trigger_risks_persist_on_records_and_claims(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            self._two_service_app(app)
            reopened = service(directory)
            record = reopened.ledger.active("svc-north")
            self.assertTrue(record.trigger_risks)
            claim = next(
                item
                for item in reopened.ledger.spectrum.snapshot().claims
                if item.owner == "svc-north" and item.role == "protection"
            )
            self.assertEqual(claim.trigger_risks, record.trigger_risks)

    def test_overlap_with_working_claim_is_rejected_with_evidence(self) -> None:
        app = service()
        _relaxed_budget(app)
        _reserve_forced(app, "svc-north", ("AC", "CD", "AE", "ED", "AF", "FD"))
        # A second service whose working path needs the south interval the standby holds.
        demand = Demand("svc-plain", "A", "D", 5)
        planner = app.planner()
        plan = planner.plan_continuous(demand, forbidden_spans=("AB", "BD", "AE", "ED", "AF", "FD"))
        # Force the working plan onto the exact occupied interval by building a claim directly.
        from opticrange.spectrum import Claim, ClaimPhase, SlotRange

        blocker = next(
            item
            for item in app.ledger.spectrum.snapshot().claims
            if item.span_id == "AC" and item.role == "protection"
        )
        conflicting = Claim(
            "AC",
            blocker.occupied,
            blocker.payload,
            "svc-plain",
            1,
            "tx-conflict",
            ClaimPhase.PREPARED,
            "working",
        )
        with self.assertRaises(SharedProtectionConflict) as caught:
            app.ledger.spectrum.prepare(
                [conflicting], expected_revision=app.ledger.spectrum.revision
            )
        evidence = caught.exception.evidence
        self.assertEqual(evidence["conflict"]["blocking_owner"], "svc-north")
        self.assertIn("working", evidence["conflict"]["reason"])

    def test_simultaneously_activatable_backup_is_rejected(self) -> None:
        app = service()
        _relaxed_budget(app)
        _reserve_forced(app, "svc-north", ("AC", "CD", "AE", "ED", "AF", "FD"))
        from opticrange.spectrum import Claim, ClaimPhase

        existing = next(
            item
            for item in app.ledger.spectrum.snapshot().claims
            if item.span_id == "AC" and item.role == "protection"
        )
        overlapping = Claim(
            "AC",
            existing.occupied,
            existing.payload,
            "svc-rival",
            1,
            "tx-rival",
            ClaimPhase.PREPARED,
            "protection",
            frozenset({"srlg:north"}),  # intersects the north trigger set
        )
        with self.assertRaises(SharedProtectionConflict) as caught:
            app.ledger.spectrum.prepare(
                [overlapping], expected_revision=app.ledger.spectrum.revision
            )
        self.assertEqual(
            caught.exception.evidence["conflict"]["reason"], "trigger_risks_intersect"
        )

    def test_budget_incompatible_overlap_is_rejected(self) -> None:
        app = service()
        _relaxed_budget(app)
        _reserve_forced(app, "svc-north", ("AC", "CD", "AE", "ED", "AF", "FD"))
        from opticrange.spectrum import Claim, ClaimPhase, SlotRange

        existing = next(
            item
            for item in app.ledger.spectrum.snapshot().claims
            if item.span_id == "AC" and item.role == "protection"
        )
        # Disjoint triggers but a wider payload -> path-budget incompatibility.
        wider = Claim(
            "AC",
            existing.occupied,
            SlotRange(existing.payload.start, existing.payload.start + 2),
            "svc-wide",
            1,
            "tx-wide",
            ClaimPhase.PREPARED,
            "protection",
            frozenset({"srlg:elsewhere"}),
        )
        with self.assertRaises(SharedProtectionConflict) as caught:
            app.ledger.spectrum.prepare(
                [wider], expected_revision=app.ledger.spectrum.revision
            )
        self.assertEqual(
            caught.exception.evidence["conflict"]["reason"], "payload_widths_differ"
        )


class FailureActivationTests(unittest.TestCase):
    def _app(self, directory=None):
        app = service(directory)
        _relaxed_budget(app)
        _reserve_forced(app, "svc-north", ("AC", "CD", "AE", "ED", "AF", "FD"))
        _reserve_forced(app, "svc-west", ("AB", "BD", "AC", "CD", "AF", "FD"))
        return app

    def test_single_risk_activates_only_its_standby(self) -> None:
        app = self._app()
        report = activate_failure(app.ledger, ["srlg:north"]).to_dict()
        self.assertEqual(
            [item["service_id"] for item in report["activated"]], ["svc-north"]
        )
        self.assertEqual(report["blocked"], [])

    def test_simultaneous_failure_atomically_selects_one_occupier(self) -> None:
        app = self._app()
        report = activate_failure(
            app.ledger, ["srlg:north", "srlg:west"]
        ).to_dict()
        activated = {item["service_id"] for item in report["activated"]}
        blocked_services = {item["service_id"] for item in report["blocked"]}
        self.assertEqual(activated, {"svc-north"})
        self.assertEqual(blocked_services, {"svc-west"})
        block = report["blocked"][0]
        self.assertEqual(block["blocking_service"], "svc-north")
        self.assertEqual(block["span_id"], "AC")
        self.assertIn("srlg:north", block["blocking_risks"])
        self.assertIn("srlg:north", block["failure_risks"])
        # A service is never both activated and blocked.
        self.assertFalse(activated & blocked_services)

    def test_activation_is_idempotent_and_replay_flagged(self) -> None:
        app = self._app()
        first = activate_failure(app.ledger, ["srlg:north"])
        self.assertFalse(first.replayed)
        second = activate_failure(app.ledger, ["srlg:north"])
        self.assertTrue(second.replayed)
        self.assertEqual(
            [item.service_id for item in first.activated],
            [item.service_id for item in second.activated],
        )

    def test_second_distinct_failure_is_rejected_until_cleared(self) -> None:
        app = self._app()
        activate_failure(app.ledger, ["srlg:north"])
        with self.assertRaises(ValidationError):
            activate_failure(app.ledger, ["srlg:west"])
        clear_failure(app.ledger)
        report = activate_failure(app.ledger, ["srlg:west"]).to_dict()
        self.assertEqual(
            [item["service_id"] for item in report["activated"]], ["svc-west"]
        )

    def test_unknown_risk_is_rejected(self) -> None:
        app = self._app()
        with self.assertRaises(ValidationError):
            activate_failure(app.ledger, ["srlg:does-not-exist"])

    def test_reservation_blocked_while_failure_active(self) -> None:
        app = self._app()
        activate_failure(app.ledger, ["srlg:north"])
        with self.assertRaises(ReservationConflict):
            app.reserve(Demand("newcomer", "A", "D", 3))
        with self.assertRaises(ReservationConflict):
            app.release("svc-north")

    def test_activation_survives_restart_and_journal_validates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            activate_failure(app.ledger, ["srlg:north", "srlg:west"])
            clear_failure(app.ledger)
            report = inspect_journal(ReservationStore(directory).events())
            self.assertTrue(report.valid)
            self.assertEqual(report.incomplete_transactions, ())
            fresh = service(directory)
            self.assertIsNone(fresh.ledger.activation)

    def test_persisted_activation_restores_winners_and_blockers(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = self._app(directory)
            activate_failure(app.ledger, ["srlg:north", "srlg:west"])
            fresh = service(directory)
            self.assertIsNotNone(fresh.ledger.activation)
            self.assertEqual(
                fresh.ledger.activation.activated_services, frozenset({"svc-north"})
            )
            self.assertEqual(
                fresh.ledger.activation.blocked_services, frozenset({"svc-west"})
            )


if __name__ == "__main__":
    unittest.main()
