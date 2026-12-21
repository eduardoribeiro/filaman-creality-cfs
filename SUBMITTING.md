# Submitting to the FilaMan plugin catalog

Process: see the [catalog README](https://github.com/Fire-Devils/filaman-system/blob/main/plugin-catalog/README.md).
Submit via the plugin submission issue form (or a PR to `plugin-catalog/catalog-v1.json`).

## Pre-flight (all automated in CI except the last two)
- [x] Public repo with a tagged GitHub release containing `creality_cfs-<version>.zip`
- [x] ZIP passes FilaMan's `PluginInstallService.validated_archive` (CI: `tests/test_manifest.py`)
- [x] `plugin.json` has `plugin_key`, `name`, `version`, `description`, `author`, `license`, `homepage`
- [x] New version for every content change (release workflow)
- [x] `min_filaman_version` = 3.14.0 (set in `catalog.json`; only tested on this version, older ones are unverified)
- [x] Tested printers and CFS setups recorded (see below); tested FilaMan version: 3.14.0
- [x] Optional icon: `creality_cfs/icon.svg`, validated against FilaMan's icon rules in CI
- [ ] **Before (re)submitting:** state which features were exercised on real printers (live consumption, Print Jobs, firmware versions); keep the text in the submission issue in sync with the latest release

## Submission text (draft)
- **Repository:** https://github.com/eduardoribeiro/filaman-creality-cfs
- **Release ZIP:** `https://github.com/eduardoribeiro/filaman-creality-cfs/releases/download/creality_cfs-v<version>/creality_cfs-<version>.zip` (use the latest release; the release notes carry its SHA-256)
- **Name / key:** Creality (Moonraker / CFS) / `creality_cfs`
- **Publisher:** Eduardo Ribeiro   **License:** MIT
- **Description:** Universal Moonraker + Creality WS (port 9999) driver for Creality Klipper printers with live CFS telemetry, automatic consumption tracking, FilaMan Print Jobs per print and experimental (off by default) touchscreen write-back.
- **Setup requirements:** Moonraker reachable from FilaMan; optional port 9999 for write-back; `aiohttp` (installed by FilaMan).
- **Tested on real hardware:** K1 (single toolhead, no CFS), K2 (two chained CFS), SparkX i7 (one CFS Lite). Other listed models are inferred from published Moonraker/Klipper output and untested. CFS write-back is experimental and untested; off by default (`enable_ws_writeback`).
- **Min FilaMan version:** 3.14.0   **Tested versions:** 3.14.0

## Catalog entry template
The release notes of every release include this block pre-filled with the URL and SHA-256 (`min_filaman_version` comes from `catalog.json`).
