"""Database side of the driver: Print Jobs, spool bookings and slot assignments.

A mixin of ``Driver``: the methods only need the few attributes declared below, and the
tests replace them on an instance to run without a database.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.core.database import async_session_maker
from app.models import Filament, PrintJob, PrintJobUsage, PrinterSlot, Spool
from app.services.print_job_service import cancel_job, complete_job, get_job
from app.services.spool_service import SpoolService

from .constants import logger
from .parsing import _mm_to_grams, slot_no_implies_cfs
from .plan import compare_plan, plan_check_note, planned_usage_rows, usage_override


class Store:
    # Set by Driver (and BaseDriver); declared here so the mixin is type-checked on its own.
    printer_id: int
    driver_key: str
    _slot_spools: dict[str, int]
    _active_spool_id: int | None
    _print_filename: str
    _default_density: float
    _default_diameter: float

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
