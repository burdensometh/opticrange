"""End-to-end defragmentation demonstration on a deterministic fragmented grid.

Narrow services are seeded at scattered intervals so the free space is split
into runs shorter than a wide lightpath's occupied width.  The demo then:

  1. proves the wide demand is blocked before defragmentation;
  2. builds a migration plan (target recomputed independently and cross-checked);
  3. executes it make-before-break with per-step atomic transactions;
  4. reconciles the final state against both the target and the reference;
  5. admits the wide lightpath on the compacted spectrum.

Run:  python scripts/defrag_demo.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opticrange.errors import SpectrumUnavailable
from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy
from opticrange.migration import (
    build_migration_plan,
    execute_migration_plan,
    reconcile,
)
from opticrange.migration.scenario import SeededService, build_seeded_ledger
from opticrange.routing import Demand, LightpathPlanner
from opticrange.spectrum import GridSpec, SlotRange, SpectrumMaskIndex, network_metrics


def build_topology() -> Topology:
    nodes = {item.id: item for item in (Node("A"), Node("B"), Node("C"), Node("D"))}
    spans = [
        FiberSpan(span_id, source, target, 40, slot_bands=((0, 64),))
        for span_id, source, target in (
            ("AB", "A", "B"),
            ("BD", "B", "D"),
            ("AC", "A", "C"),
            ("CD", "C", "D"),
        )
    ]
    return Topology(nodes, {item.id: item for item in spans}, 1, "defrag-demo")


def main() -> int:
    topology = build_topology()
    grid = GridSpec(slots=64, reserved=(SlotRange(30, 34),))
    budget = BudgetPolicy(
        version="demo-v1",
        max_section_loss_db=26,
        max_section_length_km=110,
        launch_osnr_db=32,
        min_osnr_db=12,
    )

    # Scattered width-4 services (guard 1 -> occupied width 6).  Two service
    # groups share the A->D demand over the two parallel paths: the north
    # AB-BD path and the south AC-CD path.  On every span the occupied runs
    # leave gaps of at most 4 slots and the reserved band 30-34 splits the
    # middle, so no width-12 wide lightpath has a continuous interval on any
    # budget-feasible path.
    layout = (
        ("n1", ("AB", "BD"), ("A", "B", "D"), (0, 6)),
        ("n2", ("AB", "BD"), ("A", "B", "D"), (10, 16)),
        ("n3", ("AB", "BD"), ("A", "B", "D"), (20, 26)),
        ("n4", ("AB", "BD"), ("A", "B", "D"), (34, 40)),
        ("n5", ("AB", "BD"), ("A", "B", "D"), (44, 50)),
        ("n6", ("AB", "BD"), ("A", "B", "D"), (54, 60)),
        ("u1", ("AC", "CD"), ("A", "C", "D"), (0, 6)),
        ("u2", ("AC", "CD"), ("A", "C", "D"), (10, 16)),
        ("u3", ("AC", "CD"), ("A", "C", "D"), (20, 26)),
        ("u4", ("AC", "CD"), ("A", "C", "D"), (34, 40)),
        ("u5", ("AC", "CD"), ("A", "C", "D"), (44, 50)),
        ("u6", ("AC", "CD"), ("A", "C", "D"), (54, 60)),
    )
    services = tuple(
        SeededService(
            service_id=service_id,
            span_ids=span_ids,
            node_ids=node_ids,
            occupied=occupied,
            payload_slots=4,
            guard_slots=1,
        )
        for service_id, span_ids, node_ids, occupied in layout
    )
    ledger = build_seeded_ledger(
        topology=topology, grid=grid, budget=budget, services=services
    )

    before = network_metrics(topology, ledger.spectrum.snapshot())
    before_index = SpectrumMaskIndex(topology, ledger.spectrum.snapshot())
    planner = LightpathPlanner(
        topology, ledger.spectrum.snapshot(), ledger.regenerators.snapshot(), budget
    )
    wide = Demand("wide-new", "A", "D", 12)
    wide_blocked_before = False
    try:
        planner.plan(wide)
    except SpectrumUnavailable:
        wide_blocked_before = True

    plan = build_migration_plan(ledger)
    execution = execute_migration_plan(ledger, plan)
    report = reconcile(ledger, plan)

    after = network_metrics(topology, ledger.spectrum.snapshot())
    after_index = SpectrumMaskIndex(topology, ledger.spectrum.snapshot())
    wide_plan = LightpathPlanner(
        topology, ledger.spectrum.snapshot(), ledger.regenerators.snapshot(), budget
    ).plan(wide)

    output = {
        "before": {
            "utilization": round(before.weighted_utilization, 4),
            "most_fragmented": before.most_fragmented,
            "free_runs_ab": [
                item.to_list() for item in before_index.span("AB").free_ranges
            ],
            "wide_lightpath_blocked": wide_blocked_before,
        },
        "migration": {
            "feasible": plan.feasible,
            "cycles_broken": len(plan.cycles),
            "step_count": len(plan.steps),
            "unchanged": list(plan.unchanged_services),
            "infeasible": [list(item) for item in plan.infeasible_services],
            "steps": [
                {
                    "index": step.index,
                    "service": step.service_id,
                    "kind": step.kind,
                    "generation": f"{step.from_generation}->{step.to_generation}",
                    "locks": [lock.to_dict() for lock in step.locks],
                    "blocked_by": list(step.blocked_by),
                    "budget_feasible": [item.feasible for item in step.budget],
                    "releases": [
                        lock.to_dict() for lock in step.releases_after_switch
                    ],
                }
                for step in plan.steps
            ],
        },
        "execution": execution.to_dict(),
        "reconciliation": report.to_dict(),
        "after": {
            "utilization": round(after.weighted_utilization, 4),
            "most_fragmented": after.most_fragmented,
            "free_runs_ab": [
                item.to_list() for item in after_index.span("AB").free_ranges
            ],
            "wide_lightpath_admitted": wide_plan.sections[0].occupied.to_list(),
        },
    }
    print(json.dumps(output, sort_keys=True, indent=2, ensure_ascii=False))
    return 0 if report.ok and execution.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
