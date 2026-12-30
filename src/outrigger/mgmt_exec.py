"""Run commands on a cluster's management host through a script that does the hop (IAP SSH, by default).

RemoteMgmtHost runs `bash SCRIPT -- COMMAND` (or `-f FILE` for a commands file), with the environment the caller's
`env_for(cluster)` gives. The script's folder, its name and that environment are settings (see configure()).
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from . import request_log

VAR_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
VAR_VALUE_RE = re.compile(r"^[A-Za-z0-9._:/@=,+-]*$")
UNFILLED_RE = re.compile(r"\{\{[A-Z][A-Z0-9_]*\}\}")


class Settings:
    """What the caller tells this module about itself."""

    def __init__(self) -> None:
        self.ci_dir: Optional[Callable[[], Path]] = None  # the folder that holds the script
        self.script = "gcp_mgmt_exec.sh"  # the script, run as `bash SCRIPT -- COMMAND` or `bash SCRIPT -f FILE`
        self.env_for: Callable[[Any], dict] = lambda cluster: {}  # extra environment for a cluster


settings = Settings()


def configure(**values: object) -> None:
    """Set any of Settings' fields."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such mgmt_exec setting: {name}")
        setattr(settings, name, value)


def _default_ci_dir() -> Path:
    if settings.ci_dir is None:
        raise RuntimeError("mgmt_exec has no ci_dir: call configure(ci_dir=...) first")
    return Path(settings.ci_dir())


def _kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            break
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def _parse_vars(pairs: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for kv in pairs:
        if "=" not in kv:
            raise ValueError(f"Bad --var {kv!r}: want KEY=VALUE")
        key, val = kv.split("=", 1)
        if not VAR_KEY_RE.match(key) or not VAR_VALUE_RE.match(val):
            raise ValueError(
                f"Bad --var {kv!r}: KEY like SITE, VALUE from [A-Za-z0-9._:/@=,+-]"
            )
        out[key] = val
    return out


def _render_line(line: str, vars: dict[str, str]) -> str:
    for key, val in vars.items():
        line = line.replace(f"{{{{{key}}}}}", val)
    return line


def load_commands_file(path: Path) -> list[str]:
    lines: list[str] = []
    for raw in path.read_text().splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        lines.append(raw)
    return lines


class RemoteMgmtHost:
    """Runs the script as a subprocess (the default way from a laptop)."""

    def __init__(self, ci_dir: Optional[Path] = None) -> None:
        self.ci_dir = Path(ci_dir) if ci_dir is not None else _default_ci_dir()

    def run(self, cluster: Any, command: str, *, timeout: Optional[float] = None) -> int:
        env = {**os.environ, **settings.env_for(cluster)}
        argv = ["bash", str(self.ci_dir / settings.script), "--", command]
        if timeout is None:
            return request_log.call(argv, env=env)
        proc = request_log.Popen(argv, env=env, start_new_session=True)
        try:
            return proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            return 124
        except BaseException:
            _kill_group(proc)
            raise

    def capture(
        self,
        cluster: Any,
        command: str,
        *,
        timeout: Optional[float] = None,
        stdin: Optional[str] = None,
    ) -> tuple[int, str]:
        env = {**os.environ, **settings.env_for(cluster)}
        try:
            proc = request_log.run(
                ["bash", str(self.ci_dir / settings.script), "--", command],
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                **({"input": stdin} if stdin is not None else {}),
            )
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or b"").decode() if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            return 124, out + f"\n(timed out after {timeout:.0f}s on {cluster.mgmt_host})"
        return proc.returncode, proc.stdout + proc.stderr


def run_on_cluster(
    cluster: Any,
    command: str,
    *,
    timeout: Optional[float] = None,
    ci_dir: Path | None = None,
) -> int:
    return RemoteMgmtHost(ci_dir).run(cluster, command, timeout=timeout)


def capture_on_cluster(
    cluster: Any,
    command: str,
    *,
    timeout: Optional[float] = None,
    stdin: Optional[str] = None,
) -> tuple[int, str]:
    return RemoteMgmtHost().capture(cluster, command, timeout=timeout, stdin=stdin)


def run_commands_file(
    cluster: Any,
    path: Path,
    var: list[str],
    *,
    dry_run: bool = False,
    ci_dir: Path | None = None,
) -> int:
    """Run a commands file (a folder of `gcp_mgmt_*_commands.txt` files) on the cluster's management host."""
    base = Path(ci_dir) if ci_dir is not None else _default_ci_dir()
    variables = _parse_vars(var)
    commands = load_commands_file(path)
    if not commands:
        raise ValueError("No commands to run.")
    rendered: list[str] = []
    for line in commands:
        line = _render_line(line, variables)
        if UNFILLED_RE.search(line):
            raise ValueError(f"Unfilled template in: {line} (pass --var KEY=VALUE)")
        rendered.append(line)
    if dry_run:
        env = {**os.environ, **settings.env_for(cluster)}
        args = ["bash", str(base / settings.script), "-f", str(path)]
        for kv in var:
            args += ["--var", kv]
        args.append("--dry-run")
        return request_log.call(args, env=env)
    env = {**os.environ, **settings.env_for(cluster)}
    args = ["bash", str(base / settings.script), "-f", str(path)]
    for kv in var:
        args += ["--var", kv]
    return request_log.call(args, env=env)
