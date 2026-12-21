# Roadmap / improvement ideas

Items are checked against the current driver; "done" items are listed so they are not re-proposed.

## Done
- Print Jobs per print without double deduction, restart recovery, slicer-planned grams (0.5.x/0.6.0)
- Optional `enable_consumption_tracking` / `enable_print_jobs` switches
- Experimental CFS write-back is off by default

## Correctness & robustness
1. `_book_consumption_mm` runs inside `_poll_once` while `self._lock` is held (DB I/O under the lock); move booking outside it.
2. `_pending_mm` is zeroed before booking; a failed booking loses that consumption. Restore it on failure.
3. Consumption is attributed to the slot active *at poll time*; tool changes between polls (default 5 s) can be misattributed. Subscribe to Moonraker's WebSocket (`notify_status_update`) and attribute per tool change.
4. Purge/flush waste on colour changes is not modelled (optional grams-per-change setting).
5. Material map has 9 codes; unknown codes pass through raw. Make it extensible and add more Creality types.
6. WS write-back opens a socket per push, with no retry, no ack check and plaintext `ws://`. Add retry/backoff and verify the reply (then it can leave experimental).
7. No Moonraker auth (API key / JWT). Add an optional `api_key` field.
8. Poll-failure backoff and a `last_error` in `health()`.

## Features
9. Read CFS RFID tag data / remaining length per slot (`has_rfid` is `false` today) to auto-create/match spools and sync remaining weight.
10. Real auto-match (`supports_auto_match`) by material + colour.
11. More telemetry: print progress/ETA, temperatures, humidity alerts.
12. Compare planned grams (from the slicer) with measured grams on the job and surface large deviations.
13. Validate more models (K1C, K1 Max, Hi, Ender-3 V3, K2 Plus) and CFS Lite vs CFS differences.

## Quality
14. Fake Moonraker/WS server fixtures for integration tests (Print Job lifecycle end to end); type-check (mypy/pyright); split `driver.py` (about 900 lines) into protocol/parsing, consumption, print-job and slot-model modules.
15. Stricter config schema (URL pattern/format validation).
