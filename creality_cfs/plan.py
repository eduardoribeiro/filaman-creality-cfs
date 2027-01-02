"""Planned versus measured grams (pure functions)."""
from __future__ import annotations

from typing import Any

from .constants import SLOT_LETTERS
from .parsing import _slot_name_to_index, _to_number


def plan_from_metadata(
    planned_g: Any,
    tool_map: dict[str, Any] | None,
    slot_spools: dict[str, int],
) -> list[dict[str, Any]]:
    """Map the slicer's ``filament_used_g`` (one entry per slicer filament) to slots.

    Slicer filament ``i`` is tool ``T{i//4+1}{A-D}``; Creality's ``box.map`` says which
    physical slot that tool uses. Entries with no planned grams are dropped.
    """
    if not isinstance(planned_g, list):
        return []
    plan: list[dict[str, Any]] = []
    for i, raw in enumerate(planned_g):
        grams = _to_number(raw)
        if not grams or grams <= 0:
            continue
        tool = f"T{i // 4 + 1}{SLOT_LETTERS[i % 4]}" if i < 16 else None
        slot = (tool_map or {}).get(tool, tool) if tool else None
        slot_index = _slot_name_to_index(slot) if slot else None
        plan.append(
            {
                "index": i,
                "tool": tool,
                "slot": slot,
                "spool_id": slot_spools.get(slot_index) if slot_index else None,
                "planned_g": round(grams, 2),
            }
        )
    return plan


# Plan check (finished prints only): a deviation is flagged only when it is large both
# relative to the plan and in grams, so small spools and rounding never trigger it.
PLAN_TOTAL_WARN_PCT = 15.0


PLAN_TOTAL_WARN_G = 10.0


PLAN_SPOOL_WARN_PCT = 25.0


PLAN_SPOOL_WARN_G = 10.0


def _deviation(planned_g: float, measured_g: float) -> tuple[float, float | None]:
    """(grams, percent of plan); percent is None when nothing was planned."""
    diff = round(measured_g - planned_g, 2)
    return diff, (round(diff / planned_g * 100, 1) if planned_g > 0 else None)


def compare_plan(plan: list[dict[str, Any]], used_g: dict[int, float]) -> dict[str, Any] | None:
    """Slicer plan versus the grams booked live, overall and per spool.

    None without a plan. A spool that was used but not planned (or planned but unused)
    is usually a wrong slot assignment or an unexpected auto-refill switch, so it is
    checked like any other deviation (percent is None, grams decide).
    """
    planned_total = sum(float(p.get("planned_g") or 0.0) for p in plan)
    if planned_total <= 0:
        return None
    planned_by_spool: dict[int, float] = {}
    for entry in plan:
        spool_id = entry.get("spool_id")
        if isinstance(spool_id, int):
            planned_by_spool[spool_id] = planned_by_spool.get(spool_id, 0.0) + float(entry.get("planned_g") or 0.0)

    spools = []
    for spool_id in sorted(set(planned_by_spool) | {k for k, v in used_g.items() if v > 0}):
        planned = planned_by_spool.get(spool_id, 0.0)
        measured = float(used_g.get(spool_id, 0.0))
        diff, pct = _deviation(planned, measured)
        flagged = abs(diff) >= PLAN_SPOOL_WARN_G and (pct is None or abs(pct) >= PLAN_SPOOL_WARN_PCT)
        spools.append(
            {
                "spool_id": spool_id,
                "planned_g": round(planned, 2),
                "measured_g": round(measured, 2),
                "deviation_g": diff,
                "deviation_pct": pct,
                "flagged": flagged,
            }
        )
    measured_total = sum(float(v) for v in used_g.values())
    diff, pct = _deviation(planned_total, measured_total)
    total_flagged = abs(diff) >= PLAN_TOTAL_WARN_G and pct is not None and abs(pct) >= PLAN_TOTAL_WARN_PCT
    return {
        "planned_total_g": round(planned_total, 2),
        "measured_total_g": round(measured_total, 2),
        "deviation_g": diff,
        "deviation_pct": pct,
        "flagged": total_flagged or any(s["flagged"] for s in spools),
        "spools": spools,
    }


def plan_check_note(check: dict[str, Any]) -> str:
    """One-line summary for the job's notes (used only when a deviation is flagged)."""
    pct = check["deviation_pct"]
    text = (
        f"Plan check: {check['measured_total_g']:.1f} g measured vs {check['planned_total_g']:.1f} g planned"
        f" ({check['deviation_g']:+.1f} g{'' if pct is None else f', {pct:+.1f}%'})."
    )
    odd = [
        f"spool #{s['spool_id']} {s['measured_g']:.1f} g vs {s['planned_g']:.1f} g"
        for s in check["spools"]
        if s["flagged"]
    ]
    return text + (" Off-plan: " + "; ".join(odd) + "." if odd else "")


def planned_usage_rows(
    plan: list[dict[str, Any]], existing_spool_ids: set[int | None]
) -> list[tuple[int, float]]:
    """(spool, planned grams) for planned spools that have no usage row on the job yet.

    Shown in FilaMan's "Planned" column from the start of the print. Never used for
    deduction: ``usage_override`` sends the real grams for every usage at the end.
    """
    rows: dict[int, float] = {}
    for item in plan:
        spool_id = item.get("spool_id")
        if spool_id is None or spool_id in existing_spool_ids:
            continue
        rows[int(spool_id)] = rows.get(int(spool_id), 0.0) + float(item.get("planned_g") or 0.0)
    return [(spool_id, round(grams, 2)) for spool_id, grams in rows.items()]


def usage_override(usages: list[tuple[int, int | None]], used_g: dict[int, float]) -> dict[int, float]:
    """Actual grams for EVERY usage row (0 when unused), so FilaMan never falls back
    to the planned/measured weight and deducts filament that was not extruded."""
    return {
        usage_id: float(used_g.get(spool_id, 0.0)) if spool_id is not None else 0.0
        for usage_id, spool_id in usages
    }
