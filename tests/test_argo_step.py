import pytest

from outrigger import argo_step as st


@pytest.fixture(autouse=True)
def restore_settings():
    saved = {k: getattr(st.settings, k) for k in ("marker_prefix", "check_marker_prefix", "label_prefix", "name_prefix", "host_suffixes")}
    yield
    st.configure(**saved)


def wt(env=None, name="main", params=None):
    container = {"image": "repo/app:1.0", "env": env or [], "command": ["run"], "volumeMounts": []}
    return {"spec": {"templates": [{"name": name, "container": container, "inputs": {"parameters": params or []}}]}}


def tpl(env=None):
    return wt(env)["spec"]["templates"][0]


def test_configure_refuses_unknown_names():
    with pytest.raises(TypeError):
        st.configure(nope=1)


def test_markers_labels_and_names_follow_the_settings():
    st.configure(marker_prefix="__ACME", check_marker_prefix="__ACME_CHECK", label_prefix="acme", name_prefix="acme-step")
    assert st.BEGIN == "__ACME_BEGIN__" and st.CHECK_BEGIN == "__ACME_CHECK_BEGIN__"
    workflow, _ = st.render(wt(), wt(), tag="2.0", params={}, volumes={}, namespace="ns")
    assert workflow["metadata"]["generateName"].startswith("acme-step-2-0-")
    assert workflow["metadata"]["labels"]["acme/step"] == "true"
    assert workflow["metadata"]["annotations"]["acme/image"] == "repo/app:2.0"


def test_host_suffixes_decide_which_values_are_hosts():
    assert st.endpoints(tpl([{"name": "A", "value": "db.corp.infra"}]))  == []  # not a suffix of the default
    st.configure(host_suffixes=("infra",))
    out = st.endpoints(tpl([{"name": "A_HOST", "value": "db.corp.infra"}, {"name": "A_PORT", "value": "9000"}]))
    assert out == [{"key": "A_HOST", "host": "db.corp.infra", "port": 9000}]


def test_render_swaps_the_image_tag_and_keeps_the_command():
    workflow, notes = st.render(wt(), wt(), tag="2.0", params={}, volumes={}, namespace="ns")
    container = workflow["spec"]["templates"][0]["container"]
    assert container["image"] == "repo/app:2.0" and container["command"] == ["run"]
    assert notes == []


def test_render_refuses_a_bad_tag_and_a_missing_claim():
    with pytest.raises(ValueError):
        st.render(wt(), wt(), tag="bad tag!", params={}, volumes={}, namespace="ns")
    source = wt()
    source["spec"]["templates"][0]["container"]["volumeMounts"] = [{"name": "data", "mountPath": "/d"}]
    with pytest.raises(ValueError, match="no claim given"):
        st.render(source, wt(), tag="2.0", params={}, volumes={}, namespace="ns")


def test_render_refuses_undeclared_and_unvalued_parameters():
    source = wt(params=[{"name": "mode"}])
    with pytest.raises(ValueError, match="parameter"):
        st.render(source, source, tag="2.0", params={"nope": "x"}, volumes={}, namespace="ns")
    with pytest.raises(ValueError, match="without a value"):
        st.render(source, source, tag="2.0", params={}, volumes={}, namespace="ns")


def test_host_like_keys_finds_different_service_addresses():
    source = tpl([{"name": "API", "value": "http://a.svc"}, {"name": "SAME", "value": "x"}])
    target = tpl([{"name": "API", "value": "http://b.svc"}, {"name": "SAME", "value": "x"}])
    assert st.host_like_keys(source, target) == ["API"]


def test_merged_env_takes_the_target_host_and_reports_it():
    source = tpl([{"name": "API", "value": "http://a.svc"}])
    target = tpl([{"name": "API", "value": "http://b.svc"}])
    env, notes = st.merged_env(source, target, ["API"])
    assert env == [{"name": "API", "value": "http://b.svc"}]
    assert notes == ["API: http://a.svc -> http://b.svc"]


def test_secrets_of_lists_secret_references_once():
    template = tpl([{"name": "K", "valueFrom": {"secretKeyRef": {"name": "sec", "key": "k"}}}])
    assert st.secrets_of({"spec": {"imagePullSecrets": [{"name": "pull"}]}}, template) == ["pull", "sec"]


def test_parse_check_and_check_rows_report_each_requirement():
    output = ("CHECK_PVC data Bound\nCHECK_SECRETS secret/sec\n"
              f"{st.CHECK_BEGIN}\n{{\"endpoints\": [], \"paths\": {{}}}}\n{st.CHECK_END}")
    facts = st.parse_check(output)
    assert facts["claims"] == {"data": "Bound"} and facts["secrets"] == ["sec"]
    rows = st.check_rows(facts, ["data", "gone"], ["sec", "other"], [])
    assert [r["ok"] for r in rows] == [True, False, True, False]


def test_created_name_reads_the_workflow_name():
    out = f"{st.BEGIN}\nworkflow.argoproj.io/step-abc12\n{st.END}"
    assert st.created_name(out) == "step-abc12"
    with pytest.raises(ValueError):
        st.created_name(f"{st.BEGIN}\nnothing\n{st.END}")
