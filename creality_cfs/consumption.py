"""Turning the extrusion counter into spool bookings.

A mixin of ``Driver``: attributes each millimetre to the feeding tray's spool, holds back a
reserve for the pull-back, learns it, skips gaps that cannot be attributed and flushes bookings.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .constants import (
    ACTIVE_PRINT_STATES,
    MIN_BOOK_DELTA_MM,
    RETRACT_RESERVE_MARGIN,
    RETRACT_RESERVE_MAX_MM,
    TOOLHEAD_SLOT,
    TOOLHEAD_STORED_INDEX,
    logger,
)
from .jobs import JobsMixin
from .parsing import (
    _parse_creality_color,
)
from .slots import SlotsMixin


class ConsumptionMixin(JobsMixin, SlotsMixin):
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
