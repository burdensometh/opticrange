"""JSON command-line entry point for local planning fixtures."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Mapping

from .codec import read_json
from .errors import OpticRangeError, ValidationError
from .reservation import ReservationStore, inspect_journal
from .resize.history import ResizeHistory
from .scenario import ScenarioRunner
from .service import load_network


def _load(path: str) -> Mapping[str, object]:
    raw = read_json(path)
    if not isinstance(raw, Mapping):
        raise ValidationError("input document must be an object")
    return raw


def _write(value: object, path: str | None) -> None:
    body = json.dumps(value, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    if path is None or path == "-":
        sys.stdout.write(body)
    else:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(body, encoding="utf-8")


def command_validate(args: argparse.Namespace) -> object:
    document = _load(args.document)
    definition = load_network(document)
    demands = []
    for step in document.get("steps", []):
        if isinstance(step, Mapping) and isinstance(step.get("demand"), Mapping):
            from .routing import Demand

            demands.append(Demand.from_dict(step["demand"]).to_dict())
    return {
        "valid": True,
        "topology_identity": definition.topology.identity,
        "topology_revision": definition.topology.revision,
        "nodes": len(definition.topology.nodes),
        "spans": len(definition.topology.spans),
        "grid_slots": definition.grid.slots,
        "budget_policy_identity": definition.budget.identity,
        "demands": demands,
    }


def command_run(args: argparse.Namespace) -> object:
    runner = ScenarioRunner(_load(args.document), state_dir=args.state)
    results = runner.run(stop_on_error=not args.keep_going)
    return {
        "format": "opticrange-scenario-result-v1",
        "completed_steps": len(results),
        "ok": all(item.ok for item in results),
        "steps": [item.to_dict() for item in results],
    }


def command_audit(args: argparse.Namespace) -> object:
    document = dict(_load(args.document))
    steps = list(document.get("steps", []))
    if not steps or not isinstance(steps[-1], Mapping) or steps[-1].get("op") != "audit":
        steps.append({"op": "audit", "since_last_change": True})
    document["steps"] = steps
    runner = ScenarioRunner(document, state_dir=args.state)
    results = runner.run(stop_on_error=True)
    return {
        "format": "opticrange-audit-run-v1",
        "ok": all(item.ok for item in results),
        "steps": [item.to_dict() for item in results],
    }


def command_inspect(args: argparse.Namespace) -> object:
    store = ReservationStore(args.state)
    loaded = store.load()
    if loaded is None:
        raise ValidationError("state directory has no state-v1.json")
    spectrum, regenerators, records, revision, sequence = loaded
    journal = inspect_journal(store.events())
    resize_history = ResizeHistory(args.state).reload()
    return {
        "format": "opticrange-state-inspection-v1",
        "ledger_revision": revision,
        "journal_sequence": sequence,
        "spectrum": spectrum.to_dict(),
        "regenerators": regenerators.to_dict(),
        "records": [item.to_dict() for item in records],
        "resize_changes": [item.to_dict() for item in resize_history.records],
        "transaction_stages": store.summarize_transactions(),
        "journal_report": journal.to_dict(),
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="opticrange")
    root.add_argument("--output", help="write JSON to this path; default stdout")
    commands = root.add_subparsers(dest="command", required=True)
    validate = commands.add_parser("validate", help="validate a network or scenario document")
    validate.add_argument("document")
    validate.set_defaults(handler=command_validate)
    run = commands.add_parser("run", help="run an ordered scenario")
    run.add_argument("document")
    run.add_argument("--state", required=True)
    run.add_argument("--keep-going", action="store_true")
    run.set_defaults(handler=command_run)
    resize = commands.add_parser("resize", help="run a bandwidth-change scenario")
    resize.add_argument("document")
    resize.add_argument("--state", required=True)
    resize.add_argument("--keep-going", action="store_true")
    resize.set_defaults(handler=command_run)
    audit = commands.add_parser("audit", help="run changes and produce an audit report")
    audit.add_argument("document")
    audit.add_argument("--state", required=True)
    audit.set_defaults(handler=command_audit)
    inspect = commands.add_parser("inspect", help="inspect a stopped state directory")
    inspect.add_argument("state")
    inspect.set_defaults(handler=command_inspect)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        result = args.handler(args)
    except OpticRangeError as exc:
        _write({"ok": False, "error": exc.as_dict()}, args.output)
        return 2
    except (OSError, ValueError, KeyError) as exc:
        _write({"ok": False, "error": {"code": "input_error", "message": str(exc)}}, args.output)
        return 2
    _write(result, args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
