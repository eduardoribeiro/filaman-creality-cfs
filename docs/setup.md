# Setup

## Printer prerequisites
- Moonraker reachable from the FilaMan host (default port 7125). If Moonraker requires auth, either add FilaMan's IP to `trusted_clients` or set `api_key` below. A stock Creality printer needs neither.
- Optional, experimental touchscreen write-back (off by default): the printer's Creality WebSocket on port 9999 must be reachable (`enable_ws_writeback`).

## Configuration
| Field | Default | Notes |
|---|---|---|
| `moonraker_url` | – (required) | `http://host:7125` |
| `api_key` | empty | Optional Moonraker API key, sent as `X-Api-Key`. It is not encrypted over plain `http://`, is never logged and is not shown in `health()`. Requests do not follow redirects, so the key cannot leak to another host |
| `enable_consumption_tracking` | `true` | Book extruded filament to the active spool live. Off = no deductions and no Print Jobs; print state stays visible in health |
| `enable_print_jobs` | `true` | Create/complete a FilaMan Print Job per print (needs tracking on) |
| `retract_reserve_mm` | `120` | Length held back on the feeding CFS tray for the pull-back before a tool change (20-400). The plugin raises it by itself when a printer pulls back more; this value is the floor |
| `runout_empties_spool` | `false` | When the print pauses because the filament ran out, set the feeding spool's remaining weight to zero (FilaMan then marks it empty). A run-out is always logged and noted on the Print Job; this only controls whether the spool is corrected. Not yet confirmed on hardware |
| `enable_ws_writeback` | `false` | **Experimental**, untested on real hardware. CFS only; turn on in the printer config to push assigned spools to the touchscreen. A busy printer is tried up to three times; the printer's reply is not checked (its format is unknown) and is only recorded in the debug log |
| `ws_port` | `9999` | 1–65535 |
| `poll_interval_seconds` | `5` | 2–60 |
| `request_timeout_seconds` | `10` | 2–60 |
| `material_codes` | empty | Names for Creality material codes the plugin does not know, as `code=NAME` pairs separated by commas, for example `01001=PLA, 02001=PETG`. Your entries win over the built-in ones. The built-in map has nine codes; an unknown numeric code is logged once (`unknown material code …`) and shown as the raw code, so please report it |
| `default_density_g_cm3` | `1.24` | used if the filament has no density |
| `default_diameter_mm` | `1.75` | used if the filament has no diameter |

Settings that cannot work are rejected when the printer starts, all at once, with the reason in FilaMan's log (for example `ws_port must be between 1 and 65535, got 70000; default_diameter_mm must be greater than 0, got -1.75`): a `moonraker_url` without `http://` or `https://`, without a host or with an invalid port, a number setting that is not a number, and a density or diameter below zero. An empty or zero value still means "use the default", and the poll interval and timeout are still clamped to their minimum.

## Connection problems
If Moonraker cannot be reached (printer off, network down, wrong key) the driver retries with a growing delay (the poll interval doubled per failure, at most 30 s) and goes back to the normal interval after the first successful poll. Only the first failure and a change of cause are logged as warnings; repeats stay at debug level. `health()` shows `connected`, `consecutive_failures`, `last_error`, `last_error_at` and `last_success_at`; `last_error` stays after recovery so you can see what went wrong. An HTTP 401/403 is reported as a rejected API key. Extrusion during an outage is not lost: it is booked on the next successful poll, to the slot active at that moment.

## What the log shows
Besides warnings, the driver logs at INFO the moments that explain a print afterwards: every print state change (`printing -> paused`, `paused -> printing`, `printing -> complete`, ...) with the length used so far, and the CFS being detected, no longer reported or connected again. A CFS that disappears during a print is a warning ("nothing is booked until it is back"); while idle it is info. Nothing is logged for a poll where nothing changed.

## When a tray runs out
Creality printers watch the toolhead for filament and pause the print when it disappears (`pause_on_runout`); the CFS then looks for a refill from another tray of the same material (`BOX_CHECK_MATERIAL_REFILL`, `auto_refill`). The plugin treats a pause with the toolhead sensor reporting no filament as a run-out of the spool that was feeding:
- it logs a warning naming the slot and spool (FilaMan's remaining weight for it is probably too high) and keeps the last one in `health()` as `last_runout`;
- it adds the run-out to the open Print Job's data (`runouts`);
- with `runout_empties_spool` on it takes that spool's remaining weight to zero with an adjustment event noting how much was on record, and FilaMan marks it empty. It only does so when a tray is positively feeding at the moment of the pause: a pause inside a tool change also reads "no filament" (the filament is retracted) and that spool is fine, so it is logged but left alone.

If the CFS refills from another tray the print continues on that tray and is booked to its spool like any tool change. This is based on the printers' own configuration; it has not been confirmed by a real run-out yet.

## Slot indexing
`<box>-<tray>`: `0-0..3-3` are CFS T1–T4 trays A–D; `255-0` is the external spool; `0-0` alone for a single toolhead.

## How consumption works
`print_stats.filament_used` (mm) is polled; deltas are accumulated per spool and booked in ≥5 mm chunks (and when the print ends or the active slot changes) to the spool in the active slot, converted to grams with the filament's diameter/density.

Which spool is booked:
- The slot that is positively active (CFS tray, or the toolhead on a printer without CFS) **and** has a spool assigned in FilaMan. If either is missing, nothing is booked and a warning is logged; the plugin never falls back to the last spool it saw.
- With a CFS, if no tray is active during a print and an external spool is loaded (`filament_rack` reports material/colour), the external slot's spool is used. A gap between trays during a tool change is not treated as the external spool.
- CFS tool changes: between two trays every `filament` field reads `None` for ~20-25 s and the printer extrudes a constant ~14 mm while loading the new tray (K2 log). The first poll after the outgoing tray unloads still belongs to it; what is extruded during the gap is held and booked to the incoming tray. A gap that never resolves (print ends) is logged as unbooked.
- **Filament pulled back before a tool change:** the printer pulls filament back into the CFS before it swaps trays, in several steps while the tray still reports as active, and `filament_used` drops by that much (about 36 mm on the K2, up to about 85 mm on the SparkX i7). That length was never consumed, so on a CFS the plugin holds back the last 120 mm of the feeding tray and takes the pull-back off it; the held length is booked when the next tray takes over or the print ends. Live bookings therefore trail the printer by up to 120 mm (about 0.4 g). A pull-back longer than what is held is logged as a warning, because that part was already booked. The plugin learns from it: after every pull-back it holds back at least 1.5 times the longest one it has seen (up to 400 mm), so a printer that pulls back more than the K2 or the i7 (a toolchanger, a newer model) is covered from the next tool change on, and `health()` shows the current value as `retract_reserve_mm`. `retract_reserve_mm` is the starting value and the floor; the learned value is stored with the printer's Print Jobs and read back when the next job opens, so a restart keeps it (with Print Jobs turned off it is kept in memory only). If the plugin restarts, the held length is not booked (it is counted in the "not booked" warning).
- **Start of the print:** the first tray's own ~14 mm load (it arrives before the printer reports the tray as active) is booked to that tray, like every later tool change. The printer's start-of-print prime line (about 160 mm on the K2) is real filament and is booked to the first tray; the slicer's planned grams do not include it, so on a small print the first colour can end 10-15 % above its plan.
- **CFS reported as disconnected for a moment:** once a CFS has been seen (or FilaMan holds CFS slots for the printer, or the open job saw one), "no CFS reported" is treated as a glitch and nothing is booked until it is reported again. Only a printer that never had a CFS books to its single toolhead slot. Internally that slot has its own booking index (`toolhead`) instead of `0-0`, which is also CFS 1A. The slot FilaMan stores and the plugin reports stays `0-0` (FilaMan's own toolhead convention), so existing assignments are untouched.
- If a booking fails (e.g. database error), the extruded length is kept and retried on the next poll instead of being dropped.

### Printing from the external spool
A print is either CFS or external, never both: the external spool has no feeder, so a job cannot swap between it and a CFS tray. To use it, uncheck *Enable CFS* for that print (Creality Print's send dialog, or the printer screen) and load the filament by hand (*Filament → Spool Holder*).

- During such a print every CFS tray reads `None`. The plugin books to the spool assigned to the external slot (`255-0`) only when **no CFS tray was seen active during that print** and `filament_rack` reports a material or colour. Set the material/colour for the external spool on the printer screen, and assign a FilaMan spool to the external slot.
- If `filament_rack` is not configured, or no spool is assigned to the external slot, nothing is booked (the plugin never guesses another spool) and the unbooked length is logged as a warning.
- The "no tray was seen active" check is what stops a normal CFS tool change (all trays `None` for ~20 s) from being mistaken for the external spool.
- If the external spool is fed through a spare CFS port instead (K2 with unused ports), the printer may report that port as an active tray. Assign the FilaMan spool to that slot and it is booked like any other tray; with no spool assigned, nothing is booked.

This behaviour is based on how Moonraker reports a CFS print; booking from the external spool has not been confirmed on hardware yet.

## Print Jobs
When a print starts the driver opens a FilaMan Print Job (status *Open*, source `api`) named after the G-code file. Each spool that is booked during the print (including CFS bay swaps) is added to the job with its grams. When the print ends:

| Moonraker state | Job result |
|---|---|
| `complete` | Completed |
| `cancelled` / `error` / other, filament was used | Failed (filament is still counted as used) |
| `cancelled` / `error`, nothing extruded | Cancelled (discarded) |

**No double deduction:** spools are deducted only by the live bookings. On completion FilaMan sees the printer-booked consumption and only records the grams on the job. Do not set the printer's *consumption by printer* option to "FilaMan books it" (`false`), or completion would deduct the planned grams again; leave it on *auto* or *printer*.

If the plugin restarts mid-print it resumes the open job (same file). The job stores the length that is accounted for (booked, or deliberately left unbooked because the slot or spool was unknown), and whether a CFS was seen. On a **CFS printer** the filament extruded while the plugin was down is **not booked**, because the tray may have changed in the meantime and the spool is not certain; a warning logs the length. On a single-toolhead printer the spool is certain, so what was extruded since the last accounted length is booked; length that was skipped before the restart is not booked afterwards. A job left open by a previous run is closed when the printer is no longer printing.

The same applies when **Moonraker is unreachable** for a while mid-print (network, printer Wi-Fi, a Moonraker restart) and the plugin keeps running. On a **CFS printer**, the first poll that works again continues from the printer's current counter: what was extruded during the outage is **not booked**, because trays may have changed unseen, and a warning logs the length ("extruded while Moonraker was unreachable were not booked"). This also holds if the print ended during the outage. A single-toolhead printer books the gap as usual. Outages while no print is running change nothing.

### Planned grams
If Moonraker exposes the slicer's `filament_used_g` (Creality Print does on the K2), the job stores it in its `meta` (`planned`, `planned_total_g`) with the CFS slot from `box.map` and the spool currently assigned there. It is informational only: nothing is deducted from it. Printers whose Moonraker leaves that field out (the SparkX i7) are covered too: the plugin reads the `; filament used [g] = ...` line from the last 64 KB of the G-code file with an HTTP Range request (never the whole file, at most three attempts per job). Prints that carry neither source simply have no plan. The planned spools also appear on the job from the start with their planned grams (FilaMan's "Planned" column); every row gets its real used grams when the print ends, so a spool that was planned but never used finishes at 0 g. Spools on the job otherwise come from live tracking (auto-refill can switch slots mid-print when two slots share material and colour *as set on the printer*, so the active slot can differ from the plan).

Colours are never used to match anything: slots map to spools through FilaMan's slot assignments, and the plan maps to slots through the printer's `box.map`. FilaMan colours may differ from the slicer/printer palette (e.g. the K2 only offers a fixed palette) without affecting tracking. For the same reason, the experimental write-back may not be able to show a custom FilaMan colour on the printer. On finish every spool on the job gets an explicit used-grams value (0 if nothing was extruded), so FilaMan can never fall back to a planned weight.

### Plan check
When a print **completes** and the job has a plan, the driver compares the planned grams with what was booked live and stores the result in `job.meta["plan_check"]` (totals plus one row per spool: planned, measured, deviation in g and %). It is informational: the deduction is always the measured grams.

A deviation is flagged (warning in the log and a "Plan check: ..." line in the job's notes) only when it is large in both ways: the total is off by at least 15 % **and** 10 g, or a single spool by at least 25 % **and** 10 g. A spool that was used but is not in the plan (or planned but never used) is flagged by grams alone, since that usually means a wrong slot assignment in FilaMan or an unexpected auto-refill switch. Cancelled or failed prints are not compared, because they are partial by nature. The thresholds are constants in `driver.py`; the stored per-spool numbers are also the data for modelling purge waste later.

### Slicer Link
FilaMan's Slicer Link creates its own Open print per export. With this plugin running, completing it does not deduct a second time (FilaMan reuses the printer-booked consumption), but you will have two entries for the same print: discard the Slicer Link one, or set `enable_print_jobs` to `false` to keep only the Slicer Link entries. Set `enable_consumption_tracking` to `false` only if you want Slicer Link alone to deduct.

### Slicer Link with Creality Print
Creality Print writes OrcaSlicer-style G-code statistics, so FilaMan's Slicer Link script reads its files (checked on K1 and SparkX i7 exports: per-filament grams and mm, print time, printer model, job name).

- **Where to put the command.** Creality Print has the same post-processing field as OrcaSlicer, in the process settings under *Others → Output Options → Post-processing scripts* (documented, for example, in the [GV-PostProcessors](https://github.com/GregValiant/GV-PostProcessors) README; some guides add that *Advanced* must be switched on to see it). Put one command per line. Creality Print appends the G-code path as the last argument, quoted, and runs the line through your shell on macOS and Linux ([`PostProcessor.cpp`](https://github.com/CrealityOfficial/CrealityPrint/blob/master/src/libslic3r/GCode/PostProcessor.cpp)). **Do not end a line with `;` on macOS/Linux**: the path is appended after it, so the script would run without the file and the shell would then try to execute the G-code. (Some Windows guides end lines with `;`; that is the Windows form and was not checked here.) The command's exit code must be 0 or Creality Print aborts the export with an error; Slicer Link always exits 0. The setting is saved in the process preset, not globally. Slicer Link commands are generated per printer, so keep one preset per printer or every job is logged to the same printer.
- **Send vs. export.** Creality Print runs post-processing scripts on *Export G-code* but, as of the last check (2026-12-28), not on *Send Print*: this is [CrealityPrint issue #449](https://github.com/CrealityOfficial/CrealityPrint/issues/449), and the fix in [PR #491](https://github.com/CrealityOfficial/CrealityPrint/pull/491) was still unmerged. Until a release includes it, export the G-code and upload that file, or no Slicer Link job is created. Whether your installed version already has the fix is not known here.
- **Slicer name.** The G-code header says `Creality_Print` (with an underscore), which Slicer Link does not recognise, so the job shows the slicer as "unknown". Only the label is affected; grams, time and filaments are read normally.
- **Slot mapping.** Slicer Link maps filament *i* to the *i*-th active slot of the printer by default. On a CFS this is only right when the filament order in the slicer matches the physical trays. If you assign colours to other trays, use Slicer Link's `--map`.
- **Do not compare totals with the model estimate.** On a multi-colour print the slicer's total includes the purge/flush. In a SparkX i7 export of a single object, about 54 g of model needed roughly 416 g in total across four filaments, most of it purge. The plugin books what Klipper reports as extruded, which includes purge, so large numbers on colour changes are expected.

## Live state in FilaMan
The driver implements FilaMan's optional `get_display_state()` hook, so the display feed (`GET /api/v1/display`, the Display page and anything built on it) shows what the printer is doing right now, read from the last poll (no extra requests):
- the tray that is feeding (`active_tray`, CFS unit × 4 + tray; none during a tool change, the toolhead or the external spool),
- job name, progress, layer, elapsed time, an estimated remaining time (from the progress so far, shown after the first 2 %) and the grams booked so far,
- nozzle and bed temperatures with their targets, and the state (`RUNNING`, `PAUSE`, `FINISH`, `FAILED`, `PREPARE`, `IDLE`). `PREPARE` (shown as "Preparing") covers the start of a print: Moonraker keeps the print at `standby` while the printer heats, levels and purges (about 12 minutes on the SparkX i7), so the plugin reports `PREPARE` when Klipper is busy running commands with a heater target set, or a G-code file is already running, instead of showing the printer as idle.

FilaMan's own *Print Jobs* page does not show live data; it only lists the job and, when the print ends, its spools and grams.

## Printer quirks
- **SparkX i7: pause and resume are never answered.** `POST /printer/print/pause` and `/resume` take effect but the request does not return; resuming takes about a minute. Do not send a second command while it is working. FilaMan itself only reads, so this only matters if you drive the printer through Moonraker yourself.
- **SparkX i7: start prints from the printer screen.** A print started through Moonraker's API skips the screen's CFS checks (it can pause at layer 0 on a "filament run out" prompt) and Moonraker may report it as cancelled while the printer keeps printing. The plugin books what the printer extrudes, but the job state can be wrong.
- **SparkX i7: the printer prints while Moonraker says `standby`.** After an API start the layer counter can climb for minutes while `print_stats` stays at `standby` with a counter of 0, and then catches up in one step (the whole length is booked at that moment, to the tray feeding then). The plugin logs a warning ("the printer is at layer N but reports 'standby'") and shows `untracked_print` in `health()`; it books nothing while that lasts, because the length is not known. A long `standby` at layer 0 (heating, levelling, purging) is normal and not flagged.
- **CFS unplugged mid-print (SparkX i7):** the printer notices after about 45 s and pauses itself (`box.state` becomes `disconnect`). Nothing is booked while the CFS is missing. After replugging, the trays and spool assignments come back, but the print stays paused until you resume it.
- **Start of a print:** Moonraker keeps the print at `standby` for several minutes while the printer heats, levels and purges (about 12 minutes on the i7), so FilaMan shows "Preparing" until extrusion starts.

## CFS model name
Each CFS unit in the plugin's slot summary (`ams_units`) carries `model_name` and `cfs_type`. The SparkX i7 reports `box.type` (for example `CFS-lite`, shown as **CFS Lite**). The K2 reports no type, and the K1 is assumed not to either: both are always shown as a regular **CFS**, because a CFS-C cannot be told apart from a regular CFS on the K1 adapter kit. FilaMan's own screens still label every unit "AMS A", "AMS B", ... and ignore these fields; they are there for when FilaMan lets a driver name its units.

## Tested hardware
| Printer | Setup | Status |
|---|---|---|
| Creality K1 | single toolhead, no CFS | tested |
| Creality K2 | two chained CFS | tested |
| Creality SparkX i7 | one CFS Lite | tested |
| K1C, K1 Max, Hi, Ender-3 V3 | – | not tested; inferred from published Moonraker/Klipper output |

CFS touchscreen write-back (`enable_ws_writeback`) is experimental and untested on all of the above.
