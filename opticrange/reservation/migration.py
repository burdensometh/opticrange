"""Atomic migration of lightpaths and spectrum claims across a span split.

When a maintained fiber is cut into two serial spans with the same physical
lineage, every committed lightpath that traverses the retired span must be
rewritten so that the old span is replaced by the two new spans.  The
migration is *all or nothing*:

* endpoint continuity, band coverage and a feasible loss recomputation are
  proved for every affected plan before any state changes;
* spectrum ownership (owner, generation, role, occupied and payload ranges)
  is preserved one-for-one, so a frequency slot is never lost or double
  occupied;
* primary/backup isolation continues to be evaluated by physical lineage,
  and both replacement spans keep the original lineage;
* the durable migration journal and registry make an interrupted migration
  recoverable: reopening v1 state finishes or rolls back deterministically,
  and the original span plus every plan/claim mapping stay traceable.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Mapping

from ..codec import append_jsonl, atomic_write_json, read_json, read_jsonl
from ..errors import (
    MigrationError,
    SplitPreconditionFailed,
    ValidationError,
)
from ..fiber import (
    SpanSplit,
    Topology,
    apply_span_split,
    split_identity,
)
from ..impairment import BudgetPolicy, evaluate_path, evaluate_section
from ..routing import LightpathPlan, PlanSection
from ..spectrum import Claim, ClaimPhase, SpectrumState


MIGRATION_FORMAT = "opticrange-span-migration-v1"


@dataclass(frozen=True, slots=True)
class PlanMigration:
    service_id: str
    generation: int
    role: str
    old_plan_identity: str
    new_plan_identity: str
    old_span_ids: tuple[str, ...]
    new_span_ids: tuple[str, ...]
    feasible: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "service_id": self.service_id,
            "generation": self.generation,
            "role": self.role,
            "old_plan_identity": self.old_plan_identity,
            "new_plan_identity": self.new_plan_identity,
            "old_span_ids": list(self.old_span_ids),
            "new_span_ids": list(self.new_span_ids),
            "feasible": self.feasible,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "PlanMigration":
        return cls(
            service_id=str(raw["service_id"]),
            generation=int(raw["generation"]),
            role=str(raw["role"]),
            old_plan_identity=str(raw["old_plan_identity"]),
            new_plan_identity=str(raw["new_plan_identity"]),
            old_span_ids=tuple(str(item) for item in raw["old_span_ids"]),
            new_span_ids=tuple(str(item) for item in raw["new_span_ids"]),
            feasible=bool(raw["feasible"]),
        )


@dataclass(frozen=True, slots=True)
class ClaimMigration:
    owner: str
    generation: int
    role: str
    old_span_id: str
    new_span_ids: tuple[str, str]
    occupied: tuple[int, int]
    payload: tuple[int, int]
    source_transaction_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "owner": self.owner,
            "generation": self.generation,
            "role": self.role,
            "old_span_id": self.old_span_id,
            "new_span_ids": list(self.new_span_ids),
            "occupied": list(self.occupied),
            "payload": list(self.payload),
            "source_transaction_id": self.source_transaction_id,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "ClaimMigration":
        return cls(
            owner=str(raw["owner"]),
            generation=int(raw["generation"]),
            role=str(raw["role"]),
            old_span_id=str(raw["old_span_id"]),
            new_span_ids=(str(raw["new_span_ids"][0]), str(raw["new_span_ids"][1])),
            occupied=(int(raw["occupied"][0]), int(raw["occupied"][1])),
            payload=(int(raw["payload"][0]), int(raw["payload"][1])),
            source_transaction_id=str(raw["source_transaction_id"]),
        )


@dataclass(frozen=True)
class SpanMigrationRecord:
    """Durable, traceable record of one completed span split migration."""

    migration_id: str
    split: SpanSplit
    lineage: str
    before_topology_revision: int
    after_topology_revision: int
    retired_span: dict[str, object]
    first_span: dict[str, object]
    second_span: dict[str, object]
    plans: tuple[PlanMigration, ...]
    claims: tuple[ClaimMigration, ...]
    commit_sequence: int

    def to_dict(self) -> dict[str, object]:
        return {
            "format": MIGRATION_FORMAT,
            "migration_id": self.migration_id,
            "split": self.split.to_dict(),
            "lineage": self.lineage,
            "before_topology_revision": self.before_topology_revision,
            "after_topology_revision": self.after_topology_revision,
            "retired_span": self.retired_span,
            "first_span": self.first_span,
            "second_span": self.second_span,
            "plans": [item.to_dict() for item in self.plans],
            "claims": [item.to_dict() for item in self.claims],
            "commit_sequence": self.commit_sequence,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, object]) -> "SpanMigrationRecord":
        if raw.get("format") != MIGRATION_FORMAT:
            raise ValidationError("unsupported span migration record format")
        return cls(
            migration_id=str(raw["migration_id"]),
            split=SpanSplit.from_dict(raw["split"]),
            lineage=str(raw["lineage"]),
            before_topology_revision=int(raw["before_topology_revision"]),
            after_topology_revision=int(raw["after_topology_revision"]),
            retired_span=dict(raw["retired_span"]),
            first_span=dict(raw["first_span"]),
            second_span=dict(raw["second_span"]),
            plans=tuple(PlanMigration.from_dict(item) for item in raw.get("plans", [])),
            claims=tuple(ClaimMigration.from_dict(item) for item in raw.get("claims", [])),
            commit_sequence=int(raw["commit_sequence"]),
        )


# ---------------------------------------------------------------------------
# Pure rewriting helpers (no I/O, no durable side effects)
# ---------------------------------------------------------------------------


def rewrite_span_sequence(
    span_ids: Iterable[str], split: SpanSplit
) -> tuple[str, ...]:
    rewritten: list[str] = []
    for span_id in span_ids:
        if span_id == split.span_id:
            rewritten.extend(split.new_span_ids)
        else:
            rewritten.append(span_id)
    return tuple(rewritten)


def migrate_plan(
    plan: LightpathPlan,
    split: SpanSplit,
    after_topology: Topology,
    budget: BudgetPolicy,
) -> LightpathPlan:
    """Rewrite one plan, recomputing every transparent-section proof.

    Slot intervals, regeneration boundaries, demand and pinned resource
    identities are preserved; only the span sequence and its derived proof
    change.  A ``BudgetExceeded``/validation failure propagates to the caller,
    which rejects the whole migration before touching durable state.
    """

    if split.span_id not in plan.span_ids:
        return plan
    new_sections: list[PlanSection] = []
    new_path: tuple[str, ...] = ()
    for section in plan.sections:
        section_spans = rewrite_span_sequence(section.span_ids, split)
        new_path += section_spans
        section_spans_objects = tuple(after_topology.spans[item] for item in section_spans)
        section_proof = evaluate_section(section_spans_objects, budget)
        if not section_proof.feasible:
            raise SplitPreconditionFailed(
                f"loss recomputation rejected migrated section "
                f"{section.source}->{section.target}: {', '.join(section_proof.reasons)}"
            )
        new_sections.append(
            replace(
                section,
                span_ids=section_spans,
                proof=section_proof,
            )
        )
    full_proof = evaluate_path(
        after_topology,
        new_path,
        budget,
        plan.regeneration_nodes,
    )
    if not full_proof.feasible:
        raise SplitPreconditionFailed("loss recomputation rejected the migrated lightpath")
    node_ids = after_topology.span_path_nodes(new_path)
    explanation = plan.explanation + (
        f"span {split.span_id} migrated to serial spans "
        f"{split.first_span_id},{split.second_span_id} under lineage {after_topology.spans[split.first_span_id].lineage}",
    )
    return replace(
        plan,
        span_ids=new_path,
        node_ids=node_ids,
        sections=tuple(new_sections),
        proof=full_proof,
        explanation=explanation,
    )


def migrate_spectrum_claims(
    claims: Iterable[Claim], split: SpanSplit
) -> tuple[tuple[Claim, ...], tuple[ClaimMigration, ...]]:
    """Replace each committed claim on the retired span with two owned claims.

    Owner, generation, role and exact occupied/payload slot ranges are
    preserved on both replacement spans, so occupancy moves without loss or
    duplication.  Prepared (uncommitted) claims cannot belong to a stable
    state and are rejected.
    """

    next_claims: list[Claim] = []
    migrations: list[ClaimMigration] = []
    for claim in claims:
        if claim.span_id != split.span_id:
            next_claims.append(claim)
            continue
        if claim.phase is not ClaimPhase.COMMITTED:
            raise MigrationError(
                f"cannot migrate prepared claim of {claim.owner} on {split.span_id}; "
                "recover the open transaction first"
            )
        for new_span_id in split.new_span_ids:
            next_claims.append(
                Claim(
                    new_span_id,
                    claim.occupied,
                    claim.payload,
                    claim.owner,
                    claim.generation,
                    claim.transaction_id,
                    ClaimPhase.COMMITTED,
                    claim.role,
                )
            )
        migrations.append(
            ClaimMigration(
                claim.owner,
                claim.generation,
                claim.role,
                split.span_id,
                split.new_span_ids,
                (claim.occupied.start, claim.occupied.end),
                (claim.payload.start, claim.payload.end),
                claim.transaction_id,
            )
        )
    return tuple(next_claims), tuple(migrations)


def verify_band_coverage_for_claims(
    claims: Iterable[Claim],
    split: SpanSplit,
    after_topology: Topology,
) -> None:
    """Ensure every migrated occupied interval is supported by both new spans."""

    for claim in claims:
        if claim.span_id != split.span_id:
            continue
        for new_span_id in split.new_span_ids:
            span = after_topology.spans[new_span_id]
            if not span.supports(claim.occupied.start, claim.occupied.end):
                raise SplitPreconditionFailed(
                    f"replacement span {new_span_id} does not cover occupied slots "
                    f"{claim.occupied} owned by {claim.owner}"
                )


# ---------------------------------------------------------------------------
# Durable manager
# ---------------------------------------------------------------------------


class MigrationStore:
    REGISTRY = "span-migrations-v1.jsonl"
    PREPARED = "span-migration-prepared-v1.json"
    TOPOLOGY = "topology-v1.json"

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @property
    def registry_path(self) -> Path:
        return self.root / self.REGISTRY

    @property
    def prepared_path(self) -> Path:
        return self.root / self.PREPARED

    @property
    def topology_path(self) -> Path:
        return self.root / self.TOPOLOGY

    def append_registry(self, record: SpanMigrationRecord) -> None:
        append_jsonl(self.registry_path, record.to_dict())

    def read_registry(self) -> list[SpanMigrationRecord]:
        if not self.registry_path.exists():
            return []
        records: list[SpanMigrationRecord] = []
        for raw in read_jsonl(self.registry_path):
            records.append(SpanMigrationRecord.from_dict(raw))
        return records

    def write_prepared(self, payload: Mapping[str, object]) -> None:
        atomic_write_json(self.prepared_path, payload)

    def read_prepared(self) -> dict[str, object] | None:
        if not self.prepared_path.exists():
            return None
        raw = read_json(self.prepared_path)
        if not isinstance(raw, Mapping):
            raise MigrationError("prepared migration document is not an object")
        return dict(raw)

    def clear_prepared(self) -> None:
        if self.prepared_path.exists():
            self.prepared_path.unlink()

    def write_topology(self, topology: Topology) -> None:
        atomic_write_json(self.topology_path, topology.to_dict())

    def read_topology(self) -> Topology | None:
        if not self.topology_path.exists():
            return None
        raw = read_json(self.topology_path)
        return Topology.from_dict(raw)


@dataclass(frozen=True)
class MigrationReceipt:
    migration_id: str
    lineage: str
    retired_span_id: str
    new_span_ids: tuple[str, str]
    before_topology_revision: int
    after_topology_revision: int
    migrated_services: tuple[str, ...]
    migrated_claims: int
    commit_sequence: int
    replayed: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "format": MIGRATION_FORMAT,
            "migration_id": self.migration_id,
            "lineage": self.lineage,
            "retired_span_id": self.retired_span_id,
            "new_span_ids": list(self.new_span_ids),
            "before_topology_revision": self.before_topology_revision,
            "after_topology_revision": self.after_topology_revision,
            "migrated_services": list(self.migrated_services),
            "migrated_claims": self.migrated_claims,
            "commit_sequence": self.commit_sequence,
            "replayed": self.replayed,
        }


Failpoint = Callable[[str, str], None]


class SpanMigrationManager:
    """Coordinate topology, plans and spectrum through one durable migration."""

    def __init__(self, ledger: object, *, failpoint: Failpoint | None = None) -> None:
        self.ledger = ledger
        self._failpoint = failpoint
        state_dir = getattr(ledger, "_store", None)
        root = getattr(state_dir, "root", None)
        self.store = MigrationStore(root) if root is not None else None

    # -- helpers -----------------------------------------------------------

    def _event(self, transaction_id: str, stage: str, **fields: object) -> None:
        self.ledger._event(transaction_id, stage, kind="span_split", **fields)
        if self._failpoint is not None:
            self._failpoint(stage, transaction_id)

    def _persist(self) -> None:
        self.ledger._persist()

    # -- main entry point --------------------------------------------------

    def split_span(self, split: SpanSplit) -> MigrationReceipt:
        ledger = self.ledger
        migration_id = "mig-" + split_identity(split)
        if self.store is not None:
            for record in self.store.read_registry():
                if record.migration_id == migration_id:
                    return self._replay_receipt(record)
                if record.split.span_id == split.span_id:
                    raise MigrationError(
                        f"span {split.span_id} was already migrated by {record.migration_id}"
                    )
            # An earlier identical attempt that crashed before its prepared
            # payload must be aborted in the journal before retrying, otherwise
            # the deterministic migration id would collide.
            for prior_id, stages in self._journal_migrations().items():
                if prior_id == migration_id and stages[-1] not in {
                    "migration_committed",
                    "migration_recovered",
                }:
                    raise MigrationError(
                        f"migration {migration_id} has an unresolved interrupted attempt; "
                        "reopen the state directory to recover it first"
                    )
        if split.span_id not in ledger.topology.spans:
            raise SplitPreconditionFailed(
                f"cannot split unknown or already-retired span {split.span_id}"
            )

        topology = ledger.topology
        budget = ledger.budget
        result = apply_span_split(topology, split)
        after_topology = result.after_topology

        active_records = tuple(record for record in ledger.records if record.active)
        verify_band_coverage_for_claims(
            ledger.spectrum.snapshot().claims, split, after_topology
        )

        # Rewrite every affected plan, proving loss feasibility up front.
        rewritten_entries: list[dict[str, object]] = []
        for record in active_records:
            for plan in record.plans:
                if split.span_id not in plan.span_ids:
                    continue
                new_plan = migrate_plan(plan, split, after_topology, budget)
                rewritten_entries.append(
                    {
                        "service_id": record.service_id,
                        "generation": record.generation,
                        "plan": new_plan,
                        "migration": PlanMigration(
                            record.service_id,
                            record.generation,
                            plan.role,
                            plan.identity,
                            new_plan.identity,
                            plan.span_ids,
                            new_plan.span_ids,
                            True,
                        ),
                    }
                )
        rewritten_entries.sort(
            key=lambda item: (str(item["service_id"]), int(item["generation"]), str(item["plan"].role))
        )

        # Rewrite spectrum ownership one-for-one.
        new_claims, claim_migrations = migrate_spectrum_claims(
            ledger.spectrum.snapshot().claims, split
        )

        self._event(
            migration_id,
            "migration_intent",
            span_id=split.span_id,
            new_span_ids=list(split.new_span_ids),
            lineage=result.lineage,
        )

        prepared_payload = {
            "format": "opticrange-span-migration-prepared-v1",
            "migration_id": migration_id,
            "split": split.to_dict(),
            "after_topology": after_topology.to_dict(),
            "retired_span": topology.spans[split.span_id].to_dict(),
            "first_span": result.first_span.to_dict(),
            "second_span": result.second_span.to_dict(),
            "lineage": result.lineage,
            "before_topology_revision": result.change.before_revision,
            "after_topology_revision": result.change.after_revision,
            "rewritten_plans": [
                {
                    "service_id": entry["service_id"],
                    "generation": entry["generation"],
                    "plan": entry["plan"].to_dict(),
                    "migration": entry["migration"].to_dict(),
                }
                for entry in rewritten_entries
            ],
            "claims": [item.to_dict() for item in new_claims],
            "claim_migrations": [item.to_dict() for item in claim_migrations],
        }
        if self.store is not None:
            self.store.write_prepared(prepared_payload)
            self.store.write_topology(after_topology)
        self._event(migration_id, "migration_prepared", plans=len(rewritten_entries))

        return self._commit_prepared(prepared_payload, replayed=False)

    def _commit_prepared(
        self, payload: Mapping[str, object], *, replayed: bool
    ) -> MigrationReceipt:
        ledger = self.ledger
        migration_id = str(payload["migration_id"])
        split = SpanSplit.from_dict(payload["split"])

        # Install the new topology and rewritten resources in-memory.
        self._install_prepared_state(payload)

        plan_migrations = self._collect_plan_migrations(payload)
        claim_migrations = tuple(
            ClaimMigration.from_dict(item) for item in payload["claim_migrations"]
        )

        # Determine the commit sequence up front and persist the registry
        # record *before* the terminal journal event.  A crash in this window
        # therefore always leaves the registry as the recovery authority; the
        # closing event is re-emitted idempotently on reopen if it was lost.
        ledger.revision += 1
        commit_sequence = ledger.sequence + 1
        registry_record = SpanMigrationRecord(
            migration_id=migration_id,
            split=split,
            lineage=str(payload["lineage"]),
            before_topology_revision=int(payload["before_topology_revision"]),
            after_topology_revision=int(payload["after_topology_revision"]),
            retired_span=dict(payload["retired_span"]),
            first_span=dict(payload["first_span"]),
            second_span=dict(payload["second_span"]),
            plans=tuple(sorted(plan_migrations, key=lambda item: (item.service_id, item.role))),
            claims=tuple(
                sorted(claim_migrations, key=lambda item: (item.owner, item.role))
            ),
            commit_sequence=commit_sequence,
        )
        if self.store is not None:
            self.store.append_registry(registry_record)
        self._event(
            migration_id,
            "migration_committed",
            ledger_revision=ledger.revision,
            commit_sequence=commit_sequence,
        )
        self._persist()
        if self.store is not None:
            self.store.clear_prepared()

        return MigrationReceipt(
            migration_id=migration_id,
            lineage=registry_record.lineage,
            retired_span_id=split.span_id,
            new_span_ids=split.new_span_ids,
            before_topology_revision=registry_record.before_topology_revision,
            after_topology_revision=registry_record.after_topology_revision,
            migrated_services=tuple(
                sorted({item.service_id for item in plan_migrations})
            ),
            migrated_claims=len(claim_migrations),
            commit_sequence=commit_sequence,
            replayed=replayed,
        )

    @staticmethod
    def _collect_plan_migrations(payload: Mapping[str, object]) -> list[PlanMigration]:
        return [PlanMigration.from_dict(item["migration"]) for item in payload["rewritten_plans"]]

    def _install_prepared_state(self, payload: Mapping[str, object]) -> None:
        """Idempotently install the migrated topology, claims and plans."""

        ledger = self.ledger
        after_topology = Topology.from_dict(payload["after_topology"])
        new_claims = tuple(Claim.from_dict(item) for item in payload["claims"])
        split = SpanSplit.from_dict(payload["split"])

        # The spectrum snapshot is the authoritative migration marker: claims
        # still referencing the retired span mean the resource move has not
        # been applied to this snapshot yet.
        claims_pending = any(
            claim.span_id == split.span_id for claim in ledger.spectrum.snapshot().claims
        )
        ledger.replace_topology(after_topology)
        if claims_pending:
            ledger.spectrum = SpectrumState(
                ledger.spectrum.grid, new_claims, ledger.spectrum.revision + 1
            )

        rewritten = {
            (str(item["service_id"]), int(item["generation"])): {}
            for item in payload["rewritten_plans"]
        }
        for item in payload["rewritten_plans"]:
            key = (str(item["service_id"]), int(item["generation"]))
            plan = LightpathPlan.from_dict(item["plan"])
            rewritten[key][plan.role] = plan

        for key, roles in rewritten.items():
            record = ledger._records.get(key)
            if record is None or not record.active:
                continue
            if split.span_id not in record.working.span_ids and (
                record.protection is None or split.span_id not in record.protection.span_ids
            ):
                # Already rewritten during an earlier recovery pass.
                continue
            working = roles.get("working", record.working)
            protection = roles.get("protection", record.protection)
            ledger._records[key] = replace(record, working=working, protection=protection)

    def _replay_receipt(self, record: SpanMigrationRecord) -> MigrationReceipt:
        return MigrationReceipt(
            migration_id=record.migration_id,
            lineage=record.lineage,
            retired_span_id=record.split.span_id,
            new_span_ids=record.split.new_span_ids,
            before_topology_revision=record.before_topology_revision,
            after_topology_revision=record.after_topology_revision,
            migrated_services=tuple(sorted({item.service_id for item in record.plans})),
            migrated_claims=len(record.claims),
            commit_sequence=record.commit_sequence,
            replayed=True,
        )

    # -- recovery ----------------------------------------------------------

    def _journal_migrations(self) -> dict[str, list[str]]:
        if self.store is None:
            return {}
        store = self.ledger._store
        stages: dict[str, list[str]] = {}
        for event in store.events():
            if event.get("kind") != "span_split":
                continue
            stages.setdefault(str(event.get("transaction_id", "")), []).append(
                str(event.get("stage", ""))
            )
        return stages

    def recover(self) -> tuple[str, ...]:
        """Finish or roll back an interrupted migration on state reopen.

        A prepared migration whose commit never landed is resumed from its
        durable prepared document; the snapshot holds either the old or the
        new ownership, never both, so no slot is lost or double occupied.
        A migration that crashed after writing its intent but before the
        prepared document is aborted and its journal history closed.
        """

        if self.store is None:
            return ()
        recovered: list[str] = []
        committed_ids = {item.migration_id for item in self.store.read_registry()}
        prepared = self.store.read_prepared()
        prepared_id = str(prepared["migration_id"]) if prepared is not None else None

        for migration_id, stages in self._journal_migrations().items():
            terminal = stages[-1] if stages else None
            if terminal in {"migration_recovered", "migration_aborted"}:
                continue
            if migration_id in committed_ids:
                # The registry commit is durable.  If the process died before
                # the snapshot/topology/clear-prepared work finished, finish
                # that idempotent reconciliation now, then close the history.
                if prepared is not None and migration_id == prepared_id:
                    stored_topology = self.store.read_topology()
                    if stored_topology is not None:
                        self.ledger.replace_topology(stored_topology)
                    self._install_prepared_state(prepared)
                    self._persist()
                    self.store.clear_prepared()
                if terminal != "migration_committed":
                    self._event(migration_id, "migration_recovered")
                recovered.append(migration_id)
                continue
            if prepared is not None and migration_id == prepared_id:
                stored_topology = self.store.read_topology()
                if stored_topology is not None:
                    self.ledger.replace_topology(stored_topology)
                receipt = self._commit_prepared(prepared, replayed=True)
                recovered.append(receipt.migration_id)
                continue
            # Intent (or prepared event) survived without a durable payload:
            # nothing changed in the snapshot, so close the history as aborted.
            self._event(migration_id, "migration_aborted")
            recovered.append(migration_id)
        return tuple(recovered)

    def migrations(self) -> tuple[SpanMigrationRecord, ...]:
        if self.store is None:
            return ()
        return tuple(self.store.read_registry())

    def trace_span(self, span_id: str) -> dict[str, object]:
        """Return the full split chain that produced or retired a span id."""

        migrations = self.migrations()
        produced = [item for item in migrations if span_id in item.split.new_span_ids]
        retired = [item for item in migrations if item.split.span_id == span_id]
        return {
            "span_id": span_id,
            "lineage": next(
                (item.lineage for item in [*produced, *retired]),
                None,
            ),
            "retired_by": [item.migration_id for item in retired],
            "produced_by": [item.migration_id for item in produced],
            "history": [item.to_dict() for item in [*retired, *produced]],
        }
