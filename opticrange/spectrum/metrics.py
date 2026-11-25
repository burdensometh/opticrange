"""Fragmentation metrics that retain exact slot-count meaning."""

from __future__ import annotations

from dataclasses import dataclass
from math import log2
from typing import Iterable

from ..fiber import Topology
from .index import SpectrumMaskIndex
from .intervals import SlotRange
from .model import SpectrumSnapshot


@dataclass(frozen=True, slots=True)
class SpanFragmentation:
    span_id: str
    supported_slots: int
    blocked_slots: int
    free_slots: int
    free_runs: int
    largest_free_run: int
    entropy_bits: float
    external_fragmentation: float

    @property
    def utilization(self) -> float:
        if self.supported_slots == 0:
            return 0.0
        return self.blocked_slots / self.supported_slots

    def can_fit(self, width: int) -> bool:
        return width > 0 and self.largest_free_run >= width

    def to_dict(self) -> dict[str, object]:
        return {
            "span_id": self.span_id,
            "supported_slots": self.supported_slots,
            "blocked_slots": self.blocked_slots,
            "free_slots": self.free_slots,
            "free_runs": self.free_runs,
            "largest_free_run": self.largest_free_run,
            "entropy_bits": self.entropy_bits,
            "external_fragmentation": self.external_fragmentation,
            "utilization": self.utilization,
        }


@dataclass(frozen=True, slots=True)
class PathContinuityMetric:
    span_ids: tuple[str, ...]
    common_free_slots: int
    common_free_runs: int
    largest_common_run: int
    bottleneck_span: str | None
    bottleneck_free_slots: int

    def can_fit(self, width: int) -> bool:
        return width > 0 and self.largest_common_run >= width

    def to_dict(self) -> dict[str, object]:
        return {
            "span_ids": list(self.span_ids),
            "common_free_slots": self.common_free_slots,
            "common_free_runs": self.common_free_runs,
            "largest_common_run": self.largest_common_run,
            "bottleneck_span": self.bottleneck_span,
            "bottleneck_free_slots": self.bottleneck_free_slots,
        }


@dataclass(frozen=True)
class NetworkSpectrumMetrics:
    topology_revision: int
    spectrum_revision: int
    spans: tuple[SpanFragmentation, ...]

    @property
    def total_supported_slots(self) -> int:
        return sum(item.supported_slots for item in self.spans)

    @property
    def total_free_slots(self) -> int:
        return sum(item.free_slots for item in self.spans)

    @property
    def weighted_utilization(self) -> float:
        total = self.total_supported_slots
        return 0.0 if total == 0 else 1.0 - self.total_free_slots / total

    @property
    def most_fragmented(self) -> str | None:
        if not self.spans:
            return None
        return max(
            self.spans,
            key=lambda item: (item.external_fragmentation, item.free_runs, item.span_id),
        ).span_id

    def to_dict(self) -> dict[str, object]:
        return {
            "topology_revision": self.topology_revision,
            "spectrum_revision": self.spectrum_revision,
            "spans": [item.to_dict() for item in self.spans],
            "total_supported_slots": self.total_supported_slots,
            "total_free_slots": self.total_free_slots,
            "weighted_utilization": self.weighted_utilization,
            "most_fragmented": self.most_fragmented,
        }

    def fit_histogram(self, widths: Iterable[int]) -> dict[int, int]:
        """Count spans able to admit each requested occupied width."""

        result: dict[int, int] = {}
        for width in sorted(set(int(item) for item in widths)):
            if width < 1:
                raise ValueError("fit histogram widths must be positive")
            result[width] = sum(1 for span in self.spans if span.can_fit(width))
        return result

    def percentile_largest_run(self, percentile: float) -> float:
        """Return a linearly interpolated percentile of largest free runs."""

        if not 0 <= percentile <= 100:
            raise ValueError("percentile must be between zero and one hundred")
        values = sorted(item.largest_free_run for item in self.spans)
        if not values:
            return 0.0
        if len(values) == 1:
            return float(values[0])
        position = (len(values) - 1) * percentile / 100.0
        lower = int(position)
        upper = min(lower + 1, len(values) - 1)
        fraction = position - lower
        return values[lower] * (1.0 - fraction) + values[upper] * fraction

    def capacity_summary(self, widths: Iterable[int] = (4, 8, 16, 32)) -> dict[str, object]:
        """Produce stable aggregate values without hiding per-span evidence."""

        return {
            "weighted_utilization": self.weighted_utilization,
            "most_fragmented": self.most_fragmented,
            "largest_run_p50": self.percentile_largest_run(50),
            "largest_run_p90": self.percentile_largest_run(90),
            "fit_histogram": self.fit_histogram(widths),
        }


def _entropy(ranges: Iterable[SlotRange]) -> float:
    widths = [item.width for item in ranges]
    total = sum(widths)
    if total == 0:
        return 0.0
    result = 0.0
    for width in widths:
        probability = width / total
        result -= probability * log2(probability)
    return result


def span_fragmentation(index: SpectrumMaskIndex, span_id: str) -> SpanFragmentation:
    mask = index.span(span_id)
    supported = mask.supported_mask.bit_count()
    free = mask.free_mask.bit_count()
    blocked = supported - free
    runs = mask.free_ranges
    largest = max((item.width for item in runs), default=0)
    external = 0.0 if free == 0 else 1.0 - largest / free
    return SpanFragmentation(
        span_id,
        supported,
        blocked,
        free,
        len(runs),
        largest,
        _entropy(runs),
        external,
    )


def path_continuity(index: SpectrumMaskIndex, span_ids: Iterable[str]) -> PathContinuityMetric:
    identifiers = tuple(span_ids)
    common = index.common_ranges(identifiers)
    per_span = [(item, index.span(item).free_mask.bit_count()) for item in identifiers]
    bottleneck = min(per_span, key=lambda item: (item[1], item[0])) if per_span else None
    return PathContinuityMetric(
        identifiers,
        sum(item.width for item in common),
        len(common),
        max((item.width for item in common), default=0),
        bottleneck[0] if bottleneck else None,
        bottleneck[1] if bottleneck else index.slots,
    )


def network_metrics(topology: Topology, spectrum: SpectrumSnapshot) -> NetworkSpectrumMetrics:
    index = SpectrumMaskIndex(topology, spectrum)
    spans = tuple(span_fragmentation(index, span_id) for span_id in sorted(topology.spans))
    return NetworkSpectrumMetrics(topology.revision, spectrum.revision, spans)
