#!/usr/bin/env python3
"""Build a deterministic plugin ZIP and print its sha256.

Usage: build_zip.py [--version X.Y.Z] [--out dist]
The version is stamped into the *build copy* of plugin.json only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_KEY = "creality_cfs"
EPOCH = (2020, 1, 1, 0, 0, 0)


def build(version: str | None, out_dir: Path) -> tuple[Path, str]:
    src = ROOT / PLUGIN_KEY
    manifest = json.loads((src / "plugin.json").read_text(encoding="utf-8"))
    if version:
        manifest["version"] = version
    version = manifest["version"]
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"{PLUGIN_KEY}-{version}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(src.rglob("*")):
            rel = path.relative_to(src)
            if not path.is_file() or "__pycache__" in rel.parts or any(p.startswith(".") for p in rel.parts):
                continue
            data = path.read_bytes()
            if rel.as_posix() == "plugin.json":
                data = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode()
            info = zipfile.ZipInfo(f"{PLUGIN_KEY}/{rel.as_posix()}", EPOCH)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)
    return zip_path, hashlib.sha256(zip_path.read_bytes()).hexdigest()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--version")
    ap.add_argument("--out", default="dist")
    a = ap.parse_args()
    p, digest = build(a.version, ROOT / a.out)
    print(f"{p}\n{digest}")
