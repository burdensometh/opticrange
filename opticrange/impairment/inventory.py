"""Finite regenerator inventory with band-aware conversion channels.

A regenerator node owns two kinds of resources:

* generic units keyed by a capability name. These are pass-through devices:
  they can terminate and re-emit a section only when the signal keeps the same
  slot interval (no frequency conversion);
* explicit conversion channels. Each channel declares the input band and the
  output band it bridges and how many simultaneous conversions it performs.
  A channel is consumed only when adjacent transparent sections use different
  slot intervals at the regeneration boundary.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Mapping

from ..codec import digest
from ..errors import (
    ConversionBandUnsupported,
    RegeneratorUnavailable,
    ReservationConflict,
    ValidationError,
)
from ..spectrum import SlotRange


class RegeneratorPhase(str, Enum):
    PREPARED = "prepared"
    COMMITTED = "committed"


@dataclass(frozen=True, slots=True)
class ConversionChannel:
    """A finite pool of converters bridging one input band to one output band."""

    channel_id: str
    input_band: SlotRange
    output_band: SlotRange
    capability: str = "default"
    capacity: int = 1

    def __post_init__(self) -> None:
        if not self.channel_id or not self.capability:
            raise ValidationError("conversion channel identifiers cannot be empty")
        if self.capacity < 1:
            raise ValidationError("conversion channel capacity must be positive")

    def supports(self, incoming: SlotRange, outgoing: SlotRange) -> bool:
        return self.input_band.contains(incoming) and self.output_band.contains(outgoing)

    def to_dict(self) -> dict[str, object]:
        return {
            "channel_id": self.channel_id,
            "input_band": self.input_band.to_list(),
            "output_band": self.output_band.to_list(),
            "capability": self.capability,
            "capacity": self.capacity,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ConversionChannel":
        return cls(
            channel_id=str(raw.get("channel_id", "")),
            input_band=SlotRange.parse(raw["input_band"]),
            output_band=SlotRange.parse(raw["output_band"]),
            capability=str(raw.get("capability", "default")),
            capacity=int(raw.get("capacity", 1)),
        )


@dataclass(frozen=True, slots=True)
class RegeneratorClaim:
    node_id: str
    owner: str
    generation: int
    transaction_id: str
    capability: str = "default"
    units: int = 1
    phase: RegeneratorPhase = RegeneratorPhase.PREPARED
    input_band: SlotRange | None = None
    output_band: SlotRange | None = None
    channel_id: str | None = None

    def __post_init__(self) -> None:
        if not self.node_id or not self.owner or not self.transaction_id or not self.capability:
            raise ValidationError("regenerator claim identifiers cannot be empty")
        if self.generation < 1 or self.units < 1:
            raise ValidationError("regenerator generation and units must be positive")
        band_pair = (self.input_band is None, self.output_band is None, self.channel_id is None)
        if len(set(band_pair)) != 1:
            raise ValidationError(
                "conversion claims require input band, output band and channel id together"
            )

    @property
    def is_conversion(self) -> bool:
        return self.channel_id is not None

    @property
    def channel_key(self) -> tuple[str, str] | tuple[str, str, int, int, int, int]:
        if self.channel_id is None:
            return (self.node_id, self.capability)
        return (
            self.node_id,
            self.channel_id,
            self.input_band.start,
            self.input_band.end,
            self.output_band.start,
            self.output_band.end,
        )

    def committed(self) -> "RegeneratorClaim":
        return RegeneratorClaim(
            self.node_id,
            self.owner,
            self.generation,
            self.transaction_id,
            self.capability,
            self.units,
            RegeneratorPhase.COMMITTED,
            self.input_band,
            self.output_band,
            self.channel_id,
        )

    def to_dict(self) -> dict[str, object]:
        value = {
            "node_id": self.node_id,
            "owner": self.owner,
            "generation": self.generation,
            "transaction_id": self.transaction_id,
            "capability": self.capability,
            "units": self.units,
            "phase": self.phase.value,
        }
        if self.is_conversion:
            value["channel_id"] = self.channel_id
            value["input_band"] = self.input_band.to_list()
            value["output_band"] = self.output_band.to_list()
        return value

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RegeneratorClaim":
        channel_id = raw.get("channel_id")
        input_band = SlotRange.parse(raw["input_band"]) if "input_band" in raw else None
        output_band = SlotRange.parse(raw["output_band"]) if "output_band" in raw else None
        return cls(
            str(raw["node_id"]),
            str(raw["owner"]),
            int(raw["generation"]),
            str(raw["transaction_id"]),
            str(raw.get("capability", "default")),
            int(raw.get("units", 1)),
            RegeneratorPhase(str(raw.get("phase", "prepared"))),
            input_band,
            output_band,
            str(channel_id) if channel_id is not None else None,
        )


@dataclass(frozen=True, slots=True)
class RegeneratorBinding:
    """The concrete resource selected for one regeneration boundary."""

    node_id: str
    capability: str
    incoming: SlotRange
    outgoing: SlotRange
    channel_id: str | None = None
    input_band: SlotRange | None = None
    output_band: SlotRange | None = None

    @property
    def converts(self) -> bool:
        return self.channel_id is not None

    @property
    def is_pass_through(self) -> bool:
        return self.channel_id is None

    def to_claim(
        self,
        owner: str,
        generation: int,
        transaction_id: str,
        phase: RegeneratorPhase,
    ) -> RegeneratorClaim:
        return RegeneratorClaim(
            self.node_id,
            owner,
            generation,
            transaction_id,
            self.capability,
            1,
            phase,
            self.input_band,
            self.output_band,
            self.channel_id,
        )


@dataclass(frozen=True)
class RegeneratorSnapshot:
    capacities: Mapping[str, Mapping[str, int]]
    claims: tuple[RegeneratorClaim, ...]
    revision: int
    conversions: Mapping[str, tuple[ConversionChannel, ...]] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        normalized = {
            node: tuple(sorted(channels, key=lambda item: item.channel_id))
            for node, channels in (self.conversions or {}).items()
        }
        object.__setattr__(self, "conversions", normalized)

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def channels(self, node_id: str) -> tuple[ConversionChannel, ...]:
        return self.conversions.get(node_id, ())

    def used(self, node_id: str, capability: str = "default") -> int:
        return sum(
            item.units
            for item in self.claims
            if item.node_id == node_id
            and item.capability == capability
            and not item.is_conversion
        )

    def channel_used(self, node_id: str, channel_id: str) -> int:
        return sum(
            item.units
            for item in self.claims
            if item.node_id == node_id and item.channel_id == channel_id
        )

    def available(self, node_id: str, capability: str = "default") -> int:
        capacity = int(self.capacities.get(node_id, {}).get(capability, 0))
        return capacity - self.used(node_id, capability)

    def channel_available(self, node_id: str, channel_id: str) -> int:
        for channel in self.channels(node_id):
            if channel.channel_id == channel_id:
                return channel.capacity - self.channel_used(node_id, channel_id)
        return 0

    def capable_nodes(self, capability: str = "default") -> frozenset[str]:
        return frozenset(
            node for node in self.capacities if self.available(node, capability) > 0
        )

    def supports_conversion(
        self,
        node_id: str,
        incoming: SlotRange,
        outgoing: SlotRange,
        capability: str = "default",
    ) -> bool:
        """Whether the node declares any resource bridging the two intervals."""

        if incoming == outgoing and self.available(node_id, capability) > 0:
            return True
        return any(
            channel.capability == capability and channel.supports(incoming, outgoing)
            for channel in self.channels(node_id)
        )

    def resolve_binding(
        self,
        node_id: str,
        incoming: SlotRange,
        outgoing: SlotRange,
        capability: str = "default",
    ) -> RegeneratorBinding | None:
        """Pick a concrete channel or a generic pass-through unit.

        Same-interval pass-through prefers the generic pool; a frequency change
        requires an explicit conversion channel whose bands contain both
        occupied intervals. Selection is deterministic by channel identity.
        """

        if incoming == outgoing and self.available(node_id, capability) > 0:
            return RegeneratorBinding(node_id, capability, incoming, outgoing)
        candidates = sorted(
            (
                channel
                for channel in self.channels(node_id)
                if channel.capability == capability and channel.supports(incoming, outgoing)
            ),
            key=lambda item: (
                item.input_band.start,
                item.input_band.end,
                item.output_band.start,
                item.output_band.end,
                item.channel_id,
            ),
        )
        for channel in candidates:
            if self.channel_available(node_id, channel.channel_id) > 0:
                return RegeneratorBinding(
                    node_id,
                    channel.capability,
                    incoming,
                    outgoing,
                    channel.channel_id,
                    channel.input_band,
                    channel.output_band,
                )
        return None

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-regenerators-v1",
            "capacities": {
                node: {capability: int(value) for capability, value in sorted(items.items())}
                for node, items in sorted(self.capacities.items())
            },
            "conversions": {
                node: [channel.to_dict() for channel in channels]
                for node, channels in sorted(self.conversions.items())
            },
            "claims": [item.to_dict() for item in self.claims],
            "revision": self.revision,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "RegeneratorSnapshot":
        capacities = raw.get("capacities", {})
        if not isinstance(capacities, Mapping):
            raise ValidationError("regenerator capacities must be an object")
        normalized = {
            str(node): {str(cap): int(value) for cap, value in items.items()}
            for node, items in capacities.items()
        }
        conversions_raw = raw.get("conversions", {})
        if not isinstance(conversions_raw, Mapping):
            raise ValidationError("regenerator conversions must be an object")
        conversions = {
            str(node): tuple(
                ConversionChannel.from_dict(item)
                for item in values
                if isinstance(item, Mapping)
            )
            for node, values in conversions_raw.items()
        }
        return cls(
            normalized,
            tuple(RegeneratorClaim.from_dict(item) for item in raw.get("claims", [])),
            int(raw.get("revision", 1)),
            conversions,
        )


class RegeneratorPool:
    def __init__(
        self,
        capacities: Mapping[str, Mapping[str, int]],
        claims: Iterable[RegeneratorClaim] = (),
        revision: int = 1,
        conversions: Mapping[str, Iterable[ConversionChannel]] = (),
    ) -> None:
        self.capacities = {
            str(node): {str(capability): int(value) for capability, value in values.items()}
            for node, values in capacities.items()
        }
        self.conversions: dict[str, list[ConversionChannel]] = {}
        for node, channels in (conversions or {}).items():
            self.conversions[str(node)] = list(channels)
        self._claims = list(claims)
        self.revision = revision
        if revision < 1:
            raise ValidationError("regenerator revision must be positive")
        for node, values in self.capacities.items():
            if not node or any(value < 0 for value in values.values()):
                raise ValidationError("regenerator capacities cannot be negative")
        self._validate_channels()
        self._validate_capacity()

    def _validate_channels(self) -> None:
        for node, channels in self.conversions.items():
            seen: set[str] = set()
            for channel in channels:
                if channel.channel_id in seen:
                    raise ValidationError(
                        f"duplicate conversion channel {channel.channel_id} at {node}"
                    )
                seen.add(channel.channel_id)

    def snapshot(self) -> RegeneratorSnapshot:
        return RegeneratorSnapshot(
            self.capacities,
            tuple(self._claims),
            self.revision,
            {node: tuple(channels) for node, channels in self.conversions.items()},
        )

    def _used(self, node_id: str, capability: str) -> int:
        return sum(
            item.units
            for item in self._claims
            if item.node_id == node_id
            and item.capability == capability
            and not item.is_conversion
        )

    def _channel_used(self, node_id: str, channel_id: str) -> int:
        return sum(
            item.units
            for item in self._claims
            if item.node_id == node_id and item.channel_id == channel_id
        )

    def _find_channel(self, node_id: str, channel_id: str) -> ConversionChannel | None:
        for channel in self.conversions.get(node_id, ()):
            if channel.channel_id == channel_id:
                return channel
        return None

    def available(self, node_id: str, capability: str = "default") -> int:
        return self.capacities.get(node_id, {}).get(capability, 0) - self._used(node_id, capability)

    def capable_nodes(self, capability: str = "default") -> frozenset[str]:
        return frozenset(
            node for node in self.capacities if self.available(node, capability) > 0
        )

    def _validate_capacity(self) -> None:
        for claim in self._claims:
            if claim.is_conversion:
                channel = self._find_channel(claim.node_id, claim.channel_id)
                if channel is None:
                    raise ValidationError(
                        f"regenerator claim references missing channel {claim.channel_id} "
                        f"at {claim.node_id}"
                    )
                if channel.input_band != claim.input_band or channel.output_band != claim.output_band:
                    raise ValidationError(
                        f"regenerator claim bands do not match channel {claim.channel_id} "
                        f"at {claim.node_id}"
                    )
                if self._channel_used(claim.node_id, claim.channel_id) > channel.capacity:
                    raise ValidationError(
                        f"conversion channel claims exceed capacity at "
                        f"{claim.node_id}/{claim.channel_id}"
                    )
                continue
            capacity = self.capacities.get(claim.node_id, {}).get(claim.capability, 0)
            if self._used(claim.node_id, claim.capability) > capacity:
                raise ValidationError(f"regenerator claims exceed capacity at {claim.node_id}")

    def prepare(self, claims: Iterable[RegeneratorClaim], *, expected_revision: int) -> int:
        batch = tuple(claims)
        if expected_revision != self.revision:
            raise ReservationConflict(
                f"regenerator revision changed: expected {expected_revision}, actual {self.revision}"
            )
        generic_additions: dict[tuple[str, str], int] = {}
        channel_additions: dict[tuple[str, str], int] = {}
        for claim in batch:
            if claim.phase is not RegeneratorPhase.PREPARED:
                raise ValidationError("new regenerator claims must be prepared")
            if claim.is_conversion:
                channel = self._find_channel(claim.node_id, claim.channel_id)
                if channel is None or (
                    channel.input_band != claim.input_band
                    or channel.output_band != claim.output_band
                ):
                    raise ConversionBandUnsupported(
                        f"{claim.node_id} has no channel {claim.channel_id} bridging "
                        f"{claim.input_band.to_list()} -> {claim.output_band.to_list()}"
                    )
                if channel.capability != claim.capability:
                    raise ConversionBandUnsupported(
                        f"{claim.node_id}/{claim.channel_id} does not provide capability "
                        f"{claim.capability}"
                    )
                key = (claim.node_id, claim.channel_id)
                channel_additions[key] = channel_additions.get(key, 0) + claim.units
            else:
                key = (claim.node_id, claim.capability)
                generic_additions[key] = generic_additions.get(key, 0) + claim.units
        # Band support is reported before capacity so callers can tell the two
        # rejection classes apart even for a mixed batch.
        for (node, capability), units in generic_additions.items():
            if self.available(node, capability) < units:
                raise RegeneratorUnavailable(
                    f"{node}/{capability}: needs {units}, available {self.available(node, capability)}"
                )
        for (node, channel_id), units in channel_additions.items():
            channel = self._find_channel(node, channel_id)
            remaining = channel.capacity - self._channel_used(node, channel_id)
            if remaining < units:
                raise RegeneratorUnavailable(
                    f"{node}/{channel_id}: channel capacity exhausted, needs {units}, "
                    f"available {max(remaining, 0)}"
                )
        if batch:
            self._claims.extend(batch)
            self.revision += 1
        return self.revision

    def commit_transaction(self, transaction_id: str) -> int:
        changed = False
        next_claims: list[RegeneratorClaim] = []
        for claim in self._claims:
            if claim.transaction_id == transaction_id and claim.phase is RegeneratorPhase.PREPARED:
                next_claims.append(claim.committed())
                changed = True
            else:
                next_claims.append(claim)
        if changed:
            self._claims = next_claims
            self.revision += 1
            return self.revision
        existing = [item for item in self._claims if item.transaction_id == transaction_id]
        if existing and all(item.phase is RegeneratorPhase.COMMITTED for item in existing):
            return self.revision
        if existing:
            raise ReservationConflict(f"regenerator transaction {transaction_id} has no prepared claims")
        return self.revision

    def abort_transaction(self, transaction_id: str) -> int:
        before = len(self._claims)
        self._claims = [
            item
            for item in self._claims
            if not (item.transaction_id == transaction_id and item.phase is RegeneratorPhase.PREPARED)
        ]
        if len(self._claims) != before:
            self.revision += 1
        return self.revision

    def release(self, owner: str, generation: int) -> tuple[int, int]:
        before = len(self._claims)
        self._claims = [
            item for item in self._claims if not (item.owner == owner and item.generation == generation)
        ]
        removed = before - len(self._claims)
        if removed:
            self.revision += 1
        return removed, self.revision

    @classmethod
    def from_snapshot(cls, snapshot: RegeneratorSnapshot) -> "RegeneratorPool":
        return cls(
            snapshot.capacities,
            snapshot.claims,
            snapshot.revision,
            snapshot.conversions,
        )
