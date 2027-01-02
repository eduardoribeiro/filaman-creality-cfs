"""The attributes and small helpers every part of the driver shares.

``Driver.__init__`` sets the attributes; they are declared here once so the mixins
(store, jobs, consumption, slots) are type-checked against the same names.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable
from urllib.parse import urlparse

import aiohttp

from .constants import logger
from .parsing import (
    _parse_creality_material,
)


class DriverBase:
    # From BaseDriver and Driver, declared so the mixins can use them.
    printer_id: int
    driver_key: str
    emit: Callable[[dict[str, Any]], None]

    _running: bool
    _moonraker_url: str
    _api_key: str
    _enable_ws_writeback: bool
    _config_problems: list[str]
    _ws_port: int
    _poll_interval: float
    _timeout: float
    _default_density: float
    _default_diameter: float
    _material_codes: dict[str, str]
    _unknown_codes: set[str]
    _enable_consumption_tracking: bool
    _runout_empties_spool: bool
    _reserve_floor_mm: float
    _reserve_mm: float
    _pullback_run_mm: float
    _toolhead_filament: bool | None
    _last_runout: dict[str, Any] | None
    _untracked_print: bool
    _enable_print_jobs: bool
    _connected: bool
    _session: aiohttp.ClientSession | None
    _poll_task: asyncio.Task[None] | None
    _lock: asyncio.Lock
    _consecutive_failures: int
    _last_error: str | None
    _last_error_at: str | None
    _last_success_at: str | None
    _discovered_objects: set[str] | None
    _sensor_objects: list[str]
    _slots: list[dict[str, Any]]
    _ams_units: list[dict[str, Any]]
    _has_cfs: bool
    _slot_spools: dict[str, int]
    _slot_meta: dict[str, dict[str, str]]
    _active_spool_id: int | None
    _cfs_seen: bool
    _print_state: str
    _print_filename: str
    _last_filament_used_mm: float | None
    _outage_in_print: bool
    _display_live: dict[str, Any] | None
    _pending_mm: dict[int, float]
    _unattributed_mm: float
    _print_used_cfs: bool
    _last_target: int | None
    _gap_mm: float
    _job_id: int | None
    _job_used_g: dict[int, float]
    _job_booked_mm: float
    _job_recovered: bool
    _job_plan_saved: bool
    _gcode_plan_attempts: int
    _job_progress_saved: tuple[float, bool, float] | None
    _reserve_loaded: bool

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
