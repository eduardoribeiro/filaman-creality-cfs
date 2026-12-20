"""Driver unit tests. Need the FilaMan backend on PYTHONPATH (see CI)."""
import importlib.util
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HAVE_APP = importlib.util.find_spec("app") is not None


@unittest.skipUnless(HAVE_APP, "FilaMan backend not on PYTHONPATH")
class ParserTests(unittest.TestCase):
    def setUp(self):
        from creality_cfs import driver

        self.d = driver

    def test_color(self):
        p = self.d._parse_creality_color
        self.assertEqual(p("0ffffff"), "FFFFFF")
        self.assertEqual(p("#0a1b2c3"), "A1B2C3")
        for raw in ("-1", None, "", "None"):
            self.assertEqual(p(raw), "")

    def test_material(self):
        p = self.d._parse_creality_material
        self.assertEqual(p("000004"), "PETG")
        self.assertEqual(p("999999"), "999999")
        self.assertEqual(p("-1"), "")

    def test_mm_to_grams(self):
        # 1000 mm of 1.75 mm PLA @ 1.24 g/cm3 ~= 2.98 g
        self.assertAlmostEqual(self.d._mm_to_grams(1000, 1.75, 1.24), 2.982, places=2)


@unittest.skipUnless(HAVE_APP, "FilaMan backend not on PYTHONPATH")
class SlotTests(unittest.TestCase):
    def make(self):
        from creality_cfs.driver import Driver

        return Driver(1, {"moonraker_url": "http://printer:7125"}, lambda e: None)

    def test_validate_config(self):
        from creality_cfs.driver import Driver

        with self.assertRaises(ValueError):
            Driver(1, {"moonraker_url": "printer:7125"}, lambda e: None).validate_config()

    def test_single_toolhead(self):
        d = self.make()
        d._rebuild_slots({}, {}, True)
        self.assertFalse(d._has_cfs)
        self.assertEqual([s["slot_index"] for s in d._slots], ["0-0"])
        self.assertTrue(d._slots[0]["present"])

    def test_cfs_slots(self):
        d = self.make()
        box = {"T1": {"state": "connect", "color_value": ["0ff0000"], "material_type": ["000001"]}}
        d._rebuild_slots(box, {}, None)
        self.assertTrue(d._has_cfs)
        self.assertEqual(len(d._slots), 5)  # external + 4 trays
        self.assertEqual(d._slots[1]["tray_color"], "FF0000")
        self.assertEqual(d._slots[1]["tray_type"], "PLA")
        self.assertEqual(d._detect_active_slot_index({"T1": {"state": "connect", "filament": "1B"}}), "0-1")



@unittest.skipUnless(HAVE_APP, "FilaMan backend not on PYTHONPATH")
class WritebackDefaultTests(unittest.TestCase):
    def test_experimental_writeback_is_off_by_default(self):
        import json

        from creality_cfs.driver import Driver

        d = Driver(1, {"moonraker_url": "http://printer:7125"}, lambda e: None)
        self.assertFalse(d._enable_ws_writeback)
        d = Driver(1, {"moonraker_url": "http://printer:7125", "enable_ws_writeback": True}, lambda e: None)
        self.assertTrue(d._enable_ws_writeback)
        schema = json.loads((Path(__file__).resolve().parent.parent / "creality_cfs" / "plugin.json").read_text())
        field = schema["config_schema"]["properties"]["enable_ws_writeback"]
        self.assertIs(field["default"], False)
        self.assertIn("Experimental", field["title"])


if __name__ == "__main__":
    unittest.main()
