"""Spark jobs of the spark-operator (ScheduledSparkApplication, SparkApplication) in a set of clusters.

They are applied outside the services' Helm releases (pilot ai02's user-imp-segregator-scheduled-v2 was put there
by hand with kubectl), so `k8s inspect` / `k8s inventory` don't show them. One hop per cluster group reads both kinds as
JSON from every cluster; the rows say how each job was deployed, what credentials it uses and how its last runs went.
"""
from __future__ import annotations

import json
import re
import shlex
from datetime import datetime, timezone

from . import k8s

SSA = "scheduledsparkapplications.sparkoperator.k8s.io"
SA = "sparkapplications.sparkoperator.k8s.io"
MARK = "@@@"
NO_CRD = "doesn't have a resource type"  # kubectl's error on a cluster without the operator
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
CRED_KEY_RE = re.compile(r"keyfile|service\.account|credential", re.I)
RUNS = 5


def read_command(clusters: list[tuple[str, ...]]) -> str:
    """One hop: per (name, OS user[, GKE cluster]) `### name`, then `@@@ ssa RC` + JSON and `@@@ sa RC` + JSON.
    A kind kubectl can't read prints its error after the RC line, so a failure never reads as no jobs."""
    script = "; ".join(
        f"out=$(kubectl get {kind} -A -o json --request-timeout={k8s.FIND_REQUEST_TIMEOUT} 2>&1); echo '{MARK} {tag}' $?; printf '%s\\n' \"$out\""  # noqa: E501
        for tag, kind in (("ssa", SSA), ("sa", SA))
    )
    return k8s._as_user_loop(clusters, script)


def _sections(output: str) -> dict[tuple[str, str], tuple[int, str]]:
    """(cluster, ssa|sa) -> (kubectl exit, its output)."""
    out: dict[tuple[str, str], tuple[int, str]] = {}
    cluster, key, rc, buf = None, None, 0, []

    def flush() -> None:
        if cluster and key:
            out[(cluster, key)] = (rc, "\n".join(buf))

    for line in output.splitlines():
        if line.startswith("### "):
            flush()
            cluster, key, buf = line.split()[1], None, []
        elif line.startswith(MARK + " ") and cluster:
            flush()
            parts = line.split()
            key, rc, buf = parts[1], int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else 1, []
        elif key:
            buf.append(line)
    flush()
    return out


def _ts(value: str | None) -> datetime | None:
    try:
        return datetime.strptime(value or "", "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def deployed_by(meta: dict) -> str:
    """helm:RELEASE | flux:NAME | kubectl (by hand: last-applied annotation, no owner) | unknown."""
    labels, notes = meta.get("labels") or {}, meta.get("annotations") or {}
    for key in ("helm.toolkit.fluxcd.io/name", "kustomize.toolkit.fluxcd.io/name"):
        if labels.get(key):
            ns = labels.get(key.rsplit("/", 1)[0] + "/namespace")
            return f"flux:{ns}/{labels[key]}" if ns else f"flux:{labels[key]}"
    if notes.get("meta.helm.sh/release-name") or labels.get("app.kubernetes.io/managed-by") == "Helm":
        return f"helm:{notes.get('meta.helm.sh/release-name') or labels.get('release') or '?'}"
    if "kubectl.kubernetes.io/last-applied-configuration" in notes:
        return "kubectl"
    return "unknown"


def credentials(spec: dict) -> dict:
    """What a Spark application spec authenticates with: keyfile settings in sparkConf/hadoopConf,
    GOOGLE_APPLICATION_CREDENTIALS, mounted secrets, and keyfile paths no secret is mounted over (baked in the image)."""
    conf = {**(spec.get("sparkConf") or {}), **(spec.get("hadoopConf") or {})}
    keyfiles = {k: v for k, v in conf.items() if CRED_KEY_RE.search(k)}
    env, secrets, mounts = {}, [], []
    secret_volumes = {v["name"]: (v.get("secret") or {}).get("secretName") for v in spec.get("volumes") or [] if v.get("secret")}
    for role in ("driver", "executor"):
        pod = spec.get(role) or {}
        for e in pod.get("env") or []:
            if e.get("name") == "GOOGLE_APPLICATION_CREDENTIALS":
                env[role] = e.get("value") or json.dumps(e.get("valueFrom"))
        if (pod.get("envVars") or {}).get("GOOGLE_APPLICATION_CREDENTIALS"):
            env[role] = pod["envVars"]["GOOGLE_APPLICATION_CREDENTIALS"]
        for s in pod.get("secrets") or []:
            secrets.append(f"{role}:{s.get('name')}->{s.get('path')} ({s.get('secretType', 'Generic')})")
            mounts.append(s.get("path") or "")
        for m in pod.get("volumeMounts") or []:
            if m.get("name") in secret_volumes:
                secrets.append(f"{role}:{secret_volumes[m['name']]}->{m.get('mountPath')}")
                mounts.append(m.get("mountPath") or "")
    paths = [v for v in [*keyfiles.values(), *env.values()] if isinstance(v, str) and v.startswith("/")]
    baked = sorted({p for p in paths if not any(m and p.startswith(m.rstrip("/") + "/") for m in mounts)})
    return {"keyfile_conf": keyfiles, "google_application_credentials": env, "secrets": secrets, "baked_in": baked}


def _image(spec: dict) -> str:
    return spec.get("image") or (spec.get("driver") or {}).get("image") or ""


def _run(app: dict) -> dict:
    st = app.get("status") or {}
    start = _ts(app["metadata"].get("creationTimestamp"))  # the schedule's start; submission times move with each retry
    end = _ts(st.get("terminationTime"))
    return {"name": app["metadata"]["name"], "state": (st.get("applicationState") or {}).get("state") or "",
            "started": start.strftime("%Y-%m-%dT%H:%M:%SZ") if start else "",
            "duration_s": int((end - start).total_seconds()) if start and end else None}


def _items(text: str) -> list[dict]:
    return json.JSONDecoder().raw_decode(text[text.index("{"):])[0].get("items", [])  # ignore what follows the JSON


def parse(output: str, region: str, clusters: list[str], runs: int = RUNS) -> tuple[list[dict], list[str]]:
    """(one row per ScheduledSparkApplication + one per SparkApplication no schedule owns, problems).
    A cluster without the operator's CRDs has no jobs; any other kubectl error, or a cluster that gave nothing,
    is a problem."""
    sections = _sections(output)
    rows: list[dict] = []
    problems: list[str] = []
    for cluster in clusters:
        got: dict[str, list[dict]] = {}
        for key in ("ssa", "sa"):
            if (cluster, key) not in sections:
                problems.append(f"{region} {cluster}: nothing read ({key})")
                continue
            rc, text = sections[(cluster, key)]
            if rc and NO_CRD in text:
                got[key] = []
                continue
            try:
                if rc:
                    raise ValueError
                got[key] = _items(text)
            except ValueError:
                problems.append(f"{region} {cluster}: kubectl get {key} failed: {text.strip()[-200:]}")
        apps = got.get("sa", [])
        owned: dict[tuple[str, str], list[dict]] = {}
        for a in apps:
            owner = next((o for o in a["metadata"].get("ownerReferences") or [] if o.get("kind") == "ScheduledSparkApplication"), None)
            if owner:
                owned.setdefault((a["metadata"]["namespace"], owner["name"]), []).append(a)
        for s in got.get("ssa", []):
            meta, spec, st = s["metadata"], s.get("spec") or {}, s.get("status") or {}
            template = spec.get("template") or {}
            mine = sorted(owned.pop((meta["namespace"], meta["name"]), []), key=lambda a: a["metadata"].get("creationTimestamp", ""), reverse=True)  # noqa: E501
            rows.append({
                "region": region, "cluster": cluster, "namespace": meta["namespace"], "name": meta["name"], "kind": "ScheduledSparkApplication",  # noqa: E501
                "schedule": spec.get("schedule", ""), "suspended": bool(spec.get("suspend")), "concurrency": spec.get("concurrencyPolicy", ""),  # noqa: E501
                "image": _image(template), "service_account": (template.get("driver") or {}).get("serviceAccount", ""),
                "deployed_by": deployed_by(meta), "credentials": credentials(template),
                "schedule_state": st.get("scheduleState", ""), "last_run": st.get("lastRun", ""), "next_run": st.get("nextRun", ""),
                "runs": [_run(a) for a in mine[:runs]],
            })
        for (ns, owner), left in owned.items():  # runs whose schedule is gone
            problems.append(f"{region} {cluster}: {len(left)} SparkApplication(s) of a missing schedule {ns}/{owner}")
        for a in apps:
            meta = a["metadata"]
            if any(o.get("kind") == "ScheduledSparkApplication" for o in meta.get("ownerReferences") or []):
                continue
            spec = a.get("spec") or {}
            rows.append({
                "region": region, "cluster": cluster, "namespace": meta["namespace"], "name": meta["name"], "kind": "SparkApplication",
                "schedule": "", "suspended": False, "concurrency": "", "image": _image(spec),
                "service_account": (spec.get("driver") or {}).get("serviceAccount", ""), "deployed_by": deployed_by(meta),
                "credentials": credentials(spec), "schedule_state": "", "last_run": "", "next_run": "", "runs": [_run(a)],
            })
    return rows, problems


def outside_helm(row: dict) -> bool:
    return not row["deployed_by"].startswith(("helm:", "flux:"))


# ---- writes: one ScheduledSparkApplication, its YAML saved first ----------------------------------------

def _check(name: str, namespace: str) -> None:
    for what, value in (("name", name), ("namespace", namespace)):
        if not NAME_RE.fullmatch(value):
            raise ValueError(f"bad {what} {value!r}")


def get_command(name: str, namespace: str) -> str:
    """The ScheduledSparkApplication as JSON, after a `@@@ obj RC` line (RC = kubectl's exit)."""
    _check(name, namespace)
    return f"out=$(kubectl get {SSA} {name} -n {namespace} -o json 2>&1); echo '{MARK} obj' $?; printf '%s\\n' \"$out\""


def parse_get(output: str) -> dict:
    """The object get_command printed; ValueError with kubectl's message when it couldn't be read."""
    lines = output.splitlines()
    at = next((i for i, line in enumerate(lines) if line.startswith(f"{MARK} obj")), None)
    if at is None:
        raise ValueError(output.strip()[-300:] or "no output")
    text = "\n".join(lines[at + 1:])
    if lines[at].split()[-1] != "0":
        raise ValueError(text.strip()[-300:])
    return json.loads(text[text.index("{"):])


def suspend_patch(suspend: bool) -> dict:
    return {"spec": {"suspend": suspend}}


def image_patch(template: dict, image: str) -> dict:
    """Merge patch setting the image wherever the template names one (spec.image, driver.image, executor.image)."""
    patch: dict = {"image": image}
    for role in ("driver", "executor"):
        if (template.get(role) or {}).get("image"):
            patch[role] = {"image": image}
    return {"spec": {"template": patch}}


def patch_command(name: str, namespace: str, patch: dict) -> str:
    _check(name, namespace)
    return f"kubectl patch {SSA} {name} -n {namespace} --type merge -p {shlex.quote(json.dumps(patch, separators=(',', ':')))}"
