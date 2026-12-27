"""Run a command, telling observers first. This module imports nothing else from outrigger, so a recorder
(see request_log) registers itself in OBSERVERS instead of this module importing it.

A dry run (see request_log.dry_run) sets DRY_RUN: then nothing is started, and each command gets a
stub result (exit 0, no output) so the caller goes on to the next line it would run.
"""

from __future__ import annotations

import subprocess
from contextvars import ContextVar
from typing import Any, Callable, Optional

# An observer is told each command before it runs and may return a finisher, called with the CompletedProcess (or the
# exception when the command could not start), so a recorder can note the exit status.
OBSERVERS: list[Callable[[list[str] | str], Optional[Callable[[Any], None]]]] = []

# True during a dry run: commands are stubbed, never started.
DRY_RUN: ContextVar[bool] = ContextVar("outrigger_dry_run", default=False)


def _captured_as_text(kwargs: dict[str, Any]) -> bool:
    keys = ("text", "universal_newlines", "encoding", "errors")
    return any(kwargs.get(k) for k in keys)


class StubCompleted(subprocess.CompletedProcess):
    """A dry run's stub result. Reading its answer (exit code or output) calls `on_answer`, so the request list can say
    the command used it."""

    _ANSWER = frozenset({"returncode", "stdout", "stderr", "check_returncode"})

    def __getattribute__(self, name: str) -> Any:
        if name in StubCompleted._ANSWER:
            cb = object.__getattribute__(self, "__dict__").get("on_answer")
            if cb:
                cb()
        return object.__getattribute__(self, name)


def stub_result(
    args: Any, kwargs: dict[str, Any], on_answer: Optional[Callable[[], None]] = None
) -> subprocess.CompletedProcess:
    """What a dry run returns instead of running `args`: exit 0, and empty output where the caller captured it.
    `on_answer` is called when the caller reads the answer (see StubCompleted)."""
    empty: Any = "" if _captured_as_text(kwargs) else b""
    out = empty if kwargs.get("capture_output") or kwargs.get("stdout") == subprocess.PIPE else None
    err = empty if kwargs.get("capture_output") or kwargs.get("stderr") == subprocess.PIPE else None
    result = StubCompleted(args, 0, stdout=out, stderr=err)
    if on_answer:
        result.__dict__["on_answer"] = on_answer  # set after construction: building the result is not a use
    return result


class DryPopen:
    """Stands in for subprocess.Popen in a dry run: nothing starts, it has exited with 0 and has no pipes. A caller
    that writes to its stdin will fail there, and the dry run stops at that point. Reading its answer (the exit code
    or output) calls `on_answer`."""

    def __init__(self, args: Any, on_answer: Optional[Callable[[], None]] = None, **kwargs: Any) -> None:
        self.args = args
        self.pid = 0
        self.stdin = self.stdout = self.stderr = None
        self._empty: Any = "" if _captured_as_text(kwargs) else b""
        self._on_answer = on_answer

    def _used(self) -> None:
        if self._on_answer:
            self._on_answer()

    @property
    def returncode(self) -> int:
        self._used()
        return 0

    def poll(self) -> int:
        self._used()
        return 0

    def wait(self, timeout: Optional[float] = None) -> int:
        self._used()
        return 0

    def communicate(self, input: Any = None, timeout: Optional[float] = None) -> tuple[Any, Any]:
        self._used()
        return self._empty, self._empty

    def kill(self) -> None:
        pass

    terminate = kill

    def __enter__(self) -> "DryPopen":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def run(args: Any, *popen_args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    """subprocess.run, with each observer told the command and then the outcome."""
    finishers = [f for f in (observer(args) for observer in OBSERVERS) if f]
    try:
        if DRY_RUN.get():
            result = stub_result(args, kwargs)
        else:
            result = subprocess.run(args, *popen_args, **kwargs)
    except BaseException as e:
        for finish in finishers:
            finish(e)
        raise
    for finish in finishers:
        finish(result)
    return result
