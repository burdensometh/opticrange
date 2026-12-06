"""Ordered JSON scenario execution for reproducible demonstrations."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .errors import OpticRangeError, ValidationError
from .fiber import FiberSpan
from .impairment import BudgetPolicy
from .resize.model import ResizeRequest
from .routing import Demand
from .service import NetworkService, load_network


@dataclass(frozen=True, slots=True)
class StepResult:
    index: int
    operation: str
    ok: bool
    result: object | None = None
    error: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        value = {"index": self.index, "operation": self.operation, "ok": self.ok}
        if self.result is not None:
            value["result"] = self.result
        if self.error is not None:
            value["error"] = self.error
        return value


class ScenarioRunner:
    def __init__(self, document: Mapping[str, object], state_dir: str | Path | None = None) -> None:
        self.document = document
        self.service = NetworkService(load_network(document), state_dir=state_dir)
        self._last_change = None

    def _demand(self, step: Mapping[str, object]) -> Demand:
        raw = step.get("demand")
        if not isinstance(raw, Mapping):
            raise ValidationError("plan/reserve step requires demand object")
        return Demand.from_dict(raw)

    def execute(self, step: Mapping[str, object]) -> object:
        operation = str(step.get("op", ""))
        if operation == "plan":
            return self.service.plan(self._demand(step)).to_dict()
        if operation == "reserve":
            return self.service.reserve(self._demand(step)).to_dict()
        if operation == "release":
            generation = step.get("generation")
            return self.service.release(
                str(step.get("service_id", "")),
                int(generation) if generation is not None else None,
            )
        if operation in {
            "resize", "resize_bandwidth", "change_bandwidth", "bandwidth_change",
            "scale_bandwidth", "scale",
        }:
            request = ResizeRequest.from_dict(step)
            return self.service.resize_bandwidth(
                request.service_id,
                request.payload_slots,
                guard_slots=request.guard_slots,
                request_id=request.request_id,
                strategy=request.strategy,
                reason=request.reason,
                strict=bool(step.get("strict", False)),
            )
        if operation in {"resize_reopen", "reopen_resize", "reopen"}:
            kwargs: dict[str, object] = {}
            for key in ("change_id", "request_id", "service_id", "payload_slots", "guard_slots"):
                if key in step and step[key] is not None:
                    kwargs[key] = int(step[key]) if key in {"payload_slots", "guard_slots"} else str(step[key])
            kwargs["strict"] = bool(step.get("strict", False))
            return self.service.reopen_resize(**kwargs)
        if operation in {
            "resize_history", "resize_changes", "change_history",
            "bandwidth_history", "resize_list",
        }:
            service_id = step.get("service_id", step.get("service"))
            status = step.get("status")
            return {
                "format": "opticrange-resize-history-result-v1",
                "records": self.service.resize_changes(
                    str(service_id) if service_id is not None else None,
                    status=str(status) if status is not None else None,
                ),
                "requests": self.service.resize_requests(
                    str(service_id) if service_id is not None else None
                ),
            }
        if operation == "topology_update":
            updates = tuple(FiberSpan.from_dict(item) for item in step.get("updates", []))
            removals = tuple(str(item) for item in step.get("removals", []))
            expected = step.get("expected_revision")
            self._last_change = self.service.apply_topology_change(
                updates=updates,
                removals=removals,
                expected_revision=int(expected) if expected is not None else None,
            )
            return {
                "before_revision": self._last_change.before_revision,
                "after_revision": self._last_change.after_revision,
                "changed_spans": sorted(self._last_change.changed_spans),
                "removed_spans": sorted(self._last_change.removed_spans),
            }
        if operation == "budget_update":
            raw = step.get("budget")
            if not isinstance(raw, Mapping):
                raise ValidationError("budget_update requires budget object")
            budget = BudgetPolicy.from_dict(raw)
            self.service.change_budget(budget)
            return {"budget_policy_identity": budget.identity, "version": budget.version}
        if operation == "audit":
            return self.service.audit(self._last_change if step.get("since_last_change", True) else None).to_dict()
        if operation == "inspect":
            return self.service.snapshot()
        raise ValidationError(f"unsupported scenario operation {operation!r}")

    def run(self, *, stop_on_error: bool = True) -> tuple[StepResult, ...]:
        raw_steps = self.document.get("steps", [])
        if not isinstance(raw_steps, list):
            raise ValidationError("scenario steps must be an array")
        results: list[StepResult] = []
        for index, step in enumerate(raw_steps, 1):
            if not isinstance(step, Mapping):
                raise ValidationError(f"step {index} must be an object")
            operation = str(step.get("op", ""))
            try:
                result = self.execute(step)
                results.append(StepResult(index, operation, True, result=result))
            except OpticRangeError as exc:
                results.append(StepResult(index, operation, False, error=exc.as_dict()))
                if stop_on_error:
                    break
        return tuple(results)
