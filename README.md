# OpticRange

OpticRange is an offline planner for an optical transport network that you own. It models directed fiber spans, flex-grid spectrum, optical loss, finite regenerator pools, committed lightpaths and primary/backup relationships. It never connects to or configures a device.

The planner exposes four complete workflows:

- find a route whose payload and guard bands use one continuous slot interval on every span;
- split a route at capable nodes when transparent reach is exceeded and permit a new interval after regeneration;
- reserve a link- or SRLG-disjoint primary/backup pair in one transaction;
- audit existing lightpaths after topology, spectrum, loss-model or regenerator changes.

It also provides a fifth workflow, **make-before-break spectrum
defragmentation** (`opticrange.migration`, `opticrange defrag`): it compacts the
committed occupancy so a large-bandwidth lightpath blocked by fragmentation can
be admitted, without interrupting any live service.

All decisions are deterministic. A plan records the exact topology, spectrum, impairment and inventory revisions used to create it. The reservation layer rejects a stale plan instead of silently committing it against changed resources. Spectrum claims have owners, generations and transaction phases, so replayed release messages cannot erase a newer incarnation of a service.

## Quick start

Python 3.11 or newer is sufficient; the runtime has no third-party dependency.

```sh
python -m unittest discover -s tests -v
python -m opticrange validate examples/diamond-v1.json
python -m opticrange run examples/continuous-v1.json --state var/demo-state
python -m opticrange run examples/protected-v1.json --state var/protected-state
python -m opticrange audit examples/change-audit-v1.json --state var/protected-state
python scripts/defrag_demo.py
```

`run` prints a JSON receipt containing the chosen fiber path, slot intervals, per-section loss proof, regenerator use and committed resource generation. Repeating the same request ID returns the existing receipt when the demand is identical; reusing the ID for different content is rejected.

## Input model

A topology document contains `nodes`, directed `spans`, a grid and optional regenerator pools. Span IDs are stable identities. Parallel spans are valid. A span has length, attenuation, connector and amplifier contributions, capacity bands and zero or more SRLG identifiers. Reverse direction is a different span with its own loss and availability.

Slots use half-open intervals `[start, end)`. A payload of width `w` with guard `g` occupies `w + 2g` slots, while the returned payload interval excludes the guards. Adjacent allocations are valid only when their occupied intervals do not overlap. Reserved grid bands participate in every free-space calculation.

Transparent sections are checked independently. Loss is recomputed from the pinned topology and the selected impairment-policy version; a saved aggregate is evidence, not authority. At a regeneration boundary the signal may change slots, but payload width remains constant and the selected node must have an available regenerator of the requested capability.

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
| `audit` | impact indexing, occupancy reconciliation, budget recheck and guarded repair plans |
| `migration` | deadlock-free make-before-break defragmentation, independent target recompute and reconciliation |

## Spectrum defragmentation

`opticrange defrag NETWORK --state STATE [--execute] [--services S ...]` builds
an ordered migration plan from a fragmented reservation state and, with
`--execute`, applies it and reconciles the result.

Each migration step is one atomic make-before-break transaction with an exact
phase order:

1. **lock** the new path's spans and slot intervals (spectrum prepare);
2. **confirm** the recomputed transparent-section loss/OSNR budget and, for
   protected services, the working/protection risk separation;
3. **switch owner** to a new service generation (commit) while the old
   generation stays committed, so the service never loses its path;
4. **release** the old generation's spectrum and regenerator claims.

The step ordering is deadlock free by construction. A step only runs when every
resource it needs is free aside from the moving service's own prior claims;
dependency edges always point to a strictly earlier step. When the blocking
graph contains a cycle (services that must each wait for another), a service on
the cycle is first **parked** on a free interval that no target placement will
later need, which breaks the cycle. A fully packed swap with no parking interval
is reported as an unbreakable, infeasible plan rather than attempted.

Failure semantics follow from the per-step transaction: a failed prepare or
commit aborts that step completely (no prepared claims survive), services
already switched remain on their new generation, and services not yet switched
keep their old generation. Re-running an executed plan is idempotent; steps at
the target generation are skipped and superseded parking steps are detected.

The target state is computed twice, independently: the production planner packs
each service to first-fit on its fixed route (or full reoptimization with
`--allow-reroute`), and `migration.reference` re-enumerates paths and every
aligned slot window with a private DFS/window scanner. The plan is rejected if
the two disagree, and a post-execution reconciliation re-derives expected claims
and reruns the independent recompute against the live ledger.

## Verification workloads

The native test suite includes direct positive and negative cases for all workflows. `scripts/benchmark.py` builds a deterministic sparse topology and fragmented grid, then reports candidate paths, interval scans and elapsed time. It also runs an independent small-instance enumerator; performance numbers are reported only when the optimized result matches the reference result.

The examples use documentation node names and synthetic spans. They are safe to run on a developer machine or in an isolated container.
