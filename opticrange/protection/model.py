"""Records for shared protection group activation decisions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError
from ..spectrum import SlotRange


@dataclass(frozen=True, slots=True)
class ProtectionBlock:
    """Evidence that one standby path lost an atomic arbitration to another service."""

    service_id: str
    generation: int
    span_id: str
    requested: SlotRange
    blocking_service: str
    blocking_generation: int
    blocking_range: SlotRange
    blocking_risks: frozenset[str]
    failure_risks: frozenset[str]
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "span_id": self.span_id,
            "requested": self.requested.to_list(),
            "blocking_service": self.blocking_service,
            "blocking_generation": self.blocking_generation,
            "blocking_range": self.blocking_range.to_list(),
            "blocking_risks": sorted(self.blocking_risks),
            "failure_risks": sorted(self.failure_risks),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ProtectionBlock":
        return cls(
            service_id=str(raw["service_id"]),
            generation=int(raw["generation"]),
            span_id=str(raw["span_id"]),
            requested=SlotRange.parse(raw["requested"]),
            blocking_service=str(raw["blocking_service"]),
            blocking_generation=int(raw["blocking_generation"]),
            blocking_range=SlotRange.parse(raw["blocking_range"]),
            blocking_risks=frozenset(str(item) for item in raw.get("blocking_risks", [])),
            failure_risks=frozenset(str(item) for item in raw.get("failure_risks", [])),
            reason=str(raw.get("reason", "lost_arbitration")),
        )


@dataclass(frozen=True, slots=True)
class ActivatedStandby:
    """A standby path that won every contested interval and now carries traffic."""

    service_id: str
    generation: int
    span_ids: tuple[str, ...]
    claims: tuple[tuple[str, SlotRange], ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "span_ids": list(self.span_ids),
            "claims": [[span_id, interval.to_list()] for span_id, interval in self.claims],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ActivatedStandby":
        return cls(
            service_id=str(raw["service_id"]),
            generation=int(raw["generation"]),
            span_ids=tuple(str(item) for item in raw.get("span_ids", [])),
            claims=tuple(
                (str(item[0]), SlotRange.parse(item[1])) for item in raw.get("claims", [])
            ),
        )


@dataclass(frozen=True, slots=True)
class ActivationState:
    """Durable outcome of one atomic failure activation, persisted with the ledger."""

    failure_risks: frozenset[str]
    transaction_id: str
    sequence: int
    activated: tuple[ActivatedStandby, ...]
    blocked: tuple[ProtectionBlock, ...]

    def __post_init__(self) -> None:
        if not self.failure_risks:
            raise ValidationError("an activation requires at least one failure risk")
        if not self.transaction_id or self.sequence < 1:
            raise ValidationError("activation transaction and sequence are required")
        winners = {item.service_id for item in self.activated}
        losers = {item.service_id for item in self.blocked}
        if winners & losers:
            raise ValidationError("a service cannot be both activated and blocked")

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    @property
    def activated_services(self) -> frozenset[str]:
        return frozenset(item.service_id for item in self.activated)

    @property
    def blocked_services(self) -> frozenset[str]:
        return frozenset(item.service_id for item in self.blocked)

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-protection-activation-v1",
            "failure_risks": sorted(self.failure_risks),
            "transaction_id": self.transaction_id,
            "sequence": self.sequence,
            "activated": [item.to_dict() for item in self.activated],
            "blocked": [item.to_dict() for item in self.blocked],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ActivationState":
        return cls(
            failure_risks=frozenset(str(item) for item in raw.get("failure_risks", [])),
            transaction_id=str(raw["transaction_id"]),
            sequence=int(raw["sequence"]),
            activated=tuple(
                ActivatedStandby.from_dict(item) for item in raw.get("activated", [])
            ),
            blocked=tuple(ProtectionBlock.from_dict(item) for item in raw.get("blocked", [])),
        )


@dataclass(frozen=True, slots=True)
class ProtectionActivation:
    """External receipt describing the atomic selection of actual occupiers."""

    failure_risks: frozenset[str]
    transaction_id: str
    activated: tuple[ActivatedStandby, ...]
    blocked: tuple[ProtectionBlock, ...]
    replayed: bool = False

    @property
    def ok(self) -> bool:
        return not self.blocked

    def to_dict(self) -> dict[str, object]:
        return {
            "failure_risks": sorted(self.failure_risks),
            "transaction_id": self.transaction_id,
            "activated": [item.to_dict() for item in self.activated],
            "blocked": [item.to_dict() for item in self.blocked],
            "replayed": self.replayed,
            "ok": self.ok,
        }
