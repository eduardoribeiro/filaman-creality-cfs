"""The live state FilaMan shows for a printer (pure functions)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .parsing import _to_number


def cfs_model_name(raw_type: Any) -> str:
    """Name of the filament system a printer reports, for display.

    The SparkX i7 reports ``box.type`` ("CFS-lite"); the K1 and K2 series report none,
    and are always shown as a regular "CFS" (a CFS-C on a K1 cannot be told apart from a
    regular CFS on the adapter kit).
    """
    text = str(raw_type or "").strip()
    if not text:
        return "CFS"
    words = [w for w in re.split(r"[\s_\-]+", text) if w]
    if not words:
        return "CFS"
    if words[0].lower() == "cfs":
        if len(words) == 2 and len(words[1]) == 1:
            return f"CFS-{words[1].upper()}"      # the K1-series CFS-C
        return " ".join(["CFS", *(w.capitalize() for w in words[1:])])
    return " ".join(w.capitalize() for w in words)


# Moonraker print_stats.state -> the state names FilaMan's display feed understands.
DISPLAY_STATES = {
    "printing": "RUNNING",
    "paused": "PAUSE",
    "complete": "FINISH",
    "error": "FAILED",
    "cancelled": "IDLE",
    "standby": "IDLE",
}


MIN_PROGRESS_FOR_ETA = 0.02


# Moonraker keeps print_stats at "standby" through the whole start of a print (heating,
# levelling, purging; about 12 minutes on the SparkX i7), but Klipper's idle_timeout is
# "Printing" while those commands run and the heaters have a target. FilaMan shows that as
# "Preparing" (its display state PREPARE) instead of "Idle".
PREPARE_DISPLAY_STATE = "PREPARE"


def _as_int(value: Any) -> int | None:
    number = _to_number(value)
    return None if number is None else int(round(number))


def active_tray_number(slot_index: str | None) -> int | None:
    """FilaMan's ``active_tray`` (unit*4 + tray) for a CFS slot index such as "1-2".

    The toolhead and the external spool have no tray number here.
    """
    if not slot_index or "-" not in slot_index:
        return None
    unit, _, tray = slot_index.partition("-")
    if not (unit.isdigit() and tray.isdigit()) or int(unit) >= 200 or int(tray) > 3:
        return None
    return int(unit) * 4 + int(tray)


def build_display_state(
    *,
    print_stats: dict[str, Any],
    sdcard: dict[str, Any],
    extruder: dict[str, Any],
    heater_bed: dict[str, Any],
    active_slot: str | None,
    filament_grams: float | None,
    idle_timeout: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Live state for FilaMan's display feed (job progress, temperatures, active tray)."""
    state = str(print_stats.get("state") or "standby").lower()
    in_job = state in ("printing", "paused", "complete")
    progress_raw = _to_number(sdcard.get("progress")) or 0.0
    progress = 100 if state == "complete" else max(0, min(100, int(round(progress_raw * 100))))
    print_duration = _to_number(print_stats.get("print_duration")) or 0.0
    remaining = None
    if state in ("printing", "paused") and progress_raw >= MIN_PROGRESS_FOR_ETA and print_duration > 0:
        remaining = int(print_duration * (1 - progress_raw) / progress_raw)
    layer = _as_int(sdcard.get("layer"))
    total_layers = _as_int(sdcard.get("layer_count"))
    filename = str(print_stats.get("filename") or "")
    job: dict[str, Any] = {
        "name": Path(filename).stem if (in_job and filename) else "",
        "progress": progress if in_job else None,
        "layer": layer if in_job and total_layers else None,
        "total_layers": total_layers if in_job and total_layers else None,
        "remaining_seconds": remaining,
        "elapsed_seconds": _as_int(print_stats.get("total_duration")) if in_job else None,
        "filament_grams": round(filament_grams, 2) if (in_job and filament_grams) else None,
    }
    phase = DISPLAY_STATES.get(state, "IDLE")
    if state in ("standby", "cancelled"):
        busy = str((idle_timeout or {}).get("state") or "").lower() == "printing"
        heating = (_to_number(extruder.get("target")) or 0) > 0 or (_to_number(heater_bed.get("target")) or 0) > 0
        if (busy and heating) or sdcard.get("is_active") is True:
            phase = PREPARE_DISPLAY_STATE
    state_out: dict[str, Any] = {
        "state": phase,
        "job": job,
        "temperatures": {
            "nozzle": _as_int(extruder.get("temperature")),
            "nozzle_target": _as_int(extruder.get("target")),
            "bed": _as_int(heater_bed.get("temperature")),
            "bed_target": _as_int(heater_bed.get("target")),
        },
    }
    tray = active_tray_number(active_slot)
    if tray is not None and state in ("printing", "paused"):
        state_out["active_tray"] = tray
    return state_out
