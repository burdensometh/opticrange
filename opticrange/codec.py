"""Canonical JSON and digest helpers used by durable contracts."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from enum import Enum
import hashlib
import json
from pathlib import Path
import tempfile
from typing import Any


def primitive(value: Any) -> Any:
    """Convert public domain objects into deterministic JSON primitives."""

    if is_dataclass(value):
        return primitive(asdict(value))
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(key): primitive(item) for key, item in sorted(value.items(), key=lambda x: str(x[0]))}
    if isinstance(value, (list, tuple)):
        return [primitive(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [primitive(item) for item in sorted(value)]
    if isinstance(value, Path):
        return str(value)
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(primitive(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def read_json(path: str | Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def atomic_write_json(path: str | Path, value: Any) -> None:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(primitive(value), sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=destination.parent, delete=False, prefix=destination.name + "."
    ) as handle:
        temporary = Path(handle.name)
        handle.write(body)
        handle.flush()
    temporary.replace(destination)


def append_jsonl(path: str | Path, value: Any) -> int:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    body = canonical_json(value) + "\n"
    with destination.open("a", encoding="utf-8", newline="\n") as handle:
        offset = handle.tell()
        handle.write(body)
        handle.flush()
        return offset


def read_jsonl(path: str | Path) -> list[dict[str, Any]]:
    source = Path(path)
    if not source.exists():
        return []
    records: list[dict[str, Any]] = []
    with source.open("r", encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError(f"{source}:{number}: journal record must be an object")
            records.append(value)
    return records
