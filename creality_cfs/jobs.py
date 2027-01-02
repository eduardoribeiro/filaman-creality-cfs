"""The FilaMan Print Job of the running print: open, follow, plan, close.

A mixin of ``Driver``. The job is completed with the grams the driver already booked live.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

from .constants import (
    RETRACT_RESERVE_MAX_MM,
    logger,
)
from .parsing import (
    GCODE_PLAN_ATTEMPTS,
    GCODE_TAIL_BYTES,
    parse_gcode_filament_g,
)
from .plan import (
    plan_from_metadata,
)
from .store import Store


class JobsMixin(Store):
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
