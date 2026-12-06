"""Budget-aware fused search: pruning safety, ordering and state reduction."""

from __future__ import annotations

import heapq
import random
import unittest

from opticrange.errors import BudgetExceeded, NoRouteError
from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy, RegeneratorPool, split_feasible_sections
from opticrange.routing import Demand, LightpathPlanner
from opticrange.routing.search import SearchCounters, budget_aware_candidates
from opticrange.spectrum import (
    Claim,
    ClaimPhase,
    GridSpec,
    SlotRange,
    SpectrumState,
    first_fit,
)

from tests.fixtures import budget as fixture_budget
from tests.fixtures import topology as fixture_topology


def dense_topology(nodes: int = 24, slots: int = 320, seed: int = 20261130,
                   regen_every: int = 3):
    """Fixed dense directed graph in the tight-budget pruning regime."""

    rng = random.Random(seed)
    node_map = {f"N{i}": Node(f"N{i}") for i in range(nodes)}
    spans: list[FiberSpan] = []
    for index in range(nodes - 1):
        spans.append(
            FiberSpan(
                f"chain-{index}", f"N{index}", f"N{index + 1}", 2.0,
                srlgs=frozenset({f"corridor-{index % 17}"}),
            )
        )
        for jump in (2, 5, 11):
            if index + jump < nodes:
                spans.append(
                    FiberSpan(
                        f"skip-{index}-{jump}",
                        f"N{index}",
                        f"N{index + jump}",
                        jump * 2.2,
                        srlgs=frozenset({f"corridor-{index % 17}"}),
                    )
                )
    topology = Topology(node_map, {item.id: item for item in spans}, 1, "dense-test")
    state = SpectrumState(GridSpec(slots=slots))
    claims: list[Claim] = []
    for span in spans:
        for band in range(0, slots, 16):
            if rng.random() < 0.48 and band + 4 <= slots:
                transaction = f"seed-{span.id}-{band}"
                claims.append(
                    Claim(
                        span.id,
                        SlotRange(band, band + 4),
                        SlotRange(band + 1, band + 3),
                        transaction,
                        1,
                        transaction,
                        ClaimPhase.PREPARED,
                    )
                )
    if claims:
        state.prepare(claims, expected_revision=state.revision)
        for claim in claims:
            state.commit_transaction(claim.transaction_id)
    capacities = {f"N{i}": {"default": 1} for i in range(regen_every, nodes - 1, regen_every)}
    regenerators = RegeneratorPool(capacities).snapshot()
    budget = BudgetPolicy(
        version="dense-test-v1",
        max_section_length_km=6.0,
        max_section_loss_db=3.0,
        min_osnr_db=12.0,
    )
    return topology, state.snapshot(), regenerators, budget


def unpruned_canonical_oracle(topology, spectrum_snapshot, regenerators, budget, demand):
    """Legacy two-phase procedure with an instrumented canonical traversal.

    Returns the reference choice together with the number of heap pops the
    unpruned enumeration performs while materialising the candidate window.
    """

    queue: list[tuple[float, int, tuple[str, ...], str, tuple[str, ...], frozenset[str]]] = [
        (0.0, 0, (), demand.source, (), frozenset({demand.source}))
    ]
    ordered: list[tuple[str, ...]] = []
    pops = 0
    while queue and len(ordered) < demand.candidate_limit:
        length, hops, _tie, node, span_ids, visited = heapq.heappop(queue)
        pops += 1
        if node == demand.target:
            ordered.append(span_ids)
            continue
        if hops >= demand.max_hops:
            continue
        for span in topology.outgoing(node):
            if span.target in visited:
                continue
            next_ids = (*span_ids, span.id)
            heapq.heappush(
                queue,
                (length + span.length_km, hops + 1, next_ids, span.target, next_ids,
                 visited | {span.target}),
            )

    capable = regenerators.capable_nodes(demand.regenerator_capability)
    spectrum = SpectrumState.from_snapshot(spectrum_snapshot)
    for span_ids in ordered:
        proof = split_feasible_sections(topology, span_ids, budget, capable)
        if proof is None:
            continue
        intervals: list[list[int]] = []
        for section in proof.sections:
            fit = first_fit(
                spectrum.common_free_ranges(topology, section.span_ids),
                demand.occupied_slots,
                alignment=demand.alignment,
            )
            if fit is None:
                break
            intervals.append([fit.start, fit.end])
        if len(intervals) == len(proof.sections):
            return {
                "span_ids": tuple(span_ids),
                "regen_nodes": proof.regeneration_nodes,
                "intervals": intervals,
            }, pops
    return None, pops


class BudgetSearchTests(unittest.TestCase):
    def test_dense_fixed_graph_matches_reference_and_cuts_states(self) -> None:
        topology, spectrum, regenerators, budget = dense_topology()
        demand = Demand(
            "dense-test", "N0", "N23", 4, guard_slots=1,
            allow_regeneration=True, candidate_limit=64, max_hops=24,
        )
        planner = LightpathPlanner(topology, spectrum, regenerators, budget)
        plan = planner.plan_regenerated(demand)

        reference, naive_pops = unpruned_canonical_oracle(
            topology, spectrum, regenerators, budget, demand
        )
        self.assertIsNotNone(reference)
        assert reference is not None
        self.assertEqual(plan.span_ids, reference["span_ids"])
        self.assertEqual(plan.regeneration_nodes, reference["regen_nodes"])
        self.assertEqual(
            [[section.occupied.start, section.occupied.end] for section in plan.sections],
            reference["intervals"],
        )
        # The task's headline requirement: the fused search expands a handful
        # of states where full enumeration expands ~1.6e5 on this fixed graph.
        self.assertLess(plan.stats.expanded_states, 200)
        self.assertGreater(naive_pops, 100_000)
        self.assertGreater(naive_pops / plan.stats.expanded_states, 500)
        self.assertEqual(plan.span_ids[0], "chain-0")
        self.assertEqual(
            plan.regeneration_nodes,
            ("N3", "N6", "N9", "N12", "N15", "N18", "N21"),
        )

    def test_engine_stream_matches_enumeration_order_without_pruning(self) -> None:
        topology = fixture_topology()
        budget = BudgetPolicy(version="loose", max_section_length_km=100_000.0,
                              max_section_loss_db=100_000.0)
        demand = Demand("order", "A", "D", 4, candidate_limit=32, max_hops=12)
        counters = SearchCounters()
        emitted = [
            path.spans
            for path in budget_aware_candidates(
                topology, "A", "D",
                limit=demand.candidate_limit, max_hops=demand.max_hops,
                policy=budget, allow_regeneration=False,
                counters=counters,
            )
        ]
        from opticrange.fiber import enumerate_paths

        legacy = [path.spans for path in enumerate_paths(
            topology, "A", "D", limit=demand.candidate_limit, max_hops=demand.max_hops)]
        self.assertEqual(emitted, legacy)
        self.assertGreater(counters.expanded_states, len(legacy))

    def test_later_regenerators_recover_route_overflowing_each_section(self) -> None:
        nodes = {name: Node(name) for name in ("S", "a", "r1", "b", "r2", "c", "T")}
        spans = [
            FiberSpan("S-a", "S", "a", 3.0),
            FiberSpan("a-r1", "a", "r1", 3.0),
            FiberSpan("r1-b", "r1", "b", 3.0),
            FiberSpan("b-r2", "b", "r2", 3.0),
            FiberSpan("r2-c", "r2", "c", 3.0),
            FiberSpan("c-T", "c", "T", 3.0),
        ]
        topology = Topology(nodes, {span.id: span for span in spans}, 1, "regen-recover")
        budget = BudgetPolicy(
            version="two-hop-sections", max_section_length_km=6.0,
            max_section_loss_db=20.0, min_osnr_db=10.0,
        )
        regenerators = RegeneratorPool({"r1": {"default": 1}, "r2": {"default": 1}}).snapshot()
        spectrum = SpectrumState(GridSpec(slots=64)).snapshot()
        demand = Demand("recover", "S", "T", 4, guard_slots=1,
                        allow_regeneration=True, candidate_limit=8, max_hops=12)
        plan = LightpathPlanner(topology, spectrum, regenerators, budget).plan_regenerated(demand)
        self.assertEqual(
            plan.span_ids,
            ("S-a", "a-r1", "r1-b", "b-r2", "r2-c", "c-T"),
        )
        self.assertEqual(plan.regeneration_nodes, ("r1", "r2"))
        self.assertEqual(len(plan.sections), 3)
        self.assertLess(plan.stats.expanded_states, 30)

    def test_spectrum_failure_of_earlier_path_keeps_later_canonical_choice(self) -> None:
        nodes = {name: Node(name) for name in ("S", "A", "B", "T")}
        spans = [
            # Canonically first (shorter) route whose supported band is too
            # narrow for the demanded occupied width.
            FiberSpan("SA", "S", "A", 5.0, slot_bands=((0, 5),)),
            FiberSpan("AT", "A", "T", 5.0, slot_bands=((0, 5),)),
            # Canonically second route with a wide free grid.
            FiberSpan("SB", "S", "B", 20.0, slot_bands=((0, 64),)),
            FiberSpan("BT", "B", "T", 20.0, slot_bands=((0, 64),)),
        ]
        topology = Topology(nodes, {span.id: span for span in spans}, 1, "spectrum-order")
        budget = fixture_budget()
        regenerators = RegeneratorPool({}).snapshot()
        spectrum = SpectrumState(GridSpec(slots=64)).snapshot()
        demand = Demand("spec-order", "S", "T", 4, guard_slots=1,
                        allow_regeneration=False, candidate_limit=8, max_hops=12)
        plan = LightpathPlanner(topology, spectrum, regenerators, budget).plan_continuous(demand)
        self.assertEqual(plan.span_ids, ("SB", "BT"))
        self.assertEqual(plan.sections[0].occupied, SlotRange(0, 6))
        self.assertEqual(plan.stats.rejected_spectrum, 1)
        self.assertEqual(plan.stats.candidate_paths, 2)

    def test_all_sections_budget_dead_raises_budget_exceeded(self) -> None:
        nodes = {name: Node(name) for name in ("S", "a", "T")}
        spans = [
            FiberSpan("e0", "S", "a", 4.0),
            FiberSpan("e1", "a", "T", 4.0),
        ]
        topology = Topology(nodes, {span.id: span for span in spans}, 1, "all-dead")
        budget = BudgetPolicy(version="ultra-tight", max_section_length_km=3.0,
                              max_section_loss_db=100.0)
        regenerators = RegeneratorPool({"a": {"default": 1}}).snapshot()
        spectrum = SpectrumState(GridSpec(slots=64)).snapshot()
        demand = Demand("all-dead", "S", "T", 4, allow_regeneration=True,
                        candidate_limit=8, max_hops=12)
        planner = LightpathPlanner(topology, spectrum, regenerators, budget)
        with self.assertRaises(BudgetExceeded):
            planner.plan_regenerated(demand)

    def test_missing_route_raises_no_route(self) -> None:
        nodes = {name: Node(name) for name in ("S", "A", "T")}
        spans = [FiberSpan("SA", "S", "A", 1.0)]
        topology = Topology(nodes, {span.id: span for span in spans}, 1, "no-route")
        spectrum = SpectrumState(GridSpec(slots=64)).snapshot()
        planner = LightpathPlanner(topology, spectrum, RegeneratorPool({}).snapshot(),
                                  fixture_budget())
        demand = Demand("no-route", "S", "T", 4)
        with self.assertRaises(NoRouteError):
            planner.plan_continuous(demand)
        with self.assertRaises(NoRouteError):
            planner.plan_regenerated(Demand(
                "no-route-regen", "S", "T", 4, allow_regeneration=True))


if __name__ == "__main__":
    unittest.main()
