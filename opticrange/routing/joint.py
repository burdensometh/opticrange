"""Joint path, modulation-format and flex-grid slot search.

For every enumerated path the search expands a dynamic program over path
positions and modulation formats:

* each transparent segment must use exactly one catalog format whose
  per-format limits (distance, loss, minimum OSNR) satisfy the segment budget;
* a format (and the slot interval) may change only at a regeneration boundary,
  while the carried service bandwidth stays constant over the whole lightpath;
* each segment then gets its own first-fit continuous interval on every span.

Path-level candidates are ranked by the deterministic key
``(regenerator count, total occupied slots, total length, path ordinal)`` so
ties resolve first to fewer regenerations, then to fewer occupied slots and a
shorter route, and finally to stable span identities.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..fiber import PathCandidate, Topology
from ..impairment import (
    BudgetPolicy,
    ModulationCatalog,
    ModulationFormat,
    RegeneratorSnapshot,
    SectionChoice,
    SplitSolution,
    split_feasible_sections_modulated,
)
from ..spectrum import SlotRange, SpectrumState, first_fit
from .model import Demand, PlanSection, SearchStats


@dataclass(frozen=True, slots=True)
class SectionAssignment:
    choice: SectionChoice
    occupied: SlotRange
    payload: SlotRange

    @property
    def occupied_slots(self) -> int:
        return self.occupied.width


@dataclass(frozen=True, slots=True)
class PathSolution:
    path: PathCandidate
    solution: SplitSolution
    assignments: tuple[SectionAssignment, ...]

    @property
    def regeneration_count(self) -> int:
        return self.solution.regeneration_count

    @property
    def total_occupied_slots(self) -> int:
        return sum(item.occupied.width for item in self.assignments)

    @property
    def total_length_km(self) -> float:
        return self.path.length_km

    @property
    def ranking_key(self) -> tuple[int, int, float, int]:
        return (
            self.regeneration_count,
            self.total_occupied_slots,
            round(self.total_length_km, 9),
            self.path.ordinal,
        )

    def plan_sections(self) -> tuple[PlanSection, ...]:
        sections: list[PlanSection] = []
        last = len(self.assignments) - 1
        for index, assignment in enumerate(self.assignments):
            sections.append(
                PlanSection(
                    index=index,
                    source=assignment.choice.source,
                    target=assignment.choice.target,
                    span_ids=assignment.choice.span_ids,
                    occupied=assignment.occupied,
                    payload=assignment.payload,
                    proof=assignment.choice.proof,
                    regeneration_at_end=index < last,
                    modulation_format_id=assignment.choice.modulation.id,
                )
            )
        return tuple(sections)


def _selectable_formats(
    catalog: ModulationCatalog,
    demand: Demand,
) -> tuple[ModulationFormat, ...]:
    return catalog.selectable(demand.modulation_formats or None)


def solve_path(
    topology: Topology,
    spectrum_state: SpectrumState,
    budget: BudgetPolicy,
    catalog: ModulationCatalog,
    demand: Demand,
    path: PathCandidate,
    capable_nodes: frozenset[str],
) -> PathSolution | None:
    """Return the best joint section/format/slot solution for one path."""

    formats = _selectable_formats(catalog, demand)
    if demand.is_bandwidth_driven:
        split = split_feasible_sections_modulated(
            topology,
            path.spans,
            budget,
            capable_nodes,
            formats,
            bandwidth_gbps=demand.bandwidth_gbps,
        )
    else:
        # Fixed-width legacy demands: every section keeps the same payload
        # width but the per-format budget still governs feasibility, so the
        # most robust feasible format is picked independently per section.
        split = split_feasible_sections_modulated(
            topology,
            path.spans,
            budget,
            capable_nodes,
            formats,
            fixed_payload_slots=demand.payload_slots,
        )
    if split is None:
        return None
    assignments: list[SectionAssignment] = []
    for choice in split.sections:
        occupied_width = demand.occupied_slots_for(choice.payload_slots)
        ranges = spectrum_state.common_free_ranges(topology, choice.span_ids)
        occupied = first_fit(ranges, occupied_width, alignment=demand.alignment)
        if occupied is None:
            return None
        payload = SlotRange(
            occupied.start + demand.guard_slots,
            occupied.end - demand.guard_slots,
        )
        assignments.append(SectionAssignment(choice, occupied, payload))
    return PathSolution(path, split, tuple(assignments))


@dataclass(frozen=True, slots=True)
class JointSearchResult:
    best: PathSolution | None
    stats: SearchStats
    rejected_budget_paths: tuple[int, ...]
    rejected_spectrum_paths: tuple[int, ...]


def joint_search(
    topology: Topology,
    spectrum_state: SpectrumState,
    regenerators: RegeneratorSnapshot,
    budget: BudgetPolicy,
    catalog: ModulationCatalog,
    demand: Demand,
    paths: Iterable[PathCandidate],
) -> JointSearchResult:
    """Enumerate path solutions and keep the globally best ranking key."""

    capable = regenerators.capable_nodes(demand.regenerator_capability)
    candidates = tuple(paths)
    best: PathSolution | None = None
    rejected_budget: list[int] = []
    rejected_spectrum: list[int] = []
    scans = 0
    for path in candidates:
        solution = solve_path(
            topology, spectrum_state, budget, catalog, demand, path, capable
        )
        if solution is None:
            # Distinguish budget failure from spectrum failure for the receipt.
            formats = _selectable_formats(catalog, demand)
            probe = split_feasible_sections_modulated(
                topology,
                path.spans,
                budget,
                capable,
                formats,
                bandwidth_gbps=demand.bandwidth_gbps,
                fixed_payload_slots=0 if demand.is_bandwidth_driven else demand.payload_slots,
            )
            if probe is None:
                rejected_budget.append(path.ordinal)
            else:
                rejected_spectrum.append(path.ordinal)
            continue
        scans += len(solution.assignments)
        if best is None or solution.ranking_key < best.ranking_key:
            best = solution
    stats = SearchStats(
        candidate_paths=len(candidates),
        rejected_budget=len(rejected_budget),
        rejected_spectrum=len(rejected_spectrum),
        interval_scans=scans,
        expanded_states=len(candidates) + (len(best.solution.sections) if best else 0),
    )
    return JointSearchResult(
        best=best,
        stats=stats,
        rejected_budget_paths=tuple(rejected_budget),
        rejected_spectrum_paths=tuple(rejected_spectrum),
    )
