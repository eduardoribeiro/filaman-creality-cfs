from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from typing import Any, Callable
from urllib.parse import quote, urlparse

import aiohttp

# Re-exported: tests and users import these names from the driver.
from .constants import (  # noqa: F401
    ACTIVE_PRINT_STATES,
    BACKOFF_MAX_S,
    MAX_ERROR_LEN,
    MIN_BOOK_DELTA_MM,
    RETRACT_RESERVE_MARGIN,
    RETRACT_RESERVE_MAX_MM,
    RETRACT_RESERVE_MM,
    SLOT_LETTERS,
    TOOLHEAD_SLOT,
    TOOLHEAD_STORED_INDEX,
    WS_CONNECT_TIMEOUT_S,
    WS_PUSH_ATTEMPTS,
    WS_RETRY_DELAY_S,
)
from .display import (  # noqa: F401
    DISPLAY_STATES,
    MIN_PROGRESS_FOR_ETA,
    PREPARE_DISPLAY_STATE,
    _as_int,
    active_tray_number,
    build_display_state,
    cfs_model_name,
)
from .parsing import (  # noqa: F401
    CREALITY_MATERIAL_MAP,
    GCODE_PLAN_ATTEMPTS,
    GCODE_TAIL_BYTES,
    _GCODE_FILAMENT_G,
    _config_number,
    _mm_to_grams,
    _parse_creality_color,
    _parse_creality_material,
    _slot_name_to_index,
    _to_number,
    parse_gcode_filament_g,
    parse_material_codes,
    slot_no_implies_cfs,
)
from .plan import (  # noqa: F401
    PLAN_SPOOL_WARN_G,
    PLAN_SPOOL_WARN_PCT,
    PLAN_TOTAL_WARN_G,
    PLAN_TOTAL_WARN_PCT,
    _deviation,
    compare_plan,
    plan_check_note,
    plan_from_metadata,
    planned_usage_rows,
    usage_override,
)

from app.plugins.base import BaseDriver

from .consumption import ConsumptionMixin

logger = logging.getLogger(__name__)


class Driver(ConsumptionMixin, BaseDriver):
    driver_key = "creality_cfs"

    def __init__(
        self,
        printer_id: int,
        config: dict[str, Any],
        emitter: Callable[[dict[str, Any]], None],
    ):
        super().__init__(printer_id, config, emitter)
        self._running = False   # also set by BaseDriver; declared so it is type-checked here
        self._moonraker_url = str(config.get("moonraker_url", "")).rstrip("/")
        # Optional Moonraker API key (sent as X-Api-Key). Never logged or put in health().
        self._api_key = str(config.get("api_key") or "").strip()
        self._enable_ws_writeback = bool(config.get("enable_ws_writeback", False))
        # Bad settings never stop the constructor; validate_config() reports them all at once.
        self._config_problems = []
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
        self._unknown_codes = set()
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
        self._toolhead_filament = None   # toolhead sensor at the last poll
        self._last_runout = None
        # print_stats says standby while the printer is physically printing (see _check_untracked_print)
        self._untracked_print = False
        # Print jobs are built from the booked consumption, so they need tracking.
        self._enable_print_jobs = self._enable_consumption_tracking and bool(
            config.get("enable_print_jobs", True)
        )

        self._connected = False
        self._session = None
        self._poll_task = None
        # Guards the slot model (_slots / _slot_spools) against send_filament_to_tray.
        # Consumption tracking only runs on the poll task, so it never holds it across DB I/O.
        self._lock = asyncio.Lock()

        # Poll health: consecutive failures drive the backoff, the rest shows in health().
        self._consecutive_failures = 0
        self._last_error = None
        self._last_error_at = None
        self._last_success_at = None

        self._discovered_objects = None
        self._sensor_objects = []

        self._slots = []
        self._ams_units = []
        self._has_cfs = False
        self._slot_spools = {}
        self._slot_meta = {}
        self._active_spool_id = None
        # Sticky: once a CFS has been reported (or FilaMan has CFS slots for this printer),
        # "no CFS reported" is a glitch, never a single-toolhead printer.
        self._cfs_seen = False

        # Print job & filament consumption tracking
        self._print_state = "standby"
        self._print_filename = ""
        self._last_filament_used_mm = None
        # Moonraker was unreachable while a print was active: what was extruded meanwhile
        # (and any tray change in between) was never seen.
        self._outage_in_print = False
        # Cached for get_display_state(): FilaMan reads it on every display poll.
        self._display_live = None
        # Extruded mm not yet booked, per spool (kept until the booking succeeds)
        self._pending_mm = {}
        self._unattributed_mm = 0.0
        self._print_used_cfs = False
        self._last_target = None   # spool that was feeding at the previous poll
        self._gap_mm = 0.0              # extruded during a CFS tool change, goes to the incoming tray

        # FilaMan Print Job for the print in progress (None when idle)
        self._job_id = None
        self._job_used_g = {}
        self._job_booked_mm = 0.0
        self._job_recovered = False
        self._job_plan_saved = False
        self._gcode_plan_attempts = 0
        self._job_progress_saved = None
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
