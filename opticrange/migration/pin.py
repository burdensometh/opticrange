"""Construct a plan variant pinned to a caller-chosen occupied interval.

Parking moves keep the service on its current route but shift the slot
interval.  The production planner only supports first-fit selection, so the
migration engine builds pinned variants directly.  The impairment proof is
preserved (the route does not change) while the resource revision identities
are refreshed, which makes the resulting plan acceptable to the ledger's
stale-plan validation at execution time.
"""

from __future__ import annotations

from dataclasses import replace

from ..impairment import RegeneratorSnapshot
from ..routing import LightpathPlan, PlanSection
from ..spectrum import SlotRange, SpectrumSnapshot


def pin_plan(
    plan: LightpathPlan,
    occupied: SlotRange,
    spectrum: SpectrumSnapshot,
    regenerators: RegeneratorSnapshot,
) -> LightpathPlan:
    """Return an equivalent plan whose sections use ``occupied``.

    The caller has already re-evaluated the transparent sections against the
    live impairment policy before invoking this helper, so the existing proof
    is retained.  Payload width and guards stay identical to the demand.
    """

    demand = plan.demand
    if occupied.width != demand.occupied_slots:
        raise ValueError("pinned interval width does not match the demand occupancy")
    payload = SlotRange(occupied.start + demand.guard_slots, occupied.end - demand.guard_slots)
    sections: list[PlanSection] = []
    for section in plan.sections:
        sections.append(replace(section, occupied=occupied, payload=payload))
    return replace(
        plan,
        sections=tuple(sections),
        spectrum_revision=spectrum.revision,
        spectrum_identity=spectrum.identity,
        regenerator_revision=regenerators.revision,
        regenerator_identity=regenerators.identity,
    )
