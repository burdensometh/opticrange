"""Deterministic end-to-end propagation and processing delay model.

The delay model is deliberately independent of the optical impairment budget.
A lightpath can satisfy every transparent-section loss limit while still
violating a customer-facing end-to-end latency ceiling, and regeneration adds
latency even though it restores optical reach. Passing through a relay station
(waypoint) only contributes the ordinary node processing delay; it does not by
itself consume a regenerator.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ..codec import digest
from ..errors import ValidationError


@dataclass(frozen=True, slots=True)
class DelayPolicy:
    """Versioned latency accounting policy.

    Fiber propagation delay is ``length_km * fiber_delay_us_per_km``. Every
    intermediate node the signal traverses adds ``node_processing_delay_us``
    (both passive relay stations and regeneration sites). Each optical
    regeneration additionally adds ``regeneration_delay_us`` on top of the
    ordinary node processing of that site.
    """

    version: str = "delay-v1"
    fiber_delay_us_per_km: float = 5.0
    node_processing_delay_us: float = 0.0
    regeneration_delay_us: float = 0.0
    rounding_digits: int = 6
    revision: int = 1

    def __post_init__(self) -> None:
        if not self.version:
            raise ValidationError("delay policy version cannot be empty")
        if self.fiber_delay_us_per_km < 0:
            raise ValidationError("fiber delay per km cannot be negative")
        if self.node_processing_delay_us < 0 or self.regeneration_delay_us < 0:
            raise ValidationError("delay contributions cannot be negative")
        if not 0 <= self.rounding_digits <= 12:
            raise ValidationError("rounding_digits outside supported range")
        if self.revision < 1:
            raise ValidationError("delay policy revision must be positive")

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "version": self.version,
            "fiber_delay_us_per_km": self.fiber_delay_us_per_km,
            "node_processing_delay_us": self.node_processing_delay_us,
            "regeneration_delay_us": self.regeneration_delay_us,
            "rounding_digits": self.rounding_digits,
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "DelayPolicy":
        return cls(
            version=str(raw.get("version", "delay-v1")),
            fiber_delay_us_per_km=float(raw.get("fiber_delay_us_per_km", 5.0)),
            node_processing_delay_us=float(raw.get("node_processing_delay_us", 0.0)),
            regeneration_delay_us=float(raw.get("regeneration_delay_us", 0.0)),
            rounding_digits=int(raw.get("rounding_digits", 6)),
            revision=int(raw.get("revision", 1)),
        )
