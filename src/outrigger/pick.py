"""fzf picker with a numbered fallback when fzf is not installed."""
from __future__ import annotations

import shutil
import sys

from . import run as kit_run


def fzf_available() -> bool:
    return shutil.which("fzf") is not None


def fzf_pick(
    options: list[str],
    prompt: str = "select>",
    multi: bool = False,
    query: str = "",
    preview: str = "",
) -> str | None:
    """`query` pre-fills the search box (it never pre-selects): you still choose.
    `preview` is a shell command for fzf's preview pane; {1} is the option's first tab-separated part."""
    if not options:
        return None
    if not fzf_available():
        return _numbered_pick(options, prompt)

    args = ["fzf", "--prompt", f"{prompt} ", "--pointer=▶"]
    if query:
        args += ["--query", query]
    if multi:
        args.append("--multi")
    if preview:
        args += ["--delimiter", "\t", "--tabstop", "18", "--preview", preview, "--preview-window", "down,70%,wrap"]

    proc = kit_run.run(
        args,
        input="\n".join(options),
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        return None
    choice = proc.stdout.strip()
    if multi:
        return choice
    return choice or None


def _numbered_pick(options: list[str], prompt: str) -> str | None:
    if not options:
        return None
    print(f"\n{prompt} (fzf not installed — pick by number)")
    for idx, opt in enumerate(options[:50], start=1):
        print(f"  {idx:2}. {opt}")
    if len(options) > 50:
        print(f"  … {len(options) - 50} more (install fzf for full list)")
    try:
        raw = input("Enter number: ").strip()
        if not raw:
            return None
        num = int(raw)
        if 1 <= num <= min(50, len(options)):
            return options[num - 1]
    except (ValueError, EOFError):
        return None
    print("Invalid selection.", file=sys.stderr)
    return None
