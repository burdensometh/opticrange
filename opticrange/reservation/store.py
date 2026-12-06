"""Snapshot and journal storage for reservation recovery."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping

from ..codec import append_jsonl, atomic_write_json, read_json, read_jsonl
from ..errors import RecoveryError, ValidationError
from ..impairment import RegeneratorSnapshot
from ..protection.model import ActivationState
from ..spectrum import SpectrumSnapshot
from .model import ReservationRecord


class ReservationStore:
    SNAPSHOT = "state-v1.json"
    JOURNAL = "transactions-v1.jsonl"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def snapshot_path(self) -> Path:
        return self.root / self.SNAPSHOT

    @property
    def journal_path(self) -> Path:
        return self.root / self.JOURNAL

    def append(self, record: Mapping[str, object]) -> int:
        return append_jsonl(self.journal_path, record)

    def events(self) -> list[dict[str, Any]]:
        try:
            return read_jsonl(self.journal_path)
        except (OSError, ValueError) as exc:
            raise RecoveryError(f"cannot read transaction journal: {exc}") from exc

    def save(
        self,
        *,
        spectrum: SpectrumSnapshot,
        regenerators: RegeneratorSnapshot,
        records: Iterable[ReservationRecord],
        revision: int,
        sequence: int,
        activation: ActivationState | None = None,
    ) -> None:
        atomic_write_json(
            self.snapshot_path,
            {
                "format": "opticrange-reservation-state-v1",
                "revision": revision,
                "sequence": sequence,
                "spectrum": spectrum.to_dict(),
                "regenerators": regenerators.to_dict(),
                "records": [item.to_dict() for item in records],
                "activation": activation.to_dict() if activation is not None else None,
            },
        )

    def load(
        self,
    ) -> tuple[SpectrumSnapshot, RegeneratorSnapshot, list[ReservationRecord], int, int, ActivationState | None] | None:
        if not self.snapshot_path.exists():
            return None
        try:
            raw = read_json(self.snapshot_path)
        except (OSError, ValueError) as exc:
            raise RecoveryError(f"cannot read state snapshot: {exc}") from exc
        if not isinstance(raw, Mapping) or raw.get("format") != "opticrange-reservation-state-v1":
            raise ValidationError("unsupported reservation state format")
        spectrum = raw.get("spectrum")
        regenerators = raw.get("regenerators")
        if not isinstance(spectrum, Mapping) or not isinstance(regenerators, Mapping):
            raise ValidationError("reservation snapshot lacks resources")
        activation_raw = raw.get("activation")
        activation = (
            ActivationState.from_dict(activation_raw)
            if isinstance(activation_raw, Mapping)
            else None
        )
        return (
            SpectrumSnapshot.from_dict(spectrum),
            RegeneratorSnapshot.from_dict(regenerators),
            [ReservationRecord.from_dict(item) for item in raw.get("records", [])],
            int(raw.get("revision", 1)),
            int(raw.get("sequence", 0)),
            activation,
        )

    def summarize_transactions(self) -> dict[str, tuple[str, ...]]:
        stages: dict[str, list[str]] = {}
        for event in self.events():
            transaction_id = str(event.get("transaction_id", ""))
            stage = str(event.get("stage", ""))
            if transaction_id and stage:
                stages.setdefault(transaction_id, []).append(stage)
        return {key: tuple(values) for key, values in sorted(stages.items())}
