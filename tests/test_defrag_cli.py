from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from opticrange.cli import main
from opticrange.codec import read_json
from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy
from opticrange.migration.scenario import SeededService, build_seeded_ledger
from opticrange.spectrum import GridSpec, SlotRange

NETWORK_DOC = Path(__file__).resolve().parents[1] / "examples" / "defrag-network-v1.json"


def _seed_state(directory: str) -> None:
    raw = read_json(NETWORK_DOC)
    network = raw["network"]
    topology = Topology.from_dict(network["topology"])
    grid = GridSpec.from_dict(network["grid"])
    budget = BudgetPolicy.from_dict(network["budget"])
    north = (("AB", "BD"), ("A", "B", "D"))
    south = (("AC", "CD"), ("A", "C", "D"))
    starts = (0, 10, 20, 34, 44, 54)
    layout = tuple(
        (f"n{i}", north[0], north[1], (start, start + 6))
        for i, start in enumerate(starts)
    ) + tuple(
        (f"u{i}", south[0], south[1], (start, start + 6))
        for i, start in enumerate(starts)
    )
    services = tuple(
        SeededService(sid, spans, nodes, occ, 4, 1)
        for sid, spans, nodes, occ in layout
    )
    build_seeded_ledger(
        topology=topology,
        grid=grid,
        budget=budget,
        services=services,
        state_dir=directory,
    )


class DefragCliTests(unittest.TestCase):
    def test_plan_then_execute_reconciles(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _seed_state(directory)
            plan_output = Path(directory) / "plan.json"
            code = main(
                [
                    "--output",
                    str(plan_output),
                    "defrag",
                    str(NETWORK_DOC),
                    "--state",
                    directory,
                ]
            )
            self.assertEqual(code, 0)
            plan_doc = json.loads(plan_output.read_text())
            self.assertIn("plan", plan_doc)
            self.assertTrue(plan_doc["plan"]["feasible"])
            self.assertGreater(len(plan_doc["plan"]["steps"]), 0)

            execution_output = Path(directory) / "exec.json"
            code = main(
                [
                    "--output",
                    str(execution_output),
                    "defrag",
                    str(NETWORK_DOC),
                    "--state",
                    directory,
                    "--execute",
                ]
            )
            self.assertEqual(code, 0)
            exec_doc = json.loads(execution_output.read_text())
            self.assertTrue(exec_doc["execution"]["ok"])
            self.assertTrue(exec_doc["reconciliation"]["ok"])
            self.assertTrue(
                exec_doc["reconciliation"]["reference_matches"]
            )
            self.assertFalse(
                any(
                    item["severity"] == "critical"
                    for item in exec_doc["reconciliation"]["findings"]
                )
            )

    def test_service_filter_limits_scope(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _seed_state(directory)
            output = Path(directory) / "filtered.json"
            code = main(
                [
                    "--output",
                    str(output),
                    "defrag",
                    str(NETWORK_DOC),
                    "--state",
                    directory,
                    "--services",
                    "n1",
                ]
            )
            self.assertEqual(code, 0)
            doc = json.loads(output.read_text())
            touched = {step["service_id"] for step in doc["plan"]["steps"]}
            self.assertTrue(touched.issubset({"n1"}))


if __name__ == "__main__":
    unittest.main()
