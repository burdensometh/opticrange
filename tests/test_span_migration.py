from __future__ import annotations

import tempfile
import unittest
from collections import Counter

from opticrange.audit import AuditEngine
from opticrange.errors import MigrationError, SplitPreconditionFailed
from opticrange.fiber import (
    FiberSpan,
    Node,
    SpanSplit,
    Topology,
    apply_span_split,
)
from opticrange.impairment import BudgetPolicy, RegeneratorPool
from opticrange.reservation import ReservationLedger
from opticrange.reservation.migration import (
    MigrationStore,
    SpanMigrationManager,
    migrate_plan,
    migrate_spectrum_claims,
    rewrite_span_sequence,
)
from opticrange.routing import Demand
from opticrange.service import NetworkDefinition, NetworkService
from opticrange.spectrum import ClaimPhase, GridSpec

from tests.fixtures import budget, grid, regenerators, service, topology


def simple_split() -> SpanSplit:
    return SpanSplit(
        span_id="AB",
        maintenance_node="M",
        first_span_id="AM",
        second_span_id="MB",
        first_length_km=20.0,
        second_length_km=25.0,
    )


class FiberSplitTests(unittest.TestCase):
    def test_split_preserves_lineage_and_chains_endpoints(self) -> None:
        result = apply_span_split(topology(), simple_split())
        self.assertEqual(result.change.before_revision, 1)
        self.assertEqual(result.change.after_revision, 2)
        self.assertEqual(result.change.removed_spans, frozenset({"AB"}))
        self.assertEqual(result.change.changed_spans, frozenset({"AM", "MB"}))
        first, second = result.first_span, result.second_span
        self.assertEqual((first.source, first.target), ("A", "M"))
        self.assertEqual((second.source, second.target), ("M", "B"))
        self.assertEqual(first.lineage, "AB")
        self.assertEqual(second.lineage, "AB")
        self.assertEqual(first.srlgs, topology().spans["AB"].srlgs)
        self.assertIn("M", result.after_topology.nodes)

    def test_unknown_span_and_duplicate_ids_are_preconditions(self) -> None:
        network = topology()
        with self.assertRaises(SplitPreconditionFailed):
            apply_span_split(network, SpanSplit("ZZ", "M", "ZM", "MZ", 10, 10))
        with self.assertRaises(SplitPreconditionFailed):
            apply_span_split(network, SpanSplit("AB", "M", "BD", "MB", 20, 25))
        with self.assertRaises(SplitPreconditionFailed):
            apply_span_split(network, SpanSplit("AB", "A", "AM", "MB", 20, 25))

    def test_loss_increase_rejected_without_touching_topology(self) -> None:
        network = topology()
        bad = SpanSplit(
            "AB", "M", "AM", "MB", 20, 25,
            first_connector_loss_db=6.0,
            second_connector_loss_db=6.0,
        )
        with self.assertRaises(SplitPreconditionFailed):
            apply_span_split(network, bad)
        self.assertEqual(network.revision, 1)
        self.assertIn("AB", network.spans)

    def test_band_coverage_must_cover_original_bands(self) -> None:
        custom = Topology(
            {node.id: node for node in (Node("A"), Node("B"))},
            {
                "AB": FiberSpan(
                    "AB", "A", "B", 40, slot_bands=((0, 32), (40, 64))
                )
            },
            1,
            "bands",
        )
        split = SpanSplit("AB", "M", "AM", "MB", 20, 20)
        result = apply_span_split(custom, split)
        self.assertEqual(result.first_span.slot_bands, ((0, 32), (40, 64)))


class MigrationRewriteTests(unittest.TestCase):
    def test_rewrite_span_sequence_substitutes_both_spans(self) -> None:
        split = simple_split()
        self.assertEqual(
            rewrite_span_sequence(("AB", "BD"), split),
            ("AM", "MB", "BD"),
        )
        self.assertEqual(rewrite_span_sequence(("AC", "CD"), split), ("AC", "CD"))

    def test_migrated_plan_recomputes_proof_and_keeps_slots(self) -> None:
        app = service()
        plan = app.plan(Demand("svc", "A", "D", 4))
        result = apply_span_split(app.topology, simple_split())
        migrated = migrate_plan(plan, simple_split(), result.after_topology, app.budget)
        self.assertEqual(migrated.span_ids, ("AM", "MB", "BD"))
        self.assertEqual(
            migrated.sections[0].occupied, plan.sections[0].occupied
        )
        self.assertEqual(migrated.sections[0].payload, plan.sections[0].payload)
        self.assertTrue(all(section.proof.feasible for section in migrated.sections))
        # Pinned resource identities are preserved (same demand, same resources).
        self.assertEqual(migrated.demand, plan.demand)
        self.assertEqual(migrated.topology_identity, plan.topology_identity)

    def test_claim_rewrite_duplicates_ownership_without_drift(self) -> None:
        app = service()
        app.reserve(Demand("svc", "A", "D", 4))
        claims = app.ledger.spectrum.snapshot().claims
        new_claims, migrations = migrate_spectrum_claims(claims, simple_split())
        old_ab = [c for c in claims if c.span_id == "AB"]
        self.assertEqual(len(migrations), len(old_ab))
        new_on_pieces = [
            c for c in new_claims if c.span_id in {"AM", "MB"}
        ]
        self.assertEqual(len(new_on_pieces), 2 * len(old_ab))
        for migration in migrations:
            self.assertEqual(migration.new_span_ids, ("AM", "MB"))
        for claim in new_on_pieces:
            self.assertIs(claim.phase, ClaimPhase.COMMITTED)
        # No retired-span claim survives and no slot range changes.
        self.assertFalse(any(c.span_id == "AB" for c in new_claims))


class SpanMigrationManagerTests(unittest.TestCase):
    def test_committed_migration_moves_every_claim_and_passes_audit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("svc", "A", "D", 4, protection="srlg"))
            app.reserve(Demand("plain", "A", "D", 3))
            original_ab = [
                c for c in app.ledger.spectrum.snapshot().claims if c.span_id == "AB"
            ]
            receipt = app.split_span(simple_split())
            self.assertFalse(receipt.replayed)
            self.assertEqual(receipt.migrated_claims, len(original_ab))
            self.assertEqual(receipt.lineage, "AB")

            after_claims = app.ledger.spectrum.snapshot().claims
            # No claim remains on the retired span.
            self.assertFalse(any(c.span_id == "AB" for c in after_claims))

            # Each original AB owner/range must appear once on each replacement.
            for original in original_ab:
                matches = [
                    c for c in after_claims
                    if c.owner == original.owner
                    and c.generation == original.generation
                    and c.role == original.role
                    and c.occupied == original.occupied
                    and c.payload == original.payload
                    and c.span_id in {"AM", "MB"}
                ]
                self.assertEqual(sorted(c.span_id for c in matches), ["AM", "MB"])

            # No overlapping (duplicate) occupancy on any single span.
            per_span = Counter(
                (c.span_id, tuple(c.occupied.to_list())) for c in after_claims
            )
            self.assertTrue(all(count == 1 for count in per_span.values()))

            report = AuditEngine(app.ledger).run()
            self.assertTrue(report.healthy)

    def test_lineage_based_protection_separation_survives_split(self) -> None:
        nodes = {n.id: n for n in (Node("A"), Node("B"), Node("C"), Node("D"))}
        spans = [
            FiberSpan("AB1", "A", "B", 40, physical_lineage="fiber-AB", srlgs=frozenset({"r1"})),
            FiberSpan("BD", "B", "D", 40, srlgs=frozenset({"r1"})),
            FiberSpan("AC", "A", "C", 40, physical_lineage="fiber-AC", srlgs=frozenset({"r2"})),
            FiberSpan("CD", "C", "D", 40, srlgs=frozenset({"r2"})),
        ]
        topo = Topology(nodes, {s.id: s for s in spans}, 1, "lineage-net")
        definition = NetworkDefinition(
            topo,
            GridSpec(slots=64),
            RegeneratorPool({}).snapshot(),
            BudgetPolicy(version="b", max_section_loss_db=30, max_section_length_km=200,
                         launch_osnr_db=32, min_osnr_db=12),
        )
        with tempfile.TemporaryDirectory() as directory:
            app = NetworkService(definition, state_dir=directory)
            app.ledger.reserve(
                app.planner().plan_protected(Demand("p", "A", "D", 4, protection="link"))
            )
            app.split_span(SpanSplit("AB1", "M", "AM1", "M1B", 20, 20))
            record = app.ledger.active("p")
            working_lineages = {
                app.topology.spans[span].lineage for span in record.working.span_ids
            }
            protection_lineages = {
                app.topology.spans[span].lineage for span in record.protection.span_ids
            }
            self.assertIn("fiber-AB", working_lineages)
            self.assertNotIn("fiber-AB", protection_lineages)
            self.assertTrue(app.audit().healthy)

    def test_failed_precondition_leaves_state_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("svc", "A", "D", 4))
            snapshot_claims = app.ledger.spectrum.snapshot().claims
            bad = SpanSplit(
                "AB", "M", "AM", "MB", 20, 25,
                first_connector_loss_db=8.0,
                second_connector_loss_db=8.0,
            )
            with self.assertRaises(SplitPreconditionFailed):
                app.split_span(bad)
            self.assertEqual(app.ledger.spectrum.snapshot().claims, snapshot_claims)
            self.assertEqual(app.topology.revision, 1)
            self.assertIn("AB", app.topology.spans)
            self.assertEqual(SpanMigrationManager(app.ledger).migrations(), ())

    def test_same_split_request_is_idempotent_and_replayed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("svc", "A", "D", 4))
            split = simple_split()
            first = app.split_span(split)
            second = app.split_span(split)
            self.assertTrue(second.replayed)
            self.assertEqual(first.migration_id, second.migration_id)
            self.assertEqual(len(app.migrations()), 1)

    def test_splitting_an_already_retired_span_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("svc", "A", "D", 4))
            app.split_span(simple_split())
            # A *different* request against the now-retired span cannot replay
            # and must be refused rather than silently re-splitting.
            other = SpanSplit("AB", "N", "AN", "NB", 18.0, 27.0)
            with self.assertRaises((MigrationError, SplitPreconditionFailed)):
                app.split_span(other)

    def test_chained_split_keeps_full_lineage_history(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("svc", "A", "D", 4))
            app.split_span(simple_split())  # AB -> AM, MB
            second = SpanSplit(
                span_id="MB",
                maintenance_node="N",
                first_span_id="MN",
                second_span_id="NB",
                first_length_km=10.0,
                second_length_km=15.0,
            )
            receipt = app.split_span(second)
            self.assertEqual(receipt.lineage, "AB")
            record = app.ledger.active("svc")
            self.assertEqual(record.working.span_ids, ("AM", "MN", "NB", "BD"))
            # Every descendant still carries the original physical lineage.
            for span_id in ("AM", "MN", "NB"):
                self.assertEqual(app.topology.spans[span_id].lineage, "AB")
            self.assertTrue(app.audit().healthy)
            self.assertEqual(len(app.migrations()), 2)
            trace = app.trace_span("MB")
            self.assertEqual(len(trace["history"]), 2)

    def test_band_coverage_rejects_when_occupied_slots_unsupported(self) -> None:
        # A replacement whose bands cannot hold an existing occupied interval
        # is rejected before any resource changes, even if loss is acceptable.
        nodes = {n.id: n for n in (Node("A"), Node("B"), Node("M"))}
        spans = {
            "AB": FiberSpan("AB", "A", "B", 40, slot_bands=((0, 64),)),
        }
        topo = Topology(nodes, spans, 1, "wide")
        definition = NetworkDefinition(
            topo,
            GridSpec(slots=64),
            RegeneratorPool({}).snapshot(),
            BudgetPolicy(version="b", max_section_loss_db=40, max_section_length_km=200,
                         launch_osnr_db=32, min_osnr_db=12),
        )
        with tempfile.TemporaryDirectory() as directory:
            app = NetworkService(definition, state_dir=directory)
            app.reserve(Demand("svc", "A", "B", 10))
            split = SpanSplit("AB", "M", "AM", "MB", 20, 20)
            from opticrange.fiber import build_split_spans
            from opticrange.reservation.migration import verify_band_coverage_for_claims

            first, second = build_split_spans(topo, split)
            narrow_first = first.changed(slot_bands=((0, 4),))

            # Unit-level guard: a narrow replacement span fails the check.
            narrow_topo = Topology(
                nodes,
                {"AM": narrow_first, "MB": second},
                2,
                "wide",
            )
            with self.assertRaises(SplitPreconditionFailed):
                verify_band_coverage_for_claims(
                    app.ledger.spectrum.snapshot().claims, split, narrow_topo
                )

            # With full-width bands the same occupied interval migrates fine,
            # proving coverage (not the demand itself) was the blocking factor.
            app.split_span(split)
            self.assertNotIn("AB", app.topology.spans)
            self.assertTrue(
                all(c.span_id in {"AM", "MB"} for c in app.ledger.spectrum.snapshot().claims)
            )

    def test_reopened_v1_state_traces_original_span_and_result(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = service(directory)
            app.reserve(Demand("svc", "A", "D", 4, protection="srlg"))
            receipt = app.split_span(simple_split())
            reopened = service(directory)
            record = reopened.ledger.active("svc")
            self.assertEqual(record.working.span_ids, ("AM", "MB", "BD"))
            migrations = reopened.migrations()
            self.assertEqual(len(migrations), 1)
            stored = migrations[0]
            self.assertEqual(stored.migration_id, receipt.migration_id)
            self.assertEqual(stored.retired_span["id"], "AB")
            self.assertEqual(
                [plan.role for plan in stored.plans], ["working"]
            )
            self.assertEqual(stored.claims[0].old_span_id, "AB")
            trace_old = reopened.trace_span("AB")
            self.assertEqual(trace_old["retired_by"], [receipt.migration_id])
            trace_new = reopened.trace_span("AM")
            self.assertEqual(trace_new["produced_by"], [receipt.migration_id])
            self.assertEqual(trace_new["lineage"], "AB")


class RecoveryInterleavingTests(unittest.TestCase):
    class InjectedFailure(RuntimeError):
        pass

    def _crash_and_reopen(self, fail_stage: str) -> tuple[ReservationLedger, str]:
        directory = tempfile.mkdtemp()
        seed = service(directory)
        seed.reserve(Demand("svc", "A", "D", 4, protection="srlg"))
        seed.reserve(Demand("plain", "A", "D", 3))

        def failpoint(stage: str, transaction_id: str) -> None:
            if stage == fail_stage:
                raise self.InjectedFailure(stage)

        ledger = ReservationLedger.open(
            topology(), budget(),
            seed.ledger.spectrum.__class__(grid()), regenerators(),
            directory, failpoint=failpoint,
        )
        with self.assertRaises(self.InjectedFailure):
            ledger.split_span(simple_split())

        recovered = ReservationLedger.open(
            topology(), budget(),
            seed.ledger.spectrum.__class__(grid()), regenerators(),
            directory,
        )
        return recovered, directory

    def test_crash_after_intent_rolls_back_without_losing_claims(self) -> None:
        ledger, _ = self._crash_and_reopen("migration_intent")
        self.assertEqual(ledger.active("svc").working.span_ids, ("AB", "BD"))
        # One claim per (span, owner, range): the rollback loses no occupancy
        # and creates no duplicate on a span.
        per_span = Counter(
            (c.span_id, c.owner, tuple(c.occupied.to_list()))
            for c in ledger.spectrum.snapshot().claims
        )
        self.assertTrue(all(count == 1 for count in per_span.values()))
        self.assertIn("AB", ledger.topology.spans)
        self.assertEqual(SpanMigrationManager(ledger).migrations(), ())

    def test_crash_after_prepare_resumes_without_double_occupancy(self) -> None:
        ledger, directory = self._crash_and_reopen("migration_prepared")
        self.assertEqual(
            ledger.active("svc").working.span_ids, ("AM", "MB", "BD")
        )
        per_span = Counter(
            (c.span_id, c.owner, tuple(c.occupied.to_list()))
            for c in ledger.spectrum.snapshot().claims
        )
        self.assertTrue(all(count == 1 for count in per_span.values()))
        self.assertFalse(any(c.span_id == "AB" for c in ledger.spectrum.snapshot().claims))
        store = MigrationStore(directory)
        self.assertFalse(store.prepared_path.exists())
        self.assertEqual(len(store.read_registry()), 1)

    def test_crash_at_commit_event_converges_and_reopen_is_idempotent(self) -> None:
        ledger, directory = self._crash_and_reopen("migration_committed")
        # Registry commit landed; reconciliation finishes the resource move.
        self.assertEqual(
            ledger.active("svc").working.span_ids, ("AM", "MB", "BD")
        )
        per_span = Counter(
            (c.span_id, c.owner, tuple(c.occupied.to_list()))
            for c in ledger.spectrum.snapshot().claims
        )
        self.assertTrue(all(count == 1 for count in per_span.values()))
        store = MigrationStore(directory)
        self.assertFalse(store.prepared_path.exists())
        self.assertEqual(len(store.read_registry()), 1)
        # A second reopen must not re-apply anything or duplicate the registry.
        again = ReservationLedger.open(
            topology(), budget(),
            ledger.spectrum.__class__(grid()), regenerators(),
            directory,
        )
        self.assertEqual(
            again.active("svc").working.span_ids, ("AM", "MB", "BD")
        )
        self.assertEqual(len(store.read_registry()), 1)

    def test_recovery_event_history_is_valid(self) -> None:
        from opticrange.reservation import ReservationStore, inspect_journal

        _ledger, directory = self._crash_and_reopen("migration_prepared")
        report = inspect_journal(ReservationStore(directory).events())
        self.assertTrue(report.valid, report.issues)


if __name__ == "__main__":
    unittest.main()
