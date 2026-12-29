from outrigger import k8s


def test_kubectl_writes_tells_reads_from_changes():
    assert not k8s.kubectl_writes(["get", "pods", "-n", "x"])
    assert k8s.kubectl_writes(["delete", "pod", "p"])
    assert k8s.kubectl_writes(["get pods | kubectl delete pod p"])


def test_kubectl_command_quotes_its_arguments():
    line = k8s.kubectl_command(["get", "pods", "-l", "app=a b"])
    assert line.startswith("kubectl get pods")
    assert "'app=a b'" in line or "app=a\\ b" in line


def test_with_tag_replaces_only_the_tag():
    assert k8s.with_tag("registry/img:1.2", "1.3") == "registry/img:1.3"



import pytest  # noqa: E402


@pytest.fixture
def restore_settings():
    saved = {n: getattr(k8s.Settings, n) for n in vars(k8s.Settings) if not n.startswith("_")}
    yield
    k8s.configure(**saved)


def test_defaults_are_read_at_call_time(restore_settings):
    k8s.configure(default_namespace="ns-one", default_timeout="9m")
    assert "-n ns-one" in k8s.restart_command("api")
    assert "9m" in k8s.restart_command("api")


def test_markers_follow_the_prefix(restore_settings):
    k8s.configure(marker_prefix="__MINE")
    assert k8s.JSON_BEGIN == "__MINE_JSON_BEGIN__"
    assert k8s.SHOW_SEP2 == "__MINE_SHOW_SEP2__"


def test_messages_name_the_tool(restore_settings):
    k8s.configure(tool="mytool", shell_prefix="__mt")
    script = k8s.pin_context("prod-cluster")
    assert "mytool: $(whoami)" in script
    assert "__mt_ctx" in script


def test_unknown_setting_is_refused():
    with pytest.raises(TypeError):
        k8s.configure(no_such_setting=1)
