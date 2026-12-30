"""A short-lived test pod on a cluster: run one command in it, print its output, delete it.

The caller builds the pod manifest here and runs it over a management host (see k8s.py), like the PVC helper pod
(pvc.py), but one pod per run ({name_prefix}-<random>), labelled owner={owner}, deleted when the command ends and by
Kubernetes after its deadline otherwise. The names are settings (see configure()).

A secret's value reaches the pod only as an env var from a secretKeyRef: it is never in argv, the remote
command, the journal or the manifest. The pod's log is the command's own output, so the command must not
print it (curl -w %{http_code}, not -v).

Standard library only.
"""
from __future__ import annotations

import json
import re
import secrets
import shlex

DEFAULT_IMAGE = "curlimages/curl"
DEFAULT_TIMEOUT = 300  # seconds: the pod's activeDeadlineSeconds and how long the run waits for it
MAX_TIMEOUT = 3600
MEMORY = "256Mi"
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_K8S_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?")


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.name_prefix = "test"  # pod names: {name_prefix}-<random>
        self.owner = "test"  # the pod's `owner` label, so the test pods of one user are easy to find


settings = Settings()


def configure(**values: object) -> None:
    """Set any of Settings' fields."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such testpod setting: {name}")
        setattr(settings, name, value)


def pod_name() -> str:
    return f"{settings.name_prefix}-{secrets.token_hex(3)}"


def parse_secret_env(spec: str) -> dict:
    """SECRET:KEY=VAR (or SECRET:KEY, VAR = KEY) -> an env entry that reads the value from the secret."""
    ref, _, var = spec.partition("=")
    secret, _, key = ref.partition(":")
    var = var or key
    if not (secret and key and _K8S_NAME.fullmatch(secret)):
        raise ValueError(f"{spec!r}: give SECRET:KEY=VAR, e.g. embedding-secret:EMBEDDINGS_API_KEY=OPENAI_API_KEY")
    if not _ENV_NAME.fullmatch(var):
        raise ValueError(f"{spec!r}: {var!r} is not an env var name")
    return {"name": var, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}


def parse_env(spec: str) -> dict:
    """KEY=VALUE -> a plain env entry (not for secrets: the value is in the manifest and the journal)."""
    name, sep, value = spec.partition("=")
    if not sep or not _ENV_NAME.fullmatch(name):
        raise ValueError(f"{spec!r}: give KEY=VALUE")
    return {"name": name, "value": value}


def check_timeout(timeout: int) -> int:
    if not 10 <= timeout <= MAX_TIMEOUT:
        raise ValueError(f"{timeout}: between 10 and {MAX_TIMEOUT} seconds")
    return timeout


def curl_command(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: str | None = None,
) -> list[str]:
    """Argv for curlimages/curl in a test pod: body + trailing __HTTP_CODE__ line."""
    cmd = ["curl", "-sS", "-w", "\n__HTTP_CODE__:%{http_code}\n", "-X", method.upper()]
    for name, value in (headers or {}).items():
        cmd.extend(["-H", f"{name}: {value}"])
    if data is not None:
        cmd.extend(["--data-binary", data])
    cmd.append(url)
    return cmd


def pod_manifest(name: str, namespace: str, image: str, command: list[str], env: list[dict],
                 timeout: int = DEFAULT_TIMEOUT) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "namespace": namespace, "labels": {"owner": settings.owner}},
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": timeout,
            "automountServiceAccountToken": False,
            "containers": [
                {
                    "name": "test",
                    "image": image,
                    "command": command,
                    "env": env,
                    "resources": {"requests": {"cpu": "10m", "memory": "32Mi"}, "limits": {"memory": MEMORY}},
                }
            ],
        },
    }


def run_command(manifest: dict, keep: bool = False) -> str:
    """Remote shell: create the pod, wait until it ends (or its deadline), print its log,
    delete it (unless `keep`, then say how) and exit with the container's exit code."""
    name, ns = manifest["metadata"]["name"], manifest["metadata"]["namespace"]
    pod, nsq = shlex.quote(name), shlex.quote(ns)
    polls = manifest["spec"]["activeDeadlineSeconds"] // 2 + 30  # past the deadline Kubernetes fails the pod
    cleanup = (f"echo 'kept pod/{name} in {ns}: kubectl delete pod {name} -n {ns}' >&2" if keep
               else f"kubectl delete pod {pod} -n {nsq} --ignore-not-found --wait=false >/dev/null")
    return (
        f"trap {shlex.quote(cleanup)} EXIT; "
        f"printf '%s' {shlex.quote(json.dumps(manifest))} | kubectl apply -f - >/dev/null || exit 2; "
        f"phase=; for i in $(seq {polls}); do "
        f"phase=$(kubectl get pod {pod} -n {nsq} -o jsonpath='{{.status.phase}}'); "
        f"case \"$phase\" in Succeeded|Failed) break;; esac; sleep 2; done; "
        f"kubectl logs {pod} -n {nsq} 2>&1; "
        f"code=$(kubectl get pod {pod} -n {nsq} -o jsonpath='{{.status.containerStatuses[0].state.terminated.exitCode}}'); "
        f"[ -n \"$code\" ] || {{ echo \"pod/{name} did not finish (phase: $phase)\" >&2; "
        f"kubectl describe pod {pod} -n {nsq} | tail -15 >&2; code=124; }}; "
        f"exit $code"
    )
