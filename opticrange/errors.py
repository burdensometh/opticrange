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


class TemporalConflict(ReservationConflict, SpectrumUnavailable, RegeneratorUnavailable):
    """A requested time window clashes with another owner's resource usage.

    It belongs to the reservation-conflict family while remaining catchable as
    the underlying spectrum/regenerator resource-unavailable error, matching
    the two resource stores' established exception types.
    """

    code = "temporal_conflict"

    def __init__(self, message: str, conflicts: tuple[object, ...] = ()) -> None:
        super().__init__(message)
        self.conflicts = tuple(conflicts)

    def as_dict(self) -> dict[str, object]:
        value = OpticRangeError.as_dict(self)
        value["code"] = self.code
        if self.conflicts:
            value["conflicts"] = [
                item.to_dict() if hasattr(item, "to_dict") else item for item in self.conflicts
            ]
        return value


class RecoveryError(OpticRangeError):
    code = "recovery_error"


class RepairPreconditionFailed(OpticRangeError):
    code = "repair_precondition_failed"
