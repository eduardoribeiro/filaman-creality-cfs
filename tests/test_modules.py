"""The package is split into modules; what users and the tests rely on must not move."""
import logging
import unittest

from tests.test_print_jobs import setUpModule, tearDownModule  # noqa: F401


class ModuleLayoutTests(unittest.TestCase):
    def test_every_module_logs_under_the_driver_logger_name(self):
        """People grep FilaMan's log for app.plugins.creality_cfs.driver: that name must stay."""
        from creality_cfs import constants, driver, store

        expected = logging.getLogger(driver.__name__)
        self.assertIs(driver.logger, expected)
        self.assertIs(constants.logger, expected)
        self.assertIs(store.logger, expected)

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


if __name__ == "__main__":
    unittest.main()
