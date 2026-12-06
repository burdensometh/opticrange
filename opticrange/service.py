"""Facade that connects planning, durable reservation and audit."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .audit import AuditEngine, AuditReport
from .errors import ValidationError
from .fiber import FiberSpan, Topology, TopologyChange, TopologyStore
from .impairment import BudgetPolicy, RegeneratorPool, RegeneratorSnapshot
from .reservation import ReservationLedger, ReservationReceipt
from .routing import Demand, LightpathPlan, LightpathPlanner, PlanPair
from .spectrum import GridSpec, SpectrumSnapshot, SpectrumState
from .resize import ResizeRequest
from .resize.planner import adjudicate_preserved_resize


@dataclass(frozen=True, slots=True)
class NetworkDefinition:
    topology: Topology
    grid: GridSpec
    regenerators: RegeneratorSnapshot
    budget: BudgetPolicy

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-network-v1",
            "topology": self.topology.to_dict(),
            "grid": self.grid.to_dict(),
            "regenerators": self.regenerators.to_dict(),
            "budget": self.budget.to_dict(),
        }


def load_network(raw: Mapping[str, object]) -> NetworkDefinition:
    network = raw.get("network", raw)
    if not isinstance(network, Mapping):
        raise ValidationError("network must be an object")
    topology_raw = network.get("topology", network)
    grid_raw = network.get("grid", {})
    regenerators_raw = network.get("regenerators", {"capacities": {}, "claims": [], "revision": 1})
    budget_raw = network.get("budget", {})
    if not isinstance(topology_raw, Mapping):
        raise ValidationError("network topology must be an object")
    if not isinstance(grid_raw, Mapping):
        raise ValidationError("network grid must be an object")
    if not isinstance(regenerators_raw, Mapping):
        raise ValidationError("network regenerators must be an object")
    if not isinstance(budget_raw, Mapping):
        raise ValidationError("network budget must be an object")
    if "format" not in regenerators_raw:
        regenerators_raw = {
            "format": "opticrange-regenerators-v1",
            "capacities": regenerators_raw.get("capacities", regenerators_raw),
            "claims": regenerators_raw.get("claims", []),
            "revision": regenerators_raw.get("revision", 1),
        }
    return NetworkDefinition(
        topology=Topology.from_dict(topology_raw),
        grid=GridSpec.from_dict(grid_raw),
        regenerators=RegeneratorSnapshot.from_dict(regenerators_raw),
        budget=BudgetPolicy.from_dict(budget_raw),
    )


class NetworkService:
    def __init__(
        self,
        definition: NetworkDefinition,
        *,
        state_dir: str | Path | None = None,
    ) -> None:
        self.definition = definition
        self.topologies = TopologyStore(definition.topology)
        spectrum = SpectrumState(definition.grid)
        regenerators = RegeneratorPool.from_snapshot(definition.regenerators)
        if state_dir is None:
            self.ledger = ReservationLedger(
                definition.topology,
                definition.budget,
                spectrum,
                regenerators,
            )
        else:
            self.ledger = ReservationLedger.open(
                definition.topology,
                definition.budget,
                spectrum,
                regenerators,
                state_dir,
            )

    @property
    def topology(self) -> Topology:
        return self.topologies.current

    @property
    def budget(self) -> BudgetPolicy:
        return self.ledger.budget

    def planner(self) -> LightpathPlanner:
        return LightpathPlanner(
            self.topology,
            self.ledger.spectrum.snapshot(),
            self.ledger.regenerators.snapshot(),
            self.budget,
        )

    def plan(self, demand: Demand) -> LightpathPlan | PlanPair:
        planner = self.planner()
        if demand.protection == "none":
            return planner.plan(demand)
        return planner.plan_protected(demand)

    def reserve(self, demand: Demand) -> ReservationReceipt:
        return self.ledger.reserve(self.plan(demand))

    def release(self, service_id: str, generation: int | None = None) -> dict[str, object]:
        return self.ledger.release(service_id, generation).to_dict()

    def resize_bandwidth(
        self,
        service_id: str,
        payload_slots: int | None = None,
        *,
        guard_slots: int | None = None,
        request_id: str | None = None,
        strategy: str = "preserve_route_center",
        reason: str = "",
        strict: bool = False,
    ) -> dict[str, object]:
        """Change only bandwidth while preserving route and band center when possible."""
        outcome = self.ledger.resize_bandwidth(
            service_id,
            payload_slots,
            guard_slots=guard_slots,
            request_id=request_id,
            strategy=strategy,
            reason=reason,
            strict=strict,
        )
        return outcome.to_dict()

    #: Short alias for the bandwidth-change workflow.
    resize = resize_bandwidth

    #: Idiomatic alias mirroring :meth:`change_budget`.
    def change_bandwidth(self, *args: object, **kwargs: object) -> dict[str, object]:
        return self.resize_bandwidth(*args, **kwargs)  # type: ignore[arg-type]

    def resize_plan(
        self,
        service_id: str,
        payload_slots: int,
        *,
        guard_slots: int | None = None,
        strategy: str = "preserve_route_center",
    ) -> dict[str, object]:
        """Dry-run adjudication: return the preserved-route/center change set."""
        record = self.ledger.active(service_id)
        if record is None:
            from .errors import ReservationConflict

            raise ReservationConflict(
                f"service {service_id} has no active reservation; "
                "a bandwidth change requires an existing service"
            )
        old_demand = record.working.demand
        effective_guard = old_demand.guard_slots if guard_slots is None else guard_slots
        request = ResizeRequest(
            service_id=service_id,
            payload_slots=payload_slots,
            guard_slots=guard_slots,
            strategy=strategy,
        )
        planned = adjudicate_preserved_resize(
            self.ledger,
            record,
            request,
            new_payload_slots=payload_slots,
            new_guard_slots=effective_guard,
            new_generation=self.ledger._next_generation(service_id),
        )
        from .resize.model import ResizeChangeSet

        change_set = ResizeChangeSet(
            service_id=service_id,
            old_generation=record.generation,
            new_generation=self.ledger._next_generation(service_id),
            direction=planned.direction,
            old_payload_slots=old_demand.payload_slots,
            new_payload_slots=payload_slots,
            guard_slots=effective_guard,
            roles=planned.role_changes(),
        )
        return {
            "format": "opticrange-resize-plan-v1",
            "feasible": True,
            "change_set": change_set.to_dict(),
            "plans": [plan.to_dict() for plan in planned.plans],
        }

    def reopen_resize(self, **kwargs: object) -> dict[str, object]:
        return self.ledger.reopen_resize(**kwargs).to_dict()  # type: ignore[arg-type]

    def resize_changes(
        self,
        service_id: str | None = None,
        *,
        status: str | None = None,
    ) -> list[dict[str, object]]:
        """Query success/rejection/reopen records with old/new generations and deltas."""
        return [record.to_dict() for record in self.ledger.resize_records(service_id, status=status)]

    def resize_requests(self, service_id: str | None = None) -> list[dict[str, object]]:
        return list(self.ledger.resize_requests(service_id))

    def change_history(
        self,
        service_id: str | None = None,
        *,
        status: str | None = None,
    ) -> list[dict[str, object]]:
        """Alias for :meth:`resize_changes`."""
        return self.resize_changes(service_id, status=status)

    def apply_topology_change(
        self,
        *,
        updates: tuple[FiberSpan, ...] = (),
        removals: tuple[str, ...] = (),
        expected_revision: int | None = None,
    ) -> TopologyChange:
        before = self.topology.revision
        receipt = self.topologies.apply(
            expected_revision=before if expected_revision is None else expected_revision,
            updates=updates,
            removals=removals,
        )
        self.ledger.replace_topology(self.topology)
        return self.topologies.affected_since(receipt.before_revision)

    def change_budget(self, budget: BudgetPolicy) -> None:
        self.ledger.replace_budget(budget)

    def audit(self, change: TopologyChange | None = None) -> AuditReport:
        return AuditEngine(self.ledger).run(change)

    def snapshot(self) -> dict[str, object]:
        return {
            "topology": self.topology.to_dict(),
            "spectrum": self.ledger.spectrum.snapshot().to_dict(),
            "regenerators": self.ledger.regenerators.snapshot().to_dict(),
            "budget": self.budget.to_dict(),
            "ledger_revision": self.ledger.revision,
            "records": [item.to_dict() for item in self.ledger.records],
            "resize_changes": [item.to_dict() for item in self.ledger.resize_history.records],
        }
