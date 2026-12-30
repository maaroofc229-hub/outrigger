import pytest

from outrigger import argo_wf


@pytest.fixture(autouse=True)
def restore_settings():
    saved = argo_wf.settings.marker_prefix
    yield
    argo_wf.configure(marker_prefix=saved)


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        argo_wf.configure(nope=1)


def test_markers_follow_the_setting_and_the_script_uses_them():
    argo_wf.configure(marker_prefix="__ACME_WF")
    assert argo_wf.BEGIN == "__ACME_WF_BEGIN__"
    assert "__ACME_WF_BEGIN__" in argo_wf.WF_PY and "@BEGIN@" not in argo_wf.WF_PY


def test_parse_list_reads_rows_between_markers():
    out = (f"{argo_wf.BEGIN}\nw1 Succeeded 2026-01-01T00:00:00Z 2026-01-01T00:05:00Z tpl\n"
           f"w2 Running 2026-01-02T00:00:00Z <none> <none>\n{argo_wf.END}")
    rows = argo_wf.parse_list(out)
    assert rows[0] == {"name": "w1", "phase": "Succeeded", "started": "2026-01-01T00:00:00Z",
                       "finished": "2026-01-01T00:05:00Z", "template": "tpl"}
    assert rows[1]["template"] == "<none>"


def test_wait_refuses_a_bad_step_or_match_and_unsafe_terminate():
    with pytest.raises(ValueError):
        argo_wf.wait_command("ns", until="Bad Step")
    with pytest.raises(ValueError):
        argo_wf.wait_command("ns", match="no equals")
    with pytest.raises(ValueError):
        argo_wf.wait_command("ns", prefix="p-", terminate=True)


def test_terminate_needs_names():
    with pytest.raises(ValueError):
        argo_wf.terminate_command([""], "ns")


def test_first_input_finds_the_first_node_with_the_key():
    result = {"nodes": [{"inputs": {}}, {"inputs": {"id": "u1"}}]}
    assert argo_wf.first_input(result, "id") == "u1"
    assert argo_wf.first_input(result, "missing") is None
