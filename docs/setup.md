# Setup

## Printer prerequisites
- Moonraker reachable from the FilaMan host (default port 7125). If Moonraker requires auth, add FilaMan's IP to `trusted_clients` (API-key support is on the [roadmap](roadmap.md)).
- Optional, experimental touchscreen write-back (off by default): the printer's Creality WebSocket on port 9999 must be reachable (`enable_ws_writeback`).

## Configuration
| Field | Default | Notes |
|---|---|---|
| `moonraker_url` | – (required) | `http://host:7125` |
| `enable_ws_writeback` | `false` | **Experimental**, untested on real hardware. CFS only; turn on in the printer config to push assigned spools to the touchscreen |
| `ws_port` | `9999` | |
| `poll_interval_seconds` | `5` | 2–60 |
| `request_timeout_seconds` | `10` | 2–60 |
| `default_density_g_cm3` | `1.24` | used if the filament has no density |
| `default_diameter_mm` | `1.75` | used if the filament has no diameter |

## Slot indexing
`<box>-<tray>`: `0-0..3-3` are CFS T1–T4 trays A–D; `255-0` is the external spool; `0-0` alone for a single toolhead.

## How consumption works
`print_stats.filament_used` (mm) is polled; deltas are accumulated and booked in ≥5 mm chunks (and at job end) to the spool in the active slot, converted to grams with the filament's diameter/density.
