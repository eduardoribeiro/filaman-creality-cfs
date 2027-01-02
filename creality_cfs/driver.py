from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

import aiohttp
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.database import async_session_maker
from app.models import Filament, PrintJob, PrintJobUsage, PrinterSlot, Spool
from app.plugins.base import BaseDriver
from app.services.print_job_service import cancel_job, complete_job, get_job
from app.services.spool_service import SpoolService

logger = logging.getLogger(__name__)

CREALITY_MATERIAL_MAP: dict[str, str] = {
    "000001": "PLA",
    "000002": "PLA+",
    "000003": "ABS",
    "000004": "PETG",
    "000005": "TPU",
    "000006": "ASA",
    "000007": "PA-CF",
    "000008": "PLA-CF",
    "000009": "PETG-CF",
}

SLOT_LETTERS = ("A", "B", "C", "D")
# Booking key of a single-toolhead printer's only slot. It is deliberately not "0-0": that
# index is also CFS 1A, and FilaMan stores both in the same slot row (slot_no 0), so only
# this key plus the "a CFS has been seen" guard keep the two apart when booking.
TOOLHEAD_SLOT = "toolhead"
TOOLHEAD_STORED_INDEX = "0-0"
ACTIVE_PRINT_STATES = frozenset({"printing", "paused"})
MIN_BOOK_DELTA_MM = 5.0
# Before a tool change the printer pulls filament back into the CFS and Klipper's
# ``filament_used`` drops by that much, in several steps while the tray still reports as
# active: about 36 mm on the K2, up to about 85 mm on the SparkX i7 (CFS Lite). The
# pulled-back length was never consumed, so the active tray keeps this much unbooked until
# the next tray takes over, and the pull-back is taken off it instead of being charged to
# the spool. It must cover the largest pull-back; the margin only delays booking by a
# fraction of a gram (everything is booked at the tray change or the end of the print).
RETRACT_RESERVE_MM = 120.0
# The reserve grows by itself on printers that pull back more than expected: after a
# pull-back it becomes at least RETRACT_RESERVE_MARGIN times the longest one seen, up to
# RETRACT_RESERVE_MAX_MM (a runaway guard). RETRACT_RESERVE_MM, or the "retract_reserve_mm"
# setting, is the floor and never goes down.
RETRACT_RESERVE_MARGIN = 1.5
RETRACT_RESERVE_MAX_MM = 400.0
# A failing poll is retried after poll_interval * 2**failures, capped here.
BACKOFF_MAX_S = 30
# Experimental CFS write-back: a few tries with a growing pause, each with its own connect timeout.
WS_PUSH_ATTEMPTS = 3
WS_RETRY_DELAY_S = 0.5
WS_CONNECT_TIMEOUT_S = 4.0
MAX_ERROR_LEN = 200


def _ws_timeout(seconds: float) -> Any:
    """``ws_connect`` timeout: aiohttp 3.11 wants a ClientWSTimeout, older 3.x a plain float."""
    ws_timeout = getattr(aiohttp, "ClientWSTimeout", None)
    return ws_timeout(ws_close=seconds) if ws_timeout is not None else seconds


def _parse_creality_color(raw: Any) -> str:
    """Convert Creality's 7-char '0ffffff' color string to 'FFFFFF'."""
    if not raw or str(raw) in ("-1", "None", "none", ""):
        return ""
    s = str(raw).strip().lstrip("#")
    if len(s) == 7 and s.startswith("0"):
        s = s[1:]
    return s.upper() if len(s) == 6 else ""


def _parse_creality_material(raw: Any, extra: dict[str, str] | None = None) -> str:
    """Material name for Creality's code; ``extra`` (the user's own codes) wins over the built-in map."""
    if not raw or str(raw) in ("-1", "None", "none", ""):
        return ""
    code = str(raw).strip()
    return (extra or {}).get(code) or CREALITY_MATERIAL_MAP.get(code, code)


def parse_material_codes(text: Any) -> tuple[dict[str, str], list[str]]:
    """``"01001=PLA, 02001=PETG"`` -> ({"01001": "PLA", ...}, entries that could not be read)."""
    codes: dict[str, str] = {}
    bad: list[str] = []
    for part in re.split(r"[,;\n]+", str(text or "")):
        part = part.strip()
        if not part:
            continue
        code, sep, name = part.partition("=")
        code, name = code.strip(), name.strip()[:32]
        if not sep or not code or not name:
            bad.append(part)
            continue
        codes[code] = name
    return codes, bad


def _config_number(config: dict[str, Any], key: str, default: float, cast: Any, problems: list[str]) -> Any:
    """A numeric setting; a value that is not a number is reported and replaced by the default."""
    raw = config.get(key)
    if raw is None or raw == "" or raw == 0:   # unset or cleared: the default, as it always was
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        problems.append(f"{key} must be a number, got {raw!r}")
        return default


def _to_number(raw: Any) -> float | None:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


# Some printers (the SparkX i7) do not put the slicer's planned grams into Moonraker's file
# metadata, but the G-code itself ends with "; filament used [g] = 1.73, 12.05, ...". The
# last 64 KB of the file hold it; it is requested with an HTTP Range so a multi-MB file is
# never downloaded.
GCODE_TAIL_BYTES = 65536
GCODE_PLAN_ATTEMPTS = 3
_GCODE_FILAMENT_G = re.compile(r"^;\s*filament used \[g\]\s*=\s*([0-9.,\s]+?)\s*$", re.MULTILINE)


def parse_gcode_filament_g(text: str) -> list[float] | None:
    """Per-filament planned grams from a G-code footer; None when absent or all zero."""
    matches = _GCODE_FILAMENT_G.findall(text or "")
    if not matches:
        return None
    grams = [_to_number(part.strip()) or 0.0 for part in matches[-1].split(",")]
    return grams if any(g > 0 for g in grams) else None


def _mm_to_grams(length_mm: float, diameter_mm: float, density_g_cm3: float) -> float:
    radius_mm = diameter_mm / 2.0
    volume_cm3 = math.pi * (radius_mm ** 2) * length_mm / 1000.0
    return volume_cm3 * density_g_cm3


def _slot_name_to_index(name: str) -> str | None:
    """'T2C' -> '1-2' (box 1, tray C), matching the driver's slot_index format."""
    name = str(name or "").strip().upper()
    if len(name) == 3 and name[0] == "T" and name[1] in "1234" and name[2] in SLOT_LETTERS:
        return f"{int(name[1]) - 1}-{SLOT_LETTERS.index(name[2])}"
    return None


def slot_no_implies_cfs(slot_no: int) -> bool:
    """A printer slot other than slot 0 exists only on a CFS (trays 1-15, external 1000+)."""
    return slot_no != 0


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


class Driver(BaseDriver):
    driver_key = "creality_cfs"

    def __init__(
        self,
        printer_id: int,
        config: dict[str, Any],
        emitter: Callable[[dict[str, Any]], None],
    ):
        super().__init__(printer_id, config, emitter)
        self._running: bool = False   # also set by BaseDriver; declared so it is type-checked here
        self._moonraker_url = str(config.get("moonraker_url", "")).rstrip("/")
        # Optional Moonraker API key (sent as X-Api-Key). Never logged or put in health().
        self._api_key = str(config.get("api_key") or "").strip()
        self._enable_ws_writeback = bool(config.get("enable_ws_writeback", False))
        # Bad settings never stop the constructor; validate_config() reports them all at once.
        self._config_problems: list[str] = []
        problems = self._config_problems
        self._ws_port = _config_number(config, "ws_port", 9999, lambda v: int(float(v)), problems)
        if not 1 <= self._ws_port <= 65535:
            problems.append(f"ws_port must be between 1 and 65535, got {self._ws_port}")
        self._poll_interval = max(2, _config_number(config, "poll_interval_seconds", 5, lambda v: int(float(v)), problems))
        self._timeout = max(2, _config_number(config, "request_timeout_seconds", 10, lambda v: int(float(v)), problems))
        self._default_density = _config_number(config, "default_density_g_cm3", 1.24, float, problems)
        self._default_diameter = _config_number(config, "default_diameter_mm", 1.75, float, problems)
        for key, value in (("default_density_g_cm3", self._default_density), ("default_diameter_mm", self._default_diameter)):
            if not value > 0:
                problems.append(f"{key} must be greater than 0, got {value}")
        self._material_codes, bad_codes = parse_material_codes(config.get("material_codes"))
        if bad_codes:
            logger.warning(
                "creality_cfs printer %s: ignoring material_codes entries that are not code=NAME: %s",
                printer_id,
                "; ".join(bad_codes),
            )
        self._unknown_codes: set[str] = set()
        self._enable_consumption_tracking = bool(config.get("enable_consumption_tracking", True))
        # Off by default: a run-out is always logged and noted on the job, but the spool's
        # weight is only corrected when this is on.
        self._runout_empties_spool = bool(config.get("runout_empties_spool", False))
        try:
            floor = float(config.get("retract_reserve_mm") or RETRACT_RESERVE_MM)
        except (TypeError, ValueError):
            floor = RETRACT_RESERVE_MM
        # Held back on the feeding CFS tray; raised at runtime by _learn_pullback.
        self._reserve_floor_mm = min(RETRACT_RESERVE_MAX_MM, max(20.0, floor))
        self._reserve_mm = self._reserve_floor_mm
        self._pullback_run_mm = 0.0            # length pulled back since the last extrusion
        self._toolhead_filament: bool | None = None   # toolhead sensor at the last poll
        self._last_runout: dict[str, Any] | None = None
        # print_stats says standby while the printer is physically printing (see _check_untracked_print)
        self._untracked_print = False
        # Print jobs are built from the booked consumption, so they need tracking.
        self._enable_print_jobs = self._enable_consumption_tracking and bool(
            config.get("enable_print_jobs", True)
        )

        self._connected = False
        self._session: aiohttp.ClientSession | None = None
        self._poll_task: asyncio.Task[None] | None = None
        # Guards the slot model (_slots / _slot_spools) against send_filament_to_tray.
        # Consumption tracking only runs on the poll task, so it never holds it across DB I/O.
        self._lock = asyncio.Lock()

        # Poll health: consecutive failures drive the backoff, the rest shows in health().
        self._consecutive_failures = 0
        self._last_error: str | None = None
        self._last_error_at: str | None = None
        self._last_success_at: str | None = None

        self._discovered_objects: set[str] | None = None
        self._sensor_objects: list[str] = []

        self._slots: list[dict[str, Any]] = []
        self._ams_units: list[dict[str, Any]] = []
        self._has_cfs = False
        self._slot_spools: dict[str, int] = {}
        self._slot_meta: dict[str, dict[str, str]] = {}
        self._active_spool_id: int | None = None
        # Sticky: once a CFS has been reported (or FilaMan has CFS slots for this printer),
        # "no CFS reported" is a glitch, never a single-toolhead printer.
        self._cfs_seen = False

        # Print job & filament consumption tracking
        self._print_state: str = "standby"
        self._print_filename: str = ""
        self._last_filament_used_mm: float | None = None
        # Moonraker was unreachable while a print was active: what was extruded meanwhile
        # (and any tray change in between) was never seen.
        self._outage_in_print = False
        # Cached for get_display_state(): FilaMan reads it on every display poll.
        self._display_live: dict[str, Any] | None = None
        # Extruded mm not yet booked, per spool (kept until the booking succeeds)
        self._pending_mm: dict[int, float] = {}
        self._unattributed_mm: float = 0.0
        self._print_used_cfs = False
        self._last_target: int | None = None   # spool that was feeding at the previous poll
        self._gap_mm: float = 0.0              # extruded during a CFS tool change, goes to the incoming tray

        # FilaMan Print Job for the print in progress (None when idle)
        self._job_id: int | None = None
        self._job_used_g: dict[int, float] = {}
        self._job_booked_mm: float = 0.0
        self._job_recovered = False
        self._job_plan_saved = False
        self._gcode_plan_attempts = 0
        self._job_progress_saved: tuple[float, bool, float] | None = None
        self._reserve_loaded = False   # the learned reserve is read back once per run

    def validate_config(self) -> None:
        problems = list(self._config_problems)
        if not self._moonraker_url.startswith(("http://", "https://")):
            raise ValueError("moonraker_url must start with http:// or https://")
        try:
            parsed = urlparse(self._moonraker_url)
            _ = parsed.port   # raises ValueError for a port that is not a number or out of range
            if not parsed.hostname:
                problems.append("moonraker_url has no host name")
        except ValueError:
            problems.append("moonraker_url has an invalid port")
        if problems:
            raise ValueError("; ".join(problems))

    def _material(self, raw: Any) -> str:
        """Material name for a Creality code; an unmapped code is shown as is and logged once."""
        name = _parse_creality_material(raw, self._material_codes)
        code = str(raw).strip() if raw is not None else ""
        if name == code and code.isdigit() and len(code) >= 5 and code not in self._unknown_codes:
            self._unknown_codes.add(code)
            logger.warning(
                "creality_cfs printer %s: unknown material code %s, shown as is; name it under "
                "'Extra material codes' (for example %s=PLA) or report it so it can be added",
                self.printer_id,
                code,
                code,
            )
        return name

    def _request_headers(self) -> dict[str, str]:
        return {"X-Api-Key": self._api_key} if self._api_key else {}

    def _get(self, url: str, headers: dict[str, str] | None = None):
        # No redirects: the API key must not follow a redirect to another host.
        assert self._session is not None
        if headers:
            return self._session.get(url, allow_redirects=False, headers=headers)
        return self._session.get(url, allow_redirects=False)

    @property
    def _printer_host(self) -> str:
        parsed = urlparse(self._moonraker_url)
        return parsed.hostname or ""

    async def start(self) -> None:
        self.validate_config()
        if self._running:
            return
        self._running = True
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        self._session = aiohttp.ClientSession(timeout=timeout, headers=self._request_headers())
        await self._restore_assignments_from_db()
        await self._poll_once()
        self._poll_task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        self._running = False
        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
        if self._session:
            await self._session.close()
            self._session = None
        self._connected = False
        self._discovered_objects = None

    async def _restore_assignments_from_db(self) -> None:
        """Reload existing slot -> spool assignments from FilaMan DB on startup."""
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(PrinterSlot)
                    .where(
                        PrinterSlot.printer_id == self.printer_id,
                        PrinterSlot.is_active.is_(True),
                    )
                    .options(selectinload(PrinterSlot.assignment))
                )
                for db_slot in result.scalars().all():
                    if slot_no_implies_cfs(int(db_slot.slot_no)):
                        self._cfs_seen = True
                    assignment = db_slot.assignment
                    if not assignment or not assignment.spool_id:
                        continue
                    slot_idx = None
                    if isinstance(db_slot.custom_fields, dict):
                        slot_idx = db_slot.custom_fields.get("slot_index")
                    if not slot_idx:
                        if db_slot.slot_no >= 1000:
                            slot_idx = f"255-{db_slot.slot_no - 1000}"
                        else:
                            slot_idx = f"{db_slot.slot_no // 4}-{db_slot.slot_no % 4}"
                    self._slot_spools[str(slot_idx)] = int(assignment.spool_id)
                    if self._active_spool_id is None:
                        self._active_spool_id = int(assignment.spool_id)
        except Exception as exc:
            logger.warning(
                "creality_cfs printer %s failed to restore slot assignments: %s",
                self.printer_id,
                exc,
            )

    def _next_poll_delay(self) -> float:
        """Poll interval, doubled per consecutive failure up to BACKOFF_MAX_S."""
        if self._consecutive_failures <= 0:
            return self._poll_interval
        backoff = self._poll_interval * 2 ** min(self._consecutive_failures, 6)
        return max(self._poll_interval, min(backoff, BACKOFF_MAX_S))

    def _record_failure(self, exc: BaseException) -> None:
        status = getattr(exc, "status", None)  # aiohttp.ClientResponseError
        if status in (401, 403):
            message = f"Moonraker rejected the request (HTTP {status}); check the API key"
        else:
            message = f"{type(exc).__name__}: {exc}"
        message = message[:MAX_ERROR_LEN]
        self._consecutive_failures += 1
        # Log the first failure and any change of cause; repeats stay at debug level.
        level = logging.WARNING if (self._consecutive_failures == 1 or message != self._last_error) else logging.DEBUG
        logger.log(
            level,
            "creality_cfs printer %s poll failed (%d in a row): %s",
            self.printer_id,
            self._consecutive_failures,
            message,
        )
        self._last_error = message
        self._last_error_at = datetime.now(timezone.utc).isoformat()
        self._connected = False
        self._discovered_objects = None

    def _record_success(self) -> None:
        if self._consecutive_failures:
            logger.info(
                "creality_cfs printer %s poll recovered after %d failure(s)",
                self.printer_id,
                self._consecutive_failures,
            )
        self._consecutive_failures = 0
        self._last_success_at = datetime.now(timezone.utc).isoformat()

    async def _poll_loop(self) -> None:
        while self._running:
            await asyncio.sleep(self._next_poll_delay())
            if not self._running:
                break
            try:
                await self._poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a bad poll must never end the loop
                self._record_failure(exc)

    async def _discover_objects(self) -> None:
        if not self._session:
            return
        url = f"{self._moonraker_url}/printer/objects/list"
        async with self._get(url) as resp:
            resp.raise_for_status()
            payload = await resp.json()
        objects = payload.get("result", {}).get("objects", []) or []
        self._discovered_objects = set(objects)
        self._sensor_objects = [
            obj
            for obj in objects
            if obj.startswith(("filament_switch_sensor ", "filament_motion_sensor "))
        ]

    async def _poll_once(self) -> None:
        if not self._session:
            return
        try:
            if self._discovered_objects is None:
                await self._discover_objects()

            query_objs: list[str] = []
            if self._discovered_objects:
                for candidate in (
                    "box",
                    "filament_rack",
                    "print_stats",
                    "virtual_sdcard",
                    "extruder",
                    "heater_bed",
                    "idle_timeout",
                ):
                    if candidate in self._discovered_objects:
                        query_objs.append(candidate)
                query_objs.extend(self._sensor_objects)

            status: dict[str, Any] = {}
            if query_objs:
                qs = "&".join(quote(obj, safe="") for obj in query_objs)
                url = f"{self._moonraker_url}/printer/objects/query?{qs}"
                async with self._get(url) as resp:
                    resp.raise_for_status()
                    payload = await resp.json()
                status = payload.get("result", {}).get("status", {}) or {}
            else:
                async with self._get(f"{self._moonraker_url}/printer/info") as resp:
                    resp.raise_for_status()
        except Exception as exc:
            if self._print_state in ACTIVE_PRINT_STATES:
                self._outage_in_print = True
            self._record_failure(exc)
            return

        box = status.get("box") or {}
        rack = status.get("filament_rack") or {}
        print_stats = status.get("print_stats") or {}
        sensor_detected = self._read_sensor_present(status)
        self._toolhead_filament = sensor_detected

        self._record_success()
        async with self._lock:
            self._connected = True
            self._rebuild_slots(box, rack, sensor_detected)
        # Booking and Print Job writes hit the database; keep them outside the lock so a
        # slow commit cannot block send_filament_to_tray.
        await self._track_consumption(
            print_stats, box, status.get("virtual_sdcard") or {}, rack
        )
        self._update_display_state(status, print_stats, box)
        async with self._lock:
            self._emit_slots_update()

    def _update_display_state(
        self, status: dict[str, Any], print_stats: dict[str, Any], box: dict[str, Any]
    ) -> None:
        try:
            self._display_live = build_display_state(
                print_stats=print_stats,
                sdcard=status.get("virtual_sdcard") or {},
                extruder=status.get("extruder") or {},
                heater_bed=status.get("heater_bed") or {},
                active_slot=self._detect_active_slot_index(box),
                filament_grams=sum(self._job_used_g.values()) if self._job_id is not None else None,
                idle_timeout=status.get("idle_timeout") or {},
            )
        except Exception as exc:  # display data must never break polling
            logger.debug("creality_cfs printer %s display state failed: %s", self.printer_id, exc)

    async def get_display_state(self) -> dict[str, Any] | None:
        """Cached live state for FilaMan's display feed and slot overview."""
        if self._display_live is None:
            return None
        return {**self._display_live, "connected": self._connected}

    def _read_sensor_present(self, status: dict[str, Any]) -> bool | None:
        if not self._sensor_objects:
            return None
        detected_values = [
            bool(status[obj].get("filament_detected"))
            for obj in self._sensor_objects
            if isinstance(status.get(obj), dict) and "filament_detected" in status[obj]
        ]
        if not detected_values:
            return None
        return any(detected_values)

    def _detect_active_slot_index(self, box: dict[str, Any]) -> str | None:
        if not self._has_cfs:
            # A CFS that is briefly not reported must not fall back to the toolhead
            # slot ("0-0" is also CFS 1A): once a CFS has been seen, nothing is booked.
            return None if self._cfs_seen else TOOLHEAD_SLOT
        for ams_id in range(4):
            unit = box.get(f"T{ams_id + 1}")
            if not isinstance(unit, dict) or unit.get("state") != "connect":
                continue
            fil = str(unit.get("filament") or "").strip().upper()
            if fil and fil not in ("NONE", "-1", "0"):
                letter = fil[-1]
                if letter in SLOT_LETTERS:
                    return f"{ams_id}-{SLOT_LETTERS.index(letter)}"
        return None

    def _check_untracked_print(self, state: str, sdcard: dict[str, Any]) -> None:
        """Warn when the printer is printing but print_stats says standby.

        Seen on the SparkX i7 after a print started through Moonraker's API: the layer
        counter climbs while print_stats stays at "standby" with a counter of 0, so nothing
        is booked until the state catches up. The long standby while the printer heats,
        levels and purges keeps the layer at 0, which is why only layer > 0 counts.
        Nothing is booked from here: the spool is certain but the length is not known.
        """
        try:
            layer = int(sdcard.get("layer") or 0)
        except (TypeError, ValueError):
            layer = 0
        untracked = state == "standby" and layer > 0
        if untracked and not self._untracked_print:
            logger.warning(
                "creality_cfs printer %s: the printer is at layer %s but reports 'standby'; "
                "filament used now is not counted until it reports printing",
                self.printer_id,
                layer,
            )
        elif self._untracked_print and not untracked:
            logger.info(
                "creality_cfs printer %s: print state is '%s' again", self.printer_id, state
            )
        self._untracked_print = untracked

    def _skip_outage_gap(self, filament_used_mm: float) -> None:
        """Moonraker was unreachable mid-print: continue from the current counter.

        With a CFS the tray may have changed while nothing was watching, so the spool that
        fed the gap is not certain and the gap is never booked. A single toolhead has one
        spool, so its gap is booked as usual.
        """
        if not (self._has_cfs or self._cfs_seen):
            return
        gap_mm = filament_used_mm - (self._last_filament_used_mm or 0.0)
        self._last_filament_used_mm = filament_used_mm
        self._pullback_run_mm = 0.0
        self._gap_mm = 0.0           # a tool change that was under way is not followed up
        self._last_target = None
        if gap_mm > 0:
            logger.warning(
                "creality_cfs printer %s: %.1f mm extruded while Moonraker was unreachable "
                "were not booked (the active spool is not certain)",
                self.printer_id,
                gap_mm,
            )
        else:
            logger.info(
                "creality_cfs printer %s: Moonraker is reachable again; continuing from %.1f mm",
                self.printer_id,
                filament_used_mm,
            )

    async def _track_consumption(
        self,
        print_stats: dict[str, Any],
        box: dict[str, Any],
        sdcard: dict[str, Any] | None = None,
        rack: dict[str, Any] | None = None,
    ) -> None:
        if not print_stats:
            return

        new_state = str(print_stats.get("state") or "standby").lower()
        filename = str(print_stats.get("filename") or "").strip()
        filament_used_mm = float(print_stats.get("filament_used") or 0.0)
        total_duration_s = float(print_stats.get("total_duration") or 0.0)

        prev_state = self._print_state
        self._print_state = new_state
        if new_state != prev_state and (new_state in ACTIVE_PRINT_STATES or prev_state in ACTIVE_PRINT_STATES):
            # Starts, pauses, resumes and ends, so a log shows what the printer was doing.
            logger.info(
                "creality_cfs printer %s: print %s -> %s (%.1f mm used so far)",
                self.printer_id,
                prev_state,
                new_state,
                filament_used_mm,
            )
        if filename:
            self._print_filename = filename
        self._check_untracked_print(new_state, sdcard or {})

        active = new_state in ACTIVE_PRINT_STATES
        was_active = prev_state in ACTIVE_PRINT_STATES

        if self._enable_print_jobs:
            if not self._job_recovered and not active:
                self._job_recovered = True
                await self._finalize_stale_job(new_state)
            if active and self._job_id is None:
                self._job_recovered = True
                await self._open_job(filename, filament_used_mm, total_duration_s)

        if self._job_id is not None and not self._job_plan_saved:
            plan = self._resolve_plan(sdcard or {}, box)
            if not plan:
                plan = await self._plan_from_gcode(filename, box)
            if plan:
                self._job_plan_saved = True
                await self._db_save_job_plan(self._job_id, plan)

        if self._outage_in_print:
            self._outage_in_print = False
            # Also when the print ended meanwhile: the tray reading then says nothing about
            # which spool fed the gap.
            if was_active and self._last_filament_used_mm is not None:
                self._skip_outage_gap(filament_used_mm)

        if active and not was_active:
            self._print_used_cfs = False
            self._unattributed_mm = 0.0
            self._gap_mm = 0.0
            self._last_target = None
            self._pullback_run_mm = 0.0
        slot, target_spool_id = self._resolve_booking_target(box, rack or {}, active)
        if target_spool_id is not None:
            self._active_spool_id = target_spool_id
        if prev_state == "printing" and new_state == "paused" and self._toolhead_filament is False:
            # The firmware pauses the print when the toolhead sensor loses the filament.
            await self._on_runout(
                slot,
                target_spool_id if target_spool_id is not None else self._last_target,
                filament_used_mm,
                certain=target_spool_id is not None,
            )
        # No tray feeding while a CFS print is under way: a tool change in progress.
        # Includes the moment before the first tray reports as active: its own ~14 mm
        # load arrives then and belongs to that tray, like every later tool change.
        in_tool_change = slot is None and self._has_cfs and active

        delta_mm = 0.0
        if self._last_filament_used_mm is None:
            self._last_filament_used_mm = filament_used_mm
        elif filament_used_mm < self._last_filament_used_mm:
            if was_active and active:
                # Filament pulled back before a tool change: never consumed.
                pulled_mm = self._last_filament_used_mm - filament_used_mm
                self._credit_back(
                    target_spool_id if target_spool_id is not None else self._last_target,
                    pulled_mm,
                )
                self._learn_pullback(pulled_mm)
            # Otherwise Klipper reset the counter for a new print.
            self._last_filament_used_mm = filament_used_mm
        else:
            delta_mm = filament_used_mm - self._last_filament_used_mm
            self._last_filament_used_mm = filament_used_mm
            if delta_mm > 1.0:
                self._pullback_run_mm = 0.0      # extruding again: the pull-back is over

        job_ended = was_active and not active

        if self._enable_consumption_tracking:
            if target_spool_id is not None and self._gap_mm > 0 and active:
                self._add_pending(target_spool_id, self._gap_mm)
                self._gap_mm = 0.0
            if delta_mm > 0 and (active or was_active):
                if target_spool_id is not None:
                    # The incoming tray also gets what was extruded during the tool change
                    # (the constant ~14 mm load/prime seen between trays on the K2).
                    self._add_pending(target_spool_id, delta_mm)
                elif in_tool_change and self._last_target is not None:
                    # First poll after the tray unloaded: still the outgoing spool's extrusion.
                    self._add_pending(self._last_target, delta_mm)
                elif in_tool_change:
                    self._gap_mm += delta_mm
                else:
                    # Unknown slot or no spool assigned: never guess a spool.
                    if self._unattributed_mm == 0.0:
                        logger.warning(
                            "creality_cfs printer %s: filament is being used but no spool is "
                            "assigned to the active slot; not booking",
                            self.printer_id,
                        )
                    self._unattributed_mm += delta_mm
            self._last_target = None if in_tool_change else target_spool_id
            for spool_id in list(self._pending_mm):
                mm = self._pending_mm[spool_id]
                if not active or spool_id != target_spool_id:
                    await self._flush_pending(spool_id)
                    continue
                # A CFS tray that is feeding: hold back the last stretch, which the
                # printer may pull back before the next tool change.
                reserve = self._reserve_mm if self._print_used_cfs else 0.0
                if mm - reserve >= MIN_BOOK_DELTA_MM:
                    await self._flush_pending(spool_id, keep_mm=reserve)
            if job_ended:
                self._unattributed_mm += self._gap_mm
                self._gap_mm = 0.0
                if self._unattributed_mm > 0:
                    logger.warning(
                        "creality_cfs printer %s: %.1f mm extruded without a known spool were not booked",
                        self.printer_id,
                        self._unattributed_mm,
                    )
                self._unattributed_mm = 0.0

        if job_ended and self._job_id is not None:
            await self._close_job(new_state)
        elif self._job_id is not None:
            await self._persist_job_progress()

    def _resolve_booking_target(
        self, box: dict[str, Any], rack: dict[str, Any], printing: bool
    ) -> tuple[str | None, int | None]:
        """(slot, spool) that is feeding right now; None where it cannot be determined.

        Only a slot that is positively active and has a spool assigned counts; there is
        no fallback to the previously active spool.
        """
        slot = self._detect_active_slot_index(box)
        if slot is not None and self._has_cfs and printing:
            self._print_used_cfs = True
        if slot is None and self._has_cfs and printing and not self._print_used_cfs:
            # No CFS tray is feeding: the external spool, if one is loaded. Once a tray
            # has fed in this print, a gap is a tool change in progress, not the external spool.
            if _parse_creality_color(rack.get("color_value")) or self._material(rack.get("material_type")):
                slot = "255-0"
        if slot == TOOLHEAD_SLOT:
            return slot, self._slot_spools.get(TOOLHEAD_STORED_INDEX)
        return slot, (self._slot_spools.get(slot) if slot else None)

    def _add_pending(self, spool_id: int, mm: float) -> None:
        self._pending_mm[spool_id] = self._pending_mm.get(spool_id, 0.0) + mm

    async def _on_runout(
        self, slot: str | None, spool_id: int | None, used_mm: float, certain: bool = False
    ) -> None:
        """The print paused and the toolhead sensor reports no filament: the feeding spool is empty.

        Always logged and noted on the job. The spool's weight is only corrected when
        ``runout_empties_spool`` is on and a tray is positively feeding: a pause inside a
        tool change also reads "no filament" (it is retracted), and that spool is fine.
        """
        self._last_runout = {
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "slot": slot,
            "spool_id": spool_id,
            "certain": certain,
            "filament_used_mm": round(used_mm, 1),
        }
        logger.warning(
            "creality_cfs printer %s: filament ran out (print paused, toolhead sensor reports no "
            "filament) on %s, spool %s; FilaMan's remaining weight for it is probably too high%s",
            self.printer_id,
            slot or "an unknown slot",
            spool_id if spool_id is not None else "unknown",
            "" if self._runout_empties_spool or spool_id is None else " (turn on runout_empties_spool to correct it)",
        )
        if self._job_id is not None:
            await self._db_note_runout(self._job_id, self._last_runout)
        if self._runout_empties_spool and spool_id is not None and certain:
            await self._db_empty_spool(spool_id)

    async def _db_note_runout(self, job_id: int, runout: dict[str, Any]) -> None:
        try:
            async with async_session_maker() as db:
                job = await get_job(db, job_id)
                if job is None or job.status != "pending":
                    return
                meta = job.meta or {}
                job.meta = {**meta, "runouts": [*(meta.get("runouts") or []), runout]}
                await db.commit()
        except Exception as exc:
            logger.warning("creality_cfs printer %s failed to note the run-out: %s", self.printer_id, exc)

    async def _db_empty_spool(self, spool_id: int) -> None:
        """Take the spool's remaining weight to zero (FilaMan then marks it empty)."""
        try:
            async with async_session_maker() as db:
                service = SpoolService(db)
                spool = await service.get_spool(spool_id)
                if spool is None or not spool.remaining_weight_g or spool.remaining_weight_g <= 0:
                    return
                left = float(spool.remaining_weight_g)
                await service.record_adjustment(
                    spool,
                    "relative",
                    datetime.now(timezone.utc),
                    delta_weight_g=-left,
                    source="creality_cfs",
                    note=f"Filament ran out during {self._print_filename or 'a print'}; "
                    f"{left:.1f} g were still on record",
                )
                logger.warning(
                    "creality_cfs printer %s: spool %s set to empty (%.1f g were still on record)",
                    self.printer_id,
                    spool_id,
                    left,
                )
        except Exception as exc:
            logger.warning("creality_cfs printer %s failed to empty spool %s: %s", self.printer_id, spool_id, exc)

    def _learn_pullback(self, mm: float) -> None:
        """Keep the reserve above the longest pull-back this printer has shown."""
        if mm <= 0:
            return
        self._pullback_run_mm += mm
        wanted = min(RETRACT_RESERVE_MAX_MM, self._pullback_run_mm * RETRACT_RESERVE_MARGIN)
        if wanted > self._reserve_mm + 0.5:
            logger.info(
                "creality_cfs printer %s: pull-back of %.1f mm seen, holding back %.1f mm "
                "per tray from now on (was %.1f mm)",
                self.printer_id,
                self._pullback_run_mm,
                wanted,
                self._reserve_mm,
            )
            self._reserve_mm = wanted

    def _credit_back(self, spool_id: int | None, mm: float) -> None:
        """Take filament the printer pulled back off the spool's unbooked length."""
        if spool_id is None or mm <= 0:
            return
        have = self._pending_mm.get(spool_id, 0.0)
        taken = min(have, mm)
        if have - taken > 0.1:
            self._pending_mm[spool_id] = have - taken
        else:
            self._pending_mm.pop(spool_id, None)
        if mm - taken > 1.0:
            logger.warning(
                "creality_cfs printer %s: %.1f mm pulled back from spool %s was already booked",
                self.printer_id,
                mm - taken,
                spool_id,
            )

    async def _flush_pending(self, spool_id: int, keep_mm: float = 0.0) -> None:
        mm = self._pending_mm.get(spool_id, 0.0) - keep_mm
        if mm <= 0.1:
            if self._pending_mm.get(spool_id, 0.0) <= 0.1:
                self._pending_mm.pop(spool_id, None)
            return
        grams = await self._book_consumption_mm(spool_id, mm)
        if grams is None:
            # Booking failed: keep the millimetres and retry on the next poll.
            return
        left = self._pending_mm.get(spool_id, 0.0) - mm
        if left > 0.1:
            self._pending_mm[spool_id] = left
        else:
            self._pending_mm.pop(spool_id, None)
        if grams > 0 and self._job_id is not None:
            self._job_used_g[spool_id] = self._job_used_g.get(spool_id, 0.0) + grams
            self._job_booked_mm += mm
            await self._record_job_usage(spool_id)

    # -- Print Job lifecycle -------------------------------------------------
    # Live consumption stays the single source of spool deductions. The job is
    # completed with the grams we already booked; FilaMan's complete_job sees the
    # printer-booked ``print_consumption`` events and does not deduct again.

    async def _open_job(self, filename: str, used_mm: float, duration_s: float) -> None:
        await self._restore_reserve()
        existing = await self._db_find_pending_job()
        if existing is not None:
            seen_mm = existing.get("seen_mm")
            if seen_mm is None:
                seen_mm = existing["booked_mm"]   # job written by an older version
            if existing["filename"] == filename and used_mm >= seen_mm:
                self._job_id = existing["id"]
                self._job_used_g = existing["used_g"]
                self._job_booked_mm = existing["booked_mm"]
                self._job_plan_saved = existing["has_plan"]
                self._job_progress_saved = (
                    float(seen_mm),
                    bool(existing.get("has_cfs")),
                    round(self._reserve_mm, 1),
                )
                if existing.get("has_cfs"):
                    self._cfs_seen = True
                downtime_mm = max(0.0, used_mm - seen_mm)
                if self._has_cfs or self._cfs_seen:
                    # With a CFS the tray may have changed while we were not watching, so the
                    # spool is not certain: start from the current counter and book nothing for
                    # the downtime (same for length that was deliberately left unbooked).
                    self._last_filament_used_mm = used_mm
                    if downtime_mm > 0:
                        logger.warning(
                            "creality_cfs printer %s: %.1f mm extruded while the plugin was not "
                            "running were not booked (the active spool is not certain)",
                            self.printer_id,
                            downtime_mm,
                        )
                else:
                    # A single toolhead has one spool: book what was extruded since the last
                    # length that was accounted for (booked or deliberately skipped).
                    self._last_filament_used_mm = seen_mm
                logger.info(
                    "creality_cfs printer %s resumed print job #%s", self.printer_id, self._job_id
                )
                return
            await self._db_finalize_job(existing["id"], False, "stale")
        started_at = datetime.now(timezone.utc) - timedelta(seconds=max(0.0, duration_s))
        self._job_id = await self._db_create_job(filename, started_at)
        self._job_plan_saved = False
        self._gcode_plan_attempts = 0
        self._job_used_g = {}
        self._job_booked_mm = 0.0
        self._job_progress_saved = None

    async def _close_job(self, end_state: str) -> None:
        job_id = self._job_id
        self._job_id = None
        self._job_used_g = {}
        self._job_booked_mm = 0.0
        self._job_progress_saved = None
        if job_id is not None:
            await self._db_finalize_job(job_id, end_state == "complete", end_state)

    async def _finalize_stale_job(self, state: str) -> None:
        """A pending job left by a previous run while the printer is no longer printing."""
        existing = await self._db_find_pending_job()
        if existing is not None:
            await self._db_finalize_job(existing["id"], state == "complete", state)

    def _accounted_mm(self) -> float:
        """Counter value up to which every millimetre is booked or deliberately skipped.

        Length still waiting to be booked (pending, or held for the incoming tray) is not
        accounted for, so a restart cannot lose it or count it twice.
        """
        used = self._last_filament_used_mm or 0.0
        return max(0.0, used - sum(self._pending_mm.values()) - self._gap_mm)

    async def _persist_job_progress(self) -> None:
        """Store the accounted counter value (and whether a CFS was seen) on the open job,
        so a restart resumes from it instead of guessing from the booked length."""
        if self._job_id is None:
            return
        progress = (
            round(self._accounted_mm(), 1),
            self._has_cfs or self._cfs_seen,
            round(self._reserve_mm, 1),
        )
        if progress == self._job_progress_saved:
            return
        self._job_progress_saved = progress
        await self._db_save_job_progress(self._job_id, progress[0], progress[1], progress[2])

    async def _db_save_job_progress(
        self, job_id: int, seen_mm: float, has_cfs: bool, reserve_mm: float | None = None
    ) -> None:
        try:
            async with async_session_maker() as db:
                job = await get_job(db, job_id)
                if job is None or job.status != "pending":
                    return
                job.meta = {
                    **(job.meta or {}),
                    "seen_mm": seen_mm,
                    "has_cfs": has_cfs,
                    **({"reserve_mm": reserve_mm} if reserve_mm is not None else {}),
                }
                await db.commit()
        except Exception as exc:
            logger.warning("creality_cfs printer %s failed to save job progress: %s", self.printer_id, exc)

    async def _record_job_usage(self, spool_id: int) -> None:
        if self._job_id is None:
            return
        await self._db_record_job_usage(
            self._job_id, spool_id, dict(self._job_used_g), self._job_booked_mm
        )

    async def _fetch_gcode_filament_g(self, filename: str) -> list[float] | None:
        """Planned grams read from the tail of the G-code file; None if unavailable."""
        if not self._session or not filename:
            return None
        url = f"{self._moonraker_url}/server/files/gcodes/{quote(filename)}"
        try:
            async with self._get(url, headers={"Range": f"bytes=-{GCODE_TAIL_BYTES}"}) as resp:
                # Only a partial answer: without Range support the whole file would follow.
                if resp.status != 206 or (resp.content_length or 0) > GCODE_TAIL_BYTES * 2:
                    return None
                text = (await resp.read()).decode("utf-8", "ignore")
        except Exception as exc:
            logger.debug("creality_cfs printer %s: could not read the G-code footer: %s", self.printer_id, exc)
            return None
        return parse_gcode_filament_g(text)

    async def _plan_from_gcode(self, filename: str, box: dict[str, Any]) -> list[dict[str, Any]]:
        """Plan for printers whose Moonraker metadata lacks ``filament_used_g``.

        A few attempts per job, so a printer without Range support is not asked on every poll.
        """
        if self._gcode_plan_attempts >= GCODE_PLAN_ATTEMPTS:
            return []
        grams = await self._fetch_gcode_filament_g(filename)
        if grams is None:
            self._gcode_plan_attempts += 1
            return []
        return self._resolve_plan({}, box, planned_g=grams)

    def _resolve_plan(
        self, sdcard: dict[str, Any], box: dict[str, Any], planned_g: Any = None
    ) -> list[dict[str, Any]]:
        """Slicer-planned grams per tool, mapped to the CFS slot and spool.

        Display only (stored in ``job.meta``): auto-refill can switch slots mid
        print, so attribution always comes from the live active-slot tracking.
        """
        meta = ((sdcard.get("cur_print_data") or {}).get("metadata")) or {}
        return plan_from_metadata(
            planned_g if planned_g is not None else meta.get("filament_used_g"),
            box.get("map") if isinstance(box.get("map"), dict) else None,
            self._slot_spools if self._has_cfs else {},
        )

    async def _db_save_job_plan(self, job_id: int, plan: list[dict[str, Any]]) -> None:
        try:
            async with async_session_maker() as db:
                job = await get_job(db, job_id)
                if job is None or job.status != "pending":
                    return
                job.meta = {
                    **(job.meta or {}),
                    "planned": plan,
                    "planned_total_g": round(sum(p["planned_g"] for p in plan), 2),
                }
                for spool_id, grams in planned_usage_rows(plan, {u.spool_id for u in job.usages}):
                    db.add(PrintJobUsage(print_job_id=job.id, spool_id=spool_id, planned_weight_g=grams))
                for usage in job.usages:
                    if not usage.planned_weight_g:
                        usage.planned_weight_g = sum(
                            p["planned_g"] for p in plan if p.get("spool_id") == usage.spool_id
                        )
                await db.commit()
        except Exception as exc:
            logger.warning("creality_cfs printer %s failed to save job plan: %s", self.printer_id, exc)

    async def _db_load_reserve(self) -> float | None:
        """Pull-back reserve learned by an earlier run, read from this printer's latest jobs."""
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(PrintJob)
                    .where(PrintJob.printer_id == self.printer_id)
                    .order_by(PrintJob.id.desc())
                    .limit(10)
                )
                for job in result.scalars().all():
                    meta = job.meta or {}
                    if meta.get("driver") == self.driver_key and meta.get("reserve_mm") is not None:
                        return float(meta["reserve_mm"])
        except Exception as exc:
            logger.warning("creality_cfs printer %s reserve lookup failed: %s", self.printer_id, exc)
        return None

    async def _restore_reserve(self) -> None:
        """Start from the reserve a previous run learned instead of from the floor."""
        if self._reserve_loaded:
            return
        self._reserve_loaded = True
        stored = await self._db_load_reserve()
        if stored is not None and stored > self._reserve_mm:
            self._reserve_mm = min(RETRACT_RESERVE_MAX_MM, stored)
            logger.info(
                "creality_cfs printer %s: holding back %.1f mm per tray, as learned before",
                self.printer_id,
                self._reserve_mm,
            )

    async def _db_find_pending_job(self) -> dict[str, Any] | None:
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(PrintJob)
                    .where(
                        PrintJob.printer_id == self.printer_id,
                        PrintJob.status == "pending",
                        PrintJob.source == "api",
                    )
                    .order_by(PrintJob.id.desc())
                )
                for job in result.scalars().all():
                    meta = job.meta or {}
                    if meta.get("driver") != self.driver_key:
                        continue
                    return {
                        "id": job.id,
                        "filename": meta.get("filename", ""),
                        "booked_mm": float(meta.get("booked_mm") or 0.0),
                        "used_g": {int(k): float(v) for k, v in (meta.get("used_g") or {}).items()},
                        "has_plan": bool(meta.get("planned")),
                        "seen_mm": float(meta["seen_mm"]) if meta.get("seen_mm") is not None else None,
                        "has_cfs": bool(meta.get("has_cfs")),
                    }
        except Exception as exc:
            logger.warning("creality_cfs printer %s job lookup failed: %s", self.printer_id, exc)
        return None

    async def _db_create_job(self, filename: str, started_at: datetime) -> int | None:
        try:
            async with async_session_maker() as db:
                job = PrintJob(
                    name=Path(filename).stem if filename else "Creality print",
                    printer_id=self.printer_id,
                    status="pending",
                    source="api",
                    started_at=started_at,
                    meta={
                        "driver": self.driver_key,
                        "filename": filename,
                        "used_g": {},
                        "booked_mm": 0.0,
                    },
                )
                db.add(job)
                await db.commit()
                logger.info(
                    "creality_cfs printer %s opened print job #%s (%s)",
                    self.printer_id,
                    job.id,
                    filename,
                )
                return job.id
        except Exception as exc:
            logger.exception("creality_cfs printer %s failed to open print job: %s", self.printer_id, exc)
            return None

    async def _db_record_job_usage(
        self, job_id: int, spool_id: int, used_g: dict[int, float], booked_mm: float
    ) -> None:
        try:
            async with async_session_maker() as db:
                job = await get_job(db, job_id)
                if job is None or job.status != "pending":
                    return
                if not any(u.spool_id == spool_id for u in job.usages):
                    db.add(PrintJobUsage(print_job_id=job.id, spool_id=spool_id, planned_weight_g=0.0))
                job.meta = {
                    **(job.meta or {}),
                    "used_g": {str(k): round(v, 3) for k, v in used_g.items()},
                    "booked_mm": round(booked_mm, 1),
                }
                await db.commit()
        except Exception as exc:
            logger.exception("creality_cfs printer %s failed to update print job: %s", self.printer_id, exc)

    async def _db_finalize_job(self, job_id: int, success: bool, end_state: str) -> None:
        try:
            async with async_session_maker() as db:
                job = await get_job(db, job_id)
                if job is None or job.status != "pending":
                    return
                used = {int(k): float(v) for k, v in ((job.meta or {}).get("used_g") or {}).items()}
                job.meta = {**(job.meta or {}), "end_state": end_state}
                if not success:
                    job.notes = f"Print ended in state '{end_state}'"
                else:
                    # Only a finished print is comparable: a cancelled one is partial by nature.
                    check = compare_plan((job.meta or {}).get("planned") or [], used)
                    if check is not None:
                        job.meta = {**job.meta, "plan_check": check}
                        if check["flagged"]:
                            note = plan_check_note(check)
                            job.notes = f"{job.notes}\n{note}" if job.notes else note
                            logger.warning("creality_cfs printer %s job #%s: %s", self.printer_id, job_id, note)
                if not success and sum(used.values()) <= 0:
                    await cancel_job(db, job)
                    return
                override = usage_override([(u.id, u.spool_id) for u in job.usages], used)
                await complete_job(db, job, usages_override=override, success=success)
        except Exception as exc:
            logger.exception("creality_cfs printer %s failed to finish print job #%s: %s", self.printer_id, job_id, exc)

    async def _book_consumption_mm(self, spool_id: int, length_mm: float) -> float | None:
        """Book extruded length on a spool.

        Returns the grams booked, 0.0 when there is nothing to book (spool gone or zero
        weight; do not retry) or None on a failure worth retrying.
        """
        try:
            async with async_session_maker() as db:
                result = await db.execute(
                    select(Spool)
                    .where(Spool.id == spool_id)
                    .options(selectinload(Spool.filament))
                )
                spool = result.scalar_one_or_none()
                if spool is None:
                    return 0.0

                filament = spool.filament
                diameter = (
                    float(filament.diameter_mm)
                    if filament and getattr(filament, "diameter_mm", None)
                    else self._default_diameter
                )
                density = (
                    float(filament.density_g_cm3)
                    if filament and getattr(filament, "density_g_cm3", None)
                    else self._default_density
                )
                grams = round(_mm_to_grams(length_mm, diameter, density), 3)
                if grams <= 0:
                    return 0.0

                note = (
                    f"Print: {self._print_filename} ({length_mm:.1f} mm)"
                    if self._print_filename
                    else f"Print consumption ({length_mm:.1f} mm)"
                )
                service = SpoolService(db)
                await service.record_consumption(
                    spool=spool,
                    delta_weight_g=grams,
                    event_at=datetime.now(timezone.utc),
                    source="creality_cfs",
                    note=note,
                )
                await db.commit()
                logger.info(
                    "creality_cfs printer %s booked %.3fg (%.1fmm) on spool #%s",
                    self.printer_id,
                    grams,
                    length_mm,
                    spool_id,
                )
                return grams
        except Exception as exc:
            logger.exception(
                "creality_cfs printer %s failed to book %.1fmm on spool #%s: %s",
                self.printer_id,
                length_mm,
                spool_id,
                exc,
            )
            return None

    async def _load_spool_details(
        self,
        spool_id: int | None,
        filament_data: dict[str, Any],
    ) -> dict[str, Any]:
        """Resolve vendor, name, material, color, and temps from DB with fallback."""
        material = str(filament_data.get("material_type") or filament_data.get("material") or "PLA")
        color = str(filament_data.get("color") or filament_data.get("color_hex") or "FFFFFF").lstrip("#").upper()[:6]
        min_temp = int(filament_data.get("nozzle_temp_min") or 190)
        max_temp = int(filament_data.get("nozzle_temp_max") or 230)
        vendor = "Generic"
        name = material

        if isinstance(spool_id, int):
            try:
                async with async_session_maker() as db:
                    result = await db.execute(
                        select(Spool)
                        .where(Spool.id == spool_id)
                        .options(selectinload(Spool.filament).selectinload(Filament.manufacturer))
                    )
                    spool = result.scalar_one_or_none()
                    if spool and spool.filament:
                        fil = spool.filament
                        if getattr(fil, "material_type", None):
                            material = str(fil.material_type)
                        if getattr(fil, "designation", None):
                            name = str(fil.designation)
                        if getattr(fil, "manufacturer", None) and getattr(fil.manufacturer, "name", None):
                            vendor = str(fil.manufacturer.name)
                        if getattr(fil, "extruder_temp_min", None):
                            min_temp = int(fil.extruder_temp_min)
                        if getattr(fil, "extruder_temp_max", None):
                            max_temp = int(fil.extruder_temp_max)
            except Exception as exc:
                logger.debug("creality_cfs spool #%s DB lookup fallback: %s", spool_id, exc)

        return {
            "type": material,
            "vendor": vendor,
            "name": name,
            "color": color or "FFFFFF",
            "minTemp": min_temp,
            "maxTemp": max_temp,
        }

    async def _push_to_creality_ws(
        self,
        ams_id: int,
        tray_id: int,
        details: dict[str, Any],
    ) -> None:
        """Push assigned filament to Creality CFS touchscreen via ws://<host>:9999."""
        if not self._enable_ws_writeback or not self._has_cfs or not self._session:
            return
        host = self._printer_host
        if not host:
            return

        # Creality protocol: boxId=0 is External Spool, boxId=1..4 are CFS units
        box_id = 0 if ams_id >= 200 else ams_id + 1
        slot_id = 0 if box_id == 0 else tray_id
        creality_color = f"#0{details['color'].lower()}"

        payload = {
            "method": "set",
            "params": {
                "modifyMaterial": {
                    "boxId": box_id,
                    "id": slot_id,
                    "type": details["type"],
                    "vendor": details["vendor"],
                    "name": details["name"],
                    "color": creality_color,
                    "minTemp": details["minTemp"],
                    "maxTemp": details["maxTemp"],
                }
            },
        }

        ws_url = f"ws://{host}:{self._ws_port}/"
        for attempt in range(1, WS_PUSH_ATTEMPTS + 1):
            try:
                replies = await self._ws_push_once(ws_url, payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if attempt < WS_PUSH_ATTEMPTS:
                    logger.debug(
                        "creality_cfs printer %s WS write-back attempt %d failed: %s",
                        self.printer_id,
                        attempt,
                        exc,
                    )
                    await asyncio.sleep(WS_RETRY_DELAY_S * attempt)
                    continue
                logger.warning(
                    "creality_cfs printer %s WS write-back to %s failed after %d attempts: %s",
                    self.printer_id,
                    ws_url,
                    attempt,
                    exc,
                )
                return
            logger.info(
                "creality_cfs printer %s pushed modifyMaterial to %s (boxId=%s id=%s %s %s)%s",
                self.printer_id,
                ws_url,
                box_id,
                slot_id,
                details["type"],
                creality_color,
                f" after {attempt} attempts" if attempt > 1 else "",
            )
            # The printer's reply format is not documented, so it is only recorded (for
            # learning it from a real run), not checked.
            logger.debug("creality_cfs printer %s write-back replies: %s", self.printer_id, replies)
            return

    async def _ws_push_once(self, ws_url: str, payload: dict[str, Any]) -> list[str]:
        """One connection: heartbeat, then the modifyMaterial request; returns what the printer answered."""
        assert self._session is not None
        replies: list[str] = []
        async with self._session.ws_connect(ws_url, timeout=_ws_timeout(WS_CONNECT_TIMEOUT_S)) as ws:
            for message in ({"ModeCode": "heart_beat"}, payload):
                await ws.send_str(json.dumps(message))
                try:
                    reply = await asyncio.wait_for(ws.receive(), timeout=1.0)
                    replies.append(str(getattr(reply, "data", reply))[:200])
                except asyncio.TimeoutError:
                    replies.append("(no reply within 1 s)")
        return replies
    def _rebuild_slots(
        self,
        box: dict[str, Any],
        rack: dict[str, Any],
        sensor_detected: bool | None,
    ) -> None:
        connected_boxes: list[tuple[int, str, dict[str, Any]]] = []
        for ams_id in range(4):
            unit_key = f"T{ams_id + 1}"
            unit = box.get(unit_key)
            if isinstance(unit, dict) and unit.get("state") == "connect":
                connected_boxes.append((ams_id, unit_key, unit))

        slots: list[dict[str, Any]] = []
        ams_units: list[dict[str, Any]] = []

        if connected_boxes:
            if not self._has_cfs:
                logger.info(
                    "creality_cfs printer %s: CFS %s (%d unit%s)",
                    self.printer_id,
                    "connected again" if self._cfs_seen else "detected",
                    len(connected_boxes),
                    "" if len(connected_boxes) == 1 else "s",
                )
            self._has_cfs = True
            self._cfs_seen = True
            ext_idx = "255-0"
            ext_meta = self._slot_meta.get(ext_idx, {})
            ext_color = _parse_creality_color(rack.get("color_value")) or ext_meta.get("color", "")
            ext_mat = self._material(rack.get("material_type")) or ext_meta.get("material", "")
            slots.append(
                {
                    "slot_index": ext_idx,
                    "slot_name": "External Spool",
                    "slot_kind": "external",
                    "tray_info_idx": "",
                    "tray_type": ext_mat,
                    "tray_color": ext_color,
                    "present": bool(ext_color or ext_mat or self._slot_spools.get(ext_idx)),
                    "spool_id": self._slot_spools.get(ext_idx),
                }
            )

            for ams_id, unit_key, unit in connected_boxes:
                colors = unit.get("color_value") or []
                materials = unit.get("material_type") or []
                ams_units.append(
                    {
                        "ams_id": ams_id,
                        "tray_count": 4,
                        "humidity": _to_number(unit.get("dry_and_humidity")),
                        "temp": _to_number(unit.get("temperature")),
                        "serial": str(unit.get("sn") or unit_key),
                        # Not used by FilaMan's own screens yet; the name of the CFS model
                        # (a K1/K2 reports no type: a regular "CFS").
                        "model_name": cfs_model_name(box.get("type")),
                        "cfs_type": str(box.get("type") or "") or None,
                    }
                )

                for tray_id in range(4):
                    slot_index = f"{ams_id}-{tray_id}"
                    meta = self._slot_meta.get(slot_index, {})
                    raw_color = colors[tray_id] if tray_id < len(colors) else ""
                    raw_mat = materials[tray_id] if tray_id < len(materials) else ""
                    color = _parse_creality_color(raw_color) or meta.get("color", "")
                    mat = self._material(raw_mat) or meta.get("material", "")
                    slots.append(
                        {
                            "slot_index": slot_index,
                            "slot_name": f"CFS {ams_id + 1}{SLOT_LETTERS[tray_id]}",
                            "slot_kind": "tray",
                            "tray_info_idx": "",
                            "tray_type": mat,
                            "tray_color": color,
                            "present": bool(color or mat or self._slot_spools.get(slot_index)),
                            "spool_id": self._slot_spools.get(slot_index),
                        }
                    )
        else:
            if self._has_cfs:
                printing = self._print_state in ACTIVE_PRINT_STATES
                (logger.warning if printing else logger.info)(
                    "creality_cfs printer %s: CFS no longer reported%s",
                    self.printer_id,
                    "; nothing is booked until it is back" if printing else "",
                )
            self._has_cfs = False
            th_idx = "0-0"
            meta = self._slot_meta.get(th_idx, {})
            spool_id = self._slot_spools.get(th_idx)
            present = sensor_detected if sensor_detected is not None else bool(spool_id)
            slots.append(
                {
                    "slot_index": th_idx,
                    "slot_name": "Toolhead 1",
                    "slot_kind": "toolhead",
                    "tray_info_idx": "",
                    "tray_type": meta.get("material", ""),
                    "tray_color": meta.get("color", ""),
                    "present": present,
                    "spool_id": spool_id,
                }
            )

        self._slots = slots
        self._ams_units = ams_units

    def _build_ams_info(self) -> dict[str, Any]:
        return {
            "ams_count": len(self._ams_units),
            "ams_type": "Creality CFS" if self._has_cfs else "Creality",
            "slot_count": len(self._slots),
            "external_spool": self._has_cfs,
            "ams_units": self._ams_units,
        }

    def _emit_slots_update(self) -> None:
        self.emit(
            {
                "event_type": "slots_update",
                "slots": self._slots,
                "ams_info": self._build_ams_info(),
                "active_spool_id": self._active_spool_id,
            }
        )

    async def send_filament_to_tray(
        self,
        ams_id: int,
        tray_id: int,
        filament_data: dict[str, Any],
        spool_id: int | None = None,
    ) -> None:
        if spool_id is None:
            spool_id = filament_data.get("id")
        slot_index = f"{ams_id}-{tray_id}"
        details = await self._load_spool_details(spool_id, filament_data)

        async with self._lock:
            if isinstance(spool_id, int):
                for old_idx, sid in list(self._slot_spools.items()):
                    if sid == spool_id and old_idx != slot_index:
                        self._slot_spools.pop(old_idx, None)
                        self._slot_meta.pop(old_idx, None)
                self._slot_spools[slot_index] = spool_id
                self._active_spool_id = spool_id

            self._slot_meta[slot_index] = {
                "material": details["type"],
                "color": details["color"],
            }

            for slot in self._slots:
                if slot["slot_index"] == slot_index:
                    slot["spool_id"] = spool_id
                    slot["tray_type"] = details["type"]
                    slot["tray_color"] = details["color"]
                    slot["present"] = True
                elif isinstance(spool_id, int) and slot.get("spool_id") == spool_id:
                    slot["spool_id"] = None

            self._emit_slots_update()

        await self._push_to_creality_ws(ams_id, tray_id, details)

    def health(self) -> dict[str, Any]:
        return {
            "driver_key": self.driver_key,
            "printer_id": self.printer_id,
            "running": self._running,
            "connected": self._connected,
            "moonraker_url": self._moonraker_url,
            "api_key_configured": bool(self._api_key),
            "consecutive_failures": self._consecutive_failures,
            "untracked_print": self._untracked_print,
            "last_error": self._last_error,
            "last_error_at": self._last_error_at,
            "last_success_at": self._last_success_at,
            "has_cfs": self._has_cfs,
            "ws_writeback": self._enable_ws_writeback and self._has_cfs,
            "print_state": self._print_state,
            "print_filename": self._print_filename,
            "consumption_tracking": self._enable_consumption_tracking,
            "print_jobs": self._enable_print_jobs,
            "retract_reserve_mm": round(self._reserve_mm, 1),
            "last_runout": self._last_runout,
            "print_job_id": self._job_id,
            "filament_used_mm": round(self._last_filament_used_mm or 0.0, 1),
            "active_spool_id": self._active_spool_id,
            "ams_count": len(self._ams_units),
            "slot_count": len(self._slots),
            "slots": self._slots,
        }