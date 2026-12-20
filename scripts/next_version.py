#!/usr/bin/env python3
"""Compute the next plugin version from Conventional Commits.

Source of truth is git tags named ``<plugin_key>-vX.Y.Z``. With no tag yet, the
version in plugin.json is released as-is (baseline). Only commits touching the
plugin folder count. Prints the next version, or nothing if no release is due.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_KEY = "creality_cfs"
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
HEADER = re.compile(r"^(?P<type>[a-z]+)(\([^)]*\))?(?P<bang>!)?:\s")
MINOR_TYPES = {"feat"}
PATCH_TYPES = {"fix", "perf", "refactor"}


def classify(messages: list[str]) -> str | None:
    """Return 'major' | 'minor' | 'patch' | None for a list of commit messages."""
    level = None
    rank = {"patch": 1, "minor": 2, "major": 3}
    for msg in messages:
        header = msg.splitlines()[0] if msg else ""
        m = HEADER.match(header)
        breaking = bool(re.search(r"^BREAKING[ -]CHANGE:", msg, re.M)) or bool(m and m["bang"])
        found = None
        if breaking:
            found = "major"
        elif m and m["type"] in MINOR_TYPES:
            found = "minor"
        elif m and m["type"] in PATCH_TYPES:
            found = "patch"
        if found and (level is None or rank[found] > rank[level]):
            level = found
    return level


def bump(version: str, level: str) -> str:
    major, minor, patch = map(int, SEMVER.fullmatch(version).groups())
    if level == "major" and major == 0:
        level = "minor"  # pre-1.0: breaking changes bump minor
    if level == "major":
        return f"{major + 1}.0.0"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, check=True, capture_output=True, text=True).stdout.strip()


def last_tag() -> str | None:
    tags = git("tag", "--list", f"{PLUGIN_KEY}-v*").split()
    versions = []
    for t in tags:
        v = t.removeprefix(f"{PLUGIN_KEY}-v")
        if SEMVER.fullmatch(v):
            versions.append((tuple(map(int, v.split("."))), t))
    return max(versions)[1] if versions else None


def commits_since(tag: str, target: str) -> list[str]:
    raw = git("log", f"{tag}..{target}", "--format=%B%x00", "--", PLUGIN_KEY)
    return [c.strip() for c in raw.split("\x00") if c.strip()]


def initial_version() -> str:
    """Baseline for the very first release, from catalog.json (not plugin.json)."""
    return json.loads((ROOT / "catalog.json").read_text())["initial_version"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", default="HEAD")
    ap.add_argument("--current", action="store_true", help="print the latest released version")
    args = ap.parse_args()
    tag = last_tag()
    if args.current:
        print(tag.removeprefix(f"{PLUGIN_KEY}-v") if tag else initial_version())
        return 0
    if tag is None:
        print(initial_version())  # first release: published as-is
        return 0
    level = classify(commits_since(tag, args.target))
    if level:
        print(bump(tag.removeprefix(f"{PLUGIN_KEY}-v"), level))
    return 0


if __name__ == "__main__":
    sys.exit(main())
