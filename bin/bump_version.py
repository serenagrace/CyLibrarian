#!/usr/bin/env python3
"""Bump the plugin version in pyproject.toml.

Usage: bump_version.py {major|minor|patch|X.Y.Z} [--dry-run]
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION = re.compile(r'^(version\s*=\s*")([^"]+)(")', re.M)


def bump(cur: str, arg: str) -> str:
    """Return the requested semantic version or exit on an invalid bump argument."""
    if re.fullmatch(r"\d+\.\d+\.\d+", arg):
        return arg
    major, minor, patch = map(int, cur.split("."))
    if arg == "major":
        return f"{major + 1}.0.0"
    if arg == "minor":
        return f"{major}.{minor + 1}.0"
    if arg == "patch":
        return f"{major}.{minor}.{patch + 1}"
    sys.exit(f"bad arg: {arg}")


def main() -> None:
    """Update the plugin manifest unless dry-running."""
    args = [arg for arg in sys.argv[1:] if arg != "--dry-run"]
    dry = "--dry-run" in sys.argv
    if len(args) != 1:
        sys.exit(__doc__)
    path = ROOT / "pyproject.toml"
    text = path.read_text()
    match = VERSION.search(text)
    if not match:
        sys.exit("no version in pyproject.toml")
    current = match.group(2)
    new = bump(current, args[0])
    print(f"{current} -> {new}")
    if not dry:
        path.write_text(VERSION.sub(rf"\g<1>{new}\g<3>", text, count=1))


if __name__ == "__main__":
    main()
