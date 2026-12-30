from types import SimpleNamespace

import pytest

from outrigger import k8s_forward as kf


def test_target_ref_defaults_to_a_service():
    assert kf.target_ref("api") == "svc/api"
    assert kf.target_ref("pod/api-1") == "pod/api-1"


def test_target_ref_refuses_an_empty_kind_or_name():
    with pytest.raises(ValueError):
        kf.target_ref("/api")


CLUSTER = SimpleNamespace(gke="prod-gke", remote_user="ai-gke", mgmt_host="host-1", project="proj", zone="zone-a")


def test_ssh_argv_forwards_local_to_remote_through_iap():
    argv = kf.ssh_argv(CLUSTER, "search", "api", 8080, 9000, 23000)
    assert argv[:6] == ["gcloud", "compute", "ssh", "host-1", "--project", "proj"]
    assert "--tunnel-through-iap" in argv
    assert "127.0.0.1:9000:127.0.0.1:23000" in argv
    assert argv[-1].startswith("sudo su - ai-gke -c ")


def test_remote_command_without_a_remote_user_runs_directly():
    cluster = SimpleNamespace(gke="prod-gke", remote_user="")
    cmd = kf.remote_port_forward_cmd(cluster, "search", "api", 23000, 8080)
    assert cmd.startswith("kubectl ") or "kubectl port-forward" in cmd


def test_random_remote_port_is_in_the_shared_range():
    for _ in range(50):
        assert 20000 <= kf.random_remote_port() <= 29999
