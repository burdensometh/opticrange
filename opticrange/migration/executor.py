"""Execute a migration plan against a durable ledger.

Each migration step is one atomic ledger transaction with the
make-before-break phase order.  Execution stops at the first failed step:
that step's prepared claims are rolled back by the ledger, while every
previously switched service remains on its new generation and every
not-yet-touched service keeps its old generation.  Re-running the executor is
idempotent: already-migrated steps are detected by generation and skipped.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..errors import OpticRangeError
from ..reservation import ReservationLedger
from ..spectrum import ClaimPhase
from .model import MigrationPlan, MigrationStep


@dataclass(frozen=True, slots=True)
class StepOutcome:
    index: int
    service_id: str
    kind: str
    status: str  # "migrated" | "already_current" | "superseded" | "failed"
    from_generation: int
    to_generation: int
    error: dict[str, object] | None = None

    def to_dict(self) -> dict[str, object]:
        value = {
            "index": self.index,
            "service_id": self.service_id,
            "kind": self.kind,
            "status": self.status,
            "from_generation": self.from_generation,
            "to_generation": self.to_generation,
        }
        if self.error is not None:
            value["error"] = self.error
        return value


@dataclass(frozen=True)
class MigrationExecution:
    plan_identity: str
    completed: tuple[StepOutcome, ...]
    stopped_at: int | None
    ok: bool

    @property
    def migrated_services(self) -> tuple[str, ...]:
        return tuple(
            item.service_id for item in self.completed if item.status == "migrated"
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-migration-execution-v1",
            "plan_identity": self.plan_identity,
            "ok": self.ok,
            "stopped_at": self.stopped_at,
            "migrated_services": list(self.migrated_services),
            "steps": [item.to_dict() for item in self.completed],
        }


def _step_is_current(ledger: ReservationLedger, step: MigrationStep) -> bool:
    record = ledger.active(step.service_id)
    if record is None or record.generation != step.to_generation:
        return False
    for plan in step.plans:
        committed = tuple(
            claim
            for claim in ledger.spectrum.snapshot().claims
            if claim.owner == step.service_id
            and claim.generation == step.to_generation
            and claim.phase is ClaimPhase.COMMITTED
        )
        if not committed:
            return False
    return True


def _step_superseded(ledger: ReservationLedger, step: MigrationStep) -> bool:
    """A parking step is superseded once the service reached a later generation."""

    record = ledger.active(step.service_id)
    return record is not None and record.generation > step.to_generation


def execute_migration_plan(
    ledger: ReservationLedger,
    plan: MigrationPlan,
    *,
    stop_on_failure: bool = True,
) -> MigrationExecution:
    if not plan.feasible:
        services = ", ".join(item[0] for item in plan.infeasible_services)
        raise OpticRangeError(f"cannot execute an infeasible migration plan: {services}")

    outcomes: list[StepOutcome] = []
    stopped_at: int | None = None
    for step in plan.steps:
        if _step_is_current(ledger, step):
            outcomes.append(
                StepOutcome(
                    step.index,
                    step.service_id,
                    step.kind,
                    "already_current",
                    step.from_generation,
                    step.to_generation,
                )
            )
            continue
        if _step_superseded(ledger, step):
            outcomes.append(
                StepOutcome(
                    step.index,
                    step.service_id,
                    step.kind,
                    "superseded",
                    step.from_generation,
                    step.to_generation,
                )
            )
            continue
        # A not-yet-applied step requires the plan's topology and budget
        # assumptions to still hold.  Spectrum/regenerator revision numbers
        # advance on every prior migration step, so identity continuity is
        # checked via topology/budget identity, while per-step resource
        # conflicts are enforced durably by the ledger transaction itself.
        if ledger.topology.identity != plan.topology_identity:
            raise OpticRangeError(
                "migration plan is stale: topology changed since planning"
            )
        if ledger.budget.identity != plan.budget_policy_identity:
            raise OpticRangeError(
                "migration plan is stale: impairment policy changed since planning"
            )
        try:
            ledger.migrate(
                step.replacement,
                expected_generation=step.from_generation,
            )
        except OpticRangeError as exc:
            outcomes.append(
                StepOutcome(
                    step.index,
                    step.service_id,
                    step.kind,
                    "failed",
                    step.from_generation,
                    step.to_generation,
                    exc.as_dict(),
                )
            )
            stopped_at = step.index
            if stop_on_failure:
                break
            continue
        outcomes.append(
            StepOutcome(
                step.index,
                step.service_id,
                step.kind,
                "migrated",
                step.from_generation,
                step.to_generation,
            )
        )
    ok = stopped_at is None
    return MigrationExecution(
        plan.target_identity,
        tuple(outcomes),
        stopped_at,
        ok,
    )
