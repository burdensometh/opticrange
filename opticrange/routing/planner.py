"""Continuity, regeneration and protected-pair planning."""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable

from ..errors import BudgetExceeded, NoRouteError, SpectrumUnavailable
from ..fiber import PathCandidate, Topology, enumerate_paths
from ..impairment import (
    BudgetPolicy,
    PathProof,
    RegeneratorSnapshot,
    evaluate_path,
    split_feasible_sections,
)
from ..spectrum import SpectrumSnapshot, SpectrumState, first_fit
from .model import Demand, LightpathPlan, PlanPair, PlanSection, SearchStats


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
        )

    def plan_continuous(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
        share_risks: frozenset[str] | None = None,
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
        # When planning a shareable backup, first look for a path that reuses an
        # existing standby interval; only then fall back to exclusive free capacity.
        ordered_paths = paths
        if share_risks:
            reusable_first = sorted(
                paths,
                key=lambda candidate: (
                    0
                    if self._spectrum_state.reusable_protection_ranges(
                        self.topology,
                        candidate.spans,
                        trigger_risks=share_risks,
                        occupied_width=demand.occupied_slots,
                    )
                    else 1,
                    candidate.stable_key,
                ),
            )
            ordered_paths = tuple(reusable_first)
        for path in ordered_paths:
            proof = evaluate_path(self.topology, path.spans, self.budget)
            if not proof.feasible:
                rejected_budget += 1
                continue
            ranges = self._candidate_ranges(path.spans, demand, share_risks)
            scans += len(ranges)
            fit = self._fit(path.spans, demand, share_risks)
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

    def _candidate_ranges(
        self,
        span_ids: tuple[str, ...],
        demand: Demand,
        share_risks: frozenset[str] | None,
    ) -> tuple:
        if not share_risks:
            return self._spectrum_state.common_free_ranges(self.topology, span_ids)
        # Prefer intervals already held by mutually-exclusive standbys so backup
        # paths genuinely collapse onto shared capacity before touching free slots.
        reusable = self._spectrum_state.reusable_protection_ranges(
            self.topology,
            span_ids,
            trigger_risks=share_risks,
            occupied_width=demand.occupied_slots,
        )
        exclusive = self._spectrum_state.common_free_ranges(self.topology, span_ids)
        return tuple(list(reusable) + [item for item in exclusive if item not in frozenset(reusable)])

    def _fit(
        self,
        span_ids: tuple[str, ...],
        demand: Demand,
        share_risks: frozenset[str] | None,
    ):
        if not share_risks:
            ranges = self._spectrum_state.common_free_ranges(self.topology, span_ids)
            return first_fit(ranges, demand.occupied_slots, alignment=demand.alignment)
        # Prefer an interval already reserved by a mutually-exclusive standby so the
        # new backup collapses onto shared capacity; fall back to ordinary free space.
        reusable = self._spectrum_state.reusable_protection_ranges(
            self.topology,
            span_ids,
            trigger_risks=share_risks,
            occupied_width=demand.occupied_slots,
        )
        for interval in reusable:
            if interval.width != demand.occupied_slots:
                continue
            if demand.alignment > 1 and interval.start % demand.alignment:
                continue
            return interval
        ranges = self._spectrum_state.common_free_ranges(self.topology, span_ids)
        return first_fit(ranges, demand.occupied_slots, alignment=demand.alignment)

    def plan_regenerated(
        self,
        demand: Demand,
        *,
        role: str = "working",
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
        share_risks: frozenset[str] | None = None,
    ) -> LightpathPlan:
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
                ranges = self._candidate_ranges(section_proof.span_ids, demand, share_risks)
                scans += len(ranges)
                occupied = self._fit(section_proof.span_ids, demand, share_risks)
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
            return self._make_plan(demand, role, path, proof, tuple(sections), stats, explanation)
        if rejected_budget == len(paths):
            raise BudgetExceeded("no candidate path can be split across available regenerators")
        raise SpectrumUnavailable("no per-section interval assignment is available")

    def plan(self, demand: Demand, *, role: str = "working", share_risks: frozenset[str] | None = None, **exclusions: object) -> LightpathPlan:
        if demand.allow_regeneration:
            return self.plan_regenerated(demand, role=role, share_risks=share_risks, **exclusions)
        return self.plan_continuous(demand, role=role, share_risks=share_risks, **exclusions)

    def plan_protected(self, demand: Demand) -> PlanPair:
        if demand.protection not in {"link", "srlg"}:
            raise NoRouteError("protected planning requires link or srlg separation")
        working = self.plan(demand, role="working")
        # The backup is triggered exactly by the risks carried by the working path.
        trigger_risks = self.topology.risk_set(working.span_ids)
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
            share_risks=trigger_risks,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        pair = PlanPair(working, protection, demand.protection)
        return pair

    def replan_with_demand(self, plan: LightpathPlan, **changes: object) -> LightpathPlan:
        return self.plan(replace(plan.demand, **changes), role=plan.role)
