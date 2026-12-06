from __future__ import annotations

from opticrange.fiber import FiberSpan, Node, Topology
from opticrange.impairment import BudgetPolicy, RegeneratorPool
from opticrange.service import NetworkDefinition, NetworkService
from opticrange.spectrum import GridSpec, SlotRange, SpectrumState
from opticrange.temporal import TimeWindow


def topology() -> Topology:
    nodes = {
        item.id: item
        for item in (
            Node("A"),
            Node("B"),
            Node("C"),
            Node("D"),
            Node("E", regeneration_capable=True),
            Node("F", regeneration_capable=True),
        )
    }
    spans = [
        FiberSpan("AB", "A", "B", 45, srlgs=frozenset({"north"})),
        FiberSpan("BD", "B", "D", 45, srlgs=frozenset({"north"})),
        FiberSpan("AC", "A", "C", 50, srlgs=frozenset({"south"})),
        FiberSpan("CD", "C", "D", 50, srlgs=frozenset({"south"})),
        FiberSpan("AE", "A", "E", 80, srlgs=frozenset({"west"})),
        FiberSpan("ED", "E", "D", 80, srlgs=frozenset({"east"})),
        FiberSpan("AF", "A", "F", 75, srlgs=frozenset({"reserve-a"})),
        FiberSpan("FD", "F", "D", 75, srlgs=frozenset({"reserve-b"})),
        FiberSpan("BA", "B", "A", 47, srlgs=frozenset({"north"})),
        FiberSpan("DB", "D", "B", 47, srlgs=frozenset({"north"})),
        FiberSpan("CA", "C", "A", 51, srlgs=frozenset({"south"})),
        FiberSpan("DC", "D", "C", 51, srlgs=frozenset({"south"})),
    ]
    return Topology(nodes, {item.id: item for item in spans}, 1, "fixture")


def grid() -> GridSpec:
    return GridSpec(slots=64, spacing_ghz=6.25, reserved=(SlotRange(30, 34),))


def budget() -> BudgetPolicy:
    return BudgetPolicy(
        version="test-budget-v1",
        max_section_loss_db=26,
        max_section_length_km=110,
        launch_osnr_db=32,
        min_osnr_db=12,
    )


def regenerators() -> RegeneratorPool:
    return RegeneratorPool({"E": {"default": 2}, "F": {"default": 1}})


def service(state_dir=None, now: int | None = None, clock: int | None = None) -> NetworkService:
    pool = regenerators()
    definition = NetworkDefinition(topology(), grid(), pool.snapshot(), budget())
    return NetworkService(
        definition,
        state_dir=state_dir,
        now=now,
        clock=clock,
    )


def timed_service(state_dir=None, now: int = 0) -> NetworkService:
    """Fixture service with an injected logical clock for time-window tests."""
    return service(state_dir=state_dir, now=now)


def window(start: int, end: int) -> TimeWindow:
    """Construct an absolute half-open time window in fixture clock ticks."""
    return TimeWindow(start, end)
