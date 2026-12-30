"""Read-only queries on a BigQuery project, through the `bq` CLI (it uses the gcloud login).

Every query is estimated first (a dry run, free) and refused above the caller's byte cap. A refusal says how much it
would read, so the caller raises the cap on purpose or asks for less.

Some tables are named by a key that must not reach the screen: configure(mask_pattern=...) masks it in error text.
Its first two groups are kept and the rest becomes <site>.
"""
from __future__ import annotations

import json
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Any, Callable, Iterable, Optional

from . import request_log
from .gcloud import GCLOUD_LOGIN, gcloud_login


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.project = ""  # the BigQuery project every query runs in
        self.mask_pattern: Optional[re.Pattern] = None  # what error text must not show (see the docstring)


settings = Settings()


def configure(**values: object) -> None:
    """Set any of Settings' fields."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such bigquery setting: {name}")
        setattr(settings, name, value)


GB = 10**9
TIMEOUT_SECONDS = 600
WORKERS = 5
TABLES_PER_QUERY = 100

_LOGIN = re.compile(r"reauth|not have any .*credentials|no active account|invalid_grant|refresh.*token|gcloud auth login", re.I)


class BigQueryError(RuntimeError):
    """A query that could not run. `kind`: login, denied, no-table, no-field, cap, timeout or other."""

    def __init__(self, message: str, kind: str = "other") -> None:
        super().__init__(message)
        self.kind = kind


def mask(text: str) -> str:
    """Table names without the key in them (see configure(mask_pattern=...))."""
    if settings.mask_pattern is None:
        return text
    return settings.mask_pattern.sub(lambda m: f"{m.group(1)}{m.group(2)}<site>", text)


def gb(size: float) -> str:
    return f"{size / GB:.1f} GB" if size >= GB / 10 else f"{size / 10**6:.0f} MB"


def table(dataset: str, key: str) -> str:
    """`project.dataset.key`, quoted for SQL. The key is checked because it goes into the statement as is."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", key):
        raise BigQueryError(f"not a table name in {dataset}", "no-table")
    return f"`{settings.project}.{dataset}.{key}`"


def require_login() -> None:
    """Fail before the first query when gcloud can't sign in: `bq` would wait for a password instead."""
    if request_log.dry():
        return
    ok, why = gcloud_login()
    if ok:
        return
    if ok is None:
        raise BigQueryError(f"BigQuery needs the gcloud CLI: {why}", "login")
    raise BigQueryError(f"BigQuery needs a gcloud login ({why}): run `{GCLOUD_LOGIN}`", "login")


def _error(output: str) -> BigQueryError:
    text = " ".join(line.strip() for line in output.splitlines() if "Warning" not in line and "warnings.warn" not in line)
    text = mask(re.sub(r"^.*?Error processing job '[^']*':\s*", "", text)).strip()
    if _LOGIN.search(text):
        return BigQueryError(f"BigQuery needs a gcloud login: run `{GCLOUD_LOGIN}`", "login")
    if "Access Denied" in text:
        return BigQueryError(f"no access to BigQuery project {settings.project}: {text[:200]}", "denied")
    if "Not found: Table" in text:
        return BigQueryError("no such table", "no-table")
    field = re.search(r"Unrecognized name: ([\w.]+)", text)
    if field:
        return BigQueryError(f"the table has no field {field.group(1)}", "no-field")
    if "bytes billed" in text:
        return BigQueryError(f"BigQuery refused the query: {text[:200]}", "cap")
    return BigQueryError(f"BigQuery: {text[:300] or 'failed without a message'}")


def _bq(sql: str, *args: str) -> Any:
    argv = ["bq", "query", f"--project_id={settings.project}", "--use_legacy_sql=false", "--format=json", *args]
    try:
        r = request_log.run(argv, input=sql, capture_output=True, text=True, timeout=TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise BigQueryError("the `bq` command is not installed: it comes with the Google Cloud SDK", "login") from exc
    except subprocess.TimeoutExpired as exc:
        raise BigQueryError(f"no answer from BigQuery in {TIMEOUT_SECONDS}s", "timeout") from exc
    if request_log.dry():
        return None
    if r.returncode != 0:
        raise _error(r.stdout or r.stderr or "")
    try:
        return json.loads(r.stdout or "[]")
    except ValueError as exc:
        raise BigQueryError(f"unreadable answer from bq: {mask(r.stdout[:200])}") from exc


def estimate(sql: str) -> int:
    """Bytes the query would read (a dry run: nothing is billed). Takes TABLESAMPLE into account."""
    answer = _bq(sql, "--dry_run")
    return int(answer["statistics"]["totalBytesProcessed"]) if answer else 0


def check_cap(size: float, cap_gb: float, hint: str = "", already: float = 0) -> None:
    """`already`: bytes this command has read before, which count towards the cap."""
    if size + already > cap_gb * GB:
        need = int((size + already) / GB) + 1
        done = f"{gb(already)} was read before, no more now" if already else "nothing was read"
        raise BigQueryError(
            f"this would read {gb(size)}{' more' if already else ''}, over the {cap_gb:g} GB cap; {done}. "
            f"Ask for less{f' ({hint})' if hint else ''}, or allow it with --max-gb {need}", "cap")


def run(sql: str, guard_bytes: float, max_rows: int = 5000) -> list[dict[str, Any]]:
    """The rows, with BigQuery itself refusing past `guard_bytes`. Callers check the estimate against the cap first."""
    return _bq(sql, f"--max_rows={max_rows}", f"--maximum_bytes_billed={int(max(guard_bytes, GB))}") or []


def query(sql: str, cap_gb: float, hint: str = "") -> tuple[list[dict[str, Any]], int]:
    """(rows, bytes read), refused above the cap."""
    size = estimate(sql)
    check_cap(size, cap_gb, hint)
    return run(sql, cap_gb * GB), size


def in_threads(fn: Callable[[Any], Any], items: Iterable[Any], workers: int = WORKERS) -> list[Any]:
    """fn over items in order, a few at a time. Each call keeps this context, so --offline and --show-request reach it."""
    with ThreadPoolExecutor(workers) as pool:
        return [f.result() for f in [pool.submit(copy_context().run, fn, item) for item in items]]


def query_tables(sql_by_table: dict[str, str], cap_gb: float,
                 already: float = 0) -> tuple[list[dict[str, Any]], int, dict[str, BigQueryError]]:
    """One SELECT per table, sent as UNION ALLs: (rows, bytes read, {table: why it was not read}).

    One table without a field fails its whole UNION, so a failing batch is halved (on free dry runs) until the bad
    table is alone, and only that one is left out. The cap covers all the batches together.
    """
    names = list(sql_by_table)
    skipped: dict[str, BigQueryError] = {}

    def union(batch: list[str]) -> str:
        return "\nUNION ALL\n".join(sql_by_table[n] for n in batch)

    def plan(batch: list[str]) -> list[tuple[list[str], int]]:
        try:
            return [(batch, estimate(union(batch)))]
        except BigQueryError as exc:
            if exc.kind in ("login", "denied"):
                raise
            if len(batch) == 1:
                skipped[batch[0]] = exc
                return []
            half = len(batch) // 2
            return plan(batch[:half]) + plan(batch[half:])

    batches = [names[i:i + TABLES_PER_QUERY] for i in range(0, len(names), TABLES_PER_QUERY)]
    planned = [p for part in in_threads(plan, batches) for p in part]
    size = sum(s for _, s in planned)
    check_cap(size, cap_gb, "fewer sites" if already else "", already)

    def read(item: tuple[list[str], int]) -> list[dict[str, Any]]:
        try:
            return run(union(item[0]), cap_gb * GB)
        except BigQueryError as exc:
            if exc.kind in ("login", "denied"):
                raise
            skipped.update({name: exc for name in item[0]})
            return []

    rows = [row for part in in_threads(read, planned) for row in part]
    return rows, size, skipped


def number(value: Optional[str]) -> float:
    """bq prints numbers as text, and null for an empty aggregate."""
    return float(value) if value not in (None, "") else 0.0
