"""Print Job lifecycle tests. Run without the FilaMan backend by stubbing ``app``;
the four ``_db_*`` seams and ``_book_consumption_mm`` are faked, so no DB is touched."""
import asyncio
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STUBBED: list[str] = []


def _stub_app():
    if "app" in sys.modules:
        return
    def mod(name, **attrs):
        m = types.ModuleType(name)
        m.__dict__.update(attrs)
        sys.modules[name] = m
        STUBBED.append(name)
    for name in ("app", "app.core", "app.plugins", "app.services", "app.models"):
        mod(name)
    mod("app.core.database", async_session_maker=None)
    mod("app.models", Filament=object, PrintJob=object, PrintJobUsage=object, PrinterSlot=object, Spool=object)
    class BaseDriver:
        def __init__(self, printer_id, config, emitter):
            self.printer_id, self.config, self.emitter, self._running = printer_id, config, emitter, False
    mod("app.plugins.base", BaseDriver=BaseDriver)
    mod("app.services.print_job_service", cancel_job=None, complete_job=None, get_job=None)
    mod("app.services.spool_service", SpoolService=object)
    for n in ("sqlalchemy", "sqlalchemy.orm", "aiohttp"):
        if n not in sys.modules:
            try:
                __import__(n)
            except ImportError:
                mod(n, select=None, selectinload=None, ClientSession=None, ClientTimeout=None)


def setUpModule():
    _stub_app()


def tearDownModule():
    for n in STUBBED:
        sys.modules.pop(n, None)
    sys.modules.pop("creality_cfs.driver", None)


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class FakeDriverMixin:
    """Driver with in-memory job storage and spool bookings."""

    def make(self, **cfg):
        from creality_cfs.driver import Driver

        d = Driver(1, {"moonraker_url": "http://printer:7125", **cfg}, lambda e: None)
        d.jobs = {}          # id -> {"filename","used_g","booked_mm","status","success","state"}
        d.deductions = []    # (spool_id, grams) live bookings: the ONLY spool deductions
        d.next_id = 1
        d._has_cfs = True
        d._slot_spools = {"0-0": 11, "0-1": 12, "1-2": 13}

        async def find():
            for jid, j in d.jobs.items():
                if j["status"] == "pending":
                    return {"id": jid, "filename": j["filename"], "booked_mm": j["booked_mm"], "used_g": dict(j["used_g"])}
            return None

        async def create(filename, started_at):
            jid = d.next_id
            d.next_id += 1
            d.jobs[jid] = {"filename": filename, "used_g": {}, "booked_mm": 0.0, "status": "pending"}
            return jid

        async def record(jid, spool_id, used_g, booked_mm):
            d.jobs[jid]["used_g"] = dict(used_g)
            d.jobs[jid]["booked_mm"] = booked_mm

        async def finalize(jid, success, state):
            j = d.jobs[jid]
            if j["status"] != "pending":
                return
            total = sum(j["used_g"].values())
            j["status"] = "cancelled" if (not success and total <= 0) else ("completed" if success else "failed")
            j["state"] = state

        async def book(spool_id, mm):
            grams = round(mm * 0.003, 3)
            d.deductions.append((spool_id, grams))
            return grams

        d._db_find_pending_job, d._db_create_job = find, create
        d._db_record_job_usage, d._db_finalize_job = record, finalize
        d._book_consumption_mm = book
        return d

    def poll(self, d, state, used_mm, active="1A", filename="cube.gcode"):
        stats = {"state": state, "filename": filename, "filament_used": used_mm, "total_duration": 60}
        box = {"T1": {"state": "connect", "filament": active}}
        run(d._track_consumption(stats, box))


class PrintJobTests(FakeDriverMixin, unittest.TestCase):
    def test_multi_spool_print_completes_without_double_deduction(self):
        d = self.make()
        self.poll(d, "standby", 0)
        self.poll(d, "printing", 0, "1A")
        self.assertEqual(len(d.jobs), 1)
        self.poll(d, "printing", 1000, "1A")
        self.poll(d, "printing", 2000, "1B")   # CFS swap
        self.poll(d, "printing", 3000, "1B")
        self.poll(d, "complete", 3000, "1B")
        job = d.jobs[1]
        self.assertEqual(job["status"], "completed")
        self.assertEqual(set(job["used_g"]), {11, 12})
        # Job totals equal the live bookings per spool: nothing is booked at job end.
        for spool in (11, 12):
            self.assertAlmostEqual(job["used_g"][spool], sum(g for s, g in d.deductions if s == spool), places=3)
        self.assertAlmostEqual(sum(job["used_g"].values()), 9.0, places=2)
        self.assertEqual(sum(g for _, g in d.deductions), sum(job["used_g"].values()))
        self.assertIsNone(d._job_id)

    def test_cancelled_midway_is_failed_with_consumption(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 500, "1A")
        self.poll(d, "cancelled", 500, "1A")
        self.assertEqual(d.jobs[1]["status"], "failed")
        self.assertEqual(d.jobs[1]["state"], "cancelled")

    def test_cancelled_before_extrusion_is_cancelled(self):
        d = self.make()
        self.poll(d, "printing", 0)
        self.poll(d, "error", 0)
        self.assertEqual(d.jobs[1]["status"], "cancelled")
        self.assertEqual(d.deductions, [])

    def test_pause_does_not_close_job(self):
        d = self.make()
        self.poll(d, "printing", 0)
        self.poll(d, "paused", 100)
        self.assertEqual(d.jobs[1]["status"], "pending")
        self.poll(d, "printing", 400)
        self.poll(d, "complete", 400)
        self.assertEqual(len(d.jobs), 1)
        self.assertEqual(d.jobs[1]["status"], "completed")

    def test_restart_mid_print_resumes_job_and_books_downtime(self):
        d = self.make()
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 1000)
        jobs, deductions = d.jobs, d.deductions
        # Plugin restarts: new driver instance, same DB, print still going, +2000 mm during downtime.
        d2 = self.make()
        d2.jobs, d2.deductions, d2.next_id = jobs, deductions, 2
        self.poll(d2, "printing", 3000)
        self.assertEqual(len(d2.jobs), 1)            # resumed, not duplicated
        self.assertEqual(d2._job_id, 1)
        self.assertAlmostEqual(sum(g for _, g in deductions), 9.0, places=2)   # downtime extrusion booked
        self.poll(d2, "complete", 3000)
        self.assertEqual(d2.jobs[1]["status"], "completed")
        self.assertAlmostEqual(sum(d2.jobs[1]["used_g"].values()), 9.0, places=2)

    def test_restart_after_print_ended_finalizes_stale_job(self):
        d = self.make()
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 1000)
        d2 = self.make()
        d2.jobs, d2.deductions, d2.next_id = d.jobs, d.deductions, 2
        self.poll(d2, "complete", 1000)
        self.assertEqual(d2.jobs[1]["status"], "completed")
        self.assertEqual(len(d2.jobs), 1)

    def test_restart_with_different_file_closes_stale_and_opens_new(self):
        d = self.make()
        self.poll(d, "printing", 0, filename="a.gcode")
        self.poll(d, "printing", 1000, filename="a.gcode")
        d2 = self.make()
        d2.jobs, d2.deductions, d2.next_id = d.jobs, d.deductions, 2
        self.poll(d2, "printing", 10, filename="b.gcode")
        self.assertEqual(d2.jobs[1]["status"], "failed")
        self.assertEqual(d2.jobs[2]["status"], "pending")


class GatingTests(FakeDriverMixin, unittest.TestCase):
    def test_tracking_off_books_nothing_but_exposes_state(self):
        d = self.make(enable_consumption_tracking=False)
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 5000, filename="cube.gcode")
        self.assertEqual(d.deductions, [])
        self.assertEqual(d.jobs, {})
        h = d.health()
        self.assertEqual(h["print_state"], "printing")
        self.assertEqual(h["print_filename"], "cube.gcode")
        self.assertEqual(h["filament_used_mm"], 5000.0)
        self.assertFalse(h["print_jobs"])

    def test_print_jobs_off_still_tracks_consumption(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 1000)
        self.poll(d, "complete", 1000)
        self.assertEqual(d.jobs, {})
        self.assertGreater(len(d.deductions), 0)

    def test_defaults_are_on(self):
        d = self.make()
        self.assertTrue(d._enable_consumption_tracking)
        self.assertTrue(d._enable_print_jobs)


if __name__ == "__main__":
    unittest.main()
