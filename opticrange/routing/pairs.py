"""Independent global search for feasible disjoint path pairs."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations

from ..errors import NoRouteError
from ..fiber import PathCandidate, Topology, enumerate_paths
from ..impairment import (
    BudgetPolicy,
    ModulationCatalog,
    default_catalog,
    evaluate_section,
)
from ..spectrum import SlotRange, SpectrumSnapshot, SpectrumState, first_fit
from .model import Demand


@dataclass(frozen=True, slots=True)
class PairCandidate:
    working_spans: tuple[str, ...]
    protection_spans: tuple[str, ...]
    working_interval: SlotRange
    protection_interval: SlotRange
    combined_length_km: float
    separation: str

    @property
    def stable_key(self) -> tuple[object, ...]:
        return (
            round(self.combined_length_km, 9),
            len(self.working_spans) + len(self.protection_spans),
            self.working_spans,
            self.protection_spans,
            self.working_interval,
            self.protection_interval,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "working_spans": list(self.working_spans),
            "protection_spans": list(self.protection_spans),
            "working_interval": self.working_interval.to_list(),
            "protection_interval": self.protection_interval.to_list(),
            "combined_length_km": self.combined_length_km,
            "separation": self.separation,
        }


@dataclass(frozen=True, slots=True)
class PairSearchResult:
    selected: PairCandidate
    path_count: int
    pair_count: int
    disjoint_pair_count: int
    feasible_pair_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "selected": self.selected.to_dict(),
            "path_count": self.path_count,
            "pair_count": self.pair_count,
            "disjoint_pair_count": self.disjoint_pair_count,
            "feasible_pair_count": self.feasible_pair_count,
        }


def _disjoint(topology: Topology, left: PathCandidate, right: PathCandidate, separation: str) -> bool:
    if set(left.spans) & set(right.spans):
        return False
    left_lineages = {topology.spans[item].lineage for item in left.spans}
    right_lineages = {topology.spans[item].lineage for item in right.spans}
    if left_lineages & right_lineages:
        return False
    if separation == "link":
        return True
    left_risks = {value for item in left.spans for value in topology.spans[item].srlgs}
    right_risks = {value for item in right.spans for value in topology.spans[item].srlgs}
    return not (left_risks & right_risks)


def globally_feasible_pair(
    topology: Topology,
    spectrum: SpectrumSnapshot,
    budget: BudgetPolicy,
    demand: Demand,
    *,
    path_limit: int = 64,
    modulations: ModulationCatalog | None = None,
) -> PairSearchResult:
    """Exhaust all short candidates before selecting a pair; continuous paths only."""

    if demand.protection not in {"link", "srlg"}:
        raise NoRouteError("global pair search requires link or srlg protection")
    catalog = modulations or default_catalog()
    default_format = catalog.get(catalog.default_format_id)
    if demand.is_bandwidth_driven:
        occupied_width = (
            default_format.payload_slots_for(demand.bandwidth_gbps)
            + 2 * demand.guard_slots
        )
    else:
        occupied_width = demand.occupied_slots
    paths = enumerate_paths(
        topology,
        demand.source,
        demand.target,
        limit=path_limit,
        max_hops=demand.max_hops,
    )
    state = SpectrumState.from_snapshot(spectrum)
    evaluated = 0
    disjoint = 0
    feasible: list[PairCandidate] = []
    for left, right in combinations(paths, 2):
        evaluated += 1
        if not _disjoint(topology, left, right, demand.protection):
            continue
        disjoint += 1
        left_proof = evaluate_section(
            tuple(topology.spans[item] for item in left.spans),
            budget,
            catalog.get(catalog.default_format_id),
        )
        right_proof = evaluate_section(
            tuple(topology.spans[item] for item in right.spans),
            budget,
            catalog.get(catalog.default_format_id),
        )
        if not left_proof.feasible or not right_proof.feasible:
            continue
        left_fit = first_fit(
            state.common_free_ranges(topology, left.spans),
            occupied_width,
            alignment=demand.alignment,
        )
        right_fit = first_fit(
            state.common_free_ranges(topology, right.spans),
            occupied_width,
            alignment=demand.alignment,
        )
        if left_fit is None or right_fit is None:
            continue
        ordered = sorted((left, right), key=lambda item: item.stable_key)
        first, second = ordered
        first_fit_value = left_fit if first is left else right_fit
        second_fit_value = right_fit if second is right else left_fit
        feasible.append(
            PairCandidate(
                first.spans,
                second.spans,
                first_fit_value,
                second_fit_value,
                first.length_km + second.length_km,
                demand.protection,
            )
        )
    if not feasible:
        raise NoRouteError("no globally feasible disjoint continuous path pair")
    selected = min(feasible, key=lambda item: item.stable_key)
    return PairSearchResult(selected, len(paths), evaluated, disjoint, len(feasible))
