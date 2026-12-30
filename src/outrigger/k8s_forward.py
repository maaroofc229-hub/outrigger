"""Forward a Service (or pod) of a GKE cluster to a local port, through a management host.

Two hops: `kubectl port-forward` on the mgmt host (bound to its 127.0.0.1), and `gcloud compute ssh --tunnel-through-iap
-L` from this machine to that port. The cluster is any object with its fields (gke, remote_user, mgmt_host, project,
zone), as the k8s module's GkeCluster has.
"""
from __future__ import annotations

import random
import shlex
from typing import Any

from . import k8s


def target_ref(target: str) -> str:
    """`NAME` -> `svc/NAME`; `svc/NAME`, `service/NAME`, `pod/NAME`, `deploy/NAME` stay as given."""
    if "/" in target:
        kind, _, name = target.partition("/")
        if not kind or not name:
            raise ValueError(f"not a resource: {target!r} (use NAME or svc/NAME)")
        return f"{kind}/{name}"
    return f"svc/{target}"


def remote_port_forward_cmd(cluster: Any, namespace: str, target: str, remote_port: int, target_port: int) -> str:
    """The command that runs on the mgmt host (as the cluster's OS user, context pinned)."""
    pf = (
        f"kubectl port-forward -n {shlex.quote(namespace)} {shlex.quote(target_ref(target))} "
        f"{int(remote_port)}:{int(target_port)} --address 127.0.0.1"
    )
    inner = k8s.pin_context(cluster.gke) + pf
    if cluster.remote_user:
        return f"sudo su - {shlex.quote(cluster.remote_user)} -c {shlex.quote(inner)}"
    return inner


def ssh_argv(cluster: Any, namespace: str, target: str, target_port: int, local_port: int, remote_port: int) -> list[str]:
    """gcloud argv: IAP SSH with -L local_port -> mgmt host's remote_port, running the port-forward in the foreground."""
    remote = remote_port_forward_cmd(cluster, namespace, target, remote_port, target_port)
    return [
        "gcloud", "compute", "ssh", cluster.mgmt_host,
        "--project", cluster.project, "--zone", cluster.zone, "--tunnel-through-iap",
        "--", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
        "-L", f"127.0.0.1:{int(local_port)}:127.0.0.1:{int(remote_port)}",
        remote,
    ]


def random_remote_port() -> int:
    """A port on the shared mgmt host, spread out so two forwards rarely collide."""
    return random.randint(20000, 29999)
