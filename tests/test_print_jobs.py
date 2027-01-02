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
        def emit(self, event):
            self.emitter(event)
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


def reserve():
    """Length the driver holds back on the feeding tray (read live, so tests follow it)."""
    from creality_cfs.driver import RETRACT_RESERVE_MM
    return RETRACT_RESERVE_MM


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
                    return {"id": jid, "filename": j["filename"], "booked_mm": j["booked_mm"],
                            "used_g": dict(j["used_g"]), "has_plan": j.get("has_plan", False),
                            "seen_mm": j.get("seen_mm"), "has_cfs": j.get("has_cfs", False)}
            return None

        async def create(filename, started_at):
            jid = d.next_id
            d.next_id += 1
            d.jobs[jid] = {"filename": filename, "used_g": {}, "booked_mm": 0.0, "status": "pending"}
            return jid

        async def record(jid, spool_id, used_g, booked_mm):
            d.jobs[jid]["used_g"] = dict(used_g)
            d.jobs[jid]["booked_mm"] = booked_mm

        async def save_progress(jid, seen_mm, has_cfs, reserve_mm=None):
            d.jobs[jid]["seen_mm"] = seen_mm
            d.jobs[jid]["has_cfs"] = has_cfs
            if reserve_mm is not None:
                d.jobs[jid]["reserve_mm"] = reserve_mm

        async def load_reserve():
            for jid in sorted(d.jobs, reverse=True):
                if d.jobs[jid].get("reserve_mm") is not None:
                    return d.jobs[jid]["reserve_mm"]
            return None

        d._db_save_job_progress = save_progress
        d._db_load_reserve = load_reserve

        async def finalize(jid, success, state):
            j = d.jobs[jid]
            if j["status"] != "pending":
                return
            total = sum(j["used_g"].values())
            j["status"] = "cancelled" if (not success and total <= 0) else ("completed" if success else "failed")
            j["state"] = state

        d.booked_mm = []
        d.fail_booking = 0   # number of upcoming bookings that fail (return None)

        async def book(spool_id, mm):
            if d.fail_booking > 0:
                d.fail_booking -= 1
                return None
            grams = round(mm * 0.003, 3)
            d.deductions.append((spool_id, grams))
            d.booked_mm.append((spool_id, mm))
            return grams

        d.plans = []

        async def save_plan(jid, plan):
            d.plans.append((jid, plan))
            d.jobs[jid]["has_plan"] = True

        d._db_save_job_plan = save_plan
        d._db_find_pending_job, d._db_create_job = find, create
        d._db_record_job_usage, d._db_finalize_job = record, finalize
        d._book_consumption_mm = book
        return d

    def poll(self, d, state, used_mm, active="1A", filename="cube.gcode", box_extra=None, sdcard=None, rack=None):
        stats = {"state": state, "filename": filename, "filament_used": used_mm, "total_duration": 60}
        box = {"T1": {"state": "connect", "filament": active}, **(box_extra or {})}
        run(d._track_consumption(stats, box, sdcard, rack))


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

    def restart(self, old, **cfg):
        """A new driver instance on the same database, as after a plugin restart."""
        d2 = self.make(**cfg)
        d2.jobs, d2.deductions, d2.next_id = old.jobs, old.deductions, old.next_id
        return d2

    def test_restart_mid_print_resumes_job_without_booking_cfs_downtime(self):
        d = self.make()
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 1000)
        booked_before = sum(g for _, g in d.deductions)
        # Plugin restarts; the print goes on and 2000 mm are extruded while it is down.
        d2 = self.restart(d)
        self.poll(d2, "printing", 3000, "1B")
        self.assertEqual(len(d2.jobs), 1)            # resumed, not duplicated
        self.assertEqual(d2._job_id, 1)
        # On a CFS the tray may have changed meanwhile: the downtime is not booked to anyone.
        self.assertAlmostEqual(sum(g for _, g in d2.deductions), booked_before, places=3)
        self.poll(d2, "printing", 4000, "1B")        # watching again: booked to the live tray
        self.assertAlmostEqual(d2.deductions[-1][1], (1000 - reserve()) * 0.003, places=2)   # reserve held back
        self.assertEqual(d2.deductions[-1][0], 12)
        self.poll(d2, "complete", 4000, "1B")
        self.assertAlmostEqual(d2.deductions[-1][1], reserve() * 0.003, places=2)   # released at the end
        self.assertEqual(d2.jobs[1]["status"], "completed")

    def test_restart_does_not_rebook_length_that_was_deliberately_skipped(self):
        d = self.make()
        d._slot_spools = {"0-0": 11}                 # tray 1D has no spool
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1D")         # 1000 mm skipped: unknown spool
        self.assertEqual(d.deductions, [])
        self.assertEqual(d.jobs[1]["seen_mm"], 1000.0)   # skipped length is persisted as seen
        d2 = self.restart(d)
        d2._slot_spools = {"0-0": 11, "1-0": 12}     # tray 1D got a spool assigned meanwhile
        self.poll(d2, "printing", 1500, "1A")
        self.assertEqual(d2.deductions, [])          # the old 1000 mm and the downtime stay unbooked
        self.poll(d2, "printing", 1700, "1A")
        self.assertEqual([s for s, _ in d2.deductions], [11])
        self.poll(d2, "complete", 1700, "1A")
        self.assertAlmostEqual(sum(g for _, g in d2.deductions), 0.6, places=3)   # only the 200 mm watched

    def test_restart_on_toolhead_printer_books_downtime_after_last_accounted_length(self):
        d = self.make()
        d._has_cfs = False
        d._slot_spools = {}                           # no spool yet: first 500 mm are skipped
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 500)
        d2 = self.restart(d)
        d2._has_cfs = False
        d2._slot_spools = {"0-0": 11}                 # spool assigned while the plugin was down
        self.poll(d2, "printing", 800)
        # One spool is certain: book 500 -> 800 mm, but not the skipped 0 -> 500 mm.
        self.assertEqual(len(d2.deductions), 1)
        self.assertAlmostEqual(d2.deductions[0][1], 0.9, places=3)

    def test_job_remembers_that_a_cfs_was_seen_even_if_it_is_not_reported_after_restart(self):
        d = self.make()
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 500)
        self.assertTrue(d.jobs[1]["has_cfs"])
        booked = list(d.deductions)
        d2 = self.restart(d)
        d2._has_cfs = False                           # CFS not reported on the first poll
        d2._slot_spools = {"0-0": 11}
        self.poll(d2, "printing", 2500)
        self.poll(d2, "printing", 3000)
        self.assertTrue(d2._cfs_seen)
        self.assertEqual(d2.deductions, booked)       # neither the downtime nor the glitch was booked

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


K2_PLAN = ["114.12", "130.82", "123.25", "3.24", "73.55", "161.02", "0.57", "44.35"]
K2_SDCARD = {"cur_print_data": {"metadata": {"filament_used_g": K2_PLAN}}}


class PlanTests(FakeDriverMixin, unittest.TestCase):
    def test_plan_uses_box_map_not_index_order(self):
        from creality_cfs.driver import plan_from_metadata

        # Slicer filament 0 was remapped to physical slot T2B, filament 5 to T1A.
        tool_map = {"T1A": "T2B", "T2B": "T1A"}
        plan = plan_from_metadata(K2_PLAN, tool_map, {"1-1": 21, "0-0": 22})
        by_index = {p["index"]: p for p in plan}
        self.assertEqual(by_index[0]["slot"], "T2B")
        self.assertEqual(by_index[0]["spool_id"], 21)
        self.assertEqual(by_index[5]["tool"], "T2B")
        self.assertEqual(by_index[5]["slot"], "T1A")
        self.assertEqual(by_index[5]["spool_id"], 22)
        self.assertEqual(by_index[5]["planned_g"], 161.02)

    def test_plan_without_map_falls_back_to_index_order_and_skips_zero(self):
        from creality_cfs.driver import plan_from_metadata

        plan = plan_from_metadata(["10", "0", "abc", "5"], None, {"0-3": 9})
        self.assertEqual([p["index"] for p in plan], [0, 3])
        self.assertEqual(plan[1]["slot"], "T1D")
        self.assertEqual(plan[1]["spool_id"], 9)
        self.assertEqual(plan_from_metadata(None, None, {}), [])

    def test_plan_is_saved_once_and_not_used_for_deduction(self):
        d = self.make()
        self.poll(d, "printing", 0, sdcard={})                    # metadata not there yet
        self.assertEqual(d.plans, [])
        self.poll(d, "printing", 1000, sdcard=K2_SDCARD)
        self.poll(d, "printing", 2000, sdcard=K2_SDCARD)
        self.assertEqual(len(d.plans), 1)
        self.assertEqual(len(d.plans[0][1]), 8)
        # Deductions come only from live extrusion, never from the plan (the last 60 mm
        # of the feeding tray are held back until the tray changes or the print ends).
        self.assertAlmostEqual(sum(g for _, g in d.deductions), (2000 - reserve()) * 0.003, places=2)

    def test_resumed_job_with_plan_does_not_resave(self):
        d = self.make()
        self.poll(d, "printing", 0, sdcard=K2_SDCARD)
        d2 = self.make()
        d2.jobs, d2.deductions, d2.next_id = d.jobs, d.deductions, 2
        self.poll(d2, "printing", 500, sdcard=K2_SDCARD)
        self.assertEqual(d2.plans, [])

    def test_override_covers_every_usage_with_zero_for_unused(self):
        from creality_cfs.driver import usage_override

        # Usage 3 (spool 13) has a row but no booked grams: must be an explicit 0,
        # otherwise FilaMan would book its planned weight on a cancelled print.
        override = usage_override([(1, 11), (2, 12), (3, 13), (4, None)], {11: 4.2, 12: 1.1})
        self.assertEqual(override, {1: 4.2, 2: 1.1, 3: 0.0, 4: 0.0})


EXTERNAL_RACK = {"color_value": "0ff0000", "material_type": "000001"}
EMPTY_RACK = {"color_value": "-1", "material_type": "-1"}


GCODE_FOOTER = """; EXCLUDE_OBJECT_ID_BLOCK_END

; filament used [mm] = 576.14, 4006.87, 1638.13, 1504.20
; filament used [cm3] = 1.39, 9.64, 3.94, 3.62
; filament used [g] = 1.73, 12.05, 4.93, 4.52
; filament cost = 0.03, 0.24, 0.10, 0.09
; total filament used [g] = 23.23
; total layers count = 200
"""


class GcodePlanTests(FakeDriverMixin, unittest.TestCase):
    """Printers whose Moonraker metadata has no ``filament_used_g`` (SparkX i7)."""

    def test_parse_reads_the_footer_and_ignores_total_and_other_units(self):
        from creality_cfs.driver import parse_gcode_filament_g

        self.assertEqual(parse_gcode_filament_g(GCODE_FOOTER), [1.73, 12.05, 4.93, 4.52])

    def test_parse_returns_none_without_usable_values(self):
        from creality_cfs.driver import parse_gcode_filament_g

        self.assertIsNone(parse_gcode_filament_g(""))
        self.assertIsNone(parse_gcode_filament_g("G1 X1 Y1\n; total filament used [g] = 3\n"))
        self.assertIsNone(parse_gcode_filament_g("; filament used [g] = 0.00, 0\n"))

    def test_parse_uses_the_last_match(self):
        from creality_cfs.driver import parse_gcode_filament_g

        text = "; filament used [g] = 9, 9\n" + GCODE_FOOTER
        self.assertEqual(parse_gcode_filament_g(text), [1.73, 12.05, 4.93, 4.52])

    def test_plan_comes_from_the_gcode_when_metadata_is_empty(self):
        d = self.make()
        calls = []

        async def fetch(filename):
            calls.append(filename)
            return [1.73, 12.05, 4.93, 4.52]

        d._fetch_gcode_filament_g = fetch
        self.poll(d, "printing", 0, sdcard={}, filename="dice.gcode")
        self.poll(d, "printing", 1000, sdcard={}, filename="dice.gcode")
        self.assertEqual(calls, ["dice.gcode"])          # saved once, not asked again
        self.assertEqual(len(d.plans), 1)
        plan = d.plans[0][1]
        self.assertEqual([p["tool"] for p in plan], ["T1A", "T1B", "T1C", "T1D"])
        self.assertEqual([p["planned_g"] for p in plan], [1.73, 12.05, 4.93, 4.52])

    def test_metadata_wins_and_the_file_is_not_read(self):
        d = self.make()
        calls = []

        async def fetch(filename):
            calls.append(filename)
            return [1.0]

        d._fetch_gcode_filament_g = fetch
        self.poll(d, "printing", 0, sdcard=K2_SDCARD)
        self.assertEqual(calls, [])
        self.assertEqual(len(d.plans[0][1]), 8)

    def test_unreadable_file_is_retried_a_few_times_then_left_alone(self):
        from creality_cfs.driver import GCODE_PLAN_ATTEMPTS

        d = self.make()
        calls = []

        async def fetch(filename):
            calls.append(filename)
            return None

        d._fetch_gcode_filament_g = fetch
        for i in range(GCODE_PLAN_ATTEMPTS + 4):
            self.poll(d, "printing", i * 100, sdcard={}, filename="dice.gcode")
        self.assertEqual(len(calls), GCODE_PLAN_ATTEMPTS)
        self.assertEqual(d.plans, [])

    def test_fetch_asks_only_for_the_tail_and_refuses_a_full_download(self):
        from creality_cfs.driver import GCODE_TAIL_BYTES

        seen = {}

        class Resp:
            def __init__(self, status, body=b"", length=None):
                self.status, self._body = status, body
                self.content_length = len(body) if length is None else length

            async def read(self):
                return self._body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        def make_get(resp):
            def get(url, headers=None):
                seen["url"], seen["headers"] = url, headers
                return resp
            return get

        d = self.make()
        d._session = object()
        d._moonraker_url = "http://printer:7125"
        d._get = make_get(Resp(206, GCODE_FOOTER.encode()))
        self.assertEqual(run(d._fetch_gcode_filament_g("my dice.gcode")), [1.73, 12.05, 4.93, 4.52])
        self.assertEqual(seen["url"], "http://printer:7125/server/files/gcodes/my%20dice.gcode")
        self.assertEqual(seen["headers"], {"Range": f"bytes=-{GCODE_TAIL_BYTES}"})
        # A server that ignores Range answers 200 with the whole file: never read it.
        d._get = make_get(Resp(200, b"x", length=5_000_000))
        self.assertIsNone(run(d._fetch_gcode_filament_g("dice.gcode")))
        # Network errors never propagate.
        def boom(url, headers=None):
            raise OSError("down")
        d._get = boom
        self.assertIsNone(run(d._fetch_gcode_filament_g("dice.gcode")))


class LongPullBackTests(FakeDriverMixin, unittest.TestCase):
    """SparkX i7 (CFS Lite): before every tool change the printer pulls about 82 mm back in
    steps while the tray still reports as active (recorded on a real print, layer 30)."""

    I7_PULL_BACK = [-5, -5, -5, -5, -5, -3, -2, -0.5, -1, -19.99, -5, -25.78]

    def per_spool(self, d):
        totals = {}
        for spool, mm in d.booked_mm:
            totals[spool] = totals.get(spool, 0.0) + mm
        return totals

    def test_whole_pull_back_is_credited_so_nothing_is_overbooked(self):
        d = self.make(enable_print_jobs=False)
        counter = 0.0
        self.poll(d, "printing", counter, "1A")
        for _ in range(4):                               # 1A extrudes, then the pull-back starts
            counter += 250.0
            self.poll(d, "printing", counter, "1A")
        for step in self.I7_PULL_BACK:
            counter += step
            self.poll(d, "printing", counter, "1A")      # tray still reported as 1A
        self.assertAlmostEqual(-sum(self.I7_PULL_BACK), 82.27, places=2)
        for step in (5, 9, 6, 9, 6, 15):                 # tray gap: purge and load
            counter += step
            self.poll(d, "printing", counter, "None")
        counter += 28.0                                  # the new tray reports; its first load
        self.poll(d, "printing", counter, "1B")
        for _ in range(3):
            counter += 250.0
            self.poll(d, "printing", counter, "1B")
        self.poll(d, "complete", counter, "1B")
        # Every millimetre that stayed in the extruder was booked exactly once, and what
        # the printer pulled back was never booked to the outgoing spool.
        self.assertAlmostEqual(sum(mm for _, mm in d.booked_mm), counter, places=1)
        self.assertGreater(self.per_spool(d)[12], 0.0)

    def test_pull_back_longer_than_the_reserve_is_reported(self):
        import logging

        from creality_cfs import driver as drv

        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        with self.assertLogs(drv.logger, level=logging.WARNING) as cm:
            self.poll(d, "printing", 1000 - reserve() - 40, "1A")
        self.assertIn("already booked", cm.output[0])


class LearnedReserveTests(FakeDriverMixin, unittest.TestCase):
    """The reserve follows the longest pull-back a printer shows (new printers differ)."""

    def pull_back(self, d, counter, mm, slot="1A"):
        """A pull-back in 5 mm steps while the tray still reports as active."""
        left = mm
        while left > 0:
            step = min(5.0, left)
            counter -= step
            left -= step
            self.poll(d, "printing", counter, slot)
        return counter

    def start(self, d):
        self.poll(d, "printing", 0, "1A")
        counter = 0.0
        for _ in range(6):
            counter += 250.0
            self.poll(d, "printing", counter, "1A")
        return counter

    def test_a_normal_pull_back_keeps_the_default(self):
        d = self.make(enable_print_jobs=False)
        self.assertEqual(d._reserve_mm, reserve())
        counter = self.start(d)
        self.pull_back(d, counter, 36.0)                 # K2
        self.assertEqual(d._reserve_mm, reserve())

    def test_a_longer_pull_back_raises_the_reserve_for_the_next_tool_change(self):
        from creality_cfs.driver import RETRACT_RESERVE_MARGIN

        d = self.make(enable_print_jobs=False)
        counter = self.start(d)
        counter = self.pull_back(d, counter, 200.0)      # a printer we have never seen
        self.assertAlmostEqual(d._reserve_mm, 200.0 * RETRACT_RESERVE_MARGIN, places=1)
        # Next tool change: the longer pull-back is now fully covered, nothing is over-booked.
        for _ in range(8):
            counter += 250.0
            self.poll(d, "printing", counter, "1A")
        import logging

        from creality_cfs import driver as drv

        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Catch(level=logging.WARNING)
        drv.logger.addHandler(handler)
        try:
            self.pull_back(d, counter, 200.0)
        finally:
            drv.logger.removeHandler(handler)
        self.assertEqual([r.getMessage() for r in records], [])   # no "already booked"

    def test_the_reserve_never_exceeds_the_cap(self):
        from creality_cfs.driver import RETRACT_RESERVE_MAX_MM

        d = self.make(enable_print_jobs=False)
        counter = self.start(d)
        self.pull_back(d, counter, 1200.0)
        self.assertEqual(d._reserve_mm, RETRACT_RESERVE_MAX_MM)

    def test_extruding_again_ends_a_pull_back(self):
        d = self.make(enable_print_jobs=False)
        counter = self.start(d)
        counter = self.pull_back(d, counter, 50.0)
        counter += 60.0                                  # extrusion in between
        self.poll(d, "printing", counter, "1A")
        self.pull_back(d, counter, 50.0)
        # 50 + 50 would be 150 mm of reserve if the two were added; they are not.
        self.assertEqual(d._reserve_mm, reserve())

    def test_the_configured_value_is_the_floor(self):
        d = self.make(enable_print_jobs=False, retract_reserve_mm=200)
        self.assertEqual(d._reserve_mm, 200.0)
        counter = self.start(d)
        self.pull_back(d, counter, 40.0)
        self.assertEqual(d._reserve_mm, 200.0)           # never lowered by a short pull-back

    def test_bad_configured_values_fall_back_or_are_clamped(self):
        from creality_cfs.driver import RETRACT_RESERVE_MAX_MM

        self.assertEqual(self.make(retract_reserve_mm="abc")._reserve_mm, reserve())
        self.assertEqual(self.make(retract_reserve_mm=5)._reserve_mm, 20.0)
        self.assertEqual(self.make(retract_reserve_mm=9999)._reserve_mm, RETRACT_RESERVE_MAX_MM)

    def test_health_shows_the_reserve(self):
        d = self.make()
        self.assertEqual(d.health()["retract_reserve_mm"], reserve())


class PersistedReserveTests(FakeDriverMixin, unittest.TestCase):
    """A learned reserve survives a plugin restart (stored on the printer's jobs)."""

    def learn(self, d, pull_mm=200.0):
        """Print 1500 mm, then a pull-back of pull_mm in 5 mm steps; returns the counter."""
        self.poll(d, "printing", 0, "1A")
        counter = 0.0
        for _ in range(6):
            counter += 250.0
            self.poll(d, "printing", counter, "1A")
        left = pull_mm
        while left > 0:
            step = min(5.0, left)
            counter -= step
            left -= step
            self.poll(d, "printing", counter, "1A")
        return counter

    def restart(self, old, **cfg):
        d2 = self.make(**cfg)
        d2.jobs, d2.deductions, d2.next_id = old.jobs, old.deductions, old.next_id
        return d2

    def test_learned_reserve_is_stored_on_the_job_and_used_after_a_restart(self):
        from creality_cfs.driver import RETRACT_RESERVE_MARGIN

        d = self.make()
        self.learn(d)
        learned = 200.0 * RETRACT_RESERVE_MARGIN
        self.assertAlmostEqual(d.jobs[1]["reserve_mm"], learned, places=1)
        d2 = self.restart(d)
        self.assertEqual(d2._reserve_mm, reserve())          # a fresh driver starts from the floor
        self.poll(d2, "printing", 2000, "1A")                # ...and reads it back when a job opens
        self.assertAlmostEqual(d2._reserve_mm, learned, places=1)

    def test_it_also_applies_to_the_next_print_after_the_job_has_ended(self):
        d = self.make()
        counter = self.learn(d)
        self.poll(d, "complete", counter, "1A")
        learned = d._reserve_mm
        d2 = self.restart(d)
        self.poll(d2, "printing", 0, "1A")                   # a new print: new job, same printer
        self.assertAlmostEqual(d2._reserve_mm, learned, places=1)

    def test_a_stored_value_never_lowers_the_configured_floor_and_is_capped(self):
        from creality_cfs.driver import RETRACT_RESERVE_MAX_MM

        d = self.make(retract_reserve_mm=300)
        d.jobs[1] = {"filename": "x.gcode", "used_g": {}, "booked_mm": 0.0, "status": "completed", "reserve_mm": 90.0}
        d.next_id = 2
        self.poll(d, "printing", 0, "1A")
        self.assertEqual(d._reserve_mm, 300.0)               # the floor wins over a smaller stored value
        d2 = self.make()
        d2.jobs[1] = {"filename": "x.gcode", "used_g": {}, "booked_mm": 0.0, "status": "completed", "reserve_mm": 9999.0}
        d2.next_id = 2
        self.poll(d2, "printing", 0, "1A")
        self.assertEqual(d2._reserve_mm, RETRACT_RESERVE_MAX_MM)

    def test_nothing_stored_leaves_the_floor(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.assertEqual(d._reserve_mm, reserve())


class AttributionTests(FakeDriverMixin, unittest.TestCase):
    def test_unknown_slot_never_falls_back_to_last_spool(self):
        d = self.make(enable_print_jobs=False)
        d._active_spool_id = 11                          # a spool seen earlier must not be reused
        self.poll(d, "printing", 0, "None", rack=EMPTY_RACK)
        self.poll(d, "printing", 500, "None", rack=EMPTY_RACK)
        self.poll(d, "printing", 900, "None", rack=EMPTY_RACK)
        self.poll(d, "complete", 900, "None", rack=EMPTY_RACK)
        self.assertEqual(d.deductions, [])

    def test_tool_change_gap_goes_to_incoming_tray(self):
        # Shape of the K2 log: B feeding -> None (tool change, +14 mm load) -> A feeding.
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1B")
        self.poll(d, "printing", 1000, "1B")             # 1000 mm on B (spool 12)
        self.poll(d, "printing", 1008, "None")           # first None poll: still B's extrusion
        self.poll(d, "printing", 1013, "None")           # load/prime during the gap ...
        self.poll(d, "printing", 1022, "None")           # ... 14 mm in total
        self.poll(d, "printing", 1022, "1A")             # A (spool 11) takes over
        self.poll(d, "complete", 1022, "1A")
        self.assertAlmostEqual(sum(mm for sp, mm in d.booked_mm if sp == 12), 1008.0, places=1)
        self.assertAlmostEqual(sum(mm for sp, mm in d.booked_mm if sp == 11), 14.0, places=1)

    def test_gap_that_never_resolves_is_not_booked(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1B")
        self.poll(d, "printing", 100, "1B")
        self.poll(d, "printing", 103, "None")            # outgoing spool's last bit
        self.poll(d, "printing", 120, "None")            # gap
        self.poll(d, "complete", 120, "None")
        self.assertEqual(sum(mm for _, mm in d.booked_mm), 103.0)

    def test_negative_delta_at_print_end_is_ignored(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 500, "1A")
        self.poll(d, "complete", 497, "1A")              # final retraction: -3 mm
        self.assertEqual(sum(mm for _, mm in d.booked_mm), 500.0)
        self.assertEqual({spool for spool, _ in d.booked_mm}, {11})

    def test_active_slot_without_assigned_spool_is_skipped(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1D")               # slot 0-3 has no spool in FilaMan
        self.poll(d, "printing", 800, "1D")
        self.poll(d, "complete", 800, "1D")
        self.assertEqual(d.deductions, [])
        self.assertIsNone(d._active_spool_id)

    def test_failed_booking_keeps_millimetres_and_retries(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        d.fail_booking = 2
        self.poll(d, "printing", 200, "1A")             # fails
        self.poll(d, "printing", 250, "1A")             # fails
        self.assertEqual(d.booked_mm, [])
        self.poll(d, "printing", 300, "1A")             # succeeds with everything extruded so far
        self.assertEqual(d.booked_mm, [(11, 300.0 - reserve())])   # the reserve is held back
        self.poll(d, "complete", 300, "1A")
        self.assertEqual(sum(mm for _, mm in d.booked_mm), 300.0)

    def test_failed_final_booking_is_retried_after_print_ends(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 2, "1A")               # below the 5 mm chunk size
        d.fail_booking = 1
        self.poll(d, "complete", 2, "1A")               # final flush fails
        self.assertEqual(d.booked_mm, [])
        self.poll(d, "standby", 0, "1A")                # next poll retries
        self.assertEqual(d.booked_mm, [(11, 2.0)])

    def test_tool_change_books_pending_to_previous_spool(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 2, "1A")               # 2 mm pending on spool 11
        self.poll(d, "printing", 4, "1B")               # swap: 2 mm to 11, new 2 mm pending on 12
        self.assertEqual(d.booked_mm, [(11, 2.0)])
        self.poll(d, "complete", 4, "1B")
        self.assertEqual(d.booked_mm, [(11, 2.0), (12, 2.0)])

    def test_external_spool_books_to_external_slot(self):
        d = self.make(enable_print_jobs=False)
        d._slot_spools["255-0"] = 14
        self.poll(d, "printing", 0, "None", rack=EXTERNAL_RACK)
        self.poll(d, "printing", 100, "None", rack=EXTERNAL_RACK)
        self.assertEqual(d.booked_mm, [(14, 100.0)])

    def test_external_spool_without_assignment_or_loaded_is_skipped(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "None", rack=EXTERNAL_RACK)
        self.poll(d, "printing", 100, "None", rack=EXTERNAL_RACK)   # loaded but no spool assigned
        d._slot_spools["255-0"] = 14
        self.poll(d, "printing", 200, "None", rack=EMPTY_RACK)      # assigned but nothing loaded
        self.assertEqual(d.booked_mm, [])

    def test_gap_between_cfs_trays_is_not_the_external_spool(self):
        d = self.make(enable_print_jobs=False)
        d._slot_spools["255-0"] = 14
        self.poll(d, "printing", 0, "1A", rack=EXTERNAL_RACK)
        self.poll(d, "printing", 100, "1A", rack=EXTERNAL_RACK)
        self.poll(d, "printing", 300, "None", rack=EXTERNAL_RACK)   # tool change in progress
        self.poll(d, "printing", 320, "None", rack=EXTERNAL_RACK)
        self.poll(d, "complete", 320, "None", rack=EXTERNAL_RACK)
        self.assertFalse([b for b in d.booked_mm if b[0] == 14])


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



class FakeResponse:
    def __init__(self, payload=None, status=200):
        self.payload, self.status = payload or {}, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            err = Exception(f"{self.status}, message='Unauthorized'")
            err.status = self.status
            raise err

    async def json(self):
        return self.payload


class FakeSession:
    """Serves queued /printer/objects/query payloads; records calls."""

    def __init__(self, queries=(), fail=None):
        self.queries, self.fail, self.calls = list(queries), fail, []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.fail is not None:
            raise self.fail
        if "/printer/objects/list" in url:
            return FakeResponse({"result": {"objects": ["box", "print_stats"]}})
        return FakeResponse({"result": {"status": self.queries.pop(0) if len(self.queries) > 1 else self.queries[0]}})


def _query(state, used_mm):
    return {
        "print_stats": {"state": state, "filename": "cube.gcode", "filament_used": used_mm, "total_duration": 60},
        "box": {"T1": {"state": "connect", "filament": "A"}},
    }


class ApiKeyTests(FakeDriverMixin, unittest.TestCase):
    def test_header_only_when_key_is_set(self):
        self.assertEqual(self.make()._request_headers(), {})
        self.assertEqual(self.make(api_key="  s3cret \n")._request_headers(), {"X-Api-Key": "s3cret"})

    def test_key_is_never_exposed_in_health(self):
        d = self.make(api_key="s3cret")
        health = d.health()
        self.assertTrue(health["api_key_configured"])
        self.assertNotIn("s3cret", repr(health))

    def test_requests_do_not_follow_redirects(self):
        d = self.make(api_key="s3cret")
        d._session = FakeSession(queries=[_query("standby", 0)])
        run(d._poll_once())
        self.assertTrue(d._session.calls)
        for _, kwargs in d._session.calls:
            self.assertIs(kwargs.get("allow_redirects"), False)

    def test_rejected_key_is_reported_clearly(self):
        d = self.make(api_key="wrong")
        err = Exception("401")
        err.status = 401
        d._session = FakeSession(fail=err)
        run(d._poll_once())
        self.assertIn("API key", d.health()["last_error"])
        self.assertNotIn("wrong", d.health()["last_error"])


class PollHealthTests(FakeDriverMixin, unittest.TestCase):
    def test_backoff_doubles_and_caps(self):
        d = self.make(poll_interval_seconds=5)
        delays = []
        for failures in (0, 1, 2, 3, 4, 10):
            d._consecutive_failures = failures
            delays.append(d._next_poll_delay())
        self.assertEqual(delays, [5, 10, 20, 30, 30, 30])

    def test_failures_are_recorded_and_cleared_on_recovery(self):
        d = self.make()
        d._session = FakeSession(fail=RuntimeError("boom"))
        run(d._poll_once())
        run(d._poll_once())
        health = d.health()
        self.assertEqual(health["consecutive_failures"], 2)
        self.assertIn("boom", health["last_error"])
        self.assertIsNotNone(health["last_error_at"])
        self.assertFalse(health["connected"])

        d._session = FakeSession(queries=[_query("standby", 0)])
        run(d._poll_once())
        health = d.health()
        self.assertEqual(health["consecutive_failures"], 0)
        self.assertTrue(health["connected"])
        self.assertIsNotNone(health["last_success_at"])
        self.assertIn("boom", health["last_error"])   # last error stays visible for diagnosis

    def test_poll_loop_survives_an_unexpected_error(self):
        d = self.make()
        d._running = True
        d._next_poll_delay = lambda: 0
        calls = []

        async def flaky():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("db exploded")
            d._running = False

        d._poll_once = flaky
        run(d._poll_loop())
        self.assertEqual(len(calls), 2)
        self.assertEqual(d.health()["consecutive_failures"], 1)
        self.assertIn("db exploded", d.health()["last_error"])


class LockScopeTests(FakeDriverMixin, unittest.TestCase):
    def test_booking_does_not_hold_the_slot_lock(self):
        d = self.make()
        d._session = FakeSession(queries=[_query("printing", 0), _query("printing", 2000)])
        held = []
        inner = d._book_consumption_mm

        async def book(spool_id, mm):
            held.append(d._lock.locked())
            return await inner(spool_id, mm)

        d._book_consumption_mm = book
        d._slot_spools = {"0-0": 11}
        run(d._poll_once())
        run(d._poll_once())
        self.assertTrue(held, "expected a booking during the second poll")
        self.assertFalse(any(held))


class EventLogTests(FakeDriverMixin, unittest.TestCase):
    """What the log says about the printer, so a bad print can be reconstructed afterwards."""

    def capture(self):
        import logging

        from creality_cfs import driver as drv

        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Catch(level=logging.INFO)
        old = drv.logger.level
        drv.logger.setLevel(logging.INFO)
        drv.logger.addHandler(handler)

        def done():
            drv.logger.removeHandler(handler)
            drv.logger.setLevel(old)
            return [(r.levelname, r.getMessage()) for r in records]

        return done

    def cfs_box(self):
        return {"T1": {"state": "connect", "filament": "A"}}

    def test_print_start_pause_resume_and_end_are_logged(self):
        d = self.make(enable_print_jobs=False)
        done = self.capture()
        self.poll(d, "standby", 0)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 500, "1A")             # no change: no line
        self.poll(d, "paused", 500, "1A")
        self.poll(d, "printing", 500, "1A")
        self.poll(d, "complete", 900, "1A")
        lines = [m for lvl, m in done() if "print " in m and "->" in m]
        self.assertEqual(len(lines), 4)
        self.assertIn("standby -> printing", lines[0])
        self.assertIn("printing -> paused", lines[1])
        self.assertIn("paused -> printing", lines[2])
        self.assertIn("printing -> complete", lines[3])

    def test_an_idle_printer_logs_nothing_about_state(self):
        d = self.make(enable_print_jobs=False)
        done = self.capture()
        self.poll(d, "standby", 0)
        self.poll(d, "complete", 0)
        self.assertEqual([m for _, m in done() if "->" in m], [])

    def test_cfs_detected_lost_and_back(self):
        d = self.make(enable_print_jobs=False)
        d._has_cfs = False
        done = self.capture()
        d._rebuild_slots(self.cfs_box(), {}, None)
        d._rebuild_slots(self.cfs_box(), {}, None)     # still there: no second line
        d._rebuild_slots({}, {}, None)
        d._rebuild_slots(self.cfs_box(), {}, None)
        lines = done()
        self.assertEqual([lvl for lvl, _ in lines], ["INFO", "INFO", "INFO"])
        self.assertIn("detected (1 unit)", lines[0][1])
        self.assertIn("no longer reported", lines[1][1])
        self.assertNotIn("nothing is booked", lines[1][1])
        self.assertIn("connected again", lines[2][1])

    def test_cfs_lost_during_a_print_is_a_warning(self):
        d = self.make(enable_print_jobs=False)
        d._rebuild_slots(self.cfs_box(), {}, None)
        self.poll(d, "printing", 0, "1A")
        done = self.capture()
        d._rebuild_slots({}, {}, None)
        lines = done()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0][0], "WARNING")
        self.assertIn("nothing is booked until it is back", lines[0][1])


class RunoutTests(FakeDriverMixin, unittest.TestCase):
    """The firmware pauses the print when the toolhead sensor loses the filament."""

    def make(self, **cfg):
        d = super().make(**cfg)
        d.noted, d.emptied = [], []

        async def note(job_id, runout):
            d.noted.append(runout)

        async def empty(spool_id):
            d.emptied.append(spool_id)

        d._db_note_runout, d._db_empty_spool = note, empty
        return d

    def runout(self, d, slot="1A", sensor=False):
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        d._toolhead_filament = sensor
        self.poll(d, "paused", 1000, slot)

    def test_pause_with_no_filament_is_logged_and_noted_but_leaves_the_spool_alone(self):
        d = self.make()
        with self.assertLogs("creality_cfs.driver", level="WARNING") as cm:
            self.runout(d)
        self.assertTrue(any("filament ran out" in m for m in cm.output))
        self.assertEqual(d._last_runout["spool_id"], 11)
        self.assertTrue(d._last_runout["certain"])
        self.assertEqual(len(d.noted), 1)
        self.assertEqual(d.emptied, [])                       # off by default
        self.assertEqual(d.health()["last_runout"]["spool_id"], 11)

    def test_opt_in_takes_the_feeding_spool_to_empty(self):
        d = self.make(runout_empties_spool=True)
        self.runout(d)
        self.assertEqual(d.emptied, [11])

    def test_pause_with_filament_present_is_not_a_runout(self):
        d = self.make(runout_empties_spool=True)
        self.runout(d, sensor=True)
        self.assertIsNone(d._last_runout)
        self.assertEqual((d.noted, d.emptied), ([], []))

    def test_unknown_sensor_is_not_a_runout(self):
        d = self.make(runout_empties_spool=True)
        self.runout(d, sensor=None)
        self.assertIsNone(d._last_runout)

    def test_pause_inside_a_tool_change_never_empties_the_spool(self):
        d = self.make(runout_empties_spool=True)
        self.runout(d, slot="None")                           # no tray feeding: the filament is retracted
        self.assertIsNotNone(d._last_runout)                  # still logged
        self.assertFalse(d._last_runout["certain"])
        self.assertEqual(d.emptied, [])

    def test_one_pause_is_one_runout(self):
        d = self.make()
        self.runout(d)
        self.poll(d, "paused", 1000, "1A")
        self.poll(d, "paused", 1000, "1A")
        self.assertEqual(len(d.noted), 1)

    def test_a_second_pause_after_resume_is_a_second_runout(self):
        d = self.make()
        self.runout(d)
        d._toolhead_filament = True
        self.poll(d, "printing", 1000, "1A")
        d._toolhead_filament = False
        self.poll(d, "paused", 1000, "1A")
        self.assertEqual(len(d.noted), 2)


class EmptySpoolTests(unittest.TestCase):
    """_db_empty_spool against a fake FilaMan service."""

    def run_with(self, remaining):
        from creality_cfs import driver as drv

        calls = []

        class Spool:
            remaining_weight_g = remaining

        class Service:
            def __init__(self, db):
                pass

            async def get_spool(self, spool_id):
                return Spool()

            async def record_adjustment(self, spool, kind, at, **kw):
                calls.append((kind, kw))

        class Session:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *exc):
                return False

        from creality_cfs import store as st   # the database code lives here

        saved = st.SpoolService, st.async_session_maker
        st.SpoolService, st.async_session_maker = Service, Session
        try:
            d = drv.Driver(1, {"moonraker_url": "http://printer:7125"}, lambda e: None)
            run(d._db_empty_spool(11))
        finally:
            st.SpoolService, st.async_session_maker = saved
        return calls

    def test_remaining_weight_is_taken_to_zero_with_a_note(self):
        (kind, kw), = self.run_with(412.5)
        self.assertEqual(kind, "relative")
        self.assertEqual(kw["delta_weight_g"], -412.5)
        self.assertEqual(kw["source"], "creality_cfs")
        self.assertIn("412.5 g", kw["note"])

    def test_an_already_empty_or_unknown_weight_is_left_alone(self):
        self.assertEqual(self.run_with(0), [])
        self.assertEqual(self.run_with(None), [])


class OutageTests(FakeDriverMixin, unittest.TestCase):
    """Moonraker unreachable mid-print while the plugin keeps running."""

    def outage(self, d, polls=2):
        d._session = FakeSession(fail=RuntimeError("connection lost"))
        for _ in range(polls):
            run(d._poll_once())

    def test_cfs_gap_is_not_booked_and_a_warning_says_so(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        self.outage(d)
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            # 2000 mm later the print is on another tray: who fed the gap is unknown.
            self.poll(d, "printing", 3000, "1B")
        self.assertTrue(any("Moonraker was unreachable" in m and "2000.0 mm" in m for m in logs.output))
        # Everything seen before the outage is on spool 11 (its held-back reserve is released
        # when the tray changes); nothing at all went to spool 12 for the gap.
        self.assertEqual({s for s, _ in d.deductions}, {11})
        self.assertAlmostEqual(sum(g for _, g in d.deductions) / 0.003, 1000, delta=1)
        self.poll(d, "printing", 4000, "1B")          # watching again: only this stretch counts
        self.assertEqual(d.deductions[-1][0], 12)
        self.assertAlmostEqual(d.deductions[-1][1], (1000 - reserve()) * 0.003, places=2)
        self.poll(d, "complete", 4000, "1B")
        total_mm = sum(g for _, g in d.deductions) / 0.003
        self.assertAlmostEqual(total_mm, 1000 + 1000, delta=1)   # 0-1000 and 3000-4000, not 1000-3000

    def test_gap_is_skipped_even_when_the_tray_did_not_change(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        before = list(d.deductions)
        self.outage(d)
        self.poll(d, "printing", 3000, "1A")
        self.assertEqual(d.deductions, before)        # not certain, so never guessed

    def test_next_outage_in_the_same_print_is_skipped_too(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        self.outage(d)
        self.poll(d, "printing", 2000, "1B")
        self.poll(d, "printing", 2500, "1B")
        booked = list(d.deductions)
        self.outage(d, polls=1)
        self.poll(d, "printing", 5000, "1B")
        self.assertEqual(d.deductions, booked)

    def test_print_that_ends_during_the_outage_does_not_book_the_gap(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        self.outage(d)
        self.poll(d, "complete", 3000, "1A", box_extra={"T1": {"state": "connect", "filament": "1A"}})
        # The job closes with what was seen; the gap belongs to nobody.
        self.assertEqual(d.jobs[1]["status"], "completed")
        self.assertAlmostEqual(sum(g for _, g in d.deductions) / 0.003, 1000, delta=1)

    def test_toolhead_printer_still_books_the_gap(self):
        d = self.make()
        d._has_cfs = False
        d._slot_spools = {"0-0": 11}
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 500)
        self.outage(d)
        self.poll(d, "printing", 800)                 # one spool is certain: 500 -> 800 mm is booked
        self.assertAlmostEqual(sum(g for _, g in d.deductions), 800 * 0.003, places=3)

    def test_outage_while_idle_changes_nothing(self):
        d = self.make()
        self.poll(d, "standby", 0)
        self.outage(d)
        self.assertFalse(d._outage_in_print)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 600, "1A")
        self.assertTrue(d.deductions)                 # booked as usual

    def test_failure_that_is_not_a_moonraker_error_is_not_an_outage(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 600, "1A")
        d._record_failure(RuntimeError("db exploded"))   # e.g. the poll loop's catch-all
        self.assertFalse(d._outage_in_print)

    def test_flag_clears_after_recovery(self):
        d = self.make()
        self.poll(d, "printing", 0, "1A")
        self.outage(d)
        self.assertTrue(d._outage_in_print)
        self.poll(d, "printing", 500, "1A")
        self.assertFalse(d._outage_in_print)


class UntrackedPrintTests(FakeDriverMixin, unittest.TestCase):
    """The printer prints while print_stats says standby (SparkX i7 after an API start)."""

    def test_warns_once_when_layer_climbs_in_standby(self):
        d = self.make()
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            self.poll(d, "standby", 0, "1C", sdcard={"layer": 3})
            self.poll(d, "standby", 0, "1C", sdcard={"layer": 4})
            self.poll(d, "standby", 0, "1C", sdcard={"layer": 5})
        warned = [m for m in logs.output if "reports 'standby'" in m]
        self.assertEqual(len(warned), 1)
        self.assertIn("layer 3", warned[0])
        self.assertTrue(d.health()["untracked_print"])

    def test_heating_and_levelling_at_layer_zero_is_not_flagged(self):
        d = self.make()
        with self.assertNoLogs_compat("creality_cfs.driver"):
            self.poll(d, "standby", 0, "1C", sdcard={"layer": 0, "is_active": True})
            self.poll(d, "standby", 0, "None", sdcard={})
            self.poll(d, "standby", 0, "None")
        self.assertFalse(d.health()["untracked_print"])

    def test_normal_print_is_not_flagged_and_nothing_is_booked_by_the_warning(self):
        d = self.make()
        with self.assertNoLogs_compat("creality_cfs.driver"):
            self.poll(d, "printing", 0, "1A", sdcard={"layer": 1})
            self.poll(d, "printing", 500, "1A", sdcard={"layer": 5})
            self.poll(d, "complete", 500, "1A", sdcard={"layer": 5})
        d2 = self.make()
        self.poll(d2, "standby", 0, "1C", sdcard={"layer": 6})
        self.assertEqual(d2.deductions, [])

    def test_clears_and_warns_again_for_a_new_episode(self):
        d = self.make()
        self.poll(d, "standby", 0, "1C", sdcard={"layer": 3})
        self.assertTrue(d.health()["untracked_print"])
        self.poll(d, "standby", 0, "None", sdcard={"layer": 0})
        self.assertFalse(d.health()["untracked_print"])
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            self.poll(d, "standby", 0, "1C", sdcard={"layer": 2})
        self.assertEqual(len([m for m in logs.output if "reports 'standby'" in m]), 1)

    def test_odd_layer_values_do_not_break_polling(self):
        d = self.make()
        for layer in (None, "", "x", -1, 2.7):
            self.poll(d, "standby", 0, "1C", sdcard={"layer": layer})

    def assertNoLogs_compat(self, name):
        """assertNoLogs needs Python 3.10; this runs on 3.9 too."""
        import contextlib
        import logging

        @contextlib.contextmanager
        def cm():
            records = []

            class H(logging.Handler):
                def emit(self, record):
                    records.append(record)

            handler = H(level=logging.WARNING)
            log = logging.getLogger(name)
            log.addHandler(handler)
            try:
                yield
            finally:
                log.removeHandler(handler)
            self.assertEqual([r.getMessage() for r in records], [])

        return cm()


class CfsGlitchTests(FakeDriverMixin, unittest.TestCase):
    def cfs_box(self, connected=True):
        unit = {"state": "connect" if connected else "disconnect", "filament": "A"}
        return {"T1": unit}

    def test_cfs_not_reported_for_a_moment_books_nothing(self):
        d = self.make()
        d._rebuild_slots(self.cfs_box(), {}, None)    # the CFS is reported, as on a real poll
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        booked_g = sum(g for _, g in d.deductions)    # the reserve is held for tray 1A
        # The box drops out of Moonraker's status: not a single-toolhead printer.
        d._rebuild_slots({}, {}, None)
        self.assertFalse(d._has_cfs)
        d._slot_spools = {"0-0": 11}                  # "0-0" is both CFS 1A and the toolhead index
        self.poll(d, "printing", 2000, "1A")
        # Only what tray 1A really fed before the glitch is released; the 1000 mm
        # extruded while the CFS is not reported are not booked to "0-0"'s spool.
        self.assertAlmostEqual(sum(g for _, g in d.deductions), booked_g + reserve() * 0.003, places=3)
        booked = list(d.deductions)
        # CFS is back: tracking continues on the live tray.
        d._rebuild_slots(self.cfs_box(), {}, None)
        self.poll(d, "printing", 2500, "1A")
        self.assertGreater(len(d.deductions), len(booked))

    def test_toolhead_printer_that_never_had_a_cfs_still_books(self):
        d = self.make()
        d._has_cfs = False
        d._slot_spools = {"0-0": 11}
        self.poll(d, "printing", 0)
        self.poll(d, "printing", 1000)
        self.assertEqual([s for s, _ in d.deductions], [11])
        self.assertFalse(d._cfs_seen)

    def test_toolhead_slot_has_its_own_booking_index(self):
        from creality_cfs.driver import TOOLHEAD_SLOT

        d = self.make()
        d._has_cfs = False
        self.assertEqual(d._detect_active_slot_index({}), TOOLHEAD_SLOT)
        self.assertNotEqual(TOOLHEAD_SLOT, "0-0")
        d._cfs_seen = True
        self.assertIsNone(d._detect_active_slot_index({}))

    def test_cfs_seen_is_set_by_slot_rebuild_and_by_stored_slots(self):
        from creality_cfs.driver import slot_no_implies_cfs

        d = self.make()
        d._cfs_seen = False
        d._rebuild_slots(self.cfs_box(), {}, None)
        self.assertTrue(d._cfs_seen)
        self.assertFalse(slot_no_implies_cfs(0))      # the only slot of a toolhead printer
        self.assertTrue(slot_no_implies_cfs(5))       # CFS tray
        self.assertTrue(slot_no_implies_cfs(1000))    # external spool next to a CFS



def _entry(spool_id, grams):
    return {"index": 0, "tool": "T1A", "slot": "T1A", "spool_id": spool_id, "planned_g": grams}


class PlanCheckTests(FakeDriverMixin, unittest.TestCase):
    def test_no_plan_gives_no_check(self):
        from creality_cfs.driver import compare_plan

        self.assertIsNone(compare_plan([], {1: 10.0}))

    def test_k2_print_is_within_tolerance(self):
        # Real K2 print: 650.9 g planned over 8 filaments, ~669 g measured (+2.8 %).
        from creality_cfs.driver import compare_plan

        plan = [_entry(i, g) for i, g in enumerate([114.12, 130.82, 123.25, 3.24, 73.55, 161.02, 0.57, 44.35], 1)]
        used = {1: 118.0, 2: 134.0, 3: 127.0, 4: 6.0, 5: 76.0, 6: 163.0, 7: 0.9, 8: 44.1}
        check = compare_plan(plan, used)
        self.assertFalse(check["flagged"])
        self.assertAlmostEqual(check["planned_total_g"], 650.92, places=2)
        self.assertAlmostEqual(check["deviation_pct"], 2.8, places=1)

    def test_large_total_deviation_is_flagged(self):
        from creality_cfs.driver import compare_plan

        check = compare_plan([_entry(1, 100.0)], {1: 130.0})
        self.assertTrue(check["flagged"])
        self.assertEqual(check["deviation_g"], 30.0)
        self.assertEqual(check["deviation_pct"], 30.0)

    def test_small_spool_swings_are_ignored(self):
        from creality_cfs.driver import compare_plan

        # +200 % on a 3 g plan is only 6 g: below the gram threshold.
        check = compare_plan([_entry(1, 3.0), _entry(2, 200.0)], {1: 9.0, 2: 200.0})
        self.assertFalse(check["flagged"])

    def test_used_but_unplanned_spool_is_flagged(self):
        from creality_cfs.driver import compare_plan

        check = compare_plan([_entry(1, 200.0)], {1: 200.0, 9: 25.0})
        self.assertTrue(check["flagged"])
        odd = [s for s in check["spools"] if s["flagged"]]
        self.assertEqual([s["spool_id"] for s in odd], [9])
        self.assertIsNone(odd[0]["deviation_pct"])

    def test_planned_spool_that_was_never_used_is_flagged(self):
        from creality_cfs.driver import compare_plan

        check = compare_plan([_entry(1, 100.0), _entry(2, 60.0)], {1: 100.0})
        self.assertTrue([s for s in check["spools"] if s["spool_id"] == 2][0]["flagged"])

    def test_note_names_the_off_plan_spool(self):
        from creality_cfs.driver import compare_plan, plan_check_note

        note = plan_check_note(compare_plan([_entry(1, 100.0)], {1: 100.0, 9: 25.0}))
        self.assertIn("125.0 g measured vs 100.0 g planned", note)
        self.assertIn("spool #9 25.0 g vs 0.0 g", note)


class FinalizeWiringTests(FakeDriverMixin, unittest.TestCase):
    """_db_finalize_job with the database calls replaced by in-memory fakes."""

    def finalize(self, meta, success=True, state="complete"):
        from types import SimpleNamespace
        from unittest import mock

        import creality_cfs.driver as drv

        job = SimpleNamespace(
            id=7, status="pending", notes=None, meta=meta,
            usages=[SimpleNamespace(id=70, spool_id=1)],
        )
        calls = []

        class Session:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, *exc):
                return False

        async def fake_get_job(db, jid):
            return job

        async def fake_complete(db, j, usages_override=None, success=True):
            calls.append(("complete", usages_override, success))

        async def fake_cancel(db, j):
            calls.append(("cancel",))

        from creality_cfs import store as st   # the database code lives here

        d = drv.Driver(1, {"moonraker_url": "http://printer:7125"}, lambda e: None)   # real _db_finalize_job
        with mock.patch.object(st, "async_session_maker", lambda: Session()), \
             mock.patch.object(st, "get_job", fake_get_job), \
             mock.patch.object(st, "complete_job", fake_complete), \
             mock.patch.object(st, "cancel_job", fake_cancel):
            run(d._db_finalize_job(7, success, state))
        return job, calls

    def meta(self, planned, used):
        return {"planned": planned, "used_g": {"1": used}}

    def test_finished_print_records_plan_check_without_note_when_on_plan(self):
        job, calls = self.finalize(self.meta([_entry(1, 100.0)], 104.0))
        self.assertEqual(job.meta["plan_check"]["measured_total_g"], 104.0)
        self.assertFalse(job.meta["plan_check"]["flagged"])
        self.assertIsNone(job.notes)
        self.assertEqual(calls[0][0], "complete")

    def test_deviation_adds_a_note_and_still_completes(self):
        job, calls = self.finalize(self.meta([_entry(1, 100.0)], 140.0))
        self.assertTrue(job.meta["plan_check"]["flagged"])
        self.assertIn("Plan check", job.notes)
        self.assertEqual(calls[0], ("complete", {70: 140.0}, True))   # deduction is still the measured grams

    def test_failed_print_is_not_compared_to_the_plan(self):
        job, calls = self.finalize(self.meta([_entry(1, 100.0)], 30.0), success=False, state="cancelled")
        self.assertNotIn("plan_check", job.meta)
        self.assertEqual(job.notes, "Print ended in state 'cancelled'")

    def test_job_without_plan_has_no_check(self):
        job, _ = self.finalize({"used_g": {"1": 50.0}})
        self.assertNotIn("plan_check", job.meta)


class DisplayStateTests(FakeDriverMixin, unittest.TestCase):
    STATS = {
        "state": "printing",
        "filename": "3DBenchy.stl_PLA_54m23s.gcode",
        "print_duration": 600.0,
        "total_duration": 700.4,
    }
    SDCARD = {"progress": 0.25, "layer": 60, "layer_count": 240}
    NOZZLE = {"temperature": 219.6, "target": 220.0}
    BED = {"temperature": 50.2, "target": 50.0}

    def build(self, stats=None, sdcard=None, slot="1-3", grams=4.2):
        from creality_cfs.driver import build_display_state

        return build_display_state(
            print_stats={**self.STATS, **(stats or {})},
            sdcard=self.SDCARD if sdcard is None else sdcard,
            extruder=self.NOZZLE,
            heater_bed=self.BED,
            active_slot=slot,
            filament_grams=grams,
        )

    def build_standby(self, idle_state, nozzle_target=140.0, bed_target=55.0, sdcard=None, state="standby"):
        from creality_cfs.driver import build_display_state

        return build_display_state(
            print_stats={"state": state, "filename": "dice.gcode", "print_duration": 0.0, "total_duration": 0.0},
            sdcard=sdcard or {"progress": 0.0, "layer": 0, "layer_count": 200},
            extruder={"temperature": 173.0, "target": nozzle_target},
            heater_bed={"temperature": 55.0, "target": bed_target},
            active_slot=None,
            filament_grams=None,
            idle_timeout={"state": idle_state},
        )

    def test_start_of_a_print_is_preparing_not_idle(self):
        # Moonraker says "standby" for ~12 minutes of heating, levelling and purging.
        self.assertEqual(self.build_standby("Printing")["state"], "PREPARE")
        self.assertEqual(self.build_standby("Printing", state="cancelled")["state"], "PREPARE")
        # Heaters on only (nozzle target alone counts), with commands running.
        self.assertEqual(self.build_standby("Printing", bed_target=0.0)["state"], "PREPARE")
        # A G-code file that is already running but not yet reported as printing.
        self.assertEqual(
            self.build_standby("Ready", 0.0, 0.0, sdcard={"is_active": True})["state"], "PREPARE"
        )

    def test_idle_stays_idle_when_nothing_is_running_or_heating(self):
        self.assertEqual(self.build_standby("Ready")["state"], "IDLE")             # heaters left on, nothing running
        self.assertEqual(self.build_standby("Printing", 0.0, 0.0)["state"], "IDLE")   # a macro, heaters off
        self.assertEqual(self.build_standby("Idle", 0.0, 0.0)["state"], "IDLE")

    def test_real_print_states_are_not_changed_by_the_prepare_check(self):
        for state, shown in (("printing", "RUNNING"), ("paused", "PAUSE"), ("complete", "FINISH"), ("error", "FAILED")):
            self.assertEqual(self.build_standby("Printing", state=state)["state"], shown)

    def test_active_tray_number_is_unit_times_four_plus_tray(self):
        from creality_cfs.driver import active_tray_number

        self.assertEqual(active_tray_number("0-0"), 0)
        self.assertEqual(active_tray_number("1-3"), 7)      # CFS 2, tray D
        for none in (None, "", "toolhead", "255-0", "1000-0", "1-9", "x-y"):
            self.assertIsNone(active_tray_number(none), none)

    def test_running_print_reports_progress_eta_temperatures_and_tray(self):
        out = self.build()
        self.assertEqual(out["state"], "RUNNING")
        self.assertEqual(out["active_tray"], 7)
        job = out["job"]
        self.assertEqual(job["name"], "3DBenchy.stl_PLA_54m23s")
        self.assertEqual(job["progress"], 25)
        self.assertEqual((job["layer"], job["total_layers"]), (60, 240))
        self.assertEqual(job["elapsed_seconds"], 700)
        self.assertEqual(job["remaining_seconds"], 1800)    # 600 s printed for 25 %
        self.assertEqual(job["filament_grams"], 4.2)
        self.assertEqual(out["temperatures"], {"nozzle": 220, "nozzle_target": 220, "bed": 50, "bed_target": 50})

    def test_no_eta_in_the_first_moments(self):
        out = self.build(sdcard={"progress": 0.005})
        self.assertIsNone(out["job"]["remaining_seconds"])
        self.assertEqual(out["job"]["progress"], 0)         # rounded, not made up

    def test_gap_between_trays_has_no_active_tray(self):
        self.assertNotIn("active_tray", self.build(slot=None))

    def test_toolhead_and_external_have_no_tray_number(self):
        self.assertNotIn("active_tray", self.build(slot="toolhead"))
        self.assertNotIn("active_tray", self.build(slot="255-0"))

    def test_paused_keeps_the_tray_and_is_reported_as_pause(self):
        out = self.build(stats={"state": "paused"})
        self.assertEqual(out["state"], "PAUSE")
        self.assertEqual(out["active_tray"], 7)

    def test_idle_has_no_job_and_no_tray(self):
        out = self.build(stats={"state": "standby", "filename": ""}, sdcard={"progress": 0.0}, slot=None, grams=None)
        self.assertEqual(out["state"], "IDLE")
        self.assertEqual(out["job"]["name"], "")
        self.assertIsNone(out["job"]["progress"])
        self.assertNotIn("active_tray", out)

    def test_finished_print_shows_100_percent_and_no_tray(self):
        out = self.build(stats={"state": "complete"}, sdcard={"progress": 0.97, "layer": 240, "layer_count": 240}, slot=None)
        self.assertEqual(out["state"], "FINISH")
        self.assertEqual(out["job"]["progress"], 100)
        self.assertIsNone(out["job"]["remaining_seconds"])
        self.assertNotIn("active_tray", out)

    def test_missing_objects_give_empty_values_not_errors(self):
        from creality_cfs.driver import build_display_state

        out = build_display_state(
            print_stats={}, sdcard={}, extruder={}, heater_bed={}, active_slot=None, filament_grams=None
        )
        self.assertEqual(out["state"], "IDLE")
        self.assertEqual(out["temperatures"], {"nozzle": None, "nozzle_target": None, "bed": None, "bed_target": None})

    def test_driver_serves_the_cached_state_and_tracks_the_connection(self):
        d = self.make()
        self.assertIsNone(run(d.get_display_state()))       # nothing polled yet
        box = {"T1": {"state": "connect", "filament": "D"}}
        status = {"virtual_sdcard": self.SDCARD, "extruder": self.NOZZLE, "heater_bed": self.BED}
        d._update_display_state(status, self.STATS, box)
        d._connected = True
        state = run(d.get_display_state())
        self.assertEqual(state["active_tray"], 3)           # CFS 1, tray D
        self.assertTrue(state["connected"])
        d._connected = False                                 # a failed poll flips it at once
        self.assertFalse(run(d.get_display_state())["connected"])


class RetractAndFirstLoadTests(FakeDriverMixin, unittest.TestCase):
    def per_spool(self, d):
        totals = {}
        for spool, mm in d.booked_mm:
            totals[spool] = totals.get(spool, 0.0) + mm
        return totals

    def test_pull_back_before_a_tool_change_is_not_charged_to_the_outgoing_spool(self):
        # As seen on the K2: 1875.7 -> 1839.8 mm (-35.9) while the tray still feeds, then the
        # tray reports None, the new tray loads 14 mm and prints on.
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        self.poll(d, "printing", 1040, "1A")
        self.poll(d, "printing", 1004, "1A")             # pulled back 36 mm
        self.poll(d, "printing", 1004, "None")           # tool change in progress
        self.poll(d, "printing", 1018, "1B")             # +14 mm load, new tray reports in
        self.poll(d, "printing", 1100, "1B")
        self.poll(d, "complete", 1100, "1B")
        totals = self.per_spool(d)
        self.assertAlmostEqual(totals[11], 1004.0, places=1)   # net length, not 1040
        self.assertAlmostEqual(totals[12], 96.0, places=1)     # its 14 mm load + 82 mm printed

    def test_pull_back_seen_after_the_tray_already_reports_none(self):
        # Second change in the K2 log: the drop is only visible once the tray reads None.
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")
        self.poll(d, "printing", 960, "None")            # -40 mm and the tray is already gone
        self.poll(d, "printing", 974, "1B")
        self.poll(d, "complete", 974, "1B")
        totals = self.per_spool(d)
        self.assertAlmostEqual(totals[11], 960.0, places=1)
        self.assertAlmostEqual(totals[12], 14.0, places=1)

    def test_pull_back_larger_than_the_held_length_is_only_logged(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 1000, "1A")             # the reserve is held, the rest booked
        self.poll(d, "printing", 1000 - reserve() - 30, "1A")   # more back than is held
        self.poll(d, "complete", 1000 - reserve() - 30, "1A")
        self.assertAlmostEqual(self.per_spool(d)[11], 1000.0 - reserve(), places=1)

    def test_new_print_resets_the_counter_without_crediting(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 500, "1A")
        self.poll(d, "complete", 497, "1A")
        self.poll(d, "standby", 0, "None")
        self.poll(d, "printing", 0, "1A")
        self.poll(d, "printing", 300, "1A")
        self.poll(d, "complete", 300, "1A")
        self.assertAlmostEqual(self.per_spool(d)[11], 800.0, places=1)

    def test_first_trays_own_load_is_booked_to_it_without_a_warning(self):
        import logging

        from creality_cfs import driver as drv

        d = self.make(enable_print_jobs=False)
        records = []
        handler = logging.Handler(level=logging.WARNING)
        handler.emit = records.append
        drv.logger.addHandler(handler)
        self.addCleanup(drv.logger.removeHandler, handler)
        self.poll(d, "printing", 0, "None")              # print started, no tray reports yet
        self.poll(d, "printing", 14, "None")             # the first tray loads
        self.poll(d, "printing", 14, "1A")
        self.poll(d, "printing", 500, "1A")
        self.poll(d, "complete", 500, "1A")
        self.assertEqual([r.getMessage() for r in records], [])
        self.assertAlmostEqual(self.per_spool(d)[11], 500.0, places=1)

    def test_extrusion_with_no_tray_at_all_is_still_not_booked(self):
        d = self.make(enable_print_jobs=False)
        self.poll(d, "printing", 0, "None")              # no tray, no external spool configured
        self.poll(d, "printing", 400, "None")
        self.poll(d, "complete", 400, "None")
        self.assertEqual(d.booked_mm, [])


class PlannedRowsTests(unittest.TestCase):
    PLAN = [
        {"index": 2, "tool": "T1C", "slot": "T1C", "spool_id": 9, "planned_g": 3.82},
        {"index": 3, "tool": "T1D", "slot": "T1D", "spool_id": 11, "planned_g": 5.13},
        {"index": 6, "tool": "T2C", "slot": "T2C", "spool_id": 15, "planned_g": 1.93},
        {"index": 7, "tool": "T2D", "slot": "T2D", "spool_id": 15, "planned_g": 0.5},
        {"index": 5, "tool": "T2B", "slot": "T2B", "spool_id": None, "planned_g": 2.0},
    ]

    def test_one_row_per_planned_spool_with_its_grams(self):
        from creality_cfs.driver import planned_usage_rows

        rows = dict(planned_usage_rows(self.PLAN, set()))
        self.assertEqual(rows, {9: 3.82, 11: 5.13, 15: 2.43})   # two tools on one spool add up

    def test_spools_that_already_have_a_row_are_left_alone(self):
        from creality_cfs.driver import planned_usage_rows

        rows = dict(planned_usage_rows(self.PLAN, {11}))
        self.assertNotIn(11, rows)
        self.assertEqual(set(rows), {9, 15})

    def test_tool_without_a_spool_gets_no_row(self):
        from creality_cfs.driver import planned_usage_rows

        self.assertEqual(planned_usage_rows([{"spool_id": None, "planned_g": 4.0}], set()), [])


class CfsModelNameTests(FakeDriverMixin, unittest.TestCase):
    def test_printers_that_report_no_type_are_a_regular_cfs(self):
        from creality_cfs.driver import cfs_model_name

        for raw in (None, "", "   ", "-", 0):
            self.assertEqual(cfs_model_name(raw), "CFS", repr(raw))

    def test_reported_types_are_shown_as_creality_names_them(self):
        from creality_cfs.driver import cfs_model_name

        self.assertEqual(cfs_model_name("CFS-lite"), "CFS Lite")        # SparkX i7
        self.assertEqual(cfs_model_name("cfs_mini"), "CFS Mini")
        self.assertEqual(cfs_model_name("CFS-Nano"), "CFS Nano")
        self.assertEqual(cfs_model_name("CFS"), "CFS")
        self.assertEqual(cfs_model_name("cfs-c"), "CFS-C")

    def test_a_type_that_does_not_start_with_cfs_is_kept(self):
        from creality_cfs.driver import cfs_model_name

        self.assertEqual(cfs_model_name("smart-box"), "Smart Box")

    def test_every_unit_carries_the_model_name(self):
        d = self.make()
        unit = {"state": "connect", "filament": "None", "sn": "123"}
        d._rebuild_slots({"T1": unit, "T2": dict(unit, sn="456"), "type": "CFS-lite"}, {}, None)
        self.assertEqual([u["model_name"] for u in d._ams_units], ["CFS Lite", "CFS Lite"])
        self.assertEqual({u["cfs_type"] for u in d._ams_units}, {"CFS-lite"})

    def test_k2_style_box_without_type_is_a_cfs(self):
        d = self.make()
        d._rebuild_slots({"T1": {"state": "connect", "filament": "None"}}, {}, None)
        self.assertEqual(d._ams_units[0]["model_name"], "CFS")
        self.assertIsNone(d._ams_units[0]["cfs_type"])


if __name__ == "__main__":
    unittest.main()
