from __future__ import annotations

import tempfile
import unittest

from opticrange.impairment import RegeneratorPool
from opticrange.reservation import ReservationLedger
from opticrange.routing import Demand
from opticrange.spectrum import SpectrumState

from tests.fixtures import budget, delay_policy, grid, regenerators, service, topology


class InjectedFailure(RuntimeError):
    pass


class InterleavingTests(unittest.TestCase):
    def test_failure_after_spectrum_prepare_is_rolled_back(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = service()
            demand = Demand("atomic", "A", "D", 4)
            plan = base.plan(demand)

            def fail(stage: str, transaction_id: str) -> None:
                del transaction_id
                if stage == "spectrum_prepared":
                    raise InjectedFailure(stage)

            ledger = ReservationLedger(
                topology(),
                budget(),
                SpectrumState(grid()),
                regenerators(),
                state_dir=directory,
                failpoint=fail,
                delay_policy=delay_policy(),
            )
            with self.assertRaises(InjectedFailure):
                ledger.reserve(plan)
            self.assertEqual(ledger.spectrum.snapshot().claims, ())
            self.assertIsNone(ledger.active("atomic"))

    def test_regenerator_prepare_failure_releases_spectrum(self) -> None:
        app = service()
        demand = Demand("regen", "A", "D", 4, allow_regeneration=True)
        plan = app.planner().plan_regenerated(demand, forbidden_spans={"AB", "AC", "AF"})
        empty = ReservationLedger(
            app.topology,
            app.budget,
            SpectrumState(grid()),
            RegeneratorPool({}),
            delay_policy=delay_policy(),
        )
        with self.assertRaises(Exception):
            empty.reserve(plan)
        self.assertEqual(empty.spectrum.snapshot().claims, ())


if __name__ == "__main__":
    unittest.main()
