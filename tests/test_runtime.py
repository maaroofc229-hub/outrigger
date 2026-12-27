import os
import sys
from pathlib import Path

from outrigger import envfile, pick, request_print, run


def test_run_real_command_returns_output():
    proc = run.run([sys.executable, "-c", "print('hi')"], capture_output=True, text=True)
    assert proc.returncode == 0
    assert proc.stdout.strip() == "hi"


def test_observers_see_command_and_outcome():
    seen = []

    def observer(args):
        seen.append(("start", args))
        return lambda result: seen.append(("end", getattr(result, "returncode", None)))

    run.OBSERVERS.append(observer)
    try:
        run.run([sys.executable, "-c", "pass"])
    finally:
        run.OBSERVERS.remove(observer)
    assert seen[0][0] == "start"
    assert seen[-1] == ("end", 0)


def test_dry_run_stubs_the_command():
    token = run.DRY_RUN.set(True)
    try:
        proc = run.run(["/definitely/not/a/real/binary"], capture_output=True, text=True)
    finally:
        run.DRY_RUN.reset(token)
    assert proc.returncode == 0
    assert proc.stdout == ""


def test_parse_env_file_handles_export_quotes_and_comments():
    text = "# comment\nexport A=1\nB='two words'\nC=\"x\" # trailing\n\nbad line\n"
    assert envfile.parse_env_file(text) == {"A": "1", "B": "two words", "C": "x"}


def test_load_env_prefers_environment_and_exports_file_values(tmp_path: Path, monkeypatch):
    path = tmp_path / "env"
    path.write_text("FROM_FILE=file\nALSO=file2\n")
    monkeypatch.setenv("ALSO", "env")
    monkeypatch.delenv("FROM_FILE", raising=False)
    got = envfile.load_env(["FROM_FILE", "ALSO", "MISSING"], path)
    assert got == {"FROM_FILE": "file", "ALSO": "env", "MISSING": None}
    assert os.environ["FROM_FILE"] == "file"
    monkeypatch.delenv("FROM_FILE", raising=False)


def test_numbered_pick_returns_choice(monkeypatch, capsys):
    monkeypatch.setattr(pick, "fzf_available", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "2")
    assert pick.fzf_pick(["a", "b", "c"], prompt="pick") == "b"


def test_mask_api_key_only_on_listed_hosts():
    url = "https://search.example.com/KEY123/site/search?q=shoes"
    assert request_print.mask_api_key(url) == url
    masked = request_print.mask_api_key(url, key_hosts=["search.example.com"])
    assert masked == "https://search.example.com/<API_KEY>/site/search?q=shoes"


def test_curl_command_redacts_secret_headers():
    line = request_print.curl_command(
        "https://api.example.com/x",
        headers={"Authorization": "Bearer abc", "Accept": "application/json"},
    )
    assert "Bearer abc" not in line
    assert "<redacted>" in line
    assert "Accept: application/json" in line
