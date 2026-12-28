# Roadmap / improvement ideas

Items are checked against the current driver; "done" items are listed so they are not re-proposed.

## Done
- Print Jobs per print without double deduction, restart recovery, slicer-planned grams (0.5.x/0.6.0)
- Optional `enable_consumption_tracking` / `enable_print_jobs` switches
- Experimental CFS write-back is off by default
- Booking and Print Job writes run outside the slot lock; poll-failure backoff with `last_error` in `health()`; optional Moonraker `api_key` (0.8.0)
- CFS tool-change gaps are attributed to the incoming tray and a missing slot never falls back to another spool (0.6.1)
- Planned vs measured grams stored on the job (`plan_check`), large deviations flagged (0.7.0)
- Restart mid-print and a briefly missing CFS no longer book to a guessed tray (0.7.1)
- Live job progress, temperatures and active tray in FilaMan's display feed (0.9.0); CFS model name per unit (0.10.0)

## Correctness & robustness
3. Consumption is attributed to the slot active *at poll time*; tool changes between polls (default 5 s) can be misattributed. Subscribe to Moonraker's WebSocket (`notify_status_update`) and attribute per tool change.
4. Purge/flush is counted when it is extruded through G-code (Klipper reports it), so it is booked like any other filament. Only flushing done by the CFS outside the G-code would be missed; not verified on hardware. Use the stored `plan_check` numbers to model it.
5. Material map has 9 codes; unknown codes pass through raw. Make it extensible and add more Creality types.
6. WS write-back opens a socket per push, with no retry, no ack check and plaintext `ws://`. Add retry/backoff and verify the reply (then it can leave experimental).

## Features
9. Read CFS RFID tag data / remaining length per slot (`has_rfid` is `false` today) to auto-create/match spools and sync remaining weight.
10. Real auto-match (`supports_auto_match`) by material + colour.
11. Humidity alerts (progress, ETA and temperatures shipped in 0.9.0).
13. Validate more models (K1C, K1 Max, Hi, Ender-3 V3, K2 Plus) and CFS Lite vs CFS differences.

## Quality
14. Fake Moonraker/WS server fixtures for integration tests (Print Job lifecycle end to end); type-check (mypy/pyright); split `driver.py` (about 900 lines) into protocol/parsing, consumption, print-job and slot-model modules.
15. Stricter config schema (URL pattern/format validation).
