"""Half-open integer interval algebra."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Iterator

from ..errors import ValidationError
from ..temporal import TimeWindow, TimeRange


@dataclass(frozen=True, order=True, slots=True)
class SlotRange:
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            raise ValidationError(f"invalid half-open slot range [{self.start}, {self.end})")

    @property
    def width(self) -> int:
        return self.end - self.start

    def overlaps(self, other: "SlotRange") -> bool:
        return self.start < other.end and other.start < self.end

    def touches(self, other: "SlotRange") -> bool:
        return self.end == other.start or other.end == self.start

    def contains(self, other: "SlotRange") -> bool:
        return self.start <= other.start and other.end <= self.end

    def intersection(self, other: "SlotRange") -> "SlotRange | None":
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        return SlotRange(start, end) if end > start else None

    def expand(self, left: int, right: int | None = None) -> "SlotRange":
        if right is None:
            right = left
        if left < 0 or right < 0 or self.start < left:
            raise ValidationError("slot range cannot be expanded below zero")
        return SlotRange(self.start - left, self.end + right)

    def shift(self, amount: int) -> "SlotRange":
        return SlotRange(self.start + amount, self.end + amount)

    def to_list(self) -> list[int]:
        return [self.start, self.end]

    @classmethod
    def parse(cls, value: object) -> "SlotRange":
        if not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValidationError("slot range must contain [start, end]")
        return cls(int(value[0]), int(value[1]))


def normalize_ranges(ranges: Iterable[SlotRange], *, merge_touching: bool = True) -> tuple[SlotRange, ...]:
    ordered = sorted(ranges)
    if not ordered:
        return ()
    result: list[SlotRange] = [ordered[0]]
    for item in ordered[1:]:
        previous = result[-1]
        merge = previous.overlaps(item) or (merge_touching and previous.touches(item))
        if merge:
            result[-1] = SlotRange(previous.start, max(previous.end, item.end))
        else:
            result.append(item)
    return tuple(result)


def intersect_ranges(left: Iterable[SlotRange], right: Iterable[SlotRange]) -> tuple[SlotRange, ...]:
    a = normalize_ranges(left)
    b = normalize_ranges(right)
    result: list[SlotRange] = []
    i = 0
    j = 0
    while i < len(a) and j < len(b):
        intersection = a[i].intersection(b[j])
        if intersection is not None:
            result.append(intersection)
        if a[i].end <= b[j].end:
            i += 1
        else:
            j += 1
    return normalize_ranges(result)


def intersect_many(groups: Iterable[Iterable[SlotRange]]) -> tuple[SlotRange, ...]:
    iterator = iter(groups)
    try:
        result = normalize_ranges(next(iterator))
    except StopIteration:
        return ()
    for group in iterator:
        result = intersect_ranges(result, group)
        if not result:
            break
    return result


def subtract_ranges(available: Iterable[SlotRange], blocked: Iterable[SlotRange]) -> tuple[SlotRange, ...]:
    result = list(normalize_ranges(available))
    for obstacle in normalize_ranges(blocked):
        next_result: list[SlotRange] = []
        for candidate in result:
            if not candidate.overlaps(obstacle):
                next_result.append(candidate)
                continue
            if candidate.start < obstacle.start:
                next_result.append(SlotRange(candidate.start, obstacle.start))
            if obstacle.end < candidate.end:
                next_result.append(SlotRange(obstacle.end, candidate.end))
        result = next_result
    return tuple(result)


def windows(ranges: Iterable[SlotRange], width: int) -> Iterator[SlotRange]:
    if width < 1:
        raise ValidationError("window width must be positive")
    for item in normalize_ranges(ranges):
        for start in range(item.start, item.end - width + 1):
            yield SlotRange(start, start + width)


def first_fit(ranges: Iterable[SlotRange], width: int, *, alignment: int = 1) -> SlotRange | None:
    if width < 1 or alignment < 1:
        raise ValidationError("width and alignment must be positive")
    for item in normalize_ranges(ranges):
        start = ((item.start + alignment - 1) // alignment) * alignment
        if start + width <= item.end:
            return SlotRange(start, start + width)
    return None


def bitmap(ranges: Iterable[SlotRange], size: int) -> tuple[bool, ...]:
    if size < 0:
        raise ValidationError("bitmap size cannot be negative")
    values = [False] * size
    for item in ranges:
        if item.end > size:
            raise ValidationError("range exceeds bitmap")
        values[item.start:item.end] = [True] * item.width
    return tuple(values)


def ranges_from_bitmap(values: Iterable[bool]) -> tuple[SlotRange, ...]:
    bits = tuple(bool(item) for item in values)
    result: list[SlotRange] = []
    start: int | None = None
    for index, value in enumerate((*bits, False)):
        if value and start is None:
            start = index
        elif not value and start is not None:
            result.append(SlotRange(start, index))
            start = None
    return tuple(result)
