import pytest

from outrigger import k8s, k8s_isvc, k8s_spark


def test_suspend_patch_sets_the_flag():
    assert k8s_spark.suspend_patch(True)["spec"]["suspend"] is True
    assert k8s_spark.suspend_patch(False)["spec"]["suspend"] is False


def test_get_command_names_the_spark_kinds_and_refuses_bad_names():
    cmd = k8s_spark.get_command("job-a", "search")
    assert "job-a" in cmd
    with pytest.raises(ValueError):
        k8s_spark.get_command("Bad Name", "search")


def test_isvc_namespace_comes_from_the_settings_at_call_time():
    saved = k8s.settings.default_namespace
    try:
        k8s.configure(default_namespace="ns-x")
        assert "-n ns-x" in k8s_isvc.get_command("model-a")
    finally:
        k8s.configure(default_namespace=saved)


def test_isvc_explicit_namespace_wins():
    assert "-n other" in k8s_isvc.get_command("model-a", "other")
