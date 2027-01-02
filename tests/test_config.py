"""Settings validation, extra material codes and the write-back retry."""
import asyncio
import unittest

from tests.test_print_jobs import FakeDriverMixin, run, setUpModule, tearDownModule  # noqa: F401


def driver(**cfg):
    from creality_cfs.driver import Driver

    return Driver(1, {"moonraker_url": "http://printer:7125", **cfg}, lambda e: None)


class ConfigValidationTests(unittest.TestCase):
    def test_defaults_are_valid(self):
        driver().validate_config()
        driver(ws_port=9999, poll_interval_seconds=5, default_diameter_mm=1.75).validate_config()

    def test_garbage_never_breaks_the_constructor_and_is_reported_together(self):
        d = driver(ws_port="abc", default_density_g_cm3="heavy", poll_interval_seconds="fast")
        with self.assertRaises(ValueError) as caught:
            d.validate_config()
        message = str(caught.exception)
        for key in ("ws_port", "default_density_g_cm3", "poll_interval_seconds"):
            self.assertIn(key, message)

    def test_values_that_cannot_work_are_rejected(self):
        for cfg in ({"ws_port": 70000}, {"ws_port": -5}, {"default_diameter_mm": -1.75}, {"default_density_g_cm3": -1}):
            with self.assertRaises(ValueError, msg=str(cfg)):
                driver(**cfg).validate_config()

    def test_unset_or_cleared_numbers_still_fall_back_to_the_default(self):
        d = driver(ws_port=0, default_density_g_cm3="", default_diameter_mm=None)
        d.validate_config()
        self.assertEqual((d._ws_port, d._default_density, d._default_diameter), (9999, 1.24, 1.75))

    def test_poll_settings_are_still_clamped_not_rejected(self):
        d = driver(poll_interval_seconds=1, request_timeout_seconds=1)
        d.validate_config()
        self.assertEqual((d._poll_interval, d._timeout), (2, 2))

    def test_moonraker_url_needs_a_scheme_a_host_and_a_valid_port(self):
        for url in ("printer:7125", "http://:7125", "http://printer:abc", "http://printer:99999", ""):
            with self.assertRaises(ValueError, msg=url):
                driver(moonraker_url=url).validate_config()
        driver(moonraker_url="https://printer.local:7125/").validate_config()
        driver(moonraker_url="http://192.168.1.50").validate_config()


class MaterialCodeTests(unittest.TestCase):
    def test_parse_handles_separators_bad_entries_and_long_names(self):
        from creality_cfs.driver import parse_material_codes

        codes, bad = parse_material_codes("01001=PLA, 02001 = PETG;03001=ABS\n04001=" + "X" * 50 + ", nonsense, =NAME, 05001=")
        self.assertEqual(codes["01001"], "PLA")
        self.assertEqual(codes["02001"], "PETG")
        self.assertEqual(codes["03001"], "ABS")
        self.assertEqual(len(codes["04001"]), 32)
        self.assertEqual(bad, ["nonsense", "=NAME", "05001="])
        self.assertEqual(parse_material_codes(None), ({}, []))

    def test_own_codes_win_over_the_built_in_map_and_the_rest_still_works(self):
        d = driver(material_codes="01001=PLA Silk, 000001=My PLA")
        self.assertEqual(d._material("01001"), "PLA Silk")
        self.assertEqual(d._material("000001"), "My PLA")      # the user's name wins
        self.assertEqual(d._material("000004"), "PETG")         # built-in
        self.assertEqual(d._material("-1"), "")

    def test_an_unknown_numeric_code_is_logged_once_and_shown_as_is(self):
        d = driver()
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            self.assertEqual(d._material("01234"), "01234")
            self.assertEqual(d._material("01234"), "01234")
            self.assertEqual(d._material("05678"), "05678")
        messages = [m for m in logs.output if "unknown material code" in m]
        self.assertEqual(len(messages), 2)                      # one per code, not per poll
        self.assertIn("01234=PLA", messages[0])

    def test_names_and_known_codes_are_not_flagged(self):
        d = driver()
        import logging

        records = []

        class Catch(logging.Handler):
            def emit(self, record):
                records.append(record)

        log = logging.getLogger("creality_cfs.driver")
        handler = Catch(level=logging.WARNING)
        log.addHandler(handler)
        try:
            for raw in ("PLA", "000001", "-1", None, "", "0", 12):
                d._material(raw)
        finally:
            log.removeHandler(handler)
        self.assertEqual([r.getMessage() for r in records], [])

    def test_bad_entries_are_warned_about_at_start_and_do_not_stop_the_plugin(self):
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            d = driver(material_codes="01001=PLA, oops")
        self.assertTrue(any("oops" in m for m in logs.output))
        d.validate_config()


class FakeWS:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def __aenter__(self):
        if self.fail:
            raise ConnectionError("printer is busy")
        return self

    async def __aexit__(self, *exc):
        return False

    async def send_str(self, text):
        self.sent.append(text)

    async def receive(self):
        class Msg:
            data = '{"ok": true}'

        return Msg()


class WsSession:
    """Fails the first ``failures`` connections, then works."""

    def __init__(self, failures=0):
        self.failures, self.connections, self.sockets = failures, 0, []

    def ws_connect(self, url, **kwargs):
        self.connections += 1
        ws = FakeWS(fail=self.connections <= self.failures)
        self.sockets.append(ws)
        return ws


DETAILS = {"color": "ff0000", "type": "PLA", "vendor": "V", "name": "N", "minTemp": 190, "maxTemp": 230}


class WriteBackRetryTests(FakeDriverMixin, unittest.TestCase):
    def push(self, session, **cfg):
        from creality_cfs import slots as drv   # the retry loop lives here

        self.addCleanup(setattr, drv, "WS_RETRY_DELAY_S", drv.WS_RETRY_DELAY_S)
        drv.WS_RETRY_DELAY_S = 0
        d = self.make(enable_ws_writeback=True, **cfg)
        d._session = session
        run(d._push_to_creality_ws(0, 1, DETAILS))
        return d

    def test_a_busy_printer_is_retried_and_the_push_goes_through(self):
        session = WsSession(failures=2)
        with self.assertLogs("creality_cfs.driver", level="INFO") as logs:
            self.push(session)
        self.assertEqual(session.connections, 3)
        self.assertEqual(len(session.sockets[-1].sent), 2)          # heartbeat + modifyMaterial
        self.assertTrue(any("modifyMaterial" in m and "after 3 attempts" in m for m in logs.output))
        self.assertFalse(any("WARNING" in m for m in logs.output))

    def test_it_gives_up_after_three_attempts_with_one_warning_and_no_exception(self):
        session = WsSession(failures=99)
        with self.assertLogs("creality_cfs.driver", level="WARNING") as logs:
            self.push(session)
        self.assertEqual(session.connections, 3)
        self.assertEqual(len([m for m in logs.output if "failed after 3 attempts" in m]), 1)

    def test_success_on_the_first_try_connects_once(self):
        session = WsSession(failures=0)
        self.push(session)
        self.assertEqual(session.connections, 1)

    def test_nothing_is_sent_when_write_back_is_off(self):
        from creality_cfs import driver as drv

        session = WsSession()
        d = self.make()                                             # enable_ws_writeback defaults to off
        d._session = session
        run(d._push_to_creality_ws(0, 1, DETAILS))
        self.assertEqual(session.connections, 0)
        self.assertEqual(drv.WS_PUSH_ATTEMPTS, 3)

    def test_cancellation_is_not_swallowed(self):
        class Cancelling:
            def ws_connect(self, url, **kwargs):
                raise asyncio.CancelledError()

        from creality_cfs import slots as drv   # the retry loop lives here

        self.addCleanup(setattr, drv, "WS_RETRY_DELAY_S", drv.WS_RETRY_DELAY_S)
        drv.WS_RETRY_DELAY_S = 0
        d = self.make(enable_ws_writeback=True)
        d._session = Cancelling()
        with self.assertRaises(asyncio.CancelledError):
            run(d._push_to_creality_ws(0, 1, DETAILS))


if __name__ == "__main__":
    unittest.main()
