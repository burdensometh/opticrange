# OpticRange

OpticRange is an offline planner for an optical transport network that you own. It models directed fiber spans, flex-grid spectrum, optical loss, finite regenerator pools, committed lightpaths and primary/backup relationships. It never connects to or configures a device.

The planner exposes four complete workflows:

- find a route whose payload and guard bands use one continuous slot interval on every span;
- split a route at capable nodes when transparent reach is exceeded and permit a new interval after regeneration;
- reserve a link- or SRLG-disjoint primary/backup pair in one transaction;
- audit existing lightpaths after topology, spectrum, loss-model or regenerator changes.

All decisions are deterministic. A plan records the exact topology, spectrum, impairment, modulation-catalog and inventory revisions used to create it. The reservation layer rejects a stale plan instead of silently committing it against changed resources. Spectrum claims have owners, generations and transaction phases, so replayed release messages cannot erase a newer incarnation of a service.

## Joint path, modulation and slot selection

The same service bandwidth can be carried by several flex-grid modulation
formats. A more spectrally efficient format occupies fewer slots but tolerates
a shorter transparent distance, less accumulated loss and demands a higher
minimum OSNR. A network document therefore carries a versioned
`modulations` catalog; each `ModulationFormat` pins its slot-per-Gbit/s factor
and its own distance, loss and minimum-OSNR limits.

A demand is expressed either the legacy way (`payload_slots`, one fixed width)
or as a bandwidth request (`bandwidth_gbps`, with `payload_slots: 0`). For a
bandwidth demand the planner jointly selects, in one deterministic search:

1. the fiber path (loop-free candidates ordered by length, hops and stable
   span identity);
2. one modulation format **per transparent section**, where a section may only
   use a format whose per-format limits satisfy its recomputed budget;
3. one continuous flex-grid interval per section via first fit.

At a regeneration boundary the format and the frequency interval may change,
but the carried service bandwidth stays constant across the whole lightpath.
When several global candidates are feasible they rank by
**fewest regenerations, then fewest total occupied slots, then shortest total
length**, with the stable path ordinal as the final tie breaker. A demand may
restrict the search to an allow-list of catalog format ids.

Every section in the receipt stores the chosen `modulation_format_id`, its
payload and occupied slot intervals, the per-format limits applied, and the
full per-span loss/OSNR chain so the budget can be recomputed independently.
The audit layer re-evaluates each committed section against the pinned
topology using the format recorded on that section.

## Quick start

Python 3.11 or newer is sufficient; the runtime has no third-party dependency.

```sh
python -m unittest discover -s tests -v
python -m opticrange validate examples/diamond-v1.json
python -m opticrange run examples/continuous-v1.json --state var/demo-state
python -m opticrange run examples/protected-v1.json --state var/protected-state
python -m opticrange run examples/modulated-v1.json --state var/modulated-state
python -m opticrange audit examples/change-audit-v1.json --state var/protected-state
```

`run` prints a JSON receipt containing the chosen fiber path, slot intervals, per-section loss proof, regenerator use and committed resource generation. Repeating the same request ID returns the existing receipt when the demand is identical; reusing the ID for different content is rejected.

## Input model

A topology document contains `nodes`, directed `spans`, a grid and optional regenerator pools. Span IDs are stable identities. Parallel spans are valid. A span has length, attenuation, connector and amplifier contributions, capacity bands and zero or more SRLG identifiers. Reverse direction is a different span with its own loss and availability.

Slots use half-open intervals `[start, end)`. A payload of width `w` with guard `g` occupies `w + 2g` slots, while the returned payload interval excludes the guards. Adjacent allocations are valid only when their occupied intervals do not overlap. Reserved grid bands participate in every free-space calculation.

Transparent sections are checked independently. Loss is recomputed from the pinned topology and the selected impairment-policy version; a saved aggregate is evidence, not authority. Each section additionally names its modulation format, and the global policy limits act as network-wide safety caps while the format may only tighten them. At a regeneration boundary the signal may change slots and modulation format, but the carried bandwidth and payload capacity remain constant and the selected node must have an available regenerator of the requested capability.

## State and recovery

The state directory contains a v1 JSON snapshot plus an append-only JSONL transaction journal. Snapshot replacement is atomic. A transaction first writes its intent, prepares spectrum and regenerators, writes the prepared record, then commits both resources and the ledger. Recovery rolls back an intent or prepared transaction lacking a commit record, and replays committed receipts idempotently. A deterministic failpoint can pause after each durable boundary for controlled local testing.

`opticrange inspect STATE` prints reservations, resource owners, regenerators and journal boundaries. `opticrange audit` never mutates state unless `--apply-repair` is supplied together with the audit's exact precondition revision.

## Packages

| Package | Responsibility |
| --- | --- |
| `fiber` | directed topology, revisions, SRLGs, path enumeration and topology change sets |
| `spectrum` | grids, half-open intervals, claims, conflict explanations and free-range indexes |
| `impairment` | modulation catalog, loss/OSNR policy, format-aware transparent-section proofs and regenerator inventory |
| `routing` | joint path/format/slot continuity search, regenerated search, disjoint pairs and deterministic explanations |
| `reservation` | stale-plan validation, journaling, atomic resource commit, release and recovery |
| `audit` | impact indexing, occupancy reconciliation, per-format budget recheck and guarded repair plans |

## Verification workloads

The native test suite includes direct positive and negative cases for all workflows. `scripts/benchmark.py` builds a deterministic sparse topology and fragmented grid, then reports candidate paths, interval scans and elapsed time. It also runs an independent small-instance enumerator; performance numbers are reported only when the optimized result matches the reference result.

The examples use documentation node names and synthetic spans. They are safe to run on a developer machine or in an isolated container.
