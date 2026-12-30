"""outrigger.bigquery: estimates, the cap, error kinds and leaving out one bad table. `bq` is stubbed."""
import json
import re
import subprocess

import pytest

from outrigger import bigquery as bq

KEY = "0123456789abcdef0123456789abcdef"
PROJECT = "warehouse-000"


@pytest.fixture(autouse=True)
def configured():
    saved = (bq.settings.project, bq.settings.mask_pattern)
    bq.configure(project=PROJECT, mask_pattern=re.compile(r"\b(events|search|session)([.:])[A-Za-z0-9_-]{8,}"))
    yield
    bq.configure(project=saved[0], mask_pattern=saved[1])


class FakeBq:
    """Answers a dry run with `size` bytes and a query with `rows`; `errors` maps text in the SQL to bq's message."""

    def __init__(self, size=10, rows=(), errors=None):
        self.size, self.rows, self.errors, self.calls = size, list(rows), errors or {}, []

    def __call__(self, argv, input="", **kwargs):
        dry = "--dry_run" in argv
        self.calls.append((dry, argv, input))
        for text, message in self.errors.items():
            if text in input:
                return subprocess.CompletedProcess(argv, 1, stdout=message, stderr="")
        out = {"statistics": {"totalBytesProcessed": str(self.size)}} if dry else self.rows
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(out), stderr="")

    def ran(self):
        return [c for c in self.calls if not c[0]]


def use(monkeypatch, fake):
    monkeypatch.setattr(bq.request_log, "run", fake)
    return fake


def test_a_query_is_estimated_then_run_under_the_cap(monkeypatch):
    fake = use(monkeypatch, FakeBq(size=2 * bq.GB, rows=[{"n": "3"}]))
    assert bq.query("SELECT 1", 5) == ([{"n": "3"}], 2 * bq.GB)
    assert [c[0] for c in fake.calls] == [True, False]
    assert "--maximum_bytes_billed=5000000000" in fake.calls[1][1]


def test_over_the_cap_nothing_runs_and_the_message_says_what_to_pass(monkeypatch):
    fake = use(monkeypatch, FakeBq(size=int(228.4 * bq.GB)))
    with pytest.raises(bq.BigQueryError, match=r"228\.4 GB.*60 GB cap; nothing was read.*--max-gb 229") as e:
        bq.query("SELECT 1", 60)
    assert e.value.kind == "cap"
    assert fake.ran() == []


@pytest.mark.parametrize("message,kind,shown", [
    ("Reauthentication required.", "login", "gcloud auth login"),
    ("Access Denied: Project x", "denied", "no access"),
    (f"Not found: Table {PROJECT}:events.{KEY} was not found", "no-table", "no such table"),
    ("Error in query string: Unrecognized name: user_id at [2:3]", "no-field", "no field user_id"),
    (f"Something about events.{KEY} broke", "other", "events.<site>"),
])
def test_errors_have_a_kind_and_never_show_the_api_key(monkeypatch, message, kind, shown):
    use(monkeypatch, FakeBq(errors={"SELECT": message}))
    with pytest.raises(bq.BigQueryError) as e:
        bq.query("SELECT 1", 1)
    assert e.value.kind == kind
    assert shown in str(e.value) and KEY not in str(e.value)


def test_one_bad_table_is_left_out_and_the_rest_are_read(monkeypatch):
    fake = use(monkeypatch, FakeBq(rows=[{"n": "1"}], errors={"FROM t7 ": "Unrecognized name: user_id"}))
    rows, _, skipped = bq.query_tables({f"t{i}": f"SELECT 1 FROM t{i} " for i in range(20)}, 1)
    assert list(skipped) == ["t7"] and skipped["t7"].kind == "no-field"
    read = " ".join(sql for _, _, sql in fake.ran())
    assert all(f"FROM t{i} " in read for i in range(20) if i != 7) and "FROM t7 " not in read
    assert rows


def test_a_login_error_is_not_treated_as_a_bad_table(monkeypatch):
    use(monkeypatch, FakeBq(errors={"SELECT": "Reauthentication required"}))
    with pytest.raises(bq.BigQueryError, match="gcloud auth login"):
        bq.query_tables({"a": "SELECT 1", "b": "SELECT 2"}, 1)


def test_the_cap_covers_all_batches_together(monkeypatch):
    fake = use(monkeypatch, FakeBq(size=6 * bq.GB))
    monkeypatch.setattr(bq, "TABLES_PER_QUERY", 1)
    with pytest.raises(bq.BigQueryError, match="12.0 GB"):
        bq.query_tables({"a": "SELECT 1", "b": "SELECT 2"}, 10)
    assert fake.ran() == []


def test_no_login_stops_before_the_first_query(monkeypatch):
    monkeypatch.setattr(bq, "gcloud_login", lambda: (False, "needs a new login"))
    with pytest.raises(bq.BigQueryError, match=r"needs a new login.*gcloud auth login"):
        bq.require_login()


def test_a_table_name_is_checked_before_it_goes_into_sql():
    assert bq.table("events", KEY) == f"`{PROJECT}.events.{KEY}`"
    with pytest.raises(bq.BigQueryError):
        bq.table("events", "x` UNION ALL SELECT")


def test_offline_reaches_the_worker_threads():
    from outrigger import request_log

    with request_log.dry_run():
        assert bq.in_threads(lambda _: request_log.dry(), [1, 2]) == [True, True]
        assert bq.query("SELECT 1", 1) == ([], 0)
