# OpticRange

OpticRange is an offline planner for an optical transport network that you own. It models directed fiber spans, flex-grid spectrum, optical loss, finite regenerator pools, committed lightpaths and primary/backup relationships. It never connects to or configures a device.

The planner exposes four complete workflows:

- find a route whose payload and guard bands use one continuous slot interval on every span;
- split a route at capable nodes when transparent reach is exceeded and permit a new interval after regeneration;
- reserve a link- or SRLG-disjoint primary/backup pair in one transaction;
- audit existing lightpaths after topology, spectrum, loss-model or regenerator changes.

It also performs an atomic **maintenance span split**: when a physical fiber in
service is cut into two serial segments, both replacement spans keep the same
`physical_lineage`, every committed lightpath and spectrum claim on the retired
span is migrated to the two new spans, and the move is durable and recoverable.

All decisions are deterministic. A plan records the exact topology, spectrum, impairment and inventory revisions used to create it. The reservation layer rejects a stale plan instead of silently committing it against changed resources. Spectrum claims have owners, generations and transaction phases, so replayed release messages cannot erase a newer incarnation of a service.

## Quick start

Python 3.11 or newer is sufficient; the runtime has no third-party dependency.

```sh
python -m unittest discover -s tests -v
python -m opticrange validate examples/diamond-v1.json
python -m opticrange run examples/continuous-v1.json --state var/demo-state
python -m opticrange run examples/protected-v1.json --state var/protected-state
python -m opticrange audit examples/change-audit-v1.json --state var/protected-state
```

`run` prints a JSON receipt containing the chosen fiber path, slot intervals, per-section loss proof, regenerator use and committed resource generation. Repeating the same request ID returns the existing receipt when the demand is identical; reusing the ID for different content is rejected.

## Input model

A topology document contains `nodes`, directed `spans`, a grid and optional regenerator pools. Span IDs are stable identities. Parallel spans are valid. A span has length, attenuation, connector and amplifier contributions, capacity bands and zero or more SRLG identifiers. Reverse direction is a different span with its own loss and availability.

Slots use half-open intervals `[start, end)`. A payload of width `w` with guard `g` occupies `w + 2g` slots, while the returned payload interval excludes the guards. Adjacent allocations are valid only when their occupied intervals do not overlap. Reserved grid bands participate in every free-space calculation.

Transparent sections are checked independently. Loss is recomputed from the pinned topology and the selected impairment-policy version; a saved aggregate is evidence, not authority. At a regeneration boundary the signal may change slots, but payload width remains constant and the selected node must have an available regenerator of the requested capability.

## State and recovery

The state directory contains a v1 JSON snapshot plus an append-only JSONL transaction journal. Snapshot replacement is atomic. A transaction first writes its intent, prepares spectrum and regenerators, writes the prepared record, then commits both resources and the ledger. Recovery rolls back an intent or prepared transaction lacking a commit record, and replays committed receipts idempotently. A deterministic failpoint can pause after each durable boundary for controlled local testing.

`opticrange inspect STATE` prints reservations, resource owners, regenerators and journal boundaries. `opticrange audit` never mutates state unless `--apply-repair` is supplied together with the audit's exact precondition revision.

## Maintenance span split and migration

A maintenance event divides one occupied fiber span into two serial spans. The
split is accepted only when all preconditions hold for *every* committed
lightpath on the retired span:

- **endpoint continuity** — the replacement spans chain `source -> maintenance
  node -> target` with new, non-colliding span identities;
- **band coverage** — each replacement span's `slot_bands` cover every band the
  retired span offered, so each occupied/payload interval stays supported;
- **loss recomputation** — every transparent-section proof is recomputed from
  the pinned topology and budget policy, and the serial replacement must not
  recompute to a higher raw loss than the original segment.

If any precondition fails, nothing is mutated. On success the migration is all
or nothing. Spectrum ownership (owner, generation, role, occupied and payload
ranges) moves one-for-one onto both replacement spans, so a frequency slot is
never lost or double occupied. Both new spans carry the original
`physical_lineage`, therefore primary/backup isolation continues to be judged
by lineage exactly as before the cut. Regeneration boundaries and per-section
intervals are preserved; only the span sequence and its derived proofs change.

The migration writes `migration_intent`, `migration_prepared` and
`migration_committed` journal events around an atomic snapshot replacement, a
durable prepared document, the current topology and an append-only migration
registry (`span-migrations-v1.jsonl`). Reopening v1 state after an interruption
resumes a prepared migration or closes an orphaned intent, in both cases
converging to exactly one ownership state. The registry retains the retired
span definition, both replacement spans and the old/new plan and claim mapping
for every service, so `migration_trace` and `inspect` can still reconstruct the
original segment and the migration result. Repeating the identical split
request returns the existing receipt; splitting an already-retired span id is
rejected.

## Packages

| Package | Responsibility |
| --- | --- |
| `fiber` | directed topology, revisions, SRLGs, path enumeration, topology change sets and lineage-preserving span splits |
| `spectrum` | grids, half-open intervals, claims, conflict explanations and free-range indexes |
| `impairment` | loss/OSNR policy, transparent-section proofs and regenerator inventory |
| `routing` | continuity search, regenerated search, disjoint pairs and deterministic explanations |
| `reservation` | stale-plan validation, journaling, atomic resource commit, release, recovery and durable span-split migration |
| `audit` | impact indexing, occupancy reconciliation, budget recheck and guarded repair plans |

## Verification workloads

The native test suite includes direct positive and negative cases for all workflows. `scripts/benchmark.py` builds a deterministic sparse topology and fragmented grid, then reports candidate paths, interval scans and elapsed time. It also runs an independent small-instance enumerator; performance numbers are reported only when the optimized result matches the reference result.

The examples use documentation node names and synthetic spans. They are safe to run on a developer machine or in an isolated container.
