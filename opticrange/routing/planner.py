"""Continuity, regeneration and protected-pair planning."""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable

from ..errors import BudgetExceeded, NoRouteError, SpectrumUnavailable
from ..fiber import PathCandidate, Topology, enumerate_paths
from ..impairment import (
    BudgetPolicy,
    PathProof,
    RegeneratorClaim,
    RegeneratorPhase,
    RegeneratorPool,
    RegeneratorSnapshot,
    evaluate_path,
    split_feasible_sections,
)
from ..spectrum import Claim, ClaimPhase, SpectrumSnapshot, SpectrumState, first_fit
from .model import (
    BidirectionalDemand,
    BidirectionalPlan,
    Demand,
    LightpathPlan,
    PlanPair,
    PlanSection,
    SearchStats,
)


class LightpathPlanner:
    def __init__(
        self,
        topology: Topology,
        spectrum: SpectrumSnapshot,
        regenerators: RegeneratorSnapshot,
        budget: BudgetPolicy,
        *,
        tentative_spectrum: Iterable[Claim] = (),
        tentative_regenerators: Iterable[RegeneratorClaim] = (),
    ) -> None:
        self.topology = topology
        self.spectrum = spectrum
        self.regenerators = regenerators
        self.budget = budget
        self._spectrum_state = SpectrumState.from_snapshot(spectrum)
        tentative_spectrum = tuple(tentative_spectrum)
        if tentative_spectrum:
            self._spectrum_state.prepare(
                tentative_spectrum, expected_revision=self._spectrum_state.revision
            )
        self._search_regenerators = regenerators
        tentative_regenerators = tuple(tentative_regenerators)
        if tentative_regenerators:
            pool = RegeneratorPool.from_snapshot(regenerators)
            pool.prepare(tentative_regenerators, expected_revision=pool.revision)
            self._search_regenerators = pool.snapshot()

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
        capable = self._search_regenerators.capable_nodes(demand.regenerator_capability)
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
            return self._make_plan(demand, role, path, proof, tuple(sections), stats, explanation)
        if rejected_budget == len(paths):
            raise BudgetExceeded("no candidate path can be split across available regenerators")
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

    def _plan_direction(self, demand: Demand) -> tuple[LightpathPlan, LightpathPlan | None]:
        if demand.protection == "none":
            return self.plan(demand, role="working"), None
        pair = self.plan_protected(demand)
        return pair.working, pair.protection

    @staticmethod
    def _tentative_claims(
        demand: BidirectionalDemand,
        plans: tuple[LightpathPlan, ...],
    ) -> tuple[tuple[Claim, ...], tuple[RegeneratorClaim, ...]]:
        transaction_id = "bidirectional-direction-planning"
        spectrum: list[Claim] = []
        regenerators: list[RegeneratorClaim] = []
        for plan in plans:
            for span_id, occupied, payload in plan.all_claims():
                spectrum.append(
                    Claim(
                        span_id,
                        occupied,
                        payload,
                        demand.id,
                        1,
                        transaction_id,
                        ClaimPhase.PREPARED,
                        plan.role,
                    )
                )
            for node in plan.regeneration_nodes:
                regenerators.append(
                    RegeneratorClaim(
                        node,
                        demand.id,
                        1,
                        transaction_id,
                        plan.demand.regenerator_capability,
                        1,
                        RegeneratorPhase.PREPARED,
                    )
                )
        return tuple(spectrum), tuple(regenerators)

    def plan_bidirectional(self, demand: BidirectionalDemand) -> BidirectionalPlan:
        """Plan both directions of one service against coordinated resources.

        The reverse direction is searched with the forward direction's
        spectrum intervals and regenerator units tentatively applied, so
        the two directions can never claim the same slots on a shared
        span or overdraw a regenerator pool. Pinned revisions and
        identities still come from the original snapshots, keeping the
        resulting plans committable by the reservation ledger.
        """

        forward_working, forward_protection = self._plan_direction(demand.forward_demand())
        forward_plans = (
            (forward_working,)
            if forward_protection is None
            else (forward_working, forward_protection)
        )
        tentative_spectrum, tentative_regenerators = self._tentative_claims(demand, forward_plans)
        reverse_planner = LightpathPlanner(
            self.topology,
            self.spectrum,
            self.regenerators,
            self.budget,
            tentative_spectrum=tentative_spectrum,
            tentative_regenerators=tentative_regenerators,
        )
        reverse_working, reverse_protection = reverse_planner._plan_direction(demand.reverse_demand())
        return BidirectionalPlan(
            forward_working=forward_working,
            reverse_working=reverse_working,
            forward_protection=forward_protection,
            reverse_protection=reverse_protection,
        )

    def replan_with_demand(self, plan: LightpathPlan, **changes: object) -> LightpathPlan:
        return self.plan(replace(plan.demand, **changes), role=plan.role)
