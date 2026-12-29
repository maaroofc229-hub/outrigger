import sys
from pathlib import Path

import pytest

from outrigger import request_log as rl
from outrigger import run


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    """Each test starts with recording off, the default settings, and no dry run."""
    monkeypatch.setattr(rl, "_recorded", rl.ContextVar("test_recorded", default=None))
    monkeypatch.setattr(rl, "settings", rl.Settings())
    yield
    run.DRY_RUN.set(False)


def test_recording_is_off_by_default():
    run.run([sys.executable, "-c", "pass"])
    assert not rl.active()
    assert rl.lines() == []


def test_commands_are_recorded_with_exit_status():
    token = rl._recorded.set([])
    try:
        run.run([sys.executable, "-c", "import sys; sys.exit(3)"])
        lines = rl.lines()
    finally:
        rl._recorded.reset(token)
    assert len(lines) == 1
    assert "exit 3" in lines[0]


def test_secrets_in_arguments_are_masked():
    token = rl._recorded.set([])
    try:
        rl.record_command(["tool", "--token=abc123", "-H", "Authorization: Bearer xyz", "plain"])
        lines = rl.lines()
    finally:
        rl._recorded.reset(token)
    assert "abc123" not in lines[0]
    assert "xyz" not in lines[0]
    assert "plain" in lines[0]


def test_dry_run_stubs_commands_and_marks_their_use():
    with rl.dry_run():
        proc = rl.run(["/definitely/not/a/binary"], capture_output=True, text=True)
        assert proc.returncode == 0
        lines = rl.lines()
    assert "/definitely/not/a/binary" in lines[0]


def test_dry_run_write_is_blocked_outside_writable_dirs(tmp_path: Path):
    rl.configure(writable_dirs=[tmp_path / "bookkeeping"])
    target = tmp_path / "output.txt"
    with rl.dry_run():
        with pytest.raises(rl.DryRunWriteBlocked):
            open(target, "w")
    assert not target.exists()


def test_dry_run_write_is_allowed_in_writable_dir(tmp_path: Path):
    book = tmp_path / "bookkeeping"
    book.mkdir()
    rl.configure(writable_dirs=[book])
    with rl.dry_run():
        with open(book / "state.json", "w") as f:
            f.write("{}")
    assert (book / "state.json").read_text() == "{}"


def test_dry_run_cache_write_is_dropped(tmp_path: Path):
    cache = tmp_path / "cache"
    cache.mkdir()
    rl.configure(cache_dirs=[cache])
    with rl.dry_run():
        with open(cache / "answer.json", "w") as f:  # goes to devnull, not the cache
            f.write("stub")
    assert not (cache / "answer.json").exists()


def test_cache_buster_is_dropped_from_printed_urls():
    rl.configure(cache_buster_param="nocache")
    url = "https://api.example.com/x?q=shoes&nocache=123"
    assert rl._without_cache_buster(url) == "https://api.example.com/x?q=shoes"


def test_configured_key_host_is_masked_in_printed_curl():
    rl.configure(key_hosts=["search.example.com"])
    token = rl._recorded.set([])
    try:
        rl.record("GET", "https://search.example.com/KEY999/site/search?q=x", {"Accept": "application/json"})
        lines = rl.lines()
    finally:
        rl._recorded.reset(token)
    assert "KEY999" not in lines[0]
    assert "<API_KEY>" in lines[0]


def test_export_names_the_tool_and_shows_setup_when_http_was_used():
    rl.configure(prog="mytool", setup_lines=["mytool login", "mytool connect"])
    token = rl._recorded.set([])
    try:
        rl.record("GET", "https://api.example.com/x", {})
        note = rl.export_markdown(["status", "--json"])
    finally:
        rl._recorded.reset(token)
    assert note.startswith("# mytool status --json")
    assert "mytool login" in note and "mytool connect" in note


def test_export_has_no_setup_without_http():
    rl.configure(prog="mytool", setup_lines=["mytool login"])
    token = rl._recorded.set([])
    try:
        rl.record_command(["ls"])
        note = rl.export_markdown(["ls"])
    finally:
        rl._recorded.reset(token)
    assert "mytool login" not in note


def test_remote_lines_are_removed_and_recorded_with_configured_mark():
    rl.configure(remote_mark="REMOTE-LOG ")
    token = rl._recorded.set([])
    try:
        kept = rl.take_remote("hello\nREMOTE-LOG GET https://h.example.com/a 200\nbye\n")
        lines = rl.lines()
    finally:
        rl._recorded.reset(token)
    assert kept == "hello\nbye\n"
    assert "remote GET https://h.example.com/a -> 200" in lines[0]


def test_unknown_setting_is_rejected():
    with pytest.raises(TypeError):
        rl.configure(no_such_setting=1)


def test_callable_paths_are_resolved_and_failures_skipped(tmp_path: Path):
    book = tmp_path / "book"
    book.mkdir()
    rl.configure(writable_dirs=[lambda: book, lambda: None, lambda: 1 / 0])
    with rl.dry_run():
        with open(book / "ok.txt", "w") as f:
            f.write("x")
    assert (book / "ok.txt").read_text() == "x"


def test_setup_lines_can_depend_on_the_command(tmp_path: Path):
    rl.configure(prog="mytool", setup_lines=lambda argv: [f"mytool connect {argv[-1]}"])
    token = rl._recorded.set([])
    try:
        rl.record("GET", "https://api.example.com/x", {})
        note = rl.export_markdown(["status", "prod"])
    finally:
        rl._recorded.reset(token)
    assert "mytool connect prod" in note


def test_setup_heading_is_configurable():
    rl.configure(prog="mytool", setup_lines=["mytool connect"], setup_heading="Open the tunnel first:")
    token = rl._recorded.set([])
    try:
        rl.record("GET", "https://api.example.com/x", {})
        note = rl.export_markdown(["status"])
    finally:
        rl._recorded.reset(token)
    assert "Open the tunnel first:" in note
