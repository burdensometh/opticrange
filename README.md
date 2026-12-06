# OpticRange

OpticRange is an offline planner for an optical transport network that you own. It models directed fiber spans, flex-grid spectrum, optical loss, finite regenerator pools, committed lightpaths and primary/backup relationships. It never connects to or configures a device.

The planner exposes four complete workflows:

- find a route whose payload and guard bands use one continuous slot interval on every span;
- split a route at capable nodes when transparent reach is exceeded and permit a new interval after regeneration;
- reserve a link- or SRLG-disjoint primary/backup pair in one transaction;
- audit existing lightpaths after topology, spectrum, loss-model or regenerator changes.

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

The regenerator inventory maps each node to generic unit capacities keyed by capability and, optionally, to named conversion channels that declare the input and output frequency bands they bridge together with a simultaneous-conversion capacity. Both are revisioned resources whose exact identity is pinned into every plan.

Slots use half-open intervals `[start, end)`. A payload of width `w` with guard `g` occupies `w + 2g` slots, while the returned payload interval excludes the guards. Adjacent allocations are valid only when their occupied intervals do not overlap. Reserved grid bands participate in every free-space calculation.

Transparent sections are checked independently. Loss is recomputed from the pinned topology and the selected impairment-policy version; a saved aggregate is evidence, not authority. At a regeneration boundary the signal may change slots, but payload width remains constant and the selected node must have an available regenerator of the requested capability.

### Regeneration bands and conversion channels

Not every regenerator can translate between arbitrary frequency bands. The regenerator inventory therefore describes two resource kinds per node:

- **generic units**, keyed by capability. These are pass-through devices: they can terminate and re-emit a section only while the signal keeps the same occupied slot interval;
- **conversion channels**, each declaring an `input_band`, an `output_band`, a capability and a simultaneous-conversion `capacity`. A frequency change at a boundary is allowed only when a channel's input band contains the incoming section interval and its output band contains the outgoing section interval.

Segment planning enforces this per boundary: a split is accepted only when the boundary device supports the exact input/output slot pair of the adjacent sections. Same-frequency pass-through still uses any compatible generic unit, so inventories without conversion channels keep their legacy behaviour for transparent boundaries. The plan records the concrete `RegeneratorAssignment` (generic unit or named channel with both bands) at every boundary.

Reservation and rollback deduct the specific resource: a conversion claim carries the channel id and both bands, and channel capacity is accounted independently of the generic pool. Releasing or aborting a transaction returns exactly the channels it held. Failures are reported as two distinct classes — `conversion_band_unsupported` when no declared channel bridges the required bands, and `regenerator_unavailable` when a band-compatible channel exists but its simultaneous capacity is exhausted. Audits surface the same distinction through the `regenerator_band_unsupported` and `regenerator_capacity_exhausted` findings.

## State and recovery

The state directory contains a v1 JSON snapshot plus an append-only JSONL transaction journal. Snapshot replacement is atomic. A transaction first writes its intent, prepares spectrum and regenerators, writes the prepared record, then commits both resources and the ledger. Recovery rolls back an intent or prepared transaction lacking a commit record, and replays committed receipts idempotently. A deterministic failpoint can pause after each durable boundary for controlled local testing.

`opticrange inspect STATE` prints reservations, resource owners, regenerators and journal boundaries. `opticrange audit` never mutates state unless `--apply-repair` is supplied together with the audit's exact precondition revision.

## Packages

| Package | Responsibility |
| --- | --- |
| `fiber` | directed topology, revisions, SRLGs, path enumeration and topology change sets |
| `spectrum` | grids, half-open intervals, claims, conflict explanations and free-range indexes |
| `impairment` | loss/OSNR policy, transparent-section proofs and band-aware regenerator inventory with conversion channels |
| `routing` | continuity search, regenerated search, disjoint pairs and deterministic explanations |
| `reservation` | stale-plan validation, journaling, atomic resource commit, release and recovery |
| `audit` | impact indexing, occupancy reconciliation, budget recheck and guarded repair plans |

## Verification workloads

The native test suite includes direct positive and negative cases for all workflows. `scripts/benchmark.py` builds a deterministic sparse topology and fragmented grid, then reports candidate paths, interval scans and elapsed time. It also runs an independent small-instance enumerator; performance numbers are reported only when the optimized result matches the reference result.

The examples use documentation node names and synthetic spans. They are safe to run on a developer machine or in an isolated container.
