"""KServe InferenceService (`isvc`) and Knative Revision inspection and restart helpers.

- One hop per cluster group reads `inferenceservices.serving.kserve.io` and `revisions.serving.knative.dev`.
- Reports Ready status, URL, minScale annotation (`autoscaling.knative.dev/minScale`), and predictor revisions
  (catching stuck predictors in `ContainerMissing`, `ProgressDeadlineExceeded`, or `ExitCode255`).
- `restart` patches `/spec/predictor/containers/0/env` with `RESTARTED_AT=<ts>` so Knative creates a new revision
  (annotating top-level `isvc` metadata alone does not roll a new revision).
"""
from __future__ import annotations

import json
import shlex
from typing import Optional

from . import k8s
from .k8s_spark import MARK, NAME_RE, NO_CRD, _items, _sections, deployed_by

ISVC = "inferenceservices.serving.kserve.io"
REV = "revisions.serving.knative.dev"


def read_command(clusters: list[tuple[str, ...]], namespace: Optional[str] = None) -> str:
    """One hop: per cluster `### name`, then `@@@ isvc RC` + JSON and `@@@ rev RC` + JSON."""
    ns_flag = f"-n {shlex.quote(namespace)}" if namespace else "-A"
    script = "; ".join(
        f"out=$(kubectl get {kind} {ns_flag} -o json --request-timeout={k8s.FIND_REQUEST_TIMEOUT} 2>&1); echo '{MARK} {tag}' $?; printf '%s\\n' \"$out\""  # noqa: E501
        for tag, kind in (("isvc", ISVC), ("rev", REV))
    )
    return k8s._as_user_loop(clusters, script)


def _ready_condition(status: dict) -> tuple[str, str]:
    """Return `(ready_status, reason)` from `.status.conditions` where `type == 'Ready'`."""
    for cond in status.get("conditions") or []:
        if isinstance(cond, dict) and cond.get("type") == "Ready":
            return str(cond.get("status") or "Unknown"), str(cond.get("reason") or cond.get("message") or "")
    return "Unknown", ""


def _revision_row(rev: dict) -> dict:
    meta = rev.get("metadata") or {}
    labels = meta.get("labels") or {}
    st = rev.get("status") or {}
    ready, reason = _ready_condition(st)
    return {
        "name": meta.get("name", ""),
        "namespace": meta.get("namespace", ""),
        "isvc": labels.get("serving.kserve.io/inferenceservice") or "",
        "generation": int(labels.get("serving.knative.dev/configurationGeneration") or meta.get("generation") or 0),
        "ready": ready,
        "reason": reason,
        "actual_replicas": st.get("actualReplicas"),
        "desired_replicas": st.get("desiredReplicas"),
    }


def parse(output: str, region: str, clusters: list[str]) -> tuple[list[dict], list[str]]:
    """Return `(rows, problems)` across `clusters` for KServe InferenceServices and their Knative revisions."""
    sections = _sections(output)
    rows: list[dict] = []
    problems: list[str] = []
    for cluster in clusters:
        got: dict[str, list[dict]] = {}
        for key in ("isvc", "rev"):
            if (cluster, key) not in sections:
                problems.append(f"{region} {cluster}: nothing read ({key})")
                continue
            rc, text = sections[(cluster, key)]
            if rc and (NO_CRD in text or "No resources found" in text):
                got[key] = []
                continue
            try:
                if rc:
                    raise ValueError
                got[key] = _items(text)
            except ValueError:
                problems.append(f"{region} {cluster}: kubectl get {key} failed: {text.strip()[-200:]}")
        revs_by_isvc: dict[tuple[str, str], list[dict]] = {}
        for r in got.get("rev", []):
            r_row = _revision_row(r)
            isvc_name = r_row["isvc"]
            if not isvc_name and "-predictor-" in r_row["name"]:
                isvc_name = r_row["name"].split("-predictor-", 1)[0]
            if isvc_name:
                revs_by_isvc.setdefault((r_row["namespace"], isvc_name), []).append(r_row)

        for item in got.get("isvc", []):
            meta = item.get("metadata") or {}
            spec = item.get("spec") or {}
            st = item.get("status") or {}
            annotations = meta.get("annotations") or {}
            predictor = spec.get("predictor") or {}
            containers = predictor.get("containers") or []
            image = containers[0].get("image", "") if containers and isinstance(containers[0], dict) else ""
            ready, reason = _ready_condition(st)
            ns, name = meta.get("namespace", ""), meta.get("name", "")
            my_revs = sorted(
                revs_by_isvc.get((ns, name), []),
                key=lambda r: (r["generation"], r["name"]),
                reverse=True,
            )
            rows.append({
                "region": region,
                "cluster": cluster,
                "namespace": ns,
                "name": name,
                "ready": ready,
                "reason": reason,
                "url": st.get("url") or "",
                "image": image,
                "min_scale": annotations.get("autoscaling.knative.dev/minScale") or predictor.get("minReplicas"),
                "deployed_by": deployed_by(meta),
                "revisions": my_revs[:3],
            })
    return rows, problems


def _check(name: str, namespace: str) -> None:
    for what, value in (("name", name), ("namespace", namespace)):
        if not NAME_RE.fullmatch(value):
            raise ValueError(f"bad {what} {value!r}")


def get_command(name: str, namespace: str | None = None) -> str:
    namespace = namespace or k8s.settings.default_namespace
    _check(name, namespace)
    return f"out=$(kubectl get {ISVC} {name} -n {namespace} -o json 2>&1); echo '{MARK} obj' $?; printf '%s\\n' \"$out\""


def restart_patch(obj: dict, timestamp: str) -> dict:
    """Build a merge patch on `spec.predictor` that sets `RESTARTED_AT` on the predictor container to trigger a new Knative revision."""
    spec = obj.get("spec") or {}
    predictor = spec.get("predictor") or {}
    containers = predictor.get("containers") or []
    if containers and isinstance(containers[0], dict):
        c0 = dict(containers[0])
        env = [dict(e) for e in (c0.get("env") or []) if isinstance(e, dict) and e.get("name") != "RESTARTED_AT"]
        env.append({"name": "RESTARTED_AT", "value": timestamp})
        c0["env"] = env
        return {"spec": {"predictor": {"containers": [c0, *containers[1:]]}}}
    return {
        "metadata": {
            "annotations": {
                "serving.kserve.io/restartedAt": timestamp,
            }
        }
    }


def patch_command(name: str, namespace: str, patch: dict) -> str:
    _check(name, namespace)
    return f"kubectl patch {ISVC} {name} -n {namespace} --type merge -p {shlex.quote(json.dumps(patch, separators=(',', ':')))}"
