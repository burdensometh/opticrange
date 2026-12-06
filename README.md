# OpticRange

OpticRange is an offline planner for an optical transport network that you own. It models directed fiber spans, flex-grid spectrum, optical loss, finite regenerator pools, committed lightpaths and primary/backup relationships. It never connects to or configures a device.

The planner exposes five complete workflows:

- find a route whose payload and guard bands use one continuous slot interval on every span;
- split a route at capable nodes when transparent reach is exceeded and permit a new interval after regeneration;
- reserve a link- or SRLG-disjoint primary/backup pair in one transaction;
- change only the bandwidth of an existing service, first preserving its route and per-section band center, with atomic scale-up/scale-down adjudication and a queryable change history;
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

Slots use half-open intervals `[start, end)`. A payload of width `w` with guard `g` occupies `w + 2g` slots, while the returned payload interval excludes the guards. Adjacent allocations are valid only when their occupied intervals do not overlap. Reserved grid bands participate in every free-space calculation.

Transparent sections are checked independently. Loss is recomputed from the pinned topology and the selected impairment-policy version; a saved aggregate is evidence, not authority. At a regeneration boundary the signal may change slots, but payload width remains constant and the selected node must have an available regenerator of the requested capability.

## State and recovery

The state directory contains a v1 JSON snapshot plus an append-only JSONL transaction journal. Snapshot replacement is atomic. A transaction first writes its intent, prepares spectrum and regenerators, writes the prepared record, then commits both resources and the ledger. Recovery rolls back an intent or prepared transaction lacking a commit record, and replays committed receipts idempotently. A deterministic failpoint can pause after each durable boundary for controlled local testing.

`opticrange inspect STATE` prints reservations, resource owners, regenerators and journal boundaries. `opticrange audit` never mutates state unless `--apply-repair` is supplied together with the audit's exact precondition revision.

## Bandwidth changes (resize)

An existing committed service can change only its payload width (and optionally its guard width). The default `preserve_route_center` strategy keeps the exact working/protection route, section boundaries and regeneration nodes, and recenters every section's payload on its old center with deterministic integer rounding; the new occupied interval is `payload + 2*guard`.

- **Scale-up** checks the widened payload *and* guard interval on every span against current claims (the service's own active generation is the generation being replaced), grid reserved bands and span slot bands. Working path, protection path and the same-generation regenerator inventory are adjudicated together in one swap transaction: the old generation's spectrum/regenerator claims are replaced by the new generation's and the old reservation is recorded `released`. Any conflict, capacity or injected failure rolls the swap back and leaves the old generation active and usable; the attempt is recorded as `rejected`.
- **Scale-down** releases only the surplus strips `old_occupied − new_occupied` (reported per span as `released`). The narrower new occupied interval still contains the retained guard bands, so the conflict machinery keeps other services and later generations off those guards; the returned outer gaps are freely reusable.
- Every attempt — `succeeded`, `rejected` and `reopened` — is stored in `resize-changes-v1.json` next to the state snapshot and reports `old_generation`, `new_generation`, the direction, and the per-span actual interval changes (`released`, `added`, `retained_guard`). Reopening a rejected request (`resize_reopen`) creates a linked new attempt; reopening the state directory reloads the whole history.

Scenario steps use `{"op": "resize", "service_id": ..., "payload_slots": ...}` (also accepted as `change_bandwidth`/`bandwidth_change`, with `new_payload_slots`/`bandwidth` field aliases), `{"op": "resize_reopen", "service_id": ...}` and `{"op": "resize_history"}`. The Python surface is `NetworkService.resize_bandwidth(...)` / `.resize_changes(...)` / `.reopen_resize(...)`, `ReservationLedger.resize_bandwidth(...)`, and the `opticrange.resize` / `opticrange.bandwidth` packages (`ResizeRequest`, `ResizeRecord`, `ResizeOutcome`, `ResizeHistory`, `ResizeService`). A full success/rejection/reopen lifecycle is in `examples/resize-v1.json`:

```sh
python -m opticrange run examples/resize-v1.json --state var/resize-demo-state
python -m opticrange inspect var/resize-demo-state
```

## Packages

| Package | Responsibility |
| --- | --- |
| `fiber` | directed topology, revisions, SRLGs, path enumeration and topology change sets |
| `spectrum` | grids, half-open intervals, claims, conflict explanations and free-range indexes |
| `impairment` | loss/OSNR policy, transparent-section proofs and regenerator inventory |
| `routing` | continuity search, regenerated search, disjoint pairs and deterministic explanations |
| `reservation` | stale-plan validation, journaling, atomic resource commit, release and recovery |
| `resize` | preserve-route/center bandwidth changes, joint working/protection/regenerator adjudication, generation swap transactions and queryable success/rejection/reopen history |
| `audit` | impact indexing, occupancy reconciliation, budget recheck and guarded repair plans |

## Verification workloads

The native test suite includes direct positive and negative cases for all workflows. `scripts/benchmark.py` builds a deterministic sparse topology and fragmented grid, then reports candidate paths, interval scans and elapsed time. It also runs an independent small-instance enumerator; performance numbers are reported only when the optimized result matches the reference result.

The examples use documentation node names and synthetic spans. They are safe to run on a developer machine or in an isolated container.
