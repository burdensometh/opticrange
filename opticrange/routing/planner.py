"""Continuity, regeneration and protected-pair planning."""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable

from ..errors import (
    BudgetExceeded,
    ConversionBandUnsupported,
    NoRouteError,
    RegeneratorUnavailable,
    SpectrumUnavailable,
)
from ..fiber import PathCandidate, enumerate_paths
from ..impairment import (
    BudgetPolicy,
    RegeneratorBinding,
    RegeneratorSnapshot,
    enumerate_feasible_splits,
    evaluate_path,
)
from ..spectrum import SpectrumSnapshot, SpectrumState, first_fit
from .model import Demand, LightpathPlan, PlanPair, PlanSection, RegeneratorAssignment, SearchStats


class LightpathPlanner:
    def __init__(
        self,
        topology: Topology,
        spectrum: SpectrumSnapshot,
        regenerators: RegeneratorSnapshot,
        budget: BudgetPolicy,
    ) -> None:
        self.topology = topology
        self.spectrum = spectrum
        self.regenerators = regenerators
        self.budget = budget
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
        path: PathCandidate,
        proof: PathProof,
        sections: tuple[PlanSection, ...],
        stats: SearchStats,
        explanation: Iterable[str],
        assignments: tuple[RegeneratorAssignment, ...] = (),
    ) -> LightpathPlan:
        return LightpathPlan(
            demand=demand,
            role=role,
            span_ids=path.spans,
            node_ids=path.nodes,
            sections=sections,
            proof=proof,
            topology_revision=self.topology.revision,
            topology_identity=self.topology.identity,
            spectrum_revision=self.spectrum.revision,
            spectrum_identity=self.spectrum.identity,
            regenerator_revision=self.regenerators.revision,
            regenerator_identity=self.regenerators.identity,
            budget_policy_identity=self.budget.identity,
            stats=stats,
            explanation=tuple(explanation),
            regenerator_assignments=assignments,
        )

    def plan_continuous(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> LightpathPlan:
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
            return self._make_plan(demand, role, path, proof, (section,), stats, explanation)
        if rejected_budget == len(paths):
            raise BudgetExceeded("all candidate paths exceed transparent budget")
        raise SpectrumUnavailable("no continuous interval is free on a budget-feasible path")

    def plan_regenerated(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> LightpathPlan:
        paths = self._paths(
            demand,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        if not paths:
            raise NoRouteError(f"no path for {demand.source}->{demand.target}")
        # A node is a candidate boundary when it exposes the requested
        # capability through either a generic unit or a conversion channel.
        capable = frozenset(
            node
            for node in set(self.regenerators.capacities) | set(self.regenerators.conversions)
            if self.regenerators.available(node, demand.regenerator_capability) > 0
            or any(
                channel.capability == demand.regenerator_capability
                and self.regenerators.channel_available(node, channel.channel_id) > 0
                for channel in self.regenerators.channels(node)
            )
        )
        rejected_budget = 0
        rejected_spectrum = 0
        rejected_band = 0
        rejected_capacity = 0
        scans = 0
        expanded = 0
        for path in paths:
            options = enumerate_feasible_splits(
                self.topology,
                path.spans,
                self.budget,
                capable,
                limit=demand.candidate_limit,
            )
            expanded += len(options)
            if not options:
                rejected_budget += 1
                continue
            # Each path contributes at most one rejection class, ranked so the
            # most specific regenerator explanation is never hidden by a split
            # whose only problem was spectrum placement.
            path_spectrum_failed = False
            path_band_failed = False
            path_capacity_failed = False
            for proof in options:
                sections: list[PlanSection] = []
                occupied_ranges = []
                spectrum_failed = False
                for index, section_proof in enumerate(proof.sections):
                    ranges = self._spectrum_state.common_free_ranges(
                        self.topology, section_proof.span_ids
                    )
                    scans += len(ranges)
                    occupied = first_fit(
                        ranges, demand.occupied_slots, alignment=demand.alignment
                    )
                    if occupied is None:
                        spectrum_failed = True
                        break
                    occupied_ranges.append(occupied)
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
                    path_spectrum_failed = True
                    continue
                bindings: list[RegeneratorBinding] = []
                band_failed = False
                capacity_failed = False
                for boundary, node in enumerate(proof.regeneration_nodes):
                    incoming = occupied_ranges[boundary]
                    outgoing = occupied_ranges[boundary + 1]
                    if not self.regenerators.supports_conversion(
                        node, incoming, outgoing, demand.regenerator_capability
                    ):
                        band_failed = True
                        break
                    binding = self.regenerators.resolve_binding(
                        node, incoming, outgoing, demand.regenerator_capability
                    )
                    if binding is None:
                        capacity_failed = True
                        break
                    bindings.append(binding)
                if band_failed:
                    path_band_failed = True
                    continue
                if capacity_failed:
                    path_capacity_failed = True
                    continue
                assignments = tuple(
                    RegeneratorAssignment(
                        binding.node_id,
                        binding.capability,
                        binding.incoming,
                        binding.outgoing,
                        binding.channel_id,
                        binding.input_band,
                        binding.output_band,
                    )
                    for binding in bindings
                )
                stats = SearchStats(
                    candidate_paths=len(paths),
                    rejected_budget=rejected_budget,
                    rejected_spectrum=rejected_spectrum,
                    rejected_band=rejected_band,
                    rejected_regenerator_capacity=rejected_capacity,
                    interval_scans=scans,
                    expanded_states=len(paths) + expanded,
                )
                explanation = (
                    f"selected path ordinal {path.ordinal} with {len(proof.sections)} transparent sections",
                    "regeneration boundaries are the minimum-count feasible ordered nodes",
                    "a frequency change at a boundary consumes a conversion channel whose input "
                    "and output bands contain both sections; same-frequency pass-through uses a "
                    "compatible generic unit",
                )
                return self._make_plan(
                    demand, role, path, proof, tuple(sections), stats, explanation, assignments
                )
            if path_band_failed:
                rejected_band += 1
            elif path_capacity_failed:
                rejected_capacity += 1
            else:
                rejected_spectrum += 1
        if rejected_budget == len(paths):
            raise BudgetExceeded("no candidate path can be split across available regenerators")
        decided = rejected_budget + rejected_spectrum + rejected_band + rejected_capacity
        if rejected_band and decided == len(paths):
            raise ConversionBandUnsupported(
                "no boundary device declares a conversion channel bridging the required "
                "input and output frequency bands"
            )
        if rejected_capacity and not rejected_spectrum and decided == len(paths):
            raise RegeneratorUnavailable(
                "all band-compatible conversion channels have their simultaneous conversion "
                "capacity exhausted"
            )
        raise SpectrumUnavailable("no per-section interval assignment is available")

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
