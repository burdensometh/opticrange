"""Durable queryable history of bandwidth-change attempts.

The history lives beside the reservation snapshot as
``resize-changes-v1.json``. It is append-only in spirit: every adjudication
attempt (success, rejection, reopen) gets an immutable record, and the file is
reloaded when a state directory is reopened.
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Mapping

from ..codec import atomic_write_json, read_json
from ..errors import ValidationError
from .model import ResizeRecord


class ResizeHistory:
    FORMAT = "opticrange-resize-history-v1"
    FILENAME = "resize-changes-v1.json"

    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.root = Path(state_dir) if state_dir is not None else None
        self._records: list[ResizeRecord] = []

    @property
    def path(self) -> Path | None:
        return self.root / self.FILENAME if self.root is not None else None

    @property
    def records(self) -> tuple[ResizeRecord, ...]:
        return tuple(self._records)

    def for_service(self, service_id: str) -> tuple[ResizeRecord, ...]:
        return tuple(item for item in self._records if item.service_id == service_id)

    def get(self, change_id: str) -> ResizeRecord | None:
        for item in self._records:
            if item.change_id == change_id:
                return item
        return None

    def by_request(self, request_id: str) -> tuple[ResizeRecord, ...]:
        return tuple(item for item in self._records if item.request_id == request_id)

    def next_attempt(self, service_id: str) -> int:
        return max((item.attempt for item in self.for_service(service_id)), default=0) + 1

    def add(self, record: ResizeRecord) -> ResizeRecord:
        if self.get(record.change_id) is not None:
            raise ValidationError(f"duplicate resize change id {record.change_id}")
        self._records.append(record)
        self._records.sort(key=lambda item: (item.service_id, item.attempt, item.sequence, item.change_id))
        self._save()
        return record

    def _save(self) -> None:
        if self.path is None:
            return
        atomic_write_json(
            self.path,
            {
                "format": self.FORMAT,
                "records": [item.to_dict() for item in self._records],
            },
        )

    def reload(self) -> "ResizeHistory":
        if self.path is None or not self.path.exists():
            return self
        raw = read_json(self.path)
        if not isinstance(raw, Mapping) or raw.get("format") != self.FORMAT:
            raise ValidationError("unsupported resize history format")
        self._records = [ResizeRecord.from_dict(item) for item in raw.get("records", [])]
        self._records.sort(
            key=lambda item: (item.service_id, item.attempt, item.sequence, item.change_id)
        )
        return self

    def to_dict(self) -> dict[str, object]:
        return {
            "format": self.FORMAT,
            "records": [item.to_dict() for item in self._records],
        }


def records_to_dicts(records: Iterable[ResizeRecord]) -> list[dict[str, object]]:
    return [item.to_dict() for item in records]
