from __future__ import annotations

import unittest

from opticrange.fiber import enumerate_paths
from opticrange.spectrum import Claim, ClaimPhase, SlotRange, SpectrumState

from tests.fixtures import grid, topology


class FiberSpectrumTests(unittest.TestCase):
    def test_directed_parallel_safe_path_order(self) -> None:
        network = topology()
        paths = enumerate_paths(network, "A", "D", limit=8)
        self.assertEqual(paths[0].spans, ("AB", "BD"))
        self.assertEqual(paths[1].spans, ("AC", "CD"))
        reverse = enumerate_paths(network, "D", "A", limit=8)
        self.assertEqual(reverse[0].spans, ("DB", "BA"))
        self.assertNotEqual(paths[0].length_km, reverse[0].length_km)

    def test_topology_change_reports_lineage_and_srlg(self) -> None:
        network = topology()
        replacement = network.spans["AB"].changed(length_km=46)
        updated, change = network.replace_spans([replacement])
        self.assertEqual(updated.revision, 2)
        self.assertEqual(change.changed_spans, frozenset({"AB"}))
        self.assertIn("AB", change.changed_lineages)
        self.assertIn("north", change.changed_srlgs)

    def test_half_open_boundaries_can_touch(self) -> None:
        state = SpectrumState(grid())
        left = Claim(
            "AB", SlotRange(2, 8), SlotRange(3, 7), "one", 1, "tx1", ClaimPhase.PREPARED
        )
        right = Claim(
            "AB", SlotRange(8, 14), SlotRange(9, 13), "two", 1, "tx2", ClaimPhase.PREPARED
        )
        state.prepare([left], expected_revision=1)
        state.prepare([right], expected_revision=2)
        self.assertEqual(len(state.claims_for_span("AB")), 2)

    def test_generation_scoped_release_preserves_new_service(self) -> None:
        state = SpectrumState(grid())
        old = Claim(
            "AB", SlotRange(2, 8), SlotRange(3, 7), "svc", 1, "old", ClaimPhase.PREPARED
        )
        state.prepare([old], expected_revision=1)
        state.commit_transaction("old")
        removed, _ = state.release("svc", 1)
        self.assertEqual(removed, 1)
        new = Claim(
            "AB", SlotRange(2, 8), SlotRange(3, 7), "svc", 2, "new", ClaimPhase.PREPARED
        )
        state.prepare([new], expected_revision=state.revision)
        state.commit_transaction("new")
        removed, _ = state.release("svc", 1)
        self.assertEqual(removed, 0)
        self.assertEqual(state.claims_for_span("AB")[0].generation, 2)


if __name__ == "__main__":
    unittest.main()
