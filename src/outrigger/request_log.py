"""Record the HTTP requests and shell commands a command actually ran, so `--show-request` can print them.

Recording is off unless a command turns it on (the root `--show-request` option does). Once it is on:
- every HTTP request made through `requests` is recorded by a hook on `requests.Session.send`, after it
  gets a response (a request that timed out or failed to connect is not recorded);
- every shell command started through this module's `run`, `call` or `Popen` (or through `kit.run`) is recorded
  before it starts. Call sites use these wrappers in place of `subprocess.run` / `call` / `Popen`.

`record()` and `record_command()` do nothing when recording is off, so the normal path costs nothing.
A dry run (`dry_run()`, or a `--offline` flag in the tool using this) records the same lines but does no I/O: an HTTP request gets a stub
200 answer with an empty JSON object, a shell command exits 0 with no output, an aws call returns {} and urlopen
returns an empty response. The stubs let the command run on to the next request it would make. Their answers are
not real, so a later step that depends on them can differ from a live run.
Secrets are masked: secret headers, API keys in the search URL, and `Authorization:` / `token=`-style values
inside a command's arguments. Values passed on stdin or in the environment are never recorded.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Iterator, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from . import run as kit_run
from .request_print import REDACTED, SECRET_HEADERS, curl_command, mask_api_key


class Settings:
    """What a tool tells the recorder about itself. Defaults name nothing: a tool sets these with configure()."""

    prog = "command"  # the tool's name, for the Markdown note's heading
    cache_buster_param: Optional[str] = None  # a query parameter the tool adds to defeat caches; left out of the printed URL
    # Paths, or callables returning a path (or None): answer caches, whose dry-run writes are dropped, and the tool's
    # own bookkeeping (a journal), which a dry run may write.
    cache_dirs: tuple = ()
    writable_dirs: tuple = ()
    key_hosts: tuple = ()  # hosts whose URL path carries an API key, masked in printed commands
    remote_mark = "REMOTE-HTTP "  # prefix of a line a remote script prints for each request it made
    # Shell lines the note tells the reader to run first when HTTP requests were made: a tuple, or a callable that
    # takes the command's argv and returns one.
    setup_lines: Any = ()
    setup_heading = "Run these first (the hosts may answer only through a tunnel or proxy):"


settings = Settings()


def configure(**values: Any) -> None:
    """Set any of Settings' fields. Call once, at startup, before any command runs."""
    for name, value in values.items():
        if not hasattr(Settings, name):
            raise TypeError(f"no such setting: {name}")
        setattr(settings, name, tuple(value) if isinstance(value, list) else value)


# headers `requests` adds to every call; they are noise in a curl line
DEFAULT_HEADERS = frozenset({"user-agent", "accept-encoding", "accept", "connection"})

_SECRET_IN_TEXT = re.compile(
    r"(?i)((?:authorization|x-api-key|cookie|token|password|secret)\s*[:=]\s*(?:(?:bearer|basic)\s+)?)[^\s'\"]+"
)

_recorded: ContextVar[Optional[list[dict[str, Any]]]] = ContextVar("outrigger_recorded_requests", default=None)
_hooked = False


def start(dry: bool = False) -> None:
    """Turn recording on for the rest of this command, and hook `requests` so its calls are recorded. With dry=True
    the command is a dry run (see the module docstring): nothing is sent or started."""
    _recorded.set([])
    kit_run.DRY_RUN.set(dry)
    _install_requests_hook()
    if dry:
        install_write_guard()


@contextmanager
def dry_run() -> Iterator[None]:
    """A dry run for the code inside the block: recording is on, and every request and command is stubbed."""
    token_log = _recorded.set([])
    token_dry = kit_run.DRY_RUN.set(True)
    _install_requests_hook()
    install_write_guard()
    try:
        yield
    finally:
        kit_run.DRY_RUN.reset(token_dry)
        _recorded.reset(token_log)


def active() -> bool:
    return _recorded.get() is not None


class DryRunWriteBlocked(BaseException):
    """A dry run reached a local file write it may not make: the command stops here, nothing is written. A
    BaseException, so the command's own `except Exception` handlers do not swallow it."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.path = path


class DryRunNotChecked(BaseException):
    """A dry run reached the point where a command would judge an answer it never got: it stops there, so no stub
    is reported as found, missing, healthy or failed. A BaseException, so `except Exception` does not swallow it."""


def not_checked(what: str) -> None:
    """Call just before judging what a request or command returned. Does nothing outside a dry run."""
    if dry():
        raise DryRunNotChecked(what)


def _under(path: Any, roots: list) -> bool:
    from pathlib import Path

    target = Path(os.path.abspath(os.fspath(path)))
    return any(target == r or r in target.parents for r in roots)


def _resolved(entries: tuple) -> list:
    """Settings' path entries as Paths: a callable is called (an entry that raises or gives None is skipped)."""
    from pathlib import Path

    out = []
    for entry in entries:
        try:
            value = entry() if callable(entry) else entry
        except Exception:  # the value is unknown (say, a journal not set up): that entry is skipped
            continue
        if value:
            out.append(Path(value))
    return out


def _is_cache(path: Any) -> bool:
    """A cache of fetched answers (see Settings.cache_dirs): a dry run's write to it is dropped, so no stub is cached."""
    return _under(path, _resolved(settings.cache_dirs))


def _writable_in_dry_run(path: Any) -> bool:
    """The tool's own bookkeeping (Settings.writable_dirs, a journal) may be written in a dry run. Everything else is
    the command's output, and is not written."""
    return _under(path, _resolved(settings.writable_dirs))


def _guard_write(path: Any) -> None:
    if dry() and not _writable_in_dry_run(path):
        raise DryRunWriteBlocked(os.fspath(path))


_write_guard_installed = False


def _replace_os(name: str, guarded: Callable[..., Any]) -> None:
    setattr(os, name, guarded)
    # Python 3.9 and 3.10: pathlib calls its own references to these, taken from os when pathlib was imported
    accessor = getattr(pathlib, "_NormalAccessor", None)
    if accessor and name in vars(accessor):
        setattr(accessor, name, staticmethod(guarded))


def install_write_guard() -> None:
    """In a dry run, a local file write (open for writing, mkdir, rename, remove or rmdir) stops the command, except the
    tool's own bookkeeping (Settings.writable_dirs). This is the one place that covers every command's writes,
    including those not listed here.
    Idempotent; the wrappers check dry() when they run, so outside a dry run they change nothing."""
    global _write_guard_installed
    if _write_guard_installed:
        return
    import builtins
    import io

    real_open = io.open

    def guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(c in mode for c in "wax+") and not isinstance(file, int):
            if dry() and _is_cache(file):
                return real_open(os.devnull, mode.replace("x", "w"), *args, **kwargs)
            _guard_write(file)
        return real_open(file, mode, *args, **kwargs)

    io.open = guarded_open  # type: ignore[assignment]
    builtins.open = guarded_open  # type: ignore[assignment]
    for name in ("replace", "rename", "remove", "unlink", "rmdir"):
        real = getattr(os, name)

        def guarded(path: Any, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            if dry() and _is_cache(path):
                return None
            _guard_write(path)
            return _real(path, *args, **kwargs)

        _replace_os(name, guarded)

    real_mkdir, real_os_open = os.mkdir, os.open
    writes = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC

    def guarded_mkdir(path: Any, *args: Any, **kwargs: Any) -> None:
        # mkdir(exist_ok=True) on a directory that exists changes nothing
        if not os.path.lexists(path) and not (dry() and _is_cache(path)):
            _guard_write(path)
        real_mkdir(path, *args, **kwargs)

    def guarded_os_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & writes and os.fspath(path) != os.devnull:  # subprocess.DEVNULL opens devnull for writing
            if dry() and _is_cache(path):
                path = os.devnull
            else:
                _guard_write(path)
        return real_os_open(path, flags, *args, **kwargs)

    _replace_os("mkdir", guarded_mkdir)
    _replace_os("open", guarded_os_open)  # Path.touch and tempfile.mkstemp create files with this
    _write_guard_installed = True


def skip_local_write(path: Any) -> bool:
    """In a dry run, a local file write is skipped and named; the caller returns without writing. True when skipped."""
    if not dry():
        return False
    print(f"not written (dry run): {path}", file=sys.stderr)
    return True


def dry() -> bool:
    """True during a dry run: HTTP, shell and aws calls are recorded but not made."""
    return kit_run.DRY_RUN.get()


def record(
    method: str, url: str, headers: Optional[dict[str, str]] = None, body: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """Record an HTTP request before it is sent; the caller sets its answer with set_status. Returns the entry
    (None when recording is off)."""
    log = _recorded.get()
    if log is None:
        return None
    entry = {"kind": "http", "method": method.upper(), "url": url, "headers": dict(headers or {}), "body": body,
             "status": None}
    log.append(entry)
    return entry


def set_status(entry: Optional[dict[str, Any]], status: str) -> None:
    """What the server answered, e.g. "HTTP 200", or why there was no answer ("no response: ConnectionError")."""
    if entry is not None:
        entry["status"] = status


def record_command(argv: list[str] | str) -> Optional[Callable[[Any], None]]:
    """Record a shell command about to run: its argv (a list), or the text of a shell-form command (a str).
    Returns a finisher to call with what happened: a CompletedProcess or an exit code (the exit status and the last
    line of stderr, when it was captured), or the exception when the command could not start."""
    log = _recorded.get()
    if log is None:
        return None
    if isinstance(argv, str):
        entry: dict[str, Any] = {"kind": "cmd", "text": _mask_text(argv)}
    else:
        entry = {"kind": "cmd", "argv": redact_argv([str(a) for a in argv])}
    log.append(entry)
    return lambda outcome: _finish_command(entry, outcome)


def _last_entry() -> Optional[dict[str, Any]]:
    """The entry for the command just recorded, in a dry run (None otherwise)."""
    log = _recorded.get()
    return log[-1] if dry() and log else None


def _marker(entry: Optional[dict[str, Any]]) -> Optional[Callable[[], None]]:
    """A callback that records, on the entry, that the command read its stub answer."""
    if entry is None:
        return None

    def used() -> None:
        entry["answer_used"] = True

    return used


def _finish_command(entry: dict[str, Any], outcome: Any) -> None:
    if isinstance(outcome, BaseException):
        entry["exit"] = f"not run: {type(outcome).__name__}"
        return
    code = outcome if isinstance(outcome, int) else outcome.returncode
    entry["exit"] = f"exit {code}"
    stderr = outcome.stderr if isinstance(outcome, subprocess.CompletedProcess) else None
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
    last = next((ln.strip() for ln in reversed((stderr or "").splitlines()) if ln.strip()), "")
    if last:
        entry["err"] = _mask_text(last)[:160]


def run(args: Any, *popen_args: Any, **kwargs: Any) -> subprocess.CompletedProcess:
    """subprocess.run, recorded. Same arguments and result."""
    finish = record_command(args)
    entry = _recorded.get()[-1] if dry() and _recorded.get() else None
    try:
        result = kit_run.stub_result(args, kwargs) if dry() else subprocess.run(args, *popen_args, **kwargs)
    except BaseException as e:
        if finish:
            finish(e)
        raise
    if finish:
        finish(result)  # reads the exit code: before the marker is set, so this is not counted as a use
    if entry is not None:
        result.__dict__["on_answer"] = _marker(entry)
    return result


def call(args: Any, *popen_args: Any, **kwargs: Any) -> int:
    """subprocess.call, recorded. Same arguments and result."""
    finish = record_command(args)
    try:
        code: Any = _StubCode(0) if dry() else subprocess.call(args, *popen_args, **kwargs)
    except BaseException as e:
        if finish:
            finish(e)
        raise
    if finish:
        finish(code)
    if dry():
        code.on_answer = _marker(_last_entry())  # set after the finisher, which reads the code
    return code


def Popen(args: Any, *popen_args: Any, **kwargs: Any) -> subprocess.Popen:  # noqa: N802 - mirrors subprocess.Popen
    """subprocess.Popen, recorded when it starts. Same arguments; the caller waits or kills as before."""
    record_command(args)
    if dry():
        return kit_run.DryPopen(args, on_answer=_marker(_last_entry()), **kwargs)  # type: ignore[return-value]
    return subprocess.Popen(args, *popen_args, **kwargs)


# outrigger.run's own runner is recorded here, so run never imports this module.
kit_run.OBSERVERS.append(record_command)


def _mask_text(text: str) -> str:
    return _SECRET_IN_TEXT.sub(lambda m: m.group(1) + REDACTED, text)


def redact_argv(argv: list[str]) -> list[str]:
    out: list[str] = []
    header_next = False
    for arg in argv:
        text = str(arg)
        if header_next:
            # the value of -H / --header: "Name: value"
            header_next = False
            name, sep, _ = text.partition(":")
            if sep and name.strip().lower() in SECRET_HEADERS:
                out.append(f"{name.strip()}: {REDACTED}")
            else:
                out.append(_mask_text(text))
            continue
        if text in ("-H", "--header"):
            header_next = True
            out.append(text)
            continue
        out.append(_mask_text(mask_api_key(text, settings.key_hosts) if "://" in text else text))
    return out


def _without_cache_buster(url: str) -> str:
    parts = urlsplit(url)
    param = settings.cache_buster_param
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != param]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _body_text(body: Any) -> Optional[str]:
    if body is None:
        return None
    if isinstance(body, bytes):
        return body.decode("utf-8", "replace")
    if isinstance(body, str):
        return body
    return None  # a stream or file upload: not replayable as text


_ANSWER_ATTRS = frozenset({"status_code", "json", "text", "content", "ok", "reason", "headers", "raise_for_status",
                           "iter_content", "encoding"})


def _stub_response(request: Any, entry: Any) -> Any:
    """The answer a dry run gives for a requests call: 200 with an empty JSON object. Reading its answer marks the
    request's entry as used, so the request list can say the command depended on it."""
    import requests

    class StubResponse(requests.Response):
        def __getattribute__(self, name: str) -> Any:
            if name in _ANSWER_ATTRS:
                marked = object.__getattribute__(self, "__dict__").get("_entry")
                if marked is not None:
                    marked["answer_used"] = True
            return object.__getattribute__(self, name)

    response = StubResponse()
    response.status_code = 200
    response._content = b"{}"
    response.encoding = "utf-8"
    response.url = request.url
    response.request = request
    response.headers["Content-Type"] = "application/json"
    response.__dict__["_entry"] = entry  # last: setting the fields above is not a use
    return response


def _install_requests_hook() -> None:
    global _hooked
    if _hooked:
        return
    import requests

    original_send = requests.Session.send

    def send(self: requests.Session, request: Any, **kwargs: Any) -> Any:
        headers = {k: v for k, v in request.headers.items() if k.lower() not in DEFAULT_HEADERS}
        entry = record(request.method or "GET", _without_cache_buster(request.url), headers, _body_text(request.body))
        if dry():
            set_status(entry, "offline: not sent")
            return _stub_response(request, entry)
        try:
            response = original_send(self, request, **kwargs)
        except Exception as e:
            set_status(entry, f"no response: {type(e).__name__}")
            raise
        set_status(entry, f"HTTP {response.status_code}")
        return response

    requests.Session.send = send  # type: ignore[method-assign]
    _hooked = True


USED_NOTE = "; the command used this answer, so results after it may not be real"


def _http_line(r: dict[str, Any]) -> str:
    line = curl_command(r["url"], method=r["method"], headers=r["headers"], body=r["body"], key_hosts=settings.key_hosts)
    status = f"{r['status']}{USED_NOTE}" if r.get("answer_used") and r.get("status") else r.get("status")
    return f"{line}  # {status}" if status else line  # a shell comment: the line still runs as is


def _cmd_line(r: dict[str, Any]) -> str:
    line = r["text"] if "text" in r else shlex.join(r["argv"])
    note = ""
    if r.get("exit"):
        note = f"{r['exit']}: {r['err']}" if r.get("err") else r["exit"]
    if r.get("answer_used"):
        note = note + USED_NOTE if note else USED_NOTE.lstrip("; ")
    return f"{line}  # {note}" if note else line  # a shell comment: the line still runs as is


def lines() -> list[str]:
    """One line per recorded request, in the order they ran: a curl command for HTTP, the argv for a shell command."""
    return [_http_line(r) if r["kind"] == "http" else _cmd_line(r) for r in (_recorded.get() or [])]


# ---- requests made on a remote host: the remote script prints one line per request, to stderr, starting with
# Settings.remote_mark and then "<METHOD> <url> <status-or-error>". The local side removes those lines from the output and
# records each as a request the remote side made, so --show-request prints it.


def take_remote(output: str) -> str:
    kept: list[str] = []
    log = _recorded.get()
    mark = settings.remote_mark
    for line in output.splitlines(keepends=True):
        if not line.startswith(mark):
            kept.append(line)
            continue
        if log is not None:
            payload = line[len(mark):].strip()
            parts = payload.split(" ", 2)
            text = (f"remote {parts[0]} {mask_api_key(parts[1], settings.key_hosts)} -> {parts[2]}"
                    if len(parts) == 3 else f"remote {payload}")
            log.append({"kind": "cmd", "text": _mask_text(text)})
    return "".join(kept)


def export_markdown(argv: list[str]) -> str:
    """The recorded requests and commands as a Markdown note to paste into a ticket: the command, the setup lines
    (Settings.setup_lines) when HTTP requests were made, and the lines in order. Remote-side lines are commented
    out so the code block stays runnable."""
    recorded = _recorded.get() or []
    body = [f"# {line}" if line.startswith("remote ") else line for line in lines()]
    out = [f"# {settings.prog} {shlex.join(redact_argv(argv))}", "",
           f"Made with `{settings.prog} --show-request`. Secrets are masked; the text after `#` on each line is what the "
           "server answered.", ""]
    setup = settings.setup_lines(argv) if callable(settings.setup_lines) else list(settings.setup_lines)
    if setup and any(r["kind"] == "http" for r in recorded):
        out += [settings.setup_heading, "", "```bash", *setup, "```", ""]
    if body:
        out += ["Requests and commands, in order:", "", "```bash", *body, "```", ""]
    else:
        out += ["This command sent no HTTP request or shell command.", ""]
    return "\n".join(out)


def curl_lines() -> list[str]:
    """One curl line per recorded HTTP request, in the order they were sent."""
    return [_http_line(r) for r in (_recorded.get() or []) if r["kind"] == "http"]


# ---- AWS (boto3): an API call is not an HTTP request you can replay, so it is printed as the aws CLI would
# spell it: `aws s3 get-object --bucket B --key K`. Bodies show their size, never their bytes.

_BODY_PARAMS = frozenset({"Body", "Fileobj", "Data"})


def _kebab(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "-", name).replace("_", "-").lower()


def _shown_value(name: str, value: Any) -> str:
    if name.startswith("SSECustomer") and name.endswith("Key"):
        return REDACTED  # an SSE-C key: the secret, unlike the S3 object Key
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if name in _BODY_PARAMS:
        return "<stream>"
    if isinstance(value, (list, dict, tuple)):
        return json.dumps(value, default=str)
    return str(value)


def aws_text(service: str, op: str, args: tuple = (), params: Optional[dict[str, Any]] = None) -> str:
    """The aws CLI spelling of one boto3 call: `aws <service> <op-kebab> --Param value ...`."""
    words = ["aws", service, _kebab(op)]
    words += [shlex.quote(_shown_value("", a)) for a in args]
    for name, value in (params or {}).items():
        words += [f"--{_kebab(name)}", shlex.quote(_mask_text(_shown_value(name, value)))]
    return " ".join(words)


class _RecordingPaginator:
    """A boto3 paginator: paginate() is recorded with its arguments. In a dry run its pages are empty, and
    paginating reads the answer, so it marks the request."""

    def __init__(self, make: Callable[[], Any], service: str, op: str) -> None:
        self._make, self._service, self._op = make, service, op

    def paginate(self, *args: Any, **kwargs: Any) -> Any:
        record_command(f"{aws_text(self._service, self._op, args, kwargs)} (paginated)")
        if dry():
            used = _marker(_last_entry())
            if used:
                used()
            return iter(())
        return self._make().paginate(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._make(), name)


class _StubCode(int):
    """A dry run's `call` answer: exit 0. Reading it (as a number or truth value) calls `on_answer`."""

    on_answer: Optional[Callable[[], None]] = None

    def _used(self) -> None:
        if self.on_answer:
            self.on_answer()

    def __bool__(self) -> bool:
        self._used()
        return int.__bool__(self)

    def __int__(self) -> int:
        self._used()
        return int(int.__index__(self))

    __index__ = __int__

    def __eq__(self, other: object) -> bool:
        self._used()
        return int.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        self._used()
        return int.__ne__(self, other)

    __hash__ = int.__hash__


class _StubAws(dict):
    """A dry run's aws answer: an empty response. Reading a key from it marks the request as used."""

    def __init__(self, entry: Optional[dict[str, Any]]) -> None:
        super().__init__()
        self.__dict__["_marker"] = _marker(entry)

    def _used(self) -> None:
        if self.__dict__.get("_marker"):
            self.__dict__["_marker"]()

    def __getitem__(self, key: Any) -> Any:
        self._used()
        return super().__getitem__(key)

    def get(self, key: Any, default: Any = None) -> Any:
        self._used()
        return super().get(key, default)

    def __contains__(self, key: object) -> bool:
        self._used()
        return super().__contains__(key)

    def keys(self) -> Any:
        self._used()
        return super().keys()

    def items(self) -> Any:
        self._used()
        return super().items()

    def values(self) -> Any:
        self._used()
        return super().values()

    def __eq__(self, other: object) -> bool:
        self._used()
        return dict.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        self._used()
        return dict.__ne__(self, other)

    def __bool__(self) -> bool:
        self._used()
        return dict.__len__(self) > 0

    def __len__(self) -> int:
        self._used()
        return dict.__len__(self)

    def __iter__(self) -> Any:
        self._used()
        return dict.__iter__(self)

    __hash__ = None  # type: ignore[assignment]  # a mutable mapping, as dict is


class _RecordingAws:
    """A boto3 client whose calls are printed by --show-request. Each call is recorded before it runs, so a call
    that fails still shows. Attributes that are not operations (meta, endpoint_url, ...) pass straight through.
    Pages fetched through a paginator are not listed one by one: the paginate() call is."""

    def __init__(self, client: Any, service: str) -> None:
        object.__setattr__(self, "_client", client)
        object.__setattr__(self, "_service", service)

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._client, name)
        if name.startswith("_") or not callable(attr):
            return attr
        service = self._service
        if name == "get_paginator":
            def paginator(op_name: str, *args: Any, **kwargs: Any) -> Any:
                return _RecordingPaginator(lambda: attr(op_name, *args, **kwargs), service, op_name)

            return paginator

        def call(*args: Any, **kwargs: Any) -> Any:
            record_command(aws_text(service, name, args, kwargs))
            if dry():
                return _StubAws(_last_entry())
            return attr(*args, **kwargs)

        return call


def wrap_aws_client(client: Any, service: str) -> _RecordingAws:
    return _RecordingAws(client, service)


def aws_client(service: str, **kwargs: Any) -> _RecordingAws:
    """boto3.client(service, ...), with its calls recorded for --show-request. boto3 is imported here, lazily."""
    import boto3

    return wrap_aws_client(boto3.client(service, **kwargs), service)
