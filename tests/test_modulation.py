"""Joint path / modulation / flex-grid slot planning tests."""

from __future__ import annotations

import unittest

from opticrange.errors import BudgetExceeded, SpectrumUnavailable, ValidationError
from opticrange.impairment import (
    ModulationCatalog,
    ModulationFormat,
    RegeneratorPool,
    default_catalog,
    reevaluate_plan_sections,
)
from opticrange.routing import Demand, LightpathPlanner, exhaustive_continuous_plan
from opticrange.spectrum import Claim, ClaimPhase, GridSpec, SlotRange, SpectrumState

from tests.fixtures import budget, regenerators, service, topology


def tight_catalog() -> ModulationCatalog:
    """Catalog where only short sections can use high-order formats."""

    return ModulationCatalog(
        (
            ModulationFormat(
                id="qpsk",
                label="QPSK",
                bits_per_symbol=2.0,
                slots_per_gbps=0.25,
                max_section_length_km=110.0,
                max_section_loss_db=26.0,
                min_osnr_db=12.0,
                spectral_efficiency_gbps_per_slot=4.0,
            ),
            ModulationFormat(
                id="8qam",
                label="8QAM",
                bits_per_symbol=3.0,
                slots_per_gbps=1.0 / 6.0,
                max_section_length_km=60.0,
                max_section_loss_db=20.0,
                min_osnr_db=18.0,
                spectral_efficiency_gbps_per_slot=6.0,
            ),
        ),
        version="tight-v1",
    )


class ModulationModelTests(unittest.TestCase):
    def test_slot_width_shrinks_with_spectral_efficiency(self) -> None:
        catalog = default_catalog()
        # 100 Gbit/s: QPSK 25 slots, 8QAM 17, 16QAM 13 (ceil(12.5)).
        self.assertEqual(catalog.get("qpsk").payload_slots_for(100.0), 25)
        self.assertEqual(catalog.get("8qam").payload_slots_for(100.0), 17)
        self.assertEqual(catalog.get("16qam").payload_slots_for(100.0), 13)

    def test_catalog_roundtrip_and_identity(self) -> None:
        catalog = tight_catalog()
        restored = ModulationCatalog.from_dict(catalog.to_dict())
        self.assertEqual(restored.identity, catalog.identity)
        self.assertEqual(tuple(item.id for item in restored.formats), ("qpsk", "8qam"))

    def test_demand_rejects_both_width_modes(self) -> None:
        with self.assertRaises(ValidationError):
            Demand("bad", "A", "D", 4, bandwidth_gbps=10.0)
        with self.assertRaises(ValidationError):
            Demand("bad", "A", "D", 0)

    def test_unknown_allow_list_format_rejected(self) -> None:
        app = service()
        demand = Demand(
            "x", "A", "D", 0, bandwidth_gbps=40.0, modulation_formats=("nope",)
        )
        with self.assertRaises(ValidationError):
            app.plan(demand)


class ModulatedPlanningTests(unittest.TestCase):
    def test_planner_picks_most_efficient_feasible_format(self) -> None:
        app = service()
        demand = Demand("bw", "A", "D", 0, bandwidth_gbps=100.0)
        plan = app.plan(demand)
        # AB+BD = 90 km: 16QAM capped at 65 km, so 8QAM (17 slots) beats QPSK (25).
        self.assertEqual(plan.modulation_formats, ("8qam",))
        self.assertEqual(plan.sections[0].payload.width, 17)
        self.assertEqual(plan.total_occupied_slots, 19)

    def test_independent_reference_agrees_on_format_and_interval(self) -> None:
        app = service()
        demand = Demand("bw-ref", "A", "D", 0, bandwidth_gbps=80.0)
        plan = app.planner().plan_continuous(demand)
        reference = exhaustive_continuous_plan(
            app.topology,
            app.ledger.spectrum.snapshot(),
            app.ledger.regenerators.snapshot(),
            app.budget,
            demand,
            app.modulations,
        )
        self.assertEqual(plan.span_ids, reference.span_ids)
        self.assertEqual(plan.sections[0].occupied, reference.occupied)
        self.assertEqual(plan.sections[0].format_id, reference.modulation_format_id)

    def test_allow_list_forces_robust_format_with_more_slots(self) -> None:
        app = service()
        demand = Demand(
            "robust", "A", "D", 0, bandwidth_gbps=100.0, modulation_formats=("qpsk",)
        )
        plan = app.plan(demand)
        self.assertEqual(plan.modulation_formats, ("qpsk",))
        self.assertEqual(plan.sections[0].payload.width, 25)

    def test_regeneration_allows_format_change_but_keeps_bandwidth(self) -> None:
        app = service()
        # A-E-D is 160 km total in two 80 km sections; force that route.
        demand = Demand(
            "regen-bw",
            "A",
            "D",
            0,
            bandwidth_gbps=120.0,
            allow_regeneration=True,
        )
        plan = app.planner().plan_regenerated(
            demand, forbidden_spans={"AB", "AC", "AF"}
        )
        self.assertEqual(plan.span_ids, ("AE", "ED"))
        self.assertEqual(plan.regeneration_nodes, ("E",))
        bandwidths = {section.proof.bandwidth_gbps for section in plan.sections}
        self.assertEqual(bandwidths, {120.0})
        self.assertTrue(all(section.proof.feasible for section in plan.sections))
        # Each 80 km section independently selects the most efficient feasible format.
        for section in plan.sections:
            self.assertIn(section.format_id, {"8qam", "qpsk"})

    def test_continuous_plan_rejects_when_no_format_spans_section(self) -> None:
        app = service()
        # 160 km end to end exceeds even QPSK's 140 km reach.
        demand = Demand(
            "too-far", "A", "D", 0, bandwidth_gbps=40.0
        )
        with self.assertRaises(BudgetExceeded):
            app.planner().plan_continuous(
                demand, forbidden_spans={"AB", "AC", "AF"}
            )

    def test_minimum_regeneration_wins_over_fewer_slots(self) -> None:
        # A short direct span versus a longer two-span route through a
        # regenerator.  Only the two short spans individually permit the narrow
        # high-order format, so the regenerated route would occupy fewer slots;
        # the zero-regeneration direct route must still win the ranking.
        from opticrange.fiber import FiberSpan, Node, Topology

        nodes = {"S": Node("S"), "M": Node("M", regeneration_capable=True), "T": Node("T")}
        spans = {
            "ST": FiberSpan("ST", "S", "T", 70.0),
            "SM": FiberSpan("SM", "S", "M", 45.0),
            "MT": FiberSpan("MT", "M", "T", 45.0),
        }
        topo = Topology(nodes, spans, 1, "regen-rank")
        spectrum = SpectrumState(GridSpec(slots=160))
        pool = RegeneratorPool({"M": {"default": 1}})
        planner = LightpathPlanner(
            topo,
            spectrum.snapshot(),
            pool.snapshot(),
            budget(),
            tight_catalog(),
        )
        demand = Demand(
            "rank", "S", "T", 0, bandwidth_gbps=120.0, allow_regeneration=True
        )
        plan = planner.plan(demand)
        # Direct 70 km path: 8QAM reach is 60 km, only QPSK works, no regen.
        # The SM-MT route (90 km) would regenerate at M and could use 8QAM on
        # each 45 km section, but one regeneration loses to zero regardless.
        self.assertEqual(plan.span_ids, ("ST",))
        self.assertEqual(plan.regeneration_nodes, ())
        self.assertEqual(plan.modulation_formats, ("qpsk",))

    def test_tie_breaks_on_occupied_slots_then_length(self) -> None:
        # Two equal-length routes; when slot counts tie the path ordinal
        # (stable span identity) decides, and a narrower format flips the choice.
        app = service()
        demand = Demand("tie", "A", "D", 0, bandwidth_gbps=40.0)
        plan = app.plan(demand)
        # Both AB-BD and AC-CD are 90-100 km; deterministic first ordinal wins.
        self.assertEqual(plan.span_ids, ("AB", "BD"))

    def test_occupied_slots_breaks_equal_regeneration_tie(self) -> None:
        from opticrange.fiber import FiberSpan, Node, Topology

        # Both two-hop routes exceed single-section reach, so each needs one
        # regeneration; the route whose sections admit the narrower 8QAM format
        # must win on total occupied slots.
        nodes = {
            n: Node(n, regeneration_capable=(n in ("M", "N")))
            for n in ("S", "M", "N", "T")
        }
        spans = {
            "SM": FiberSpan("SM", "S", "M", 100.0),
            "MT": FiberSpan("MT", "M", "T", 100.0),
            "SN": FiberSpan("SN", "S", "N", 70.0),
            "NT": FiberSpan("NT", "N", "T", 70.0),
        }
        topo = Topology(nodes, spans, 1, "slot-rank")
        pool = RegeneratorPool({"M": {"default": 1}, "N": {"default": 1}})
        planner = LightpathPlanner(
            topo,
            SpectrumState(GridSpec(slots=200)).snapshot(),
            pool.snapshot(),
            budget(),
            default_catalog(),
        )
        plan = planner.plan_regenerated(
            Demand("r", "S", "T", 0, bandwidth_gbps=100.0)
        )
        self.assertEqual(plan.span_ids, ("SN", "NT"))
        self.assertEqual(plan.regeneration_nodes, ("N",))
        self.assertEqual(plan.modulation_formats, ("8qam", "8qam"))

    def test_section_proof_records_recomputable_budget(self) -> None:
        app = service()
        demand = Demand("proof", "A", "D", 0, bandwidth_gbps=100.0)
        plan = app.plan(demand)
        section = plan.sections[0]
        proof = section.proof
        # Per-format applied limits are pinned on the proof.
        self.assertEqual(proof.format_id, "8qam")
        self.assertEqual(proof.max_section_length_km, 95.0)
        self.assertEqual(proof.min_osnr_db, 17.0)
        # The per-span budget chain recomputes the section totals.
        self.assertAlmostEqual(
            sum(item.length_km for item in proof.span_budgets),
            proof.length_km,
            places=6,
        )
        # Re-evaluation against the current topology reproduces feasibility.
        recomputed = reevaluate_plan_sections(
            app.topology,
            (item.proof for item in plan.sections),
            app.budget,
            app.modulations,
        )
        self.assertTrue(recomputed.feasible)
        self.assertEqual(recomputed.format_ids, ("8qam",))

    def test_spectrum_failure_distinguished_from_budget_failure(self) -> None:
        # Build a small-grid topology where the single budget-feasible path's
        # common free interval cannot hold the narrowest modulated window.
        from opticrange.fiber import FiberSpan, Node, Topology

        nodes = {"S": Node("S"), "T": Node("T")}
        spans = {"ST": FiberSpan("ST", "S", "T", 40.0, slot_bands=((0, 20),))}
        topo = Topology(nodes, spans, 1, "tight-grid")
        spectrum = SpectrumState(GridSpec(slots=20))
        # Occupy almost everything, leaving only 4 free slots (no guards room).
        spectrum.prepare(
            [
                Claim(
                    "ST",
                    SlotRange(4, 20),
                    SlotRange(5, 19),
                    "blocker",
                    1,
                    "tx-block",
                    ClaimPhase.PREPARED,
                )
            ],
            expected_revision=1,
        )
        spectrum.commit_transaction("tx-block")
        planner = LightpathPlanner(
            topo,
            spectrum.snapshot(),
            regenerators().snapshot(),
            budget(),
            default_catalog(),
        )
        # 200 Gbit/s needs at least 25 payload slots even on QPSK; the 16-slot
        # free window cannot host it, while the optical budget itself is fine.
        demand = Demand("blocked", "S", "T", 0, bandwidth_gbps=200.0)
        with self.assertRaises(SpectrumUnavailable):
            planner.plan(demand)

    def test_receipt_roundtrip_preserves_per_section_choices(self) -> None:
        app = service()
        demand = Demand("roundtrip", "A", "D", 0, bandwidth_gbps=100.0)
        plan = app.plan(demand)
        restored = type(plan).from_dict(plan.to_dict())
        self.assertEqual(restored.identity, plan.identity)
        self.assertEqual(
            [section.format_id for section in restored.sections],
            [section.format_id for section in plan.sections],
        )
        self.assertEqual(
            restored.modulation_catalog_identity, plan.modulation_catalog_identity
        )
        self.assertEqual(
            restored.sections[0].proof.applied_limits(),
            plan.sections[0].proof.applied_limits(),
        )

    def test_audit_reevaluates_regenerated_sections_under_their_formats(self) -> None:
        app = service()
        demand = Demand(
            "audit-regen",
            "A",
            "D",
            0,
            bandwidth_gbps=120.0,
            allow_regeneration=True,
        )
        app.reserve(demand)
        # Recompute through the same audit entry point the engine uses.
        record = app.ledger.active("audit-regen")
        recomputed = reevaluate_plan_sections(
            app.topology,
            (section.proof for section in record.working.sections),
            app.budget,
            app.modulations,
        )
        self.assertTrue(recomputed.feasible)
        self.assertEqual(
            recomputed.format_ids,
            tuple(section.format_id for section in record.working.sections),
        )
        report = app.audit()
        self.assertTrue(report.healthy)

    def test_legacy_section_without_persisted_limits_uses_policy_fallback(self) -> None:
        app = service()
        plan = app.plan(Demand("legacy-audit", "A", "D", 6))
        proof_dict = plan.sections[0].proof.to_dict()
        # Simulate a pre-modulation persisted proof with no format/limit fields.
        for key in (
            "format_id",
            "max_section_length_km",
            "max_section_loss_db",
            "min_osnr_db",
            "payload_slots",
            "bandwidth_gbps",
        ):
            proof_dict.pop(key)
        from opticrange.impairment import SectionProof

        legacy_proof = SectionProof.from_dict(proof_dict)
        recomputed = reevaluate_plan_sections(
            app.topology,
            (legacy_proof,),
            app.budget,
            app.modulations,
        )
        self.assertTrue(recomputed.feasible)
        self.assertEqual(recomputed.sections[0].format_id, "qpsk")


if __name__ == "__main__":
    unittest.main()
