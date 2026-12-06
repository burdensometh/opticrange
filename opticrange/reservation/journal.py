"""Independent validation of durable transaction event histories."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping


TERMINAL_STAGES = frozenset(
    {
        "committed",
        "aborted",
        "released",
        "recovered_abort",
        "migration_committed",
        "migration_recovered",
        "migration_aborted",
    }
)


@dataclass(frozen=True, slots=True)
class JournalIssue:
    code: str
    transaction_id: str | None
    sequence: int | None
    message: str

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "transaction_id": self.transaction_id,
            "sequence": self.sequence,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class TransactionHistory:
    transaction_id: str
    sequences: tuple[int, ...]
    stages: tuple[str, ...]

    @property
    def terminal(self) -> bool:
        return bool(self.stages and self.stages[-1] in TERMINAL_STAGES)

    @property
    def terminal_stage(self) -> str | None:
        return self.stages[-1] if self.terminal else None

    def to_dict(self) -> dict[str, object]:
        return {
            "transaction_id": self.transaction_id,
            "sequences": list(self.sequences),
            "stages": list(self.stages),
            "terminal": self.terminal,
            "terminal_stage": self.terminal_stage,
        }


@dataclass(frozen=True)
class JournalReport:
    histories: tuple[TransactionHistory, ...]
    issues: tuple[JournalIssue, ...]
    first_sequence: int | None
    last_sequence: int | None

    @property
    def valid(self) -> bool:
        return not self.issues

    @property
    def incomplete_transactions(self) -> tuple[str, ...]:
        return tuple(item.transaction_id for item in self.histories if not item.terminal)

    def to_dict(self) -> dict[str, object]:
        return {
            "histories": [item.to_dict() for item in self.histories],
            "issues": [item.to_dict() for item in self.issues],
            "first_sequence": self.first_sequence,
            "last_sequence": self.last_sequence,
            "incomplete_transactions": list(self.incomplete_transactions),
            "valid": self.valid,
        }


def _allowed(previous: str | None, stage: str) -> bool:
    allowed = {
        None: {
            "intent",
            "release_intent",
            "sample_boundary",
            "migration_intent",
            "migration_prepared",
        },
        "intent": {"spectrum_prepared", "aborted", "recovered_abort"},
        "spectrum_prepared": {"resources_prepared", "aborted", "recovered_abort"},
        "resources_prepared": {"committed", "aborted", "recovered_abort"},
        "release_intent": {"released", "recovered_abort"},
        "migration_intent": {"migration_prepared", "migration_aborted", "migration_recovered"},
        "migration_prepared": {
            "migration_committed",
            "migration_aborted",
            "migration_recovered",
        },
        "sample_boundary": set(),
        "committed": set(),
        "released": set(),
        "aborted": set(),
        "recovered_abort": set(),
        "migration_committed": set(),
        "migration_recovered": set(),
        "migration_aborted": set(),
    }
    return stage in allowed.get(previous, set())


def inspect_journal(events: Iterable[Mapping[str, object]]) -> JournalReport:
    by_transaction: dict[str, list[tuple[int, str]]] = {}
    issues: list[JournalIssue] = []
    previous_sequence: int | None = None
    first_sequence: int | None = None
    last_sequence: int | None = None
    for index, event in enumerate(events, 1):
        try:
            sequence = int(event["sequence"])
        except (KeyError, TypeError, ValueError):
            issues.append(JournalIssue("invalid_sequence", None, None, f"record {index} has no integer sequence"))
            continue
        transaction_id = str(event.get("transaction_id", ""))
        stage = str(event.get("stage", ""))
        if not transaction_id or not stage:
            issues.append(
                JournalIssue("invalid_record", transaction_id or None, sequence, "record lacks transaction or stage")
            )
            continue
        if first_sequence is None:
            first_sequence = sequence
        last_sequence = sequence
        if previous_sequence is not None and sequence <= previous_sequence:
            issues.append(
                JournalIssue(
                    "non_monotonic_sequence",
                    transaction_id,
                    sequence,
                    f"sequence {sequence} follows {previous_sequence}",
                )
            )
        previous_sequence = sequence
        by_transaction.setdefault(transaction_id, []).append((sequence, stage))
    histories: list[TransactionHistory] = []
    for transaction_id, records in sorted(by_transaction.items()):
        records.sort()
        previous: str | None = None
        for sequence, stage in records:
            if not _allowed(previous, stage):
                issues.append(
                    JournalIssue(
                        "invalid_transition",
                        transaction_id,
                        sequence,
                        f"stage {stage!r} cannot follow {previous!r}",
                    )
                )
            previous = stage
        histories.append(
            TransactionHistory(
                transaction_id,
                tuple(sequence for sequence, _ in records),
                tuple(stage for _, stage in records),
            )
        )
    return JournalReport(tuple(histories), tuple(issues), first_sequence, last_sequence)
