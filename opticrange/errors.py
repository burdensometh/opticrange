"""Domain errors exposed by the planner and state machine."""


class OpticRangeError(Exception):
    """Base class for errors safe to present to an API caller."""

    code = "opticrange_error"

    def as_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": str(self)}


class ValidationError(OpticRangeError):
    code = "validation_error"


class TopologyError(OpticRangeError):
    code = "topology_error"


class NoRouteError(OpticRangeError):
    code = "no_route"


class SpectrumUnavailable(OpticRangeError):
    code = "spectrum_unavailable"


class BudgetExceeded(OpticRangeError):
    code = "budget_exceeded"


class RegeneratorUnavailable(OpticRangeError):
    code = "regenerator_unavailable"


class ReservationConflict(OpticRangeError):
    code = "reservation_conflict"


class StalePlan(ReservationConflict):
    code = "stale_plan"


class RecoveryError(OpticRangeError):
    code = "recovery_error"


class RepairPreconditionFailed(OpticRangeError):
    code = "repair_precondition_failed"


class SplitPreconditionFailed(OpticRangeError):
    code = "split_precondition_failed"


class MigrationError(OpticRangeError):
    code = "migration_error"
