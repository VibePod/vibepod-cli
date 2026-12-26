#!/usr/bin/env python3
"""Bump the pinned ACP adapter versions in ``src/vibepod/core/agents.py``.

``vp run --acp`` fetches the claude, codex and pi adapters with npx. Their
versions are pinned in ``ACP_ADAPTER_PACKAGES`` so that an upstream release
can't change what runs between two VibePod releases. This script looks up the
latest published version of each adapter on the npm registry and rewrites the
pins, so that every bump arrives as a reviewable change.

Usage:
    python scripts/update_acp_adapters.py          # rewrite outdated pins
    python scripts/update_acp_adapters.py --check  # exit 1 if any is outdated
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

AGENTS_FILE = Path(__file__).resolve().parents[1] / "src" / "vibepod" / "core" / "agents.py"
REGISTRY = "https://registry.npmjs.org"

# One pin per line inside the ACP_ADAPTER_PACKAGES dict: "agent": "name@version",
PIN_RE = re.compile(
    r'^(\s+"(?P<agent>[\w-]+)": ")(?P<name>(?:@[\w.-]+/)?[\w.-]+)@(?P<version>[\w.+-]+)(",)$',
)


def pins(text: str) -> list[tuple[int, re.Match[str]]]:
    """Return (line index, match) for each pin in the ACP_ADAPTER_PACKAGES block."""
    lines = text.splitlines()
    try:
        start = next(i for i, line in enumerate(lines) if line.startswith("ACP_ADAPTER_PACKAGES"))
    except StopIteration:
        raise SystemExit(f"ACP_ADAPTER_PACKAGES not found in {AGENTS_FILE}") from None
    found = []
    for index in range(start + 1, len(lines)):
        if lines[index].startswith("}"):
            break
        match = PIN_RE.match(lines[index])
        if match is None:
            raise SystemExit(f"Unexpected line in ACP_ADAPTER_PACKAGES: {lines[index]!r}")
        found.append((index, match))
    if not found:
        raise SystemExit("ACP_ADAPTER_PACKAGES has no pins")
    return found


def latest_version(name: str) -> str:
    url = f"{REGISTRY}/{urllib.parse.quote(name, safe='@')}/latest"
    with urllib.request.urlopen(url, timeout=30) as response:
        version = json.load(response)["version"]
    if not isinstance(version, str) or not version:
        raise SystemExit(f"No version for {name} in the registry's answer")
    return version


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check",
        action="store_true",
        help="only report; exit 1 if a pin is outdated",
    )
    args = parser.parse_args()

    text = AGENTS_FILE.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    outdated = 0
    for index, match in pins(text):
        name, pinned = match["name"], match["version"]
        latest = latest_version(name)
        if latest == pinned:
            print(f"{match['agent']}: {name}@{pinned} is current")
            continue
        outdated += 1
        print(f"{match['agent']}: {name}@{pinned} -> {latest}")
        ending = lines[index][len(lines[index].rstrip("\r\n")) :]
        lines[index] = f"{match.group(1)}{name}@{latest}{match.group(5)}{ending}"

    if args.check:
        return 1 if outdated else 0
    if outdated:
        AGENTS_FILE.write_text("".join(lines), encoding="utf-8")
        print(f"Updated {outdated} pin(s) in {AGENTS_FILE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
