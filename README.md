# OpticRange

OpticRange is an offline planner for an optical transport network that you own. It models directed fiber spans, flex-grid spectrum, optical loss, finite regenerator pools, committed lightpaths and primary/backup relationships. It never connects to or configures a device.

The planner exposes four complete workflows:

- find a route whose payload and guard bands use one continuous slot interval on every span;
- split a route at capable nodes when transparent reach is exceeded and permit a new interval after regeneration;
- reserve a link- or SRLG-disjoint primary/backup pair in one transaction;
- audit existing lightpaths after topology, spectrum, loss-model or regenerator changes.

On top of these, a demand may carry an **ordered relay (waypoint) contract** and an
**end-to-end delay ceiling**. The route must visit the named relay stations in the
given order, and its recomputed end-to-end latency (fiber propagation, node
processing and optical regeneration) must stay within the ceiling. Detours and
regeneration both add latency; merely passing through a relay station never
occupies a regenerator. Primary and backup each satisfy the contract independently,
and a relay they share never lets them share a connecting fiber. See *Ordered relay
and delay contracts* below.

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

## Ordered relay and delay contracts

A demand adds two optional fields:

- `waypoints`: an ordered array of node ids. The planned node sequence must contain
  every relay station as an ordered subsequence; the route is enumerated leg by leg
  (`source -> w0 -> w1 -> ... -> target`) and concatenated legs are rejected unless
  the whole route stays loop-free. An order that no simple path can satisfy yields
  `no_route`.
- `max_delay_us`: an inclusive end-to-end latency ceiling.

Latency is governed by a versioned `delay` policy and is always recomputed from the
current topology — never trusted from a saved aggregate:

```
total = sum(span.length_km * fiber_delay_us_per_km)
      + intermediate_nodes * node_processing_delay_us
      + regeneration_count * regeneration_delay_us
```

A longer fiber detour raises the propagation term, and each optical regeneration
adds `regeneration_delay_us` on top of the ordinary node processing at that site.
A relay station the lightpath merely passes through contributes only node processing
and records a `WaypointVisit` with `regenerated_here=false`; it does not consume a
regenerator. When no candidate can meet the relay order or the ceiling, planning
fails with `waypoint_violation` / `delay_limit_exceeded` rather than returning a
non-conforming route.

Each plan pins `delay_policy_revision` and `delay_policy_identity` and carries a
`delay_ledger` (every contribution) plus its ordered `waypoint_visits`. For
protected demands both roles plan against the same relay order and ceiling, while
the protection route is still forbidden from reusing any working span, lineage or
SRLG — so a relay that both routes visit never becomes a shared fiber.

After a topology or delay-policy change a previously produced plan is rejected as
`stale_plan` at commit time. Audits recompute the contract against live state and
emit `waypoint_order_violation` (naming the first contract index and relay node no
longer reached in order) or `delay_limit_violation` (with the expected ceiling and
recomputed actual latency), alongside a `delay_model_changed` warning when only the
policy identity differs while the path still conforms.

## State and recovery

The state directory contains a v1 JSON snapshot plus an append-only JSONL transaction journal. Snapshot replacement is atomic. A transaction first writes its intent, prepares spectrum and regenerators, writes the prepared record, then commits both resources and the ledger. Recovery rolls back an intent or prepared transaction lacking a commit record, and replays committed receipts idempotently. A deterministic failpoint can pause after each durable boundary for controlled local testing.

`opticrange inspect STATE` prints reservations, resource owners, regenerators and journal boundaries. `opticrange audit` never mutates state unless `--apply-repair` is supplied together with the audit's exact precondition revision.

## Packages

| Package | Responsibility |
| --- | --- |
| `fiber` | directed topology, revisions, SRLGs, path/waypoint enumeration and topology change sets |
| `spectrum` | grids, half-open intervals, claims, conflict explanations and free-range indexes |
| `impairment` | loss/OSNR policy, transparent-section proofs and regenerator inventory |
| `delay` | versioned latency policy, ordered relay contracts, waypoint visits and end-to-end delay ledgers |
| `routing` | continuity search, regenerated search, waypoint/delay-constrained disjoint pairs and deterministic explanations |
| `reservation` | stale-plan validation (including delay policy), journaling, atomic resource commit, release and recovery |
| `audit` | impact indexing, occupancy reconciliation, budget/delay/waypoint recheck and guarded repair plans |

## Verification workloads

The native test suite includes direct positive and negative cases for all workflows. `scripts/benchmark.py` builds a deterministic sparse topology and fragmented grid, then reports candidate paths, interval scans and elapsed time. It also runs an independent small-instance enumerator; performance numbers are reported only when the optimized result matches the reference result.

The examples use documentation node names and synthetic spans. They are safe to run on a developer machine or in an isolated container.
