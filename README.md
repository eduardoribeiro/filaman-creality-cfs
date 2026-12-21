# FilaMan – Creality (Moonraker / CFS)

A [FilaMan](https://github.com/Fire-Devils/filaman-system) **driver plugin** for Creality Klipper printers
(K1, K1C, K1 Max, K2, SparkX i7, Hi, Ender-3 V3) via Moonraker and the Creality WebSocket (port 9999).

- Auto-detects single-toolhead printers and chained CFS boxes (T1–T4, plus external spool)
- Live slot telemetry (material, colour, humidity, temperature)
- Automatic filament consumption tracking booked against the assigned spool (`enable_consumption_tracking`, on by default)
- FilaMan **Print Jobs**: one job per print with grams per spool, no double deduction, resumes after a restart (`enable_print_jobs`, on by default; see [docs/setup.md](docs/setup.md#print-jobs))
- Plugin icon in the FilaMan sidebar and admin list
- **Experimental, off by default:** push spools assigned in FilaMan to the CFS touchscreen (enable `enable_ws_writeback` in the printer config; not yet tested on real hardware)

## Install
1. Download `creality_cfs-<version>.zip` from the [latest release](../../releases/latest).
2. FilaMan → Admin → Plugins → **Upload ZIP** (or install from the catalog once listed).
3. Add a printer using the *Creality (Moonraker / CFS)* driver and set the Moonraker URL (e.g. `http://192.168.0.229:7125`).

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

## License
MIT
