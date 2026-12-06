"""Reservation records and externally visible receipts."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError
from ..routing import LightpathPlan
from ..temporal import TimeWindow


class ReservationStatus(str, Enum):
    COMMITTED = "committed"
    RELEASED = "released"


@dataclass(frozen=True)
class ReservationRecord:
    service_id: str
    generation: int
    working: LightpathPlan
    protection: LightpathPlan | None
    transaction_id: str
    status: ReservationStatus
    commit_sequence: int
    released_sequence: int | None = None

    def __post_init__(self) -> None:
        if not self.service_id or not self.transaction_id:
            raise ValidationError("reservation identifiers cannot be empty")
        if self.generation < 1 or self.commit_sequence < 1:
            raise ValidationError("reservation generation and sequence must be positive")
        if self.working.demand.id != self.service_id:
            raise ValidationError("working plan does not belong to service")
        if self.protection is not None and self.protection.demand.id != self.service_id:
            raise ValidationError("protection plan does not belong to service")
        if self.status is ReservationStatus.RELEASED and self.released_sequence is None:
            raise ValidationError("released reservation requires released_sequence")

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    @property
    def active(self) -> bool:
        return self.status is ReservationStatus.COMMITTED

    @property
    def window(self) -> TimeWindow | None:
        """Absolute time window shared by every plan of this reservation."""
        return self.working.demand.time_window

    @property
    def time_window(self) -> TimeWindow | None:
        return self.window

    @property
    def schedule(self) -> TimeWindow | None:
        return self.window

    @property
    def plans(self) -> tuple[LightpathPlan, ...]:
        return (self.working,) if self.protection is None else (self.working, self.protection)

    def released(self, sequence: int) -> "ReservationRecord":
        return ReservationRecord(
            self.service_id,
            self.generation,
            self.working,
            self.protection,
            self.transaction_id,
            ReservationStatus.RELEASED,
            self.commit_sequence,
            sequence,
        )

    def to_dict(self) -> dict[str, object]:
        window = self.window.to_dict() if self.window is not None else None
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "time_window": window,
            "window": self.window.to_list() if self.window is not None else None,
            "working": self.working.to_dict(),
            "protection": self.protection.to_dict() if self.protection else None,
            "transaction_id": self.transaction_id,
            "status": self.status.value,
            "commit_sequence": self.commit_sequence,
            "released_sequence": self.released_sequence,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ReservationRecord":
        protection = raw.get("protection")
        return cls(
            service_id=str(raw["service_id"]),
            generation=int(raw["generation"]),
            working=LightpathPlan.from_dict(raw["working"]),
            protection=LightpathPlan.from_dict(protection) if isinstance(protection, Mapping) else None,
            transaction_id=str(raw["transaction_id"]),
            status=ReservationStatus(str(raw["status"])),
            commit_sequence=int(raw["commit_sequence"]),
            released_sequence=(
                int(raw["released_sequence"]) if raw.get("released_sequence") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class ReservationReceipt:
    service_id: str
    generation: int
    transaction_id: str
    status: str
    working_plan_identity: str
    protection_plan_identity: str | None
    spectrum_revision: int
    regenerator_revision: int
    ledger_revision: int
    replayed: bool = False
    time_window: TimeWindow | None = None

    @property
    def window(self) -> TimeWindow | None:
        return self.time_window

    @property
    def schedule(self) -> TimeWindow | None:
        return self.time_window

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "transaction_id": self.transaction_id,
            "status": self.status,
            "working_plan_identity": self.working_plan_identity,
            "protection_plan_identity": self.protection_plan_identity,
            "spectrum_revision": self.spectrum_revision,
            "regenerator_revision": self.regenerator_revision,
            "ledger_revision": self.ledger_revision,
            "replayed": self.replayed,
            "time_window": self.time_window.to_dict() if self.time_window is not None else None,
            "window": self.time_window.to_list() if self.time_window is not None else None,
        }
