"""Modulation formats and the catalog used for joint path/format/slot planning.

The same service bandwidth can be carried by several flex-grid modulation
formats.  A more spectrally efficient format uses fewer slots but tolerates
less accumulated loss, a shorter transparent distance and demands a higher
minimum OSNR.  A catalog is a versioned, identity-bearing resource so every
plan receipt pins the exact format table used to make the per-section budget
decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Iterable, Mapping

from ..codec import digest
from ..errors import ValidationError

DEFAULT_FORMAT_ID = "qpsk"


@dataclass(frozen=True, slots=True)
class ModulationFormat:
    """One selectable modulation format.

    ``slots_per_gbps`` (fractional slots per Gbit/s, excluding guard bands)
    drives the flex-grid slot width for a requested bandwidth.  The remaining
    fields are the transparent-section budget that a section must satisfy when
    this format is selected; they are intentionally per-format rather than
    global so higher-order formats can carry tighter limits.
    """

    id: str
    label: str
    bits_per_symbol: float
    slots_per_gbps: float
    max_section_length_km: float
    max_section_loss_db: float
    min_osnr_db: float
    spectral_efficiency_gbps_per_slot: float = 0.0

    def __post_init__(self) -> None:
        if not self.id or self.id.strip() != self.id:
            raise ValidationError("modulation format id must be a non-empty trimmed string")
        if not self.label:
            raise ValidationError("modulation format label cannot be empty")
        if self.bits_per_symbol <= 0:
            raise ValidationError("bits_per_symbol must be positive")
        if self.slots_per_gbps <= 0:
            raise ValidationError("slots_per_gbps must be positive")
        if self.max_section_length_km <= 0 or self.max_section_loss_db <= 0:
            raise ValidationError("format section limits must be positive")

    def payload_slots_for(self, bandwidth_gbps: float) -> int:
        """Smallest positive integer payload slot count that carries the bandwidth."""

        if bandwidth_gbps <= 0:
            raise ValidationError("bandwidth must be positive")
        return max(1, ceil(self.slots_per_gbps * bandwidth_gbps - 1e-12))

    def capacity_of_payload_slots(self, payload_slots: int) -> float:
        """Bandwidth in Gbit/s carried by ``payload_slots`` payload slots."""

        if payload_slots < 1:
            raise ValidationError("payload slot count must be positive")
        efficiency = self.spectral_efficiency_gbps_per_slot or (1.0 / self.slots_per_gbps)
        return round(payload_slots * efficiency, 6)

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "label": self.label,
            "bits_per_symbol": self.bits_per_symbol,
            "slots_per_gbps": self.slots_per_gbps,
            "max_section_length_km": self.max_section_length_km,
            "max_section_loss_db": self.max_section_loss_db,
            "min_osnr_db": self.min_osnr_db,
            "spectral_efficiency_gbps_per_slot": self.spectral_efficiency_gbps_per_slot,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ModulationFormat":
        return cls(
            id=str(raw.get("id", "")),
            label=str(raw.get("label", str(raw.get("id", "")))),
            bits_per_symbol=float(raw.get("bits_per_symbol", 0.0)),
            slots_per_gbps=float(raw.get("slots_per_gbps", 0.0)),
            max_section_length_km=float(raw.get("max_section_length_km", 0.0)),
            max_section_loss_db=float(raw.get("max_section_loss_db", 0.0)),
            min_osnr_db=float(raw.get("min_osnr_db", 0.0)),
            spectral_efficiency_gbps_per_slot=float(
                raw.get("spectral_efficiency_gbps_per_slot", 0.0)
            ),
        )


def default_catalog() -> "ModulationCatalog":
    """Built-in coherent flex-grid ladder, ordered from most to least robust.

    The default ``qpsk`` entry reproduces the legacy single-format budget
    limits (140 km / 28 dB / 14 dB OSNR) so fixed-slot demands keep their
    historical behaviour byte for byte.
    """

    formats = (
        ModulationFormat(
            id="qpsk",
            label="QPSK",
            bits_per_symbol=2.0,
            slots_per_gbps=0.25,
            max_section_length_km=140.0,
            max_section_loss_db=28.0,
            min_osnr_db=14.0,
            spectral_efficiency_gbps_per_slot=4.0,
        ),
        ModulationFormat(
            id="8qam",
            label="8QAM",
            bits_per_symbol=3.0,
            slots_per_gbps=2.0 / 12.0,
            max_section_length_km=95.0,
            max_section_loss_db=24.0,
            min_osnr_db=17.0,
            spectral_efficiency_gbps_per_slot=6.0,
        ),
        ModulationFormat(
            id="16qam",
            label="16QAM",
            bits_per_symbol=4.0,
            slots_per_gbps=0.125,
            max_section_length_km=65.0,
            max_section_loss_db=20.0,
            min_osnr_db=20.0,
            spectral_efficiency_gbps_per_slot=8.0,
        ),
    )
    return ModulationCatalog(formats, version="modulation-catalog-v1")


@dataclass(frozen=True)
class ModulationCatalog:
    """Versioned table of modulation formats available to the planner."""

    formats: tuple[ModulationFormat, ...]
    version: str = "modulation-catalog-v1"
    default_format_id: str = DEFAULT_FORMAT_ID

    def __post_init__(self) -> None:
        if not self.version:
            raise ValidationError("modulation catalog version cannot be empty")
        if not self.formats:
            raise ValidationError("modulation catalog requires at least one format")
        identifiers = [item.id for item in self.formats]
        if len(set(identifiers)) != len(identifiers):
            raise ValidationError("duplicate modulation format id")
        if self.default_format_id not in identifiers:
            raise ValidationError(
                f"default format {self.default_format_id!r} is missing from the catalog"
            )

    @property
    def identity(self) -> str:
        return digest(self.to_dict())

    def get(self, format_id: str) -> ModulationFormat:
        for item in self.formats:
            if item.id == format_id:
                return item
        raise ValidationError(f"unknown modulation format {format_id!r}")

    def selectable(self, allowed: Iterable[str] | None = None) -> tuple[ModulationFormat, ...]:
        """Formats usable for a demand, in catalog order with allowed-list filtering."""

        if allowed is None:
            return self.formats
        permitted = frozenset(allowed)
        unknown = sorted(permitted - {item.id for item in self.formats})
        if unknown:
            raise ValidationError(f"unknown modulation formats: {', '.join(unknown)}")
        selected = tuple(item for item in self.formats if item.id in permitted)
        if not selected:
            raise ValidationError("demand modulation allow-list selects no catalog format")
        return selected

    def to_dict(self) -> dict[str, object]:
        return {
            "format": "opticrange-modulation-catalog-v1",
            "version": self.version,
            "default_format_id": self.default_format_id,
            "formats": [item.to_dict() for item in self.formats],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ModulationCatalog":
        raw_formats = raw.get("formats")
        if not isinstance(raw_formats, list) or not raw_formats:
            raise ValidationError("modulation catalog requires a non-empty formats array")
        formats = tuple(ModulationFormat.from_dict(item) for item in raw_formats)
        return cls(
            formats,
            version=str(raw.get("version", "modulation-catalog-v1")),
            default_format_id=str(raw.get("default_format_id", DEFAULT_FORMAT_ID)),
        )
