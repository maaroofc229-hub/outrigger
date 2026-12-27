"""Read `KEY=VALUE` / `export KEY=VALUE` lines from an env file into os.environ.

For commands that need one or two keys from a personal env file without asking for a sourced shell:
values already in the environment win.
"""
from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Iterable, Optional


def parse_env_file(text: str) -> dict[str, str]:
    """{KEY: value} for every assignment line; quotes are stripped like a shell would."""
    found: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.replace("_", "").isalnum():
            continue
        try:
            parts = shlex.split(value, comments=True)
        except ValueError:
            parts = [value.strip()]
        found[key] = parts[0] if parts else ""
    return found


def load_env(keys: Iterable[str], path: Path) -> dict[str, Optional[str]]:
    """Values for `keys`: os.environ first, then the env file at `path` (which also gets exported into
    os.environ for the rest of the process). Missing keys map to None."""
    keys = list(keys)
    result: dict[str, Optional[str]] = {k: os.environ.get(k) or None for k in keys}
    if all(result.values()):
        return result
    try:
        parsed = parse_env_file(path.read_text(encoding="utf-8"))
    except OSError:
        return result
    for k in keys:
        if not result[k] and parsed.get(k):
            result[k] = parsed[k]
            os.environ[k] = parsed[k]
    return result
