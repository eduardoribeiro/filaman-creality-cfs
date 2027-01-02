"""Parsing of Creality values, G-code footers and slot names (pure functions)."""
from __future__ import annotations

import math
import re
from typing import Any

from .constants import SLOT_LETTERS

CREALITY_MATERIAL_MAP: dict[str, str] = {
    "000001": "PLA",
    "000002": "PLA+",
    "000003": "ABS",
    "000004": "PETG",
    "000005": "TPU",
    "000006": "ASA",
    "000007": "PA-CF",
    "000008": "PLA-CF",
    "000009": "PETG-CF",
}


def _parse_creality_color(raw: Any) -> str:
    """Convert Creality's 7-char '0ffffff' color string to 'FFFFFF'."""
    if not raw or str(raw) in ("-1", "None", "none", ""):
        return ""
    s = str(raw).strip().lstrip("#")
    if len(s) == 7 and s.startswith("0"):
        s = s[1:]
    return s.upper() if len(s) == 6 else ""


def _parse_creality_material(raw: Any, extra: dict[str, str] | None = None) -> str:
    """Material name for Creality's code; ``extra`` (the user's own codes) wins over the built-in map."""
    if not raw or str(raw) in ("-1", "None", "none", ""):
        return ""
    code = str(raw).strip()
    return (extra or {}).get(code) or CREALITY_MATERIAL_MAP.get(code, code)


def parse_material_codes(text: Any) -> tuple[dict[str, str], list[str]]:
    """``"01001=PLA, 02001=PETG"`` -> ({"01001": "PLA", ...}, entries that could not be read)."""
    codes: dict[str, str] = {}
    bad: list[str] = []
    for part in re.split(r"[,;\n]+", str(text or "")):
        part = part.strip()
        if not part:
            continue
        code, sep, name = part.partition("=")
        code, name = code.strip(), name.strip()[:32]
        if not sep or not code or not name:
            bad.append(part)
            continue
        codes[code] = name
    return codes, bad


def _config_number(config: dict[str, Any], key: str, default: float, cast: Any, problems: list[str]) -> Any:
    """A numeric setting; a value that is not a number is reported and replaced by the default."""
    raw = config.get(key)
    if raw is None or raw == "" or raw == 0:   # unset or cleared: the default, as it always was
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        problems.append(f"{key} must be a number, got {raw!r}")
        return default


def _to_number(raw: Any) -> float | None:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


# Some printers (the SparkX i7) do not put the slicer's planned grams into Moonraker's file
# metadata, but the G-code itself ends with "; filament used [g] = 1.73, 12.05, ...". The
# last 64 KB of the file hold it; it is requested with an HTTP Range so a multi-MB file is
# never downloaded.
GCODE_TAIL_BYTES = 65536


GCODE_PLAN_ATTEMPTS = 3


_GCODE_FILAMENT_G = re.compile(r"^;\s*filament used \[g\]\s*=\s*([0-9.,\s]+?)\s*$", re.MULTILINE)


def parse_gcode_filament_g(text: str) -> list[float] | None:
    """Per-filament planned grams from a G-code footer; None when absent or all zero."""
    matches = _GCODE_FILAMENT_G.findall(text or "")
    if not matches:
        return None
    grams = [_to_number(part.strip()) or 0.0 for part in matches[-1].split(",")]
    return grams if any(g > 0 for g in grams) else None


def _mm_to_grams(length_mm: float, diameter_mm: float, density_g_cm3: float) -> float:
    radius_mm = diameter_mm / 2.0
    volume_cm3 = math.pi * (radius_mm ** 2) * length_mm / 1000.0
    return volume_cm3 * density_g_cm3


def _slot_name_to_index(name: str) -> str | None:
    """'T2C' -> '1-2' (box 1, tray C), matching the driver's slot_index format."""
    name = str(name or "").strip().upper()
    if len(name) == 3 and name[0] == "T" and name[1] in "1234" and name[2] in SLOT_LETTERS:
        return f"{int(name[1]) - 1}-{SLOT_LETTERS.index(name[2])}"
    return None


def slot_no_implies_cfs(slot_no: int) -> bool:
    """A printer slot other than slot 0 exists only on a CFS (trays 1-15, external 1000+)."""
    return slot_no != 0
