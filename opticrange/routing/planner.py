"""Continuity, regeneration and protected-pair planning.

The planner jointly selects the fiber path, the per-transparent-section
modulation format and the per-section flex-grid slot interval.  See
:mod:`opticrange.routing.joint` for the ranking and feasibility rules.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable

from ..errors import BudgetExceeded, NoRouteError, SpectrumUnavailable
from ..fiber import PathCandidate, Topology, enumerate_paths
from ..impairment import (
    BudgetPolicy,
    ModulationCatalog,
    RegeneratorSnapshot,
    default_catalog,
    evaluate_path,
    split_feasible_sections,
)
from ..spectrum import SpectrumSnapshot, SpectrumState, first_fit
from .joint import PathSolution, joint_search
from .model import Demand, LightpathPlan, PlanPair, PlanSection, SearchStats


class LightpathPlanner:
    def __init__(
        self,
        topology: Topology,
        spectrum: SpectrumSnapshot,
        regenerators: RegeneratorSnapshot,
        budget: BudgetPolicy,
        modulations: ModulationCatalog | None = None,
    ) -> None:
        self.topology = topology
        self.spectrum = spectrum
        self.regenerators = regenerators
        self.budget = budget
        self.modulations = modulations if modulations is not None else default_catalog()
        self._spectrum_state = SpectrumState.from_snapshot(spectrum)

    def _paths(
        self,
        demand: Demand,
        *,
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> tuple[PathCandidate, ...]:
        return enumerate_paths(
            self.topology,
            demand.source,
            demand.target,
            limit=demand.candidate_limit,
            max_hops=demand.max_hops,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )

    def _make_plan(
        self,
        demand: Demand,
        role: str,
        solution: PathSolution,
        stats: SearchStats,
        explanation: Iterable[str],
    ) -> LightpathPlan:
        path = solution.path
        return LightpathPlan(
            demand=demand,
            role=role,
            span_ids=path.spans,
            node_ids=path.nodes,
            sections=solution.plan_sections(),
            proof=solution.solution.proof,
            topology_revision=self.topology.revision,
            topology_identity=self.topology.identity,
            spectrum_revision=self.spectrum.revision,
            spectrum_identity=self.spectrum.identity,
            regenerator_revision=self.regenerators.revision,
            regenerator_identity=self.regenerators.identity,
            budget_policy_identity=self.budget.identity,
            modulation_catalog_identity=self.modulations.identity,
            modulation_catalog_version=self.modulations.version,
            stats=stats,
            explanation=tuple(explanation),
        )

    def _explanation(self, solution: PathSolution, demand: Demand) -> tuple[str, ...]:
        format_summary = ", ".join(
            f"section {index}: {assignment.choice.modulation.id} "
            f"({assignment.choice.payload_slots} payload slots, "
            f"interval {assignment.occupied.start}:{assignment.occupied.end})"
            for index, assignment in enumerate(solution.assignments)
        )
        lines = [
            f"selected path ordinal {solution.path.ordinal} ranked by "
            "regenerators, occupied slots and total length",
            f"{solution.regeneration_count} regeneration boundary(ies); "
            "modulation and frequency may change only at regeneration while "
            f"the carried {demand.bandwidth_gbps or demand.payload_slots} "
            f"{'Gbit/s' if demand.is_bandwidth_driven else 'payload-slot'} demand stays constant",
            "per-section format choices: " + format_summary,
            "each section proof records the per-format distance, loss and "
            "minimum-OSNR limits applied to the recomputed budget",
        ]
        return tuple(lines)

    def plan_continuous(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> LightpathPlan:
        continuous = replace(demand, allow_regeneration=False)
        paths = self._paths(
            continuous,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        if not paths:
            raise NoRouteError(f"no path for {demand.source}->{demand.target}")
        # A transparent plan has no capable regeneration nodes available.
        from ..impairment import RegeneratorSnapshot as _Snapshot

        empty_regenerators = _Snapshot({}, (), self.regenerators.revision)
        result = joint_search(
            self.topology,
            self._spectrum_state,
            empty_regenerators,
            self.budget,
            self.modulations,
            continuous,
            paths,
        )
        if result.best is None:
            if result.stats.rejected_spectrum == 0:
                # Every path failed the optical budget for every allowed format.
                raise BudgetExceeded(
                    "all candidate paths exceed every allowed modulation budget"
                )
            # At least one path was budget-feasible but no interval fit, or the
            # candidate set mixed budget and spectrum failures.
            raise SpectrumUnavailable(
                "no continuous interval is free on a budget-feasible path"
            )
        return self._make_plan(
            continuous, role, result.best, result.stats, self._explanation(result.best, continuous)
        )

    def plan_regenerated(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> LightpathPlan:
        regenerated = replace(demand, allow_regeneration=True)
        paths = self._paths(
            regenerated,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        if not paths:
            raise NoRouteError(f"no path for {demand.source}->{demand.target}")
        result = joint_search(
            self.topology,
            self._spectrum_state,
            self.regenerators,
            self.budget,
            self.modulations,
            regenerated,
            paths,
        )
        if result.best is None:
            if result.stats.rejected_spectrum == 0:
                raise BudgetExceeded(
                    "no candidate path can be split across available regenerators "
                    "with an allowed modulation format"
                )
            raise SpectrumUnavailable("no per-section interval assignment is available")
        return self._make_plan(
            regenerated,
            role,
            result.best,
            result.stats,
            self._explanation(result.best, regenerated),
        )

    def plan(self, demand: Demand, *, role: str = "working", **exclusions: object) -> LightpathPlan:
        if demand.allow_regeneration:
            return self.plan_regenerated(demand, role=role, **exclusions)
        return self.plan_continuous(demand, role=role, **exclusions)

    def plan_protected(self, demand: Demand) -> PlanPair:
        if demand.protection not in {"link", "srlg"}:
            raise NoRouteError("protected planning requires link or srlg separation")
        working = self.plan(demand, role="working")
        forbidden_spans: frozenset[str] = frozenset()
        forbidden_srlgs: frozenset[str] = frozenset()
        forbidden_lineages: frozenset[str] = frozenset()
        if demand.protection == "link":
            forbidden_spans = frozenset(working.span_ids)
            forbidden_lineages = frozenset(self.topology.spans[item].lineage for item in working.span_ids)
        else:
            forbidden_srlgs = frozenset(
                value for item in working.span_ids for value in self.topology.spans[item].srlgs
            )
            forbidden_lineages = frozenset(self.topology.spans[item].lineage for item in working.span_ids)
        protection = self.plan(
            demand,
            role="protection",
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        return PlanPair(working, protection, demand.protection)

    def replan_with_demand(self, plan: LightpathPlan, **changes: object) -> LightpathPlan:
        return self.plan(replace(plan.demand, **changes), role=plan.role)

    # ------------------------------------------------------------------
    # Legacy single-format helpers retained for callers and the audit layer.
    # ------------------------------------------------------------------

    def legacy_continuous(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> LightpathPlan:
        """Original fixed-width, global-policy continuity search."""

        paths = self._paths(
            demand,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        if not paths:
            raise NoRouteError(f"no path for {demand.source}->{demand.target}")
        rejected_budget = 0
        rejected_spectrum = 0
        scans = 0
        for path in paths:
            proof = evaluate_path(self.topology, path.spans, self.budget)
            if not proof.feasible:
                rejected_budget += 1
                continue
            ranges = self._spectrum_state.common_free_ranges(self.topology, path.spans)
            scans += len(ranges)
            fit = first_fit(ranges, demand.occupied_slots, alignment=demand.alignment)
            if fit is None:
                rejected_spectrum += 1
                continue
            payload = type(fit)(fit.start + demand.guard_slots, fit.end - demand.guard_slots)
            section = PlanSection(
                0,
                demand.source,
                demand.target,
                path.spans,
                fit,
                payload,
                proof.sections[0],
                False,
            )
            stats = SearchStats(
                candidate_paths=len(paths),
                rejected_budget=rejected_budget,
                rejected_spectrum=rejected_spectrum,
                interval_scans=scans,
                expanded_states=len(paths),
            )
            explanation = (
                f"selected path ordinal {path.ordinal} by length, hop count and stable span identity",
                f"one occupied interval {fit.start}:{fit.end} is free on every span",
                f"transparent section satisfies {self.budget.version}",
            )
            return self._legacy_plan(demand, role, path, proof, (section,), stats, explanation)
        if rejected_budget == len(paths):
            raise BudgetExceeded("all candidate paths exceed transparent budget")
        raise SpectrumUnavailable("no continuous interval is free on a budget-feasible path")

    def legacy_regenerated(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> LightpathPlan:
        """Original fixed-width minimum-regenerator split."""

        paths = self._paths(
            demand,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        if not paths:
            raise NoRouteError(f"no path for {demand.source}->{demand.target}")
        capable = self.regenerators.capable_nodes(demand.regenerator_capability)
        rejected_budget = 0
        rejected_spectrum = 0
        scans = 0
        for path in paths:
            proof = split_feasible_sections(self.topology, path.spans, self.budget, capable)
            if proof is None:
                rejected_budget += 1
                continue
            sections: list[PlanSection] = []
            spectrum_failed = False
            for index, section_proof in enumerate(proof.sections):
                ranges = self._spectrum_state.common_free_ranges(self.topology, section_proof.span_ids)
                scans += len(ranges)
                occupied = first_fit(ranges, demand.occupied_slots, alignment=demand.alignment)
                if occupied is None:
                    spectrum_failed = True
                    break
                payload = type(occupied)(
                    occupied.start + demand.guard_slots,
                    occupied.end - demand.guard_slots,
                )
                sections.append(
                    PlanSection(
                        index,
                        section_proof.source,
                        section_proof.target,
                        section_proof.span_ids,
                        occupied,
                        payload,
                        section_proof,
                        index < len(proof.sections) - 1,
                    )
                )
            if spectrum_failed:
                rejected_spectrum += 1
                continue
            stats = SearchStats(
                candidate_paths=len(paths),
                rejected_budget=rejected_budget,
                rejected_spectrum=rejected_spectrum,
                interval_scans=scans,
                expanded_states=len(paths) + len(proof.sections),
            )
            explanation = (
                f"selected path ordinal {path.ordinal} with {len(proof.sections)} transparent sections",
                "regeneration boundaries are the minimum-count feasible ordered nodes",
                "each section has its own continuous interval and may change frequency only at regeneration",
            )
            return self._legacy_plan(demand, role, path, proof, tuple(sections), stats, explanation)
        if rejected_budget == len(paths):
            raise BudgetExceeded("no candidate path can be split across available regenerators")
        raise SpectrumUnavailable("no per-section interval assignment is available")

    def _legacy_plan(
        self,
        demand: Demand,
        role: str,
        path: PathCandidate,
        proof: object,
        sections: tuple[PlanSection, ...],
        stats: SearchStats,
        explanation: Iterable[str],
    ) -> LightpathPlan:
        return LightpathPlan(
            demand=demand,
            role=role,
            span_ids=path.spans,
            node_ids=path.nodes,
            sections=sections,
            proof=proof,  # type: ignore[arg-type]
            topology_revision=self.topology.revision,
            topology_identity=self.topology.identity,
            spectrum_revision=self.spectrum.revision,
            spectrum_identity=self.spectrum.identity,
            regenerator_revision=self.regenerators.revision,
            regenerator_identity=self.regenerators.identity,
            budget_policy_identity=self.budget.identity,
            modulation_catalog_identity=self.modulations.identity,
            modulation_catalog_version=self.modulations.version,
            stats=stats,
            explanation=tuple(explanation),
        )
