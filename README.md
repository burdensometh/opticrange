# OpticRange

OpticRange is an offline planner for an optical transport network that you own. It models directed fiber spans, flex-grid spectrum, optical loss, finite regenerator pools, committed lightpaths and primary/backup relationships. It never connects to or configures a device.

The planner exposes four complete workflows:

- find a route whose payload and guard bands use one continuous slot interval on every span;
- split a route at capable nodes when transparent reach is exceeded and permit a new interval after regeneration;
- reserve a link- or SRLG-disjoint primary/backup pair in one transaction;
- audit existing lightpaths after topology, spectrum, loss-model or regenerator changes.

It also implements **shared protection groups**: backup paths whose working paths are endangered by mutually exclusive failure risks may share the same flex-grid slot capacity, while every working path and any backup that could activate simultaneously keeps an exclusive interval.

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

## Shared protection groups

A standby lightpath only carries traffic after the working path it protects fails. When the working paths of two services are endangered by disjoint sets of risks, their backups can never be needed at the same moment, so their backup claims may overlap on the same slot interval. OpticRange stores the **trigger risk set** of every protected service at commit time and enforces three rules:

1. **Working paths stay exclusive.** A backup may never overlap a working claim, and backups with intersecting trigger risk sets (which could activate together) also keep exclusive capacity.
2. **Overlap requires disjoint triggers and compatible budgets.** Two protection claims overlap only when their trigger risk sets are pairwise disjoint *and* they use the identical occupied interval with identical payload width. Any other overlap is rejected with a `shared_protection_conflict` whose evidence names the blocking service, its generation, the span and range, the intersecting or incompatible risk/budget, and the candidate's own trigger risks.
3. **Failure activation is atomic.** `activate_failure` selects the actual occupier of every shared interval in one decision. If a single failure event triggers two backups that contend for the same slot, exactly one wins deterministically and the loser is reported as blocked, citing the blocking service and the failure risks that made the demands simultaneous. `clear_failure` returns the network to the standby state; both decisions are journaled (`protection_activated` / `protection_cleared`) and restored from the snapshot after a restart. Reservations cannot change while an activation is in effect.

Trigger risks use the same identifiers as the topology: `span:<id>`, `lineage:<physical-lineage>` and `srlg:<name>`. The planner prefers reusing an existing compatible standby interval over consuming new free slots, so protected services genuinely collapse onto shared capacity.

## State and recovery

The state directory contains a v1 JSON snapshot plus an append-only JSONL transaction journal. Snapshot replacement is atomic. A transaction first writes its intent, prepares spectrum and regenerators, writes the prepared record, then commits both resources and the ledger. Recovery rolls back an intent or prepared transaction lacking a commit record, and replays committed receipts idempotently. A deterministic failpoint can pause after each durable boundary for controlled local testing.

`opticrange inspect STATE` prints reservations, resource owners, regenerators and journal boundaries. `opticrange audit` never mutates state unless `--apply-repair` is supplied together with the audit's exact precondition revision.

## Packages

| Package | Responsibility |
| --- | --- |
| `fiber` | directed topology, revisions, SRLGs, path enumeration and topology change sets |
| `spectrum` | grids, half-open intervals, claims, conflict explanations and free-range indexes |
| `impairment` | loss/OSNR policy, transparent-section proofs and regenerator inventory |
| `routing` | continuity search, regenerated search, disjoint pairs and deterministic explanations |
| `reservation` | stale-plan validation, journaling, atomic resource commit, release and recovery |
| `protection` | trigger-risk sharing admission, atomic failure activation and blocking evidence |
| `audit` | impact indexing, occupancy reconciliation, budget recheck and guarded repair plans |

## Verification workloads

The native test suite includes direct positive and negative cases for all workflows. `scripts/benchmark.py` builds a deterministic sparse topology and fragmented grid, then reports candidate paths, interval scans and elapsed time. It also runs an independent small-instance enumerator; performance numbers are reported only when the optimized result matches the reference result.

The examples use documentation node names and synthetic spans. They are safe to run on a developer machine or in an isolated container.
