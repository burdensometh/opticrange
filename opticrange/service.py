"""Facade that connects planning, durable reservation and audit."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Mapping

from .audit import AuditEngine, AuditReport
from .errors import ValidationError
from .fiber import FiberSpan, SpanSplit, Topology, TopologyChange, TopologyStore
from .impairment import BudgetPolicy, RegeneratorPool, RegeneratorSnapshot
from .reservation import ReservationLedger, ReservationReceipt
from .routing import Demand, LightpathPlan, LightpathPlanner, PlanPair
from .spectrum import GridSpec, SpectrumSnapshot, SpectrumState

if TYPE_CHECKING:
    from .reservation import MigrationReceipt, SpanMigrationRecord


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
            # The ledger self-adopts the topology authority persisted by any
            # committed span-split migration; mirror it into the change store.
            self.topologies._topology = self.ledger.topology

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

    def split_span(self, split: SpanSplit) -> "MigrationReceipt":
        """Split a maintained span and migrate every lightpath on its lineage."""

        receipt = self.ledger.split_span(split)
        # The migration owns the topology revision; mirror it into the store so
        # service.topology and the change journal observe the same topology.
        self.topologies._topology = self.ledger.topology
        return receipt

    def migrations(self) -> tuple["SpanMigrationRecord", ...]:
        return self.ledger.migrations().migrations()

    def trace_span(self, span_id: str) -> dict[str, object]:
        return self.ledger.migrations().trace_span(span_id)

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
        }
