"""Replay of real printer traces through the driver's poll path.

The fixtures in ``tests/fixtures`` are per-poll samples recorded from a SparkX i7 while it
printed (state, layer, ``filament_used`` counter and the tray that was feeding). They are fed
through ``Driver._poll_once`` by a scripted fake Moonraker, so fetching, parsing, attribution,
booking and the Print Job lifecycle run exactly as they do on a printer.
"""
import csv
import unittest
from pathlib import Path

from tests.test_print_jobs import FakeDriverMixin, FakeResponse, run, setUpModule, tearDownModule  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures"
FILENAME = "ColourDice.stl_PLA_1h16m24s.gcode"
MM_TO_G = 0.003   # the fake booking in FakeDriverMixin books 3 mg per mm


def load(name):
    rows = []
    with open(FIXTURES / name, newline="") as fh:
        lines = (line for line in fh if not line.startswith("#"))
        for row in csv.DictReader(lines):
            rows.append(
                {
                    "seconds": int(row["seconds"]),
                    "state": row["state"],
                    "layer": int(row["layer"]),
                    "counter": float(row["counter_mm"]),
                    "tray": row["tray"],
                }
            )
    return rows


def status_of(row):
    return {
        "print_stats": {
            "state": row["state"],
            "filename": FILENAME,
            "filament_used": row["counter"],
            "total_duration": row["seconds"],
        },
        "virtual_sdcard": {"layer": row["layer"]},
        "box": {"T1": {"state": "connect", "filament": row["tray"]}},
    }


class ScriptedMoonraker:
    """A fake session that answers Moonraker's object list and query from a script.

    ``unreachable`` is a range of poll numbers during which every request fails, like a
    network drop; the script keeps advancing meanwhile (the printer keeps printing).
    """

    OBJECTS = ["box", "print_stats", "virtual_sdcard", "extruder", "heater_bed", "idle_timeout"]

    def __init__(self, rows, unreachable=None, start=0):
        self.rows, self.index, self.unreachable = rows, start, unreachable

    @property
    def done(self):
        return self.index >= len(self.rows)

    def get(self, url, **kwargs):
        if self.unreachable and self.index in self.unreachable:
            self.index += 1     # a failed poll makes a single request; time moves on
            raise ConnectionError("Cannot connect to host printer:7125")
        if "/printer/objects/list" in url:
            return FakeResponse({"result": {"objects": self.OBJECTS}})
        row = self.rows[min(self.index, len(self.rows) - 1)]
        self.index += 1
        return FakeResponse({"result": {"status": status_of(row)}})


TRAY_SPOOLS = {"0-0": 11, "0-1": 12, "0-2": 13, "0-3": 14}   # trays A-D


def per_spool(driver):
    totals = {}
    for spool, mm in driver.booked_mm:
        totals[spool] = totals.get(spool, 0.0) + mm
    return totals


class ReplayTests(FakeDriverMixin, unittest.TestCase):
    def driver(self, rows, **script):
        d = self.make()
        d._slot_spools = dict(TRAY_SPOOLS)
        d._session = ScriptedMoonraker(rows, **script)
        return d

    def drain(self, d):
        while not d._session.done:
            run(d._poll_once())

    def test_full_print_books_each_colour_to_its_own_tray_and_nothing_twice(self):
        rows = load("i7_colour_dice.csv")
        d = self.driver(rows)
        self.drain(d)
        final = rows[-1]["counter"]
        booked_mm = sum(per_spool(d).values())
        # Pull-backs are credited back and the held-back reserve is released at the end, so
        # the bookings add up to exactly what the printer counted.
        self.assertAlmostEqual(booked_mm, final, delta=1.0)
        self.assertEqual(set(per_spool(d)), {11, 12, 13, 14})        # all four colours
        job = d.jobs[1]
        self.assertEqual(job["status"], "completed")
        # The job holds what was booked live; nothing is deducted again at job end.
        self.assertAlmostEqual(sum(job["used_g"].values()), sum(g for _, g in d.deductions), places=6)
        self.assertIsNone(d._job_id)

    def test_per_colour_totals_match_the_recorded_run(self):
        """Snapshot of the current behaviour on the recorded print; change it deliberately.

        On the printer the heaviest spool lost 11.99 g (here 3975.9 mm = 11.93 g) and the
        total was 23.27 g on an older plugin that over-booked; this is 22.79 g.
        """
        d = self.driver(load("i7_colour_dice.csv"))
        self.drain(d)
        expected = {11: 554.8, 12: 3975.9, 13: 1494.1, 14: 1571.6}
        got = per_spool(d)
        self.assertEqual(set(got), set(expected))
        for spool, mm in expected.items():
            self.assertAlmostEqual(got[spool], mm, delta=1.0, msg=f"spool {spool}")

    def test_standby_while_printing_warns_and_books_the_catch_up_to_the_feeding_tray(self):
        """The i7 ran a print for minutes at standby, then reported 970.8 mm at once (job #5)."""
        rows = load("i7_standby_while_printing.csv")
        d = self.driver(rows)
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            self.drain(d)
        self.assertTrue(any("layer 15 but reports 'standby'" in m for m in logs.output))
        self.assertEqual(set(per_spool(d)), {13})                     # tray C, as on the printer
        self.assertAlmostEqual(sum(per_spool(d).values()), 970.8, delta=0.5)
        self.assertEqual(d.jobs[1]["status"], "failed")               # ended in standby, like job #5
        self.assertFalse(d.health()["untracked_print"])

    def test_plugin_restart_in_the_middle_of_the_print_never_over_books(self):
        rows = load("i7_colour_dice.csv")
        final = rows[-1]["counter"]
        d = self.driver(rows)
        while d._session.index < 400:
            run(d._poll_once())
        d2 = self.make()
        d2.jobs, d2.deductions, d2.next_id = d.jobs, d.deductions, d.next_id
        d2._slot_spools = dict(TRAY_SPOOLS)
        d2._session = ScriptedMoonraker(rows, start=d._session.index)
        d2.booked_mm = d.booked_mm                                    # same bookings, one ledger
        self.drain(d2)
        self.assertEqual(len(d2.jobs), 1)                             # resumed, not duplicated
        self.assertEqual(d2.jobs[1]["status"], "completed")
        booked_mm = sum(per_spool(d2).values())
        self.assertLessEqual(booked_mm, final + 1.0)
        self.assertGreater(booked_mm, final - 250.0)                  # the held-back reserve is not booked

    def test_moonraker_outage_in_the_middle_of_the_print_skips_the_gap(self):
        rows = load("i7_colour_dice.csv")
        final = rows[-1]["counter"]
        d = self.driver(rows, unreachable=range(300, 330))            # 30 polls = 2.5 minutes
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            self.drain(d)
        gap = rows[330]["counter"] - rows[300]["counter"]
        self.assertGreater(gap, 100.0)
        self.assertTrue(any("Moonraker was unreachable" in m for m in logs.output))
        booked_mm = sum(per_spool(d).values())
        self.assertLessEqual(booked_mm, final - gap + 1.0)            # the gap was not booked
        self.assertGreater(booked_mm, final - gap - 250.0)
        self.assertEqual(d.jobs[1]["status"], "completed")


if __name__ == "__main__":
    unittest.main()
