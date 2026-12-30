"""One step of an Argo WorkflowTemplate, run on its own as a single-step Workflow.

Rendered from a template in one cluster and submitted in another (a test cluster): the template's container as is
(command, args, env, resources, security context, mounts) with these substitutions: the image tag under test; for the
env vars that name a service or a place (`host_keys`), the target cluster's own template's values, so the run talks to
the target's services; explicit env overrides; the target's volume claims; optional sidecars and a command wrapper; and
no retries, so a failure shows at once. Everything else stays as the source template has it. The caller runs the submit
and the wait over a management host.

The marker prefixes, the label and annotation prefix, the default name prefix and the host suffixes that mark a host
name are settings (see configure()).

Standard library + PyYAML.
"""
# ruff: noqa: E501 - the remote probe script below is sent as it is: its long lines stay as they were
from __future__ import annotations

import base64
import json
import re
import shlex
from typing import Any, Iterable, Optional

import yaml

from . import request_log


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.marker_prefix = "__ARGO_STEP"  # the markers of submit and the check: {prefix}_BEGIN__ / _END__
        self.check_marker_prefix = "__STEP_CHECK"  # the markers of the check's probe: {prefix}_BEGIN__ / _END__
        self.label_prefix = "step"  # labels {prefix}/step and {prefix}/tag, annotation {prefix}/image
        self.name_prefix = "step"  # generateName: {name_prefix}-{tag}-
        self.host_suffixes: tuple = ("svc", "internal")  # a host name ends in one of these (and so is host-like)


settings = Settings()
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
PARAM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@=,+-]*$")
_HOSTLIKE = None  # built by _apply()


def step_template(workflow_template: dict, name: Optional[str] = None) -> dict:
    """The container template of a WorkflowTemplate manifest: the one called `name`, else the first."""
    for t in (workflow_template.get("spec") or {}).get("templates") or []:
        if t.get("container") and (name is None or t.get("name") == name):
            return t
    raise ValueError(f"no container template{f' named {name!r}' if name else ''} in the WorkflowTemplate")


def env_map(template: dict) -> dict[str, Any]:
    return {e["name"]: e for e in (template.get("container") or {}).get("env", []) if e.get("name")}


def image_repo(image: str) -> str:
    return image.rsplit(":", 1)[0] if ":" in image.rsplit("/", 1)[-1] else image


def host_like_keys(source: dict, target: dict) -> list[str]:
    """Env vars both templates set to different, host-looking values (a URL, a host name with a host suffix, host:port): the default
    `host_keys` when the caller gives none."""
    s, t = env_map(source), env_map(target)
    return sorted(k for k in s if k in t and "value" in s[k] and "value" in t[k] and s[k]["value"] != t[k]["value"]
                  and (_HOSTLIKE.search(str(s[k]["value"])) or _HOSTLIKE.search(str(t[k]["value"]))))


def merged_env(source: dict, target: dict, host_keys: Iterable[str], overrides: Optional[dict[str, str]] = None) -> tuple[list[dict], list[str]]:
    """Source's env with the target's values for host_keys and explicit overrides (added when the source lacks the
    variable); returns (env list, change notes). A host var the target lacks keeps the source value, reported."""
    s_env, t_env, notes, out = env_map(source), env_map(target), [], []
    overrides, host_keys = overrides or {}, set(host_keys)
    for name, e in s_env.items():
        entry = dict(e)
        if name in overrides:
            entry = {"name": name, "value": overrides[name]}
            notes.append(f"{name}: override -> {overrides[name]}")
        elif name in host_keys:
            if name in t_env and "value" in t_env[name]:
                if t_env[name]["value"] != e.get("value"):
                    notes.append(f"{name}: {e.get('value')} -> {t_env[name]['value']}")
                entry = {"name": name, "value": t_env[name]["value"]}
            else:
                notes.append(f"{name}: target has no value, keeping {e.get('value')!r} (may not resolve there)")
        out.append(entry)
    for name, value in overrides.items():
        if name not in s_env:
            out.append({"name": name, "value": value})
            notes.append(f"{name}: added -> {value}")
    return out, notes


def set_env(container: dict, values: dict[str, str]) -> None:
    """Replace or add env vars on a container (used by sidecar helpers to point the main container at them)."""
    container["env"] = [e for e in container.get("env", []) if e.get("name") not in values] + [{"name": k, "value": v} for k, v in values.items()]


def render(source_wt: dict, target_wt: dict, *, tag: str, params: dict[str, str], volumes: dict[str, str],
           namespace: str, host_keys: Optional[Iterable[str]] = None, template_name: Optional[str] = None,
           env_overrides: Optional[dict[str, str]] = None, sidecars: Optional[list[dict]] = None,
           command: Optional[list[str]] = None, extra_env: Optional[dict[str, str]] = None, deadline: Optional[int] = None,
           name_prefix: Optional[str] = None, labels: Optional[dict[str, str]] = None, annotations: Optional[dict[str, str]] = None,
           pull_secret: Optional[str] = "image-pull-secret", ttl_seconds: int = 6 * 3600) -> tuple[dict, list[str]]:
    """The Workflow document and the env change notes.

    params: the template's input parameters (name -> value). volumes: mount name -> PersistentVolumeClaim in the target.
    host_keys: None = host_like_keys(source, target). extra_env: applied last (sidecar wiring). command: replaces the
    container command (e.g. a wait-for-sidecar wrapper around it); args are kept."""
    if not TAG_RE.match(tag):
        raise ValueError(f"{tag!r} is not a valid image tag")
    for k, v in params.items():
        if not PARAM_RE.match(k) or not PARAM_RE.match(str(v)):
            raise ValueError(f"parameter {k}={v!r}: letters, digits and . _ : / @ = , + - only")
    for mount, claim in volumes.items():
        if not NAME_RE.match(claim):
            raise ValueError(f"{claim!r} is not a valid volume claim")
    src_t, tgt_t = step_template(source_wt, template_name), step_template(target_wt, template_name)
    keys = list(host_keys) if host_keys is not None else host_like_keys(src_t, tgt_t)
    container = json.loads(json.dumps(src_t["container"]))
    container["image"] = f"{image_repo(container['image'])}:{tag}"
    container["imagePullPolicy"] = "IfNotPresent"
    container["env"], notes = merged_env(src_t, tgt_t, keys, env_overrides)
    if extra_env:
        set_env(container, extra_env)
    if command:
        container["command"] = command
    mounted = {m.get("name") for m in container.get("volumeMounts") or []}
    missing = sorted(mounted - set(volumes))
    if missing:
        raise ValueError(f"no claim given for mount(s) {', '.join(missing)}: --volume NAME=CLAIM")
    declared = {x.get("name"): x for x in (src_t.get("inputs") or {}).get("parameters", [])}
    unknown = sorted(set(params) - set(declared)) if declared else []
    if unknown:
        raise ValueError(f"the template has no parameter(s) {', '.join(unknown)} (it takes: {', '.join(declared)})")
    absent = sorted(n for n, x in declared.items() if n not in params and "value" not in x and "default" not in x)
    if absent:
        raise ValueError(f"parameter(s) without a value: {', '.join(absent)} (-p NAME=VALUE)")
    step = {"name": "step", "inputs": src_t.get("inputs") or {}, "container": container, "retryStrategy": {"limit": 0},
            "activeDeadlineSeconds": deadline or src_t.get("activeDeadlineSeconds") or 5400, **({"sidecars": sidecars} if sidecars else {})}
    short_tag = re.sub(r"[^a-z0-9]", "-", tag.lower())[:20].strip("-")
    workflow = {
        "apiVersion": "argoproj.io/v1alpha1",
        "kind": "Workflow",
        "metadata": {
            "generateName": f"{name_prefix or settings.name_prefix}-{short_tag}-",
            "namespace": namespace,
            "labels": {f"{settings.label_prefix}/step": "true", f"{settings.label_prefix}/tag": short_tag, **(labels or {})},
            "annotations": {f"{settings.label_prefix}/image": container["image"], **(annotations or {})},
        },
        "spec": {
            "entrypoint": "step",
            "arguments": {"parameters": [{"name": k, "value": str(v)} for k, v in params.items()]},
            **({"imagePullSecrets": [{"name": pull_secret}]} if pull_secret else {}),
            "volumes": [{"name": m, "persistentVolumeClaim": {"claimName": c}} for m, c in volumes.items()],
            "ttlStrategy": {"secondsAfterCompletion": ttl_seconds},
            "templates": [step],
        },
    }
    return workflow, notes


def submit_command(workflow: dict) -> str:
    """`kubectl create -f -` with the Workflow as base64 (safe through sudo su -c quoting); the name between markers."""
    b64 = base64.b64encode(yaml.safe_dump(workflow, sort_keys=False).encode()).decode()
    ns = shlex.quote(workflow["metadata"]["namespace"])
    return f"echo {BEGIN}; echo {b64} | base64 -d | kubectl create -n {ns} -f - -o name 2>&1; echo {END}"


def between_markers(output: str) -> str:
    end = output.rfind(END)
    start = output.rfind(BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        request_log.not_checked("the remote command's answer")
        raise ValueError("no step markers found (remote command failed?)")
    return output[start + len(BEGIN):end].strip("\n")


def created_name(output: str) -> str:
    """The workflow name from `kubectl create -o name` (workflow.argoproj.io/<name>)."""
    text = between_markers(output)
    m = re.search(r"workflow\.argoproj\.io/([a-z0-9-]+)", text)
    if not m:
        raise ValueError(f"kubectl create did not return a workflow name: {text[:300]}")
    return m.group(1)


# --- check: what a step needs, read-only ---------------------------------------------------

DEFAULT_PORTS = {"http": 80, "https": 443, "nats": 4222, "redis": 6379, "rediss": 6380, "kafka": 9092}


def endpoints(template: dict) -> list[dict]:
    """Every host the step's env names, as {key, host, port}: URLs (port from the scheme when absent), host:port lists
    (Kafka bootstrap), bare names with a host suffix (port from a sibling <PREFIX>_PORT var, else DNS only: port None; statsd,
    being UDP, DNS only too)."""
    env = {k: str(e["value"]) for k, e in env_map(template).items() if "value" in e}
    out = []
    for key, value in sorted(env.items()):
        if not _HOSTLIKE.search(value):
            continue
        for part in (p.strip() for p in value.split(",") if p.strip()):
            m = re.match(r"^(?:(?P<scheme>[a-z][a-z0-9+.-]*)://)?(?P<host>[A-Za-z0-9.-]+)(?::(?P<port>\d{1,5}))?(?:/.*)?$", part)
            if not m or "." not in m["host"] and not m["scheme"] and not m["port"]:
                continue  # a path such as /filestore/solr, or a word
            port = int(m["port"]) if m["port"] else DEFAULT_PORTS.get(m["scheme"] or "")
            udp = "STATSD" in key or port == 8125  # a TCP connect proves nothing: DNS only
            if udp:
                port = None
            elif port is None:
                sibling = env.get(re.sub(r"_(HOST|URL|ADDR|ADDRESS)$", "", key) + "_PORT", "")
                port = int(sibling) if sibling.isdigit() else None
            out.append({"key": key, "host": m["host"], "port": port})
    return out


def secrets_of(workflow_template: dict, template: dict) -> list[str]:
    """Secrets the step reads: env secretKeyRef, envFrom secretRef, imagePullSecrets (spec and template level)."""
    c = template.get("container") or {}
    names = {e["valueFrom"]["secretKeyRef"]["name"] for e in c.get("env", []) if (e.get("valueFrom") or {}).get("secretKeyRef")}
    names |= {e["secretRef"]["name"] for e in c.get("envFrom", []) if e.get("secretRef")}
    for holder in ((workflow_template.get("spec") or {}), template):
        names |= {s["name"] for s in holder.get("imagePullSecrets") or [] if s.get("name")}
    return sorted(names)


# Runs inside the namespace (the PVC helper pod: python3): resolve and connect to each endpoint, list each path (a
# directory: its entries; a file: its name and size; empty either way = not ready).
_PROBE_PY_TEMPLATE = r'''
import json, os, socket, sys
eps, paths = json.loads(sys.argv[1]), json.loads(sys.argv[2])
rows = []
for e in eps:
    r = dict(e)
    try:
        r["ip"] = socket.gethostbyname(e["host"])
        if e.get("port"):
            socket.create_connection((e["host"], e["port"]), 5).close()
        r["ok"] = True
    except Exception as x:
        r["ok"], r["error"] = False, f"{type(x).__name__}: {x}"[:160]
    rows.append(r)
listing = {}
for p in paths:
    try:
        if os.path.isfile(p):
            listing[p] = {"files": [f"{os.path.basename(p)} ({os.path.getsize(p)} bytes)"], "dirs": []} if os.path.getsize(p) else {"files": [], "dirs": []}
            continue
        names = sorted(os.listdir(p))
        listing[p] = {"files": [n for n in names if os.path.isfile(os.path.join(p, n))][:50], "dirs": [n for n in names if os.path.isdir(os.path.join(p, n))][:50]}
    except Exception as x:
        listing[p] = {"error": f"{type(x).__name__}: {x}"[:160]}
print("@CHECK_BEGIN@"); print(json.dumps({"endpoints": rows, "paths": listing})); print("@CHECK_END@")
'''


def configure(**values: object) -> None:
    """Set any of Settings' fields, then rebuild the markers, the host pattern and the probe from them."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such argo_step setting: {name}")
        setattr(settings, name, value)
    _apply()


def _apply() -> None:
    global BEGIN, END, CHECK_BEGIN, CHECK_END, _HOSTLIKE, PROBE_PY
    BEGIN, END = f"{settings.marker_prefix}_BEGIN__", f"{settings.marker_prefix}_END__"
    CHECK_BEGIN = f"{settings.check_marker_prefix}_BEGIN__"
    CHECK_END = f"{settings.check_marker_prefix}_END__"
    suffixes = "".join(rf"\.{re.escape(s)}\b|" for s in settings.host_suffixes)
    _HOSTLIKE = re.compile(rf"://|{suffixes}^[a-z0-9.-]+:\d{{2,5}}(,|$)")
    PROBE_PY = _PROBE_PY_TEMPLATE.replace("@CHECK_BEGIN@", CHECK_BEGIN).replace("@CHECK_END@", CHECK_END)


def probe_script(eps: list[dict], paths: list[str]) -> str:
    b64 = base64.b64encode(PROBE_PY.encode()).decode()
    return f'python3 -c "$(echo {b64} | base64 -d)" {shlex.quote(json.dumps(eps))} {shlex.quote(json.dumps(paths))}'


def check_command(namespace: str, claims: list[str], secrets: list[str], probe: Optional[str] = None) -> str:
    """One mgmt-host hop: each claim's phase, which secrets exist, then (when given, with a claim) the probe in the
    first claim's read-only helper pod, which sits in the namespace and so resolves names as the step would."""
    from . import pvc

    ns = shlex.quote(namespace)
    parts = [f"echo CHECK_PVC {shlex.quote(c)} $(kubectl -n {ns} get pvc {shlex.quote(c)} -o jsonpath='{{.status.phase}}' 2>&1)" for c in claims]
    if secrets:
        parts.append(f"echo CHECK_SECRETS $(kubectl -n {ns} get secret {' '.join(shlex.quote(s) for s in secrets)} -o name 2>&1 | tr '\\n' ' ')")
    if probe and claims:
        parts.append(pvc.exec_command(claims[0], namespace, probe, read_only=True))
    return "; ".join(parts) or "true"


def parse_check(output: str) -> dict:
    facts: dict[str, Any] = {"claims": {}, "secrets": []}
    for line in output.splitlines():
        if line.startswith("CHECK_PVC "):
            _, name, *state = line.split(" ")
            facts["claims"][name] = " ".join(state).strip()
        elif line.startswith("CHECK_SECRETS "):
            facts["secrets"] = [s.split("/", 1)[-1] for s in line.split()[1:] if s.startswith("secret/")]
    end = output.rfind(CHECK_END)
    start = output.rfind(CHECK_BEGIN, 0, end) if end >= 0 else -1
    if start >= 0:
        facts.update(json.loads(output[start + len(CHECK_BEGIN):end]))
    return facts


def check_rows(facts: dict, claims: list[str], secrets: list[str], paths: list[str], optional: Iterable[str] = ()) -> list[dict]:
    """{ok: True | False | None (warning), what, detail} for each requirement, in the order they matter. Hosts of the
    `optional` env vars that fail are warnings (the step runs without them)."""
    optional = set(optional)
    rows = []
    for c in claims:
        state = facts["claims"].get(c, "")
        rows.append({"ok": state == "Bound", "what": "pvc", "detail": f"{c}: {state or 'not found'}"})
    for s in secrets:
        rows.append({"ok": s in facts["secrets"], "what": "secret", "detail": s})
    for e in facts.get("endpoints", []):
        where = f"{e['host']}:{e['port']}" if e.get("port") else f"{e['host']} (dns only)"
        ok = e["ok"] or (None if e["key"] in optional else False)
        rows.append({"ok": ok, "what": "host", "detail": f"{e['key']} {where}" + (f": {e['error']}" if not e["ok"] else "") + (" (optional)" if ok is None else "")})
    for p in paths:
        got = (facts.get("paths") or {}).get(p)
        if got is None:
            rows.append({"ok": False, "what": "path", "detail": f"{p}: not checked (no helper pod output)"})
        elif "error" in got:
            rows.append({"ok": False, "what": "path", "detail": f"{p}: {got['error']}"})
        else:
            rows.append({"ok": bool(got["files"] or got["dirs"]), "what": "path", "detail": f"{p}: " + (", ".join(got["files"] + [d + "/" for d in got["dirs"]])[:200] or "empty")})
    return rows


_apply()
