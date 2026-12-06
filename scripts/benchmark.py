"""Reproducible planner workload with an independent small-instance check."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy, RegeneratorPool, default_catalog
from opticrange.routing import Demand, LightpathPlanner, exhaustive_continuous_plan
from opticrange.spectrum import Claim, ClaimPhase, GridSpec, SlotRange, SpectrumState


def build(nodes: int, slots: int, seed: int) -> tuple[Topology, SpectrumState]:
    rng = random.Random(seed)
    node_map = {f"N{i}": Node(f"N{i}") for i in range(nodes)}
    spans: list[FiberSpan] = []
    for index in range(nodes - 1):
        spans.append(FiberSpan(f"chain-{index}", f"N{index}", f"N{index + 1}", 2.0))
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
    topology = Topology(node_map, {item.id: item for item in spans}, 1, "benchmark")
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
    return topology, state


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nodes", type=int, default=256)
    parser.add_argument("--slots", type=int, default=320)
    parser.add_argument("--seed", type=int, default=20261130)
    args = parser.parse_args()
    topology, spectrum = build(args.nodes, args.slots, args.seed)
    budget = BudgetPolicy(max_section_length_km=args.nodes * 3, max_section_loss_db=args.nodes)
    regenerators = RegeneratorPool({}).snapshot()
    catalog = default_catalog()
    demand = Demand("benchmark", "N0", f"N{args.nodes - 1}", 4, candidate_limit=64, max_hops=args.nodes)
    started = time.perf_counter()
    plan = LightpathPlanner(
        topology, spectrum.snapshot(), regenerators, budget, catalog
    ).plan_continuous(demand)
    elapsed = time.perf_counter() - started
    reference_ok = None
    if args.nodes <= 14:
        reference = exhaustive_continuous_plan(
            topology, spectrum.snapshot(), regenerators, budget, demand, catalog
        )
        reference_ok = reference.span_ids == plan.span_ids and reference.occupied == plan.sections[0].occupied
        if not reference_ok:
            raise SystemExit("optimized planner disagrees with independent reference")
    print(
        json.dumps(
            {
                "nodes": args.nodes,
                "spans": len(topology.spans),
                "slots": args.slots,
                "claims": len(spectrum.snapshot().claims),
                "elapsed_seconds": elapsed,
                "selected_hops": len(plan.span_ids),
                "selected_interval": plan.sections[0].occupied.to_list(),
                "search_stats": plan.stats.to_dict(),
                "reference_checked": reference_ok,
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
