from types import SimpleNamespace

import pytest

from outrigger import mgmt_exec as me


@pytest.fixture(autouse=True)
def restore_settings():
    saved = (me.settings.ci_dir, me.settings.script, me.settings.env_for)
    yield
    me.settings.ci_dir, me.settings.script, me.settings.env_for = saved


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        me.configure(no_such_setting=1)


def test_no_ci_dir_is_an_error_until_configured(tmp_path):
    me.configure(ci_dir=None)
    with pytest.raises(RuntimeError):
        me.RemoteMgmtHost()
    me.configure(ci_dir=lambda: tmp_path)
    assert me.RemoteMgmtHost().ci_dir == tmp_path


def test_parse_vars_accepts_key_value_and_refuses_the_rest():
    assert me._parse_vars(["SITE=abc", "N=1"]) == {"SITE": "abc", "N": "1"}
    with pytest.raises(ValueError):
        me._parse_vars(["noequals"])
    with pytest.raises(ValueError):
        me._parse_vars(["lower=x"])


def test_render_line_fills_the_template():
    assert me._render_line("echo {{SITE}}", {"SITE": "abc"}) == "echo abc"


def test_load_commands_file_skips_blanks_and_comments(tmp_path):
    f = tmp_path / "commands.txt"
    f.write_text("# a comment\n\necho one\n   # indented comment\necho two\n")
    assert me.load_commands_file(f) == ["echo one", "echo two"]


def test_run_commands_file_refuses_an_empty_file(tmp_path):
    f = tmp_path / "empty.txt"
    f.write_text("# nothing\n")
    with pytest.raises(ValueError):
        me.run_commands_file(SimpleNamespace(), f, [], ci_dir=tmp_path, dry_run=True)


def test_run_commands_file_refuses_an_unfilled_template(tmp_path):
    f = tmp_path / "t.txt"
    f.write_text("echo {{SITE}}\n")
    with pytest.raises(ValueError, match="Unfilled template"):
        me.run_commands_file(SimpleNamespace(), f, [], ci_dir=tmp_path, dry_run=True)


def test_run_on_cluster_builds_the_script_argv_and_environment(tmp_path, monkeypatch):
    seen = {}

    def fake_call(argv, env=None):
        seen["argv"], seen["env"] = argv, env
        return 0

    monkeypatch.setattr(me.request_log, "call", fake_call)
    me.configure(env_for=lambda cluster: {"CLUSTER": cluster.name})
    rc = me.run_on_cluster(SimpleNamespace(name="c1"), "kubectl get pods", ci_dir=tmp_path)
    assert rc == 0
    assert seen["argv"] == ["bash", str(tmp_path / "gcp_mgmt_exec.sh"), "--", "kubectl get pods"]
    assert seen["env"]["CLUSTER"] == "c1"


def test_the_script_name_is_a_setting(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(me.request_log, "call", lambda argv, env=None: seen.setdefault("argv", argv) and 0)
    me.configure(script="other.sh", env_for=lambda cluster: {})
    me.run_on_cluster(SimpleNamespace(), "x", ci_dir=tmp_path)
    assert seen["argv"][1] == str(tmp_path / "other.sh")
