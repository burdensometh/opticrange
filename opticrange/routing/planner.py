"""Continuity, regeneration and protected-pair planning."""

from __future__ import annotations

from dataclasses import replace
from typing import Iterable

from ..delay import DelayPolicy, evaluate_contract
from ..errors import (
    BudgetExceeded,
    DelayLimitExceeded,
    NoRouteError,
    SpectrumUnavailable,
    WaypointViolation,
)
from ..fiber import PathCandidate, Topology, enumerate_paths, enumerate_waypoint_paths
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
        delay_policy: DelayPolicy | None = None,
    ) -> None:
        self.topology = topology
        self.spectrum = spectrum
        self.regenerators = regenerators
        self.budget = budget
        self.delay_policy = delay_policy if delay_policy is not None else DelayPolicy()
        self._spectrum_state = SpectrumState.from_snapshot(spectrum)

    def _paths(
        self,
        demand: Demand,
        *,
        forbidden_spans: Iterable[str] = (),
        forbidden_srlgs: Iterable[str] = (),
        forbidden_lineages: Iterable[str] = (),
    ) -> tuple[PathCandidate, ...]:
        common = dict(
            limit=demand.candidate_limit,
            max_hops=demand.max_hops,
            forbidden_spans=forbidden_spans,
            forbidden_srlgs=forbidden_srlgs,
            forbidden_lineages=forbidden_lineages,
        )
        if demand.waypoints:
            return enumerate_waypoint_paths(
                self.topology,
                demand.source,
                demand.target,
                demand.waypoints,
                **common,
            )
        return enumerate_paths(
            self.topology,
            demand.source,
            demand.target,
            **common,
        )

    def _delay_evidence(
        self,
        demand: Demand,
        path: PathCandidate,
        regeneration_nodes: Iterable[str] = (),
    ):
        evaluation = evaluate_contract(
            self.topology,
            path.spans,
            path.nodes,
            demand.waypoint_contract,
            self.delay_policy,
            regeneration_nodes=tuple(regeneration_nodes),
            limit_us=demand.max_delay_us,
        )
        if evaluation.first_violation is not None:
            index = evaluation.first_violation
            raise WaypointViolation(
                f"relay station {demand.waypoints[index]!r} (contract index {index}) "
                "is not reached in the required order"
            )
        if demand.max_delay_us is not None and evaluation.delay_exceeded_by_us > 0:
            raise DelayLimitExceeded(
                f"end-to-end delay {evaluation.ledger.total_delay_us}us exceeds ceiling "
                f"{demand.max_delay_us}us by {evaluation.delay_exceeded_by_us}us"
            )
        return evaluation

    def _make_plan(
        self,
        demand: Demand,
        role: str,
        path: PathCandidate,
        proof: PathProof,
        sections: tuple[PlanSection, ...],
        stats: SearchStats,
        explanation: Iterable[str],
        delay_ledger,
        waypoint_visits,
    ) -> LightpathPlan:
        return LightpathPlan(
            demand=demand,
            role=role,
            span_ids=path.spans,
            node_ids=path.nodes,
            sections=sections,
            proof=proof,
            delay_ledger=delay_ledger,
            waypoint_visits=waypoint_visits,
            topology_revision=self.topology.revision,
            topology_identity=self.topology.identity,
            spectrum_revision=self.spectrum.revision,
            spectrum_identity=self.spectrum.identity,
            regenerator_revision=self.regenerators.revision,
            regenerator_identity=self.regenerators.identity,
            budget_policy_identity=self.budget.identity,
            delay_policy_revision=getattr(self.delay_policy, "revision", 1),
            delay_policy_identity=self.delay_policy.identity,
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
        rejected_delay = 0
        scans = 0
        for path in paths:
            proof = evaluate_path(self.topology, path.spans, self.budget)
            if not proof.feasible:
                rejected_budget += 1
                continue
            try:
                evaluation = self._delay_evidence(demand, path)
            except (WaypointViolation, DelayLimitExceeded):
                rejected_delay += 1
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
                rejected_delay=rejected_delay,
                interval_scans=scans,
                expanded_states=len(paths),
            )
            explanation = [
                f"selected path ordinal {path.ordinal} by length, hop count and stable span identity",
                f"one occupied interval {fit.start}:{fit.end} is free on every span",
                f"transparent section satisfies {self.budget.version}",
            ]
            explanation.extend(self._contract_explanation(demand, evaluation))
            return self._make_plan(
                demand,
                role,
                path,
                proof,
                (section,),
                stats,
                tuple(explanation),
                evaluation.ledger,
                evaluation.visits,
            )
        raise self._no_feasible_error(paths, rejected_budget, rejected_spectrum, rejected_delay)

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
        capable = self.regenerators.capable_nodes(demand.regenerator_capability)
        rejected_budget = 0
        rejected_spectrum = 0
        rejected_delay = 0
        scans = 0
        for path in paths:
            proof = split_feasible_sections(self.topology, path.spans, self.budget, capable)
            if proof is None:
                rejected_budget += 1
                continue
            try:
                evaluation = self._delay_evidence(
                    demand, path, regeneration_nodes=proof.regeneration_nodes
                )
            except (WaypointViolation, DelayLimitExceeded):
                rejected_delay += 1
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
                rejected_delay=rejected_delay,
                interval_scans=scans,
                expanded_states=len(paths) + len(proof.sections),
            )
            explanation = [
                f"selected path ordinal {path.ordinal} with {len(proof.sections)} transparent sections",
                "regeneration boundaries are the minimum-count feasible ordered nodes",
                "each section has its own continuous interval and may change frequency only at regeneration",
            ]
            explanation.extend(self._contract_explanation(demand, evaluation))
            return self._make_plan(
                demand,
                role,
                path,
                proof,
                tuple(sections),
                stats,
                tuple(explanation),
                evaluation.ledger,
                evaluation.visits,
            )
        raise self._no_feasible_error(paths, rejected_budget, rejected_spectrum, rejected_delay)

    def _contract_explanation(self, demand: Demand, evaluation) -> list[str]:
        lines: list[str] = []
        if demand.waypoints:
            ordered = " -> ".join(
                f"{visit.waypoint}@node{visit.node_position}" for visit in evaluation.visits
            )
            lines.append(f"ordered relay traversal satisfied: {ordered}")
            passive = [visit.waypoint for visit in evaluation.visits if not visit.regenerated_here]
            if passive:
                lines.append(
                    "relay visits without regeneration do not occupy regenerators: "
                    + ", ".join(passive)
                )
        if demand.max_delay_us is not None:
            lines.append(
                f"end-to-end delay {evaluation.ledger.total_delay_us}us within ceiling "
                f"{demand.max_delay_us}us under {self.delay_policy.version}"
            )
        return lines

    def _no_feasible_error(
        self,
        paths: tuple[PathCandidate, ...],
        rejected_budget: int,
        rejected_spectrum: int,
        rejected_delay: int,
    ) -> Exception:
        # Prefer the most specific failure explanation.
        if rejected_budget == len(paths):
            return BudgetExceeded("all candidate paths exceed transparent budget")
        if rejected_delay and not rejected_spectrum:
            return DelayLimitExceeded(
                "no candidate path satisfies the ordered relay and end-to-end delay contract"
            )
        if rejected_spectrum:
            return SpectrumUnavailable("no continuous interval is free on a feasible path")
        if rejected_delay:
            return DelayLimitExceeded(
                "no candidate path satisfies the ordered relay and end-to-end delay contract"
            )
        return SpectrumUnavailable("no per-section interval assignment is available")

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
        # Both roles carry the same relay order and delay ceiling. The protection
        # route is forbidden from reusing any working fiber/lineage/SRLG, so a
        # shared relay station never implies a shared connecting fiber.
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
