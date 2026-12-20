#!/usr/bin/env python3
"""Generate release notes (grouped Conventional Commits + catalog entry)."""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_KEY = "creality_cfs"
GROUPS = [("feat", "Features"), ("fix", "Fixes"), ("perf", "Performance"), ("refactor", "Refactoring")]
HEADER = re.compile(r"^(?P<type>[a-z]+)(\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s(?P<desc>.+)$")


def subjects(since: str | None) -> list[str]:
    rng = f"{since}..HEAD" if since else "HEAD"
    out = subprocess.run(["git", "log", rng, "--format=%s", "--", PLUGIN_KEY], cwd=ROOT,
                         check=True, capture_output=True, text=True).stdout
    return [s for s in out.splitlines() if s]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--version", required=True)
    ap.add_argument("--since")
    ap.add_argument("--sha256", required=True)
    ap.add_argument("--repo-url", required=True)
    ap.add_argument("--output", required=True)
    a = ap.parse_args()

    manifest = json.loads((ROOT / PLUGIN_KEY / "plugin.json").read_text())
    buckets: dict[str, list[str]] = {}
    for s in subjects(a.since):
        m = HEADER.match(s)
        if not m:
            continue
        label = "Breaking changes" if m["bang"] else dict(GROUPS).get(m["type"])
        if label:
            buckets.setdefault(label, []).append(m["desc"])
    lines = [f"## {PLUGIN_KEY} {a.version}", ""]
    if not buckets:
        lines += ["Initial release.", ""]
    for label in ["Breaking changes"] + [g for _, g in GROUPS]:
        if label in buckets:
            lines += [f"### {label}", *[f"- {d}" for d in buckets[label]], ""]
    url = f"{a.repo_url}/releases/download/{PLUGIN_KEY}-v{a.version}/{PLUGIN_KEY}-{a.version}.zip"
    catalog = json.loads((ROOT / "catalog.json").read_text())
    entry = {
        "plugin_key": PLUGIN_KEY, "name": manifest["name"], "description": manifest["description"],
        "publisher": manifest["author"], "repository_url": a.repo_url, "version": a.version,
        "min_filaman_version": catalog.get("min_filaman_version") or "TODO",
        "github_release_url": url, "sha256": a.sha256,
    }
    lines += ["### Catalog entry", "", f"SHA-256: `{a.sha256}`", "", "```json",
              json.dumps(entry, indent=2, ensure_ascii=False), "```", ""]
    Path(a.output).write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
