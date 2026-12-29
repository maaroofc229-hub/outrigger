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

