"""Fixed dense-graph workload for the budget-aware ordered search.

The graph is a deterministic dense directed DAG (cheap chain spans plus long
skip spans, parallel corridors and fragmented spectrum).  The transparent
budget is tight enough that most candidates overflow a section halfway along
the route, while regenerator nodes spaced along the chain corridor keep the
canonical shortest route feasible.

The script reports:
  * the optimized planner result and its ``expanded_states`` (the fused
    budget/regeneration-aware search);
  * the unpruned canonical enumeration expansion count -- the work the
    historical two-phase planner paid inside ``enumerate_paths`` -- for the
    same fixed graph.

Correctness is checked against the unchanged per-path reference pipeline.
"""

from __future__ import annotations

import argparse
import heapq
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy, RegeneratorPool, split_feasible_sections
from opticrange.routing import Demand, LightpathPlanner
from opticrange.spectrum import Claim, ClaimPhase, GridSpec, SlotRange, SpectrumState, first_fit


def build_dense(nodes: int, slots: int, seed: int, *, regen_every: int) -> tuple[Topology, SpectrumState, dict]:
    import random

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
    topology = Topology(node_map, {item.id: item for item in spans}, 1, "dense-pruning")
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
    capacities = {
        f"N{i}": {"default": 1} for i in range(regen_every, nodes - 1, regen_every)
    }
    return topology, state, capacities


def naive_enumeration_expansions(topology: Topology, source: str, target: str,
                                 *, limit: int, max_hops: int, pop_cap: int) -> dict:
    """Instrumented copy of enumerate_paths traversal without budget pruning."""

    queue: list[tuple[float, int, tuple[str, ...], str, tuple[str, ...], frozenset[str]]] = [
        (0.0, 0, (), source, (), frozenset({source}))
    ]
    targets = 0
    pops = 0
    capped = False
    while queue and targets < limit:
        _length, hops, _tie, node, span_ids, visited = heapq.heappop(queue)
        pops += 1
        if pops > pop_cap:
            capped = True
            break
        if node == target:
            targets += 1
            continue
        if hops >= max_hops:
            continue
        for span in topology.outgoing(node):
            if span.target in visited:
                continue
            next_ids = (*span_ids, span.id)
            heapq.heappush(
                queue,
                (_length + span.length_km, hops + 1, next_ids, span.target, next_ids,
                 visited | {span.target}),
            )
    return {"pops": pops, "targets": targets, "capped": capped, "heap_size": len(queue)}


def reference_pipeline(topology, spectrum_snapshot, regenerators, budget, demand):
    """The historical two-phase decision procedure over canonical candidates."""

    from opticrange.fiber import enumerate_paths

    paths = enumerate_paths(
        topology, demand.source, demand.target,
        limit=demand.candidate_limit, max_hops=demand.max_hops,
    )
    capable = regenerators.capable_nodes(demand.regenerator_capability)
    state = SpectrumState.from_snapshot(spectrum_snapshot)
    for path in paths:
        proof = split_feasible_sections(topology, path.spans, budget, capable)
        if proof is None:
            continue
        intervals = []
        ok = True
        for section in proof.sections:
            fit = first_fit(
                state.common_free_ranges(topology, section.span_ids),
                demand.occupied_slots,
                alignment=demand.alignment,
            )
            if fit is None:
                ok = False
                break
            intervals.append([fit.start, fit.end])
        if ok:
            return {
                "span_ids": list(path.spans),
                "regen_nodes": list(proof.regeneration_nodes),
                "intervals": intervals,
                "candidate_paths": len(paths),
            }
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--nodes", type=int, default=24)
    parser.add_argument("--slots", type=int, default=320)
    parser.add_argument("--seed", type=int, default=20261130)
    parser.add_argument("--regen-every", type=int, default=3)
    parser.add_argument("--section-length-km", type=float, default=6.0)
    parser.add_argument("--section-loss-db", type=float, default=3.0)
    parser.add_argument("--candidate-limit", type=int, default=64)
    parser.add_argument("--naive-pop-cap", type=int, default=2_000_000)
    args = parser.parse_args()

    topology, spectrum_state, capacities = build_dense(
        args.nodes, args.slots, args.seed, regen_every=args.regen_every)
    budget = BudgetPolicy(
        version="dense-pruning-v1",
        max_section_length_km=args.section_length_km,
        max_section_loss_db=args.section_loss_db,
        min_osnr_db=12.0,
    )
    regenerators = RegeneratorPool(capacities).snapshot()
    demand = Demand(
        "dense-pruning", "N0", f"N{args.nodes - 1}", 4, guard_slots=1,
        allow_regeneration=True, candidate_limit=args.candidate_limit,
        max_hops=args.nodes,
    )

    started = time.perf_counter()
    plan = LightpathPlanner(
        topology, spectrum_state.snapshot(), regenerators, budget
    ).plan_regenerated(demand)
    elapsed = time.perf_counter() - started

    # The historical reference materialises the canonical candidate list, which
    # is itself the cost being removed; only run it where that enumeration
    # completes comfortably.  Larger sizes are covered by the differential
    # test suite and by the capped naive counter below.
    reference = None
    reference_matches: bool | None = None
    if args.nodes <= 28:
        reference = reference_pipeline(
            topology, spectrum_state.snapshot(), regenerators, budget, demand)
        reference_matches = reference is not None and (
            reference["span_ids"] == list(plan.span_ids)
            and reference["regen_nodes"] == list(plan.regeneration_nodes)
            and reference["intervals"] == [
                [section.occupied.start, section.occupied.end] for section in plan.sections
            ]
        )

    naive = naive_enumeration_expansions(
        topology, demand.source, demand.target,
        limit=args.candidate_limit, max_hops=demand.max_hops,
        pop_cap=args.naive_pop_cap,
    )

    new_states = plan.stats.expanded_states
    reduction = None if naive["capped"] or naive["pops"] == 0 else round(naive["pops"] / new_states, 1)
    print(json.dumps({
        "nodes": args.nodes,
        "spans": len(topology.spans),
        "regen_nodes": len(capacities),
        "budget": {
            "max_section_length_km": args.section_length_km,
            "max_section_loss_db": args.section_loss_db,
        },
        "selected_hops": len(plan.span_ids),
        "selected_path_first_last": [plan.span_ids[0], plan.span_ids[-1]],
        "regeneration_nodes": list(plan.regeneration_nodes),
        "interval_count": len(plan.sections),
        "elapsed_seconds": round(elapsed, 6),
        "new_search_stats": plan.stats.to_dict(),
        "naive_enumeration": naive,
        "expanded_state_reduction_x": reduction,
        "reference_matches": reference_matches,
    }, sort_keys=True, indent=2))
    if reference_matches is False:
        print("optimized planner disagrees with reference pipeline", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
