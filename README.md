# FilaMan – Creality (Moonraker / CFS)

A [FilaMan](https://github.com/Fire-Devils/filaman-system) **driver plugin** for Creality Klipper printers
via Moonraker (and, optionally, the Creality WebSocket on port 9999). It books the filament a print really used to the
right spool, also on printers with one or more **CFS** units, and shows the printer's state in FilaMan.

**Tested on real hardware:** K1 (single toolhead, no CFS), **K2** (two chained CFS) and **SparkX i7** (one CFS Lite).
K1C, K1 Max, Hi and Ender-3 V3 are expected to work from their published Moonraker output but are untested (see [Tested hardware](docs/setup.md#tested-hardware)).

## What it does
- **Consumption tracking:** books extruded filament live to the spool in the active slot (`enable_consumption_tracking`, on by default). A spool is only charged when the slot is certain; with no active tray, no assigned spool, or a CFS that is briefly not reported, nothing is booked and a warning is logged instead of guessing.
- **CFS tool changes:** the gap between two trays goes to the incoming tray, and filament the printer pulls back before a swap is credited back instead of being charged to the outgoing spool. The length held back for that adapts to the printer (`retract_reserve_mm` is the floor).
- **Print Jobs:** one FilaMan job per print with the grams per spool, planned grams read from Moonraker or the G-code footer, no double deduction, and it resumes the same job after a FilaMan or plugin restart (`enable_print_jobs`, on by default; see [Print Jobs](docs/setup.md#print-jobs)).
- **Live state in FilaMan:** progress, temperatures, the feeding tray and a state that says what the printer is doing (Printing, Paused, **Preparing** while it heats, levels and purges, Finished, Failed), plus the CFS model per unit (CFS, CFS Lite).
- **Slots and auto-detection:** single toolhead printers, chained CFS boxes (T1–T4) and the external spool, with material, colour, humidity and temperature per slot.
- **Robust against a flaky connection:** failed polls back off and recover by themselves; `health()` shows the last error and when the printer was last reached. Optional Moonraker API key.
- **Works with Slicer Link and Creality Print:** see [Slicer Link](docs/setup.md#slicer-link).
- **Experimental, off by default:** push spools assigned in FilaMan to the CFS touchscreen (`enable_ws_writeback`; not yet tested on real hardware).

Not covered yet: printing from the external spool has not been confirmed on hardware (nothing is booked when the spool is unknown), and RFID data and auto-matching of spools are on the [roadmap](docs/roadmap.md).

## Install
1. Download `creality_cfs-<version>.zip` from the [latest release](../../releases/latest).
2. FilaMan → Admin → Plugins → **Upload ZIP** (or install from the catalog once listed).
3. Add a printer using the *Creality (Moonraker / CFS)* driver and set the Moonraker URL (e.g. `http://192.168.1.50:7125`).

Requirements: Moonraker reachable from FilaMan; for touchscreen write-back, port 9999 reachable on the printer.
See [docs/setup.md](docs/setup.md).

## Development
```bash
# FilaMan backend is the test runtime (pin matches CI)
git clone https://github.com/Fire-Devils/filaman-system.git .filaman-system
uv venv --python 3.12 .venv && uv pip install -p .venv -e ".filaman-system/backend[dev]" "aiohttp>=3.9,<4"
PYTHONPATH=.filaman-system/backend:. .venv/bin/python -m unittest discover -s tests -v
python scripts/build_zip.py --out dist      # builds dist/creality_cfs-<version>.zip + prints sha256
```
Repo layout: `creality_cfs/` is the plugin (the only thing shipped); `scripts/` release tooling; `tests/`; `docs/`.

## Releases & versioning
Every merge to `main` runs [release.yml](.github/workflows/release.yml): tests → version → ZIP → GitHub release.
Versions follow [SemVer](https://semver.org) and are derived from [Conventional Commits](https://www.conventionalcommits.org)
touching `creality_cfs/` since the last `creality_cfs-vX.Y.Z` tag:

| Commit type | Bump |
|---|---|
| `feat:` | minor |
| `fix:` `perf:` `refactor:` | patch |
| `feat!:` / `BREAKING CHANGE:` footer | major (minor while `< 1.0.0`) |
| `docs:` `chore:` `ci:` `test:` `style:` | no release |

Use **squash merge with the PR title as commit message**; CI enforces a Conventional Commit PR title.
Git tags are the source of truth: `creality_cfs/plugin.json` carries the placeholder `0.0.0-dev`; the real version is stamped into the release ZIP at build
time. The first release uses `initial_version` from `catalog.json`. A manual run with *dev* ticked publishes a `-dev.N` prerelease.

## Roadmap
See [docs/roadmap.md](docs/roadmap.md). Catalog submission: [SUBMITTING.md](SUBMITTING.md).

## Report an issue or request a feature
Open an [issue](https://github.com/eduardoribeiro/filaman-creality-cfs/issues/new/choose) and pick the form. A bug report asks for the printer, the filament system and a few log lines, which is what makes it possible to reproduce. In FilaMan, **Admin → Plugins → the ⓘ button** on this plugin has a **Homepage** link to this repository. Problems with FilaMan itself (spools, locations, the web interface) belong in [FilaMan's own tracker](https://github.com/Fire-Devils/filaman-system/issues).

## License
MIT
