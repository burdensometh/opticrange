"""End-to-end delay ledger, ordered relay traversal and contract evaluation.

A :class:`WaypointContract` captures a customer's ordered relay requirement.
A :class:`DelayLedger` is the recomputable evidence attached to a plan: it
records the exact relay visits, every delay contribution and the resulting
end-to-end latency. Passing through a relay station is recorded as a visit but
never implies regenerator occupancy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from ..codec import digest
from ..errors import ValidationError
from ..fiber import FiberSpan, Topology
from .policy import DelayPolicy


@dataclass(frozen=True, slots=True)
class WaypointVisit:
    """Evidence that one required relay station was reached on the path."""

    waypoint: str
    required_index: int
    node_position: int
    regenerated_here: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "waypoint": self.waypoint,
            "required_index": self.required_index,
            "node_position": self.node_position,
            "regenerated_here": self.regenerated_here,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "WaypointVisit":
        return cls(
            waypoint=str(raw["waypoint"]),
            required_index=int(raw["required_index"]),
            node_position=int(raw["node_position"]),
            regenerated_here=bool(raw.get("regenerated_here", False)),
        )


@dataclass(frozen=True, slots=True)
class DelayComponent:
    kind: str
    reference: str
    delay_us: float

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "reference": self.reference, "delay_us": self.delay_us}

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "DelayComponent":
        return cls(
            kind=str(raw["kind"]),
            reference=str(raw["reference"]),
            delay_us=float(raw["delay_us"]),
        )


@dataclass(frozen=True, slots=True)
class DelayLedger:
    """Recomputable end-to-end delay proof for a single lightpath."""

    policy_version: str
    span_count: int
    fiber_delay_us: float
    node_processing_delay_us: float
    regeneration_delay_us: float
    total_delay_us: float
    components: tuple[DelayComponent, ...]

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "policy_version": self.policy_version,
            "span_count": self.span_count,
            "fiber_delay_us": self.fiber_delay_us,
            "node_processing_delay_us": self.node_processing_delay_us,
            "regeneration_delay_us": self.regeneration_delay_us,
            "total_delay_us": self.total_delay_us,
            "components": [item.to_dict() for item in self.components],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "DelayLedger":
        return cls(
            policy_version=str(raw["policy_version"]),
            span_count=int(raw["span_count"]),
            fiber_delay_us=float(raw["fiber_delay_us"]),
            node_processing_delay_us=float(raw["node_processing_delay_us"]),
            regeneration_delay_us=float(raw["regeneration_delay_us"]),
            total_delay_us=float(raw["total_delay_us"]),
            components=tuple(DelayComponent.from_dict(item) for item in raw.get("components", [])),
        )


@dataclass(frozen=True, slots=True)
class WaypointContract:
    """Ordered relay stations a lightpath must traverse, in this order."""

    waypoints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if any(not item or item.strip() != item for item in self.waypoints):
            raise ValidationError("waypoint ids must be non-empty trimmed strings")

    def __len__(self) -> int:
        return len(self.waypoints)

    def to_dict(self) -> dict[str, object]:
        return {"waypoints": list(self.waypoints)}

    @classmethod
    def from_value(cls, raw: object) -> "WaypointContract":
        if raw is None:
            return cls()
        if isinstance(raw, Mapping):
            values = raw.get("waypoints", [])
        else:
            values = raw
        if not isinstance(values, (list, tuple)):
            raise ValidationError("waypoints must be an array of node ids")
        return cls(tuple(str(item) for item in values))


def match_waypoints(
    node_ids: Sequence[str],
    contract: WaypointContract,
    *,
    regeneration_nodes: Iterable[str] = (),
) -> tuple[WaypointVisit, ...]:
    """Match required relay stations to path positions, enforcing order.

    Relay stations are matched greedily in contract order against the path's
    node sequence (a subsequence match). A waypoint may legitimately appear
    more than once; the earliest still-valid occurrence is recorded. Visiting
    a relay station is independent of regenerating there.
    """

    regenerated = frozenset(regeneration_nodes)
    positions: dict[str, list[int]] = {}
    for index, node in enumerate(node_ids):
        positions.setdefault(node, []).append(index)
    visits: list[WaypointVisit] = []
    cursor = 0
    for required_index, waypoint in enumerate(contract.waypoints):
        candidates = positions.get(waypoint, ())
        chosen = next((position for position in candidates if position >= cursor), None)
        if chosen is None:
            raise ValidationError(
                f"waypoint {waypoint!r} (index {required_index}) is not reached in the required order"
            )
        visits.append(
            WaypointVisit(
                waypoint=waypoint,
                required_index=required_index,
                node_position=chosen,
                regenerated_here=waypoint in regenerated,
            )
        )
        cursor = chosen + 1
    return tuple(visits)


def first_waypoint_violation(
    node_ids: Sequence[str],
    contract: WaypointContract,
) -> int | None:
    """Return the contract index of the first relay station not reached in order."""

    cursor = 0
    for required_index, waypoint in enumerate(contract.waypoints):
        found = next(
            (index for index in range(cursor, len(node_ids)) if node_ids[index] == waypoint),
            None,
        )
        if found is None:
            return required_index
        cursor = found + 1
    return None


def evaluate_delay(
    topology: Topology,
    span_ids: Sequence[str],
    policy: DelayPolicy,
    *,
    regeneration_nodes: Iterable[str] = (),
) -> DelayLedger:
    """Recompute end-to-end latency from the pinned topology and policy.

    A saved aggregate is evidence, not authority: every contribution is
    recomputed from the current span lengths and the delay policy.
    """

    identifiers = tuple(span_ids)
    if not identifiers:
        return DelayLedger(policy.version, 0, 0.0, 0.0, 0.0, 0.0, ())
    spans: list[FiberSpan] = [topology.spans[item] for item in identifiers]
    digits = policy.rounding_digits
    components: list[DelayComponent] = []
    fiber_total = 0.0
    for span in spans:
        contribution = span.length_km * policy.fiber_delay_us_per_km
        fiber_total += contribution
        components.append(
            DelayComponent("fiber", span.id, round(contribution, digits))
        )
    # Each intermediate node (between consecutive spans) processes the signal.
    intermediate_count = max(len(spans) - 1, 0)
    node_total = intermediate_count * policy.node_processing_delay_us
    if policy.node_processing_delay_us:
        for span in spans[:-1]:
            components.append(
                DelayComponent("node", span.target, round(policy.node_processing_delay_us, digits))
            )
    regenerated = tuple(regeneration_nodes)
    regeneration_total = len(regenerated) * policy.regeneration_delay_us
    for node in regenerated:
        components.append(
            DelayComponent("regeneration", node, round(policy.regeneration_delay_us, digits))
        )
    total = fiber_total + node_total + regeneration_total
    return DelayLedger(
        policy_version=policy.version,
        span_count=len(spans),
        fiber_delay_us=round(fiber_total, digits),
        node_processing_delay_us=round(node_total, digits),
        regeneration_delay_us=round(regeneration_total, digits),
        total_delay_us=round(total, digits),
        components=tuple(components),
    )


@dataclass(frozen=True, slots=True)
class DelayEvaluation:
    """Result of checking a full relay + latency contract against a path."""

    feasible: bool
    ledger: DelayLedger
    visits: tuple[WaypointVisit, ...]
    first_violation: int | None
    limit_us: float | None
    delay_exceeded_by_us: float

    def to_dict(self) -> dict[str, object]:
        return {
            "feasible": self.feasible,
            "ledger": self.ledger.to_dict(),
            "visits": [item.to_dict() for item in self.visits],
            "first_waypoint_violation": self.first_violation,
            "limit_us": self.limit_us,
            "delay_exceeded_by_us": self.delay_exceeded_by_us,
        }


def evaluate_contract(
    topology: Topology,
    span_ids: Sequence[str],
    node_ids: Sequence[str],
    contract: WaypointContract,
    policy: DelayPolicy,
    *,
    regeneration_nodes: Iterable[str] = (),
    limit_us: float | None = None,
) -> DelayEvaluation:
    """Check ordered relay traversal and the end-to-end latency ceiling together."""

    regenerated = tuple(regeneration_nodes)
    violation = first_waypoint_violation(node_ids, contract)
    if violation is None:
        visits = match_waypoints(node_ids, contract, regeneration_nodes=regenerated)
    else:
        visits = ()
    ledger = evaluate_delay(topology, span_ids, policy, regeneration_nodes=regenerated)
    over = 0.0
    delay_violated = limit_us is not None and ledger.total_delay_us > limit_us + 1e-9
    if delay_violated:
        over = round(ledger.total_delay_us - float(limit_us), policy.rounding_digits)
    feasible = violation is None and not delay_violated
    return DelayEvaluation(
        feasible=feasible,
        ledger=ledger,
        visits=visits,
        first_violation=violation,
        limit_us=limit_us,
        delay_exceeded_by_us=over,
    )
