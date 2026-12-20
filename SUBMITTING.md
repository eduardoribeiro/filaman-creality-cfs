# Submitting to the FilaMan plugin catalog

Process: see the [catalog README](https://github.com/Fire-Devils/filaman-system/blob/main/plugin-catalog/README.md).
Submit via the plugin submission issue form (or a PR to `plugin-catalog/catalog-v1.json`).

## Pre-flight (all automated in CI except the last two)
- [x] Public repo with a tagged GitHub release containing `creality_cfs-<version>.zip`
- [x] ZIP passes FilaMan's `PluginInstallService.validated_archive` (CI: `tests/test_manifest.py`)
- [x] `plugin.json` has `plugin_key`, `name`, `version`, `description`, `author`, `license`, `homepage`
- [x] New version for every content change (release workflow)
- [ ] **Determine `min_filaman_version`** (then set it in `catalog.json`; it feeds the release notes) – test on the oldest FilaMan you claim (needs `SpoolService.record_consumption`, `PrinterSlot.custom_fields`)
- [ ] **Record tested FilaMan versions** and tested printers/firmware

## Submission text (draft)
- **Repository:** https://github.com/eduardoribeiro/filaman-creality-cfs
- **Release ZIP:** `https://github.com/eduardoribeiro/filaman-creality-cfs/releases/download/creality_cfs-v<version>/creality_cfs-<version>.zip`
- **Name / key:** Creality (Moonraker / CFS) / `creality_cfs`
- **Publisher:** Eduardo Ribeiro   **License:** MIT
- **Description:** Universal Moonraker + Creality WS (port 9999) driver for Creality Klipper printers with live CFS telemetry, automatic consumption tracking and two-way touchscreen write-back.
- **Setup requirements:** Moonraker reachable from FilaMan; optional port 9999 for write-back; `aiohttp` (installed by FilaMan).
- **Min FilaMan version:** set `min_filaman_version` in `catalog.json`   **Tested versions:** TODO

## Catalog entry template
The release notes of every release include this block pre-filled with the URL and SHA-256 (add `min_filaman_version`).
