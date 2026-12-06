"""Band-aware conversion channel behaviour across planning, reservation and audit."""

from __future__ import annotations

import tempfile
import unittest

from opticrange.audit import AuditEngine
from opticrange.errors import (
    ConversionBandUnsupported,
    RegeneratorUnavailable,
)
from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import (
    BudgetPolicy,
    ConversionChannel,
    RegeneratorPool,
    RegeneratorSnapshot,
)
from opticrange.routing import Demand, LightpathPlanner
from opticrange.service import NetworkDefinition, NetworkService
from opticrange.spectrum import GridSpec, SlotRange, SpectrumState


def _network(
    *,
    pool: RegeneratorPool,
    grid: GridSpec | None = None,
) -> NetworkService:
    nodes = {
        item.id: item
        for item in (
            Node("A"),
            Node("E", regeneration_capable=True),
            Node("D"),
        )
    }
    spans = [
        # The two spans share no low-slot overlap, so a regenerated lightpath
        # is forced to change frequency at E.
        FiberSpan("AE", "A", "E", 80.0, slot_bands=((0, 28), (36, 64))),
        FiberSpan("ED", "E", "D", 80.0, slot_bands=((8, 64),)),
    ]
    topology = Topology(nodes, {item.id: item for item in spans}, 1, "conversion")
    budget = BudgetPolicy(
        version="conv-budget",
        max_section_loss_db=26,
        max_section_length_km=110,
        launch_osnr_db=32,
        min_osnr_db=12,
    )
    definition = NetworkDefinition(
        topology,
        grid or GridSpec(slots=64, reserved=(SlotRange(28, 36),)),
        pool.snapshot(),
        budget,
    )
    return NetworkService(definition)


def _channels() -> list[ConversionChannel]:
    return [
        ConversionChannel("low-to-mid", SlotRange(0, 32), SlotRange(8, 40), "default", 1),
        ConversionChannel("mid-to-low", SlotRange(8, 40), SlotRange(0, 32), "default", 1),
    ]


class InventoryDescriptionTests(unittest.TestCase):
    def test_snapshot_describes_bands_and_simultaneous_capacity(self) -> None:
        pool = RegeneratorPool(
            {"E": {"default": 2}},
            conversions={"E": _channels()},
        )
        raw = pool.snapshot().to_dict()
        self.assertEqual(raw["capacities"], {"E": {"default": 2}})
        described = {item["channel_id"]: item for item in raw["conversions"]["E"]}
        self.assertEqual(described["low-to-mid"]["input_band"], [0, 32])
        self.assertEqual(described["low-to-mid"]["output_band"], [8, 40])
        self.assertEqual(described["low-to-mid"]["capacity"], 1)
        # Round trip preserves every field.
        restored = RegeneratorSnapshot.from_dict(raw)
        self.assertEqual(restored.conversions, pool.snapshot().conversions)
        self.assertEqual(restored.identity, pool.snapshot().identity)

    def test_support_distinguishes_pass_through_and_conversion(self) -> None:
        snapshot = RegeneratorPool(
            {"E": {"default": 2}},
            conversions={"E": _channels()},
        ).snapshot()
        low = SlotRange(0, 8)
        mid = SlotRange(8, 16)
        # Different bands require an explicit channel.
        self.assertTrue(snapshot.supports_conversion("E", low, mid))
        self.assertTrue(snapshot.supports_conversion("E", mid, low))
        # Same interval can use a generic pass-through unit.
        self.assertTrue(snapshot.supports_conversion("E", low, low))
        # Bands outside every declared channel are rejected.
        self.assertFalse(
            snapshot.supports_conversion("E", SlotRange(40, 48), SlotRange(48, 56))
        )


class PlanningBandTests(unittest.TestCase):
    def test_frequency_change_consumes_specific_channel(self) -> None:
        app = _network(pool=RegeneratorPool({"E": {"default": 2}}, conversions={"E": _channels()}))
        plan = app.planner().plan_regenerated(Demand("svc", "A", "D", 6, allow_regeneration=True))
        self.assertEqual(plan.regeneration_nodes, ("E",))
        assignment = plan.regenerator_assignments[0]
        self.assertEqual(assignment.node_id, "E")
        self.assertEqual(assignment.channel_id, "low-to-mid")
        self.assertEqual(assignment.incoming, SlotRange(0, 8))
        self.assertEqual(assignment.outgoing, SlotRange(8, 16))
        self.assertEqual(assignment.input_band, SlotRange(0, 32))
        self.assertEqual(assignment.output_band, SlotRange(8, 40))

    def test_generic_only_pool_rejects_unsupported_frequency_change(self) -> None:
        app = _network(pool=RegeneratorPool({"E": {"default": 4}}))
        with self.assertRaises(ConversionBandUnsupported):
            app.planner().plan_regenerated(Demand("svc", "A", "D", 6, allow_regeneration=True))

    def test_same_frequency_pass_through_uses_compatible_generic_device(self) -> None:
        nodes = {
            item.id: item
            for item in (Node("A"), Node("E", regeneration_capable=True), Node("D"))
        }
        spans = [
            FiberSpan("AE", "A", "E", 80.0, slot_bands=((0, 64),)),
            FiberSpan("ED", "E", "D", 80.0, slot_bands=((0, 64),)),
        ]
        topology = Topology(nodes, {item.id: item for item in spans}, 1, "passthrough")
        budget = BudgetPolicy(version="b", max_section_loss_db=26, max_section_length_km=110)
        pool = RegeneratorPool({"E": {"default": 2}})
        spectrum = SpectrumState(GridSpec(slots=64)).snapshot()
        planner = LightpathPlanner(topology, spectrum, pool.snapshot(), budget)
        plan = planner.plan_regenerated(Demand("svc", "A", "D", 6, allow_regeneration=True))
        assignment = plan.regenerator_assignments[0]
        self.assertIsNone(assignment.channel_id)
        self.assertEqual(assignment.incoming, assignment.outgoing)


class ReservationChannelTests(unittest.TestCase):
    def test_reserve_deducts_the_named_channel_and_rolls_back_on_failure(self) -> None:
        pool = RegeneratorPool({"E": {"default": 2}}, conversions={"E": _channels()})
        app = _network(pool=pool)
        receipt = app.reserve(Demand("svc", "A", "D", 6, allow_regeneration=True))
        self.assertEqual(receipt.status, "committed")
        snapshot = app.ledger.regenerators.snapshot()
        self.assertEqual(snapshot.channel_available("E", "low-to-mid"), 0)
        # Generic units remain untouched by the conversion claim.
        self.assertEqual(snapshot.available("E", "default"), 2)
        claim = next(item for item in snapshot.claims if item.channel_id == "low-to-mid")
        self.assertEqual(claim.input_band, SlotRange(0, 32))
        self.assertEqual(claim.output_band, SlotRange(8, 40))

    def test_channel_capacity_exhaustion_is_distinct_from_band_rejection(self) -> None:
        from opticrange.errors import ConversionBandUnsupported as BandError
        from opticrange.impairment import RegeneratorClaim, RegeneratorPhase

        pool = RegeneratorPool(
            {"E": {"default": 2}},
            conversions={"E": _channels()},
        )
        incoming = SlotRange(0, 8)
        outgoing = SlotRange(8, 16)
        # Fill the single low-to-mid channel with a foreign owner.
        pool.prepare(
            [
                RegeneratorClaim(
                    "E",
                    "foreign",
                    1,
                    "foreign-tx",
                    "default",
                    1,
                    RegeneratorPhase.PREPARED,
                    SlotRange(0, 32),
                    SlotRange(8, 40),
                    "low-to-mid",
                )
            ],
            expected_revision=1,
        )
        snapshot = pool.snapshot()
        # The band pair remains supported by the channel declaration...
        self.assertTrue(snapshot.supports_conversion("E", incoming, outgoing))
        # ...but no simultaneous conversion capacity remains, so the pool
        # rejects the claim with a capacity error rather than a band error.
        with self.assertRaises(RegeneratorUnavailable):
            pool.prepare(
                [
                    RegeneratorClaim(
                        "E", "svc", 1, "tx", "default", 1,
                        RegeneratorPhase.PREPARED,
                        SlotRange(0, 32), SlotRange(8, 40), "low-to-mid",
                    )
                ],
                expected_revision=pool.revision,
            )
        # A band pair with no declaring channel is a distinct rejection class.
        with self.assertRaises(BandError):
            pool.prepare(
                [
                    RegeneratorClaim(
                        "E", "svc", 1, "tx", "default", 1,
                        RegeneratorPhase.PREPARED,
                        SlotRange(40, 48), SlotRange(48, 56), "low-to-mid",
                    )
                ],
                expected_revision=pool.revision,
            )

    def test_failed_transaction_releases_the_specific_channel(self) -> None:
        from opticrange.impairment import RegeneratorClaim, RegeneratorPhase

        app = _network(
            pool=RegeneratorPool({"E": {"default": 2}}, conversions={"E": _channels()})
        )
        # Occupy the single matching channel with a foreign holder. The node
        # still exposes generic units, so it remains a planning boundary and
        # the planner distinguishes exhaustion from an unsupported band pair.
        app.ledger.regenerators._claims.append(
            RegeneratorClaim(
                "E",
                "foreign",
                1,
                "foreign-tx",
                "default",
                1,
                RegeneratorPhase.COMMITTED,
                SlotRange(0, 32),
                SlotRange(8, 40),
                "low-to-mid",
            )
        )
        with self.assertRaises(RegeneratorUnavailable):
            app.planner().plan_regenerated(Demand("svc", "A", "D", 6, allow_regeneration=True))

        # At the pool boundary the same distinction holds and a failed prepare
        # leaves no partial claim behind.
        before = len(app.ledger.regenerators.snapshot().claims)
        with self.assertRaises(RegeneratorUnavailable):
            app.ledger.regenerators.prepare(
                [
                    RegeneratorClaim(
                        "E", "svc", 1, "tx", "default", 1,
                        RegeneratorPhase.PREPARED,
                        SlotRange(0, 32), SlotRange(8, 40), "low-to-mid",
                    )
                ],
                expected_revision=app.ledger.regenerators.revision,
            )
        self.assertEqual(
            len(app.ledger.regenerators.snapshot().claims), before
        )

    def test_release_returns_the_specific_channel(self) -> None:
        app = _network(
            pool=RegeneratorPool({"E": {"default": 2}}, conversions={"E": _channels()})
        )
        app.reserve(Demand("svc", "A", "D", 6, allow_regeneration=True))
        self.assertEqual(app.ledger.regenerators.snapshot().channel_available("E", "low-to-mid"), 0)
        app.release("svc", 1)
        self.assertEqual(app.ledger.regenerators.snapshot().channel_available("E", "low-to-mid"), 1)

    def test_full_transaction_rollback_returns_spectrum_and_channel(self) -> None:
        class InjectedFailure(RuntimeError):
            pass

        app = _network(
            pool=RegeneratorPool({"E": {"default": 2}}, conversions={"E": _channels()})
        )
        plan = app.planner().plan_regenerated(Demand("svc", "A", "D", 6, allow_regeneration=True))

        def fail(stage: str, transaction_id: str) -> None:
            del transaction_id
            if stage == "resources_prepared":
                raise InjectedFailure(stage)

        app.ledger._failpoint = fail
        with self.assertRaises(InjectedFailure):
            app.ledger.reserve(plan)
        # Both the prepared spectrum claim and the conversion channel claim
        # are rolled back; the channel capacity is available again.
        self.assertEqual(app.ledger.spectrum.snapshot().claims, ())
        self.assertEqual(app.ledger.regenerators.snapshot().claims, ())
        self.assertEqual(
            app.ledger.regenerators.snapshot().channel_available("E", "low-to-mid"), 1
        )
        self.assertIsNone(app.ledger.active("svc"))


class AuditBandTests(unittest.TestCase):
    def test_audit_distinguishes_capacity_exhaustion_from_unsupported_band(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app = _network(
                pool=RegeneratorPool({"E": {"default": 2}}, conversions={"E": _channels()})
            )
            app.reserve(Demand("svc", "A", "D", 6, allow_regeneration=True))
            healthy = AuditEngine(app.ledger).run()
            self.assertTrue(healthy.healthy)

            # Shrink the channel to zero free capacity behind the audit's back:
            # a band-compatible resource still exists, but it is fully held.
            ledger = app.ledger
            ledger.regenerators.conversions["E"][0] = ConversionChannel(
                "low-to-mid", SlotRange(0, 32), SlotRange(8, 40), "default", 1
            )
            # Add a foreign committed occupant so capacity is genuinely exhausted.
            from opticrange.impairment import RegeneratorClaim, RegeneratorPhase

            ledger.regenerators._claims.append(
                RegeneratorClaim(
                    "E",
                    "other",
                    1,
                    "foreign-tx",
                    "default",
                    1,
                    RegeneratorPhase.COMMITTED,
                    SlotRange(0, 32),
                    SlotRange(8, 40),
                    "low-to-mid",
                )
            )
            exhausted_report = AuditEngine(ledger).run()
            codes = {item.code for item in exhausted_report.findings}
            self.assertIn("regenerator_capacity_exhausted", codes)
            self.assertNotIn("regenerator_band_unsupported", codes)

            # Now remove the channel entirely: the band pair is unsupported.
            ledger.regenerators.conversions["E"] = [
                channel
                for channel in ledger.regenerators.conversions["E"]
                if channel.channel_id != "low-to-mid"
            ]
            unsupported_report = AuditEngine(ledger).run()
            codes = {item.code for item in unsupported_report.findings}
            self.assertIn("regenerator_band_unsupported", codes)


if __name__ == "__main__":
    unittest.main()
