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
- Filament pulled back before a tool change is credited back, the first tray's load is booked, planned grams shown (0.8.1)
- Live job progress, temperatures and active tray in FilaMan's display feed (0.9.0); CFS model name per unit (0.10.0)
- Planned grams read from the G-code footer when Moonraker has none (SparkX i7) (0.10.1)
- Pull-back reserve raised to 120 mm for the CFS Lite's longer pull-back (0.10.2); it now grows by itself on printers that pull back more, with `retract_reserve_mm` as the floor (0.12.0)
- "Preparing" display state while the printer heats, levels and purges (0.11.0)
- Print state changes and the CFS being lost or found are logged (0.13.0); a tray that runs out is noted on the job and can empty the spool in FilaMan (0.14.0, `runout_empties_spool`)
- Filament extruded while Moonraker was unreachable mid-print is not booked on a CFS printer (0.14.1); a warning when the printer prints while Moonraker says `standby` (0.15.0)
- Listed in FilaMan's plugin catalog (0.15.0 is the listed version; new versions need a catalog issue, so releases are submitted in batches)
- The learned pull-back reserve is kept across restarts
- Purge/flush is booked like any other filament: verified on the K2 and the SparkX i7, per-spool grams match the weight drop

## Correctness & robustness
3. Consumption is attributed to the slot active *at poll time*; tool changes between polls (default 5 s) can be misattributed. The tool-change gap, the pull-back credit and the reserve cover this in practice (no misattribution seen on the K2 or the i7), so the priority is low. Subscribing to Moonraker's WebSocket (`notify_status_update`) would attribute per tool change.
5. Material map has 9 codes; unknown codes pass through raw. Make it extensible and add more Creality types.
6. WS write-back opens a socket per push, with no retry, no ack check and plaintext `ws://`. Add retry/backoff and verify the reply (then it can leave experimental).

## Features
9. Read CFS RFID tag data / remaining length per slot (`has_rfid` is `false` today) to auto-create/match spools and sync remaining weight.
10. Real auto-match (`supports_auto_match`) by material + colour.
11. Humidity alerts (progress, ETA and temperatures shipped in 0.9.0).
13. Validate more models (K1C, K1 Max, Hi, Ender-3 V3, K2 Plus). CFS Lite against CFS is verified (SparkX i7 against K2).

## Quality
14. Fake Moonraker/WS server fixtures for integration tests (Print Job lifecycle end to end); type-check (mypy/pyright); split `driver.py` (about 1,500 lines) into protocol/parsing, consumption, print-job and slot-model modules.
15. Stricter config schema (URL pattern/format validation).

## Small items found on real prints
- While a CFS is unplugged mid-print the toolhead slot shows as `0-0`, the same index as CFS 1A. Cosmetic: nothing is booked then, but a distinct index would be clearer.
- Re-run a short K2 print on the current version to confirm the pull-back credit with the 120 mm reserve.
- Still to try on the K2: slicer remap, a slot without an assigned spool, a tray running empty, FilaMan down during a print. External-spool printing needs a hardware setup first.

## Ideas that need FilaMan changes (not for this plugin)
- Slot View could mark the spool feeding right now, and the Print Jobs page could show live progress.
- Let a driver supply the unit name ("CFS Lite A" instead of "AMS A").
