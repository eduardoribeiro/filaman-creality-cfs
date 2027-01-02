"""The package is split into modules; what users and the tests rely on must not move."""
import logging
import unittest

from tests.test_print_jobs import setUpModule, tearDownModule  # noqa: F401


class ModuleLayoutTests(unittest.TestCase):
    def test_every_module_logs_under_the_driver_logger_name(self):
        """People grep FilaMan's log for app.plugins.creality_cfs.driver: that name must stay."""
        from creality_cfs import base, consumption, constants, driver, jobs, slots, store

        expected = logging.getLogger(driver.__name__)
        self.assertIs(driver.logger, expected)
        for module in (constants, store, base, jobs, consumption, slots):
            self.assertIs(module.logger, expected, module.__name__)

    def test_names_people_import_from_the_driver_are_still_there(self):
        from creality_cfs import driver

        for name in (
            "Driver", "TOOLHEAD_SLOT", "RETRACT_RESERVE_MM", "WS_PUSH_ATTEMPTS", "GCODE_TAIL_BYTES",
            "build_display_state", "active_tray_number", "cfs_model_name", "compare_plan",
            "plan_check_note", "plan_from_metadata", "planned_usage_rows", "usage_override",
            "parse_gcode_filament_g", "parse_material_codes", "slot_no_implies_cfs",
            "_parse_creality_material", "_parse_creality_color",
        ):
            self.assertTrue(hasattr(driver, name), name)

    def test_the_database_methods_are_inherited_from_the_store(self):
        from creality_cfs.driver import Driver
        from creality_cfs.store import Store

        self.assertTrue(issubclass(Driver, Store))
        for name in ("_db_find_pending_job", "_db_finalize_job", "_book_consumption_mm", "_load_spool_details"):
            self.assertIn(name, vars(Store))
            self.assertNotIn(name, vars(Driver))

    def test_the_driver_is_made_of_the_mixins_in_a_fixed_order(self):
        """Each concern lives in one module; a method must not be defined in two of them."""
        from creality_cfs.base import DriverBase
        from creality_cfs.consumption import ConsumptionMixin
        from creality_cfs.driver import Driver
        from creality_cfs.jobs import JobsMixin
        from creality_cfs.slots import SlotsMixin
        from creality_cfs.store import Store

        for mixin in (JobsMixin, SlotsMixin):
            self.assertTrue(issubclass(ConsumptionMixin, mixin))
        self.assertEqual(
            [c for c in Driver.__mro__ if c in (Driver, ConsumptionMixin, JobsMixin, SlotsMixin, Store, DriverBase)],
            [Driver, ConsumptionMixin, JobsMixin, SlotsMixin, Store, DriverBase],
        )
        seen: dict[str, str] = {}
        for cls in (Driver, ConsumptionMixin, JobsMixin, SlotsMixin, Store, DriverBase):
            for name, value in vars(cls).items():
                if callable(value) and not name.startswith("__"):
                    self.assertNotIn(name, seen, f"{name} is in {cls.__name__} and {seen.get(name)}")
                    seen[name] = cls.__name__
        for name in ("_track_consumption", "_open_job", "_rebuild_slots", "_push_to_creality_ws", "_material"):
            self.assertIn(name, seen)
        self.assertEqual(seen["_track_consumption"], "ConsumptionMixin")
        self.assertEqual(seen["_open_job"], "JobsMixin")
        self.assertEqual(seen["_push_to_creality_ws"], "SlotsMixin")
        self.assertEqual(seen["_material"], "DriverBase")
        self.assertEqual(seen["_poll_once"], "Driver")


if __name__ == "__main__":
    unittest.main()
