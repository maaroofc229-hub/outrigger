"""Argo workflows from a cluster: list them, show their pod steps, wait for one.

One remote script for every caller: a workflow by name, or the newest one whose name starts with a prefix, is not in an
exclude list and (`match`) carries a given parameter value (for a workflow that a caller started with an id parameter,
the id tells it apart from other workflows with the same prefix; a prefix alone also matches longer names). It is
watched until it finishes, or until a step is scheduled (`until`, matched on the node's display name), optionally
terminating it then. Pod nodes come back with their inputs, exit code and message; the last log lines of each pod when
asked. The marker prefix is a setting (see configure()). Standard library only.
"""
# ruff: noqa: E501 - the remote script below is sent as it is: its long lines stay as they were
from __future__ import annotations

import base64
import json
import re
import shlex
from typing import Any, Iterable, Optional

from . import request_log


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.marker_prefix = "__ARGO_WF"  # the output markers: {prefix}_BEGIN__ and {prefix}_END__


settings = Settings()
STEP_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MATCH_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*=[^,\s]+$")
LIST_COLUMNS = ("custom-columns=N:.metadata.name,P:.status.phase,S:.status.startedAt,F:.status.finishedAt,"
                "T:.spec.workflowTemplateRef.name")

NOT_FOUND_GRACE = 60  # seconds a named workflow may be missing (just submitted, API lag) before `wait` gives up

# python3 - MODE NS ARGS…  (show NAME… | wait NAME PREFIX EXCLUDE UNTIL TERMINATE TIMEOUT CONTAINER TAIL [GRACE [MATCH]])
# MATCH = KEY=VALUE: with PREFIX, only a workflow whose parameter KEY (spec.arguments, else a pod node's input) is VALUE
_WF_PY_TEMPLATE = r'''
import json, subprocess, sys, time
mode, ns = sys.argv[1], sys.argv[2]
def kc(*a):
    p = subprocess.run(["kubectl", "-n", ns, *a], capture_output=True, text=True)
    return p.returncode, p.stdout, p.stderr
def nodes_of(w):
    out = []
    for n in (w.get("status", {}).get("nodes") or {}).values():
        if n.get("type") != "Pod": continue
        out.append({"step": n.get("displayName"), "template": n.get("templateName") or (n.get("templateRef") or {}).get("name"),
                    "phase": n.get("phase"), "started": n.get("startedAt"), "finished": n.get("finishedAt"),
                    "exit": (n.get("outputs") or {}).get("exitCode"), "message": n.get("message", ""), "pod": n.get("id"),
                    "node": n.get("hostNodeName"), "inputs": {p["name"]: p.get("value") for p in (n.get("inputs") or {}).get("parameters", [])}})
    return sorted(out, key=lambda x: x["started"] or "")
def summary(name, w):
    s = (w or {}).get("status", {})
    return {"name": name, "phase": s.get("phase"), "message": s.get("message", ""), "started": s.get("startedAt"),
            "finished": s.get("finishedAt"), "template": ((w or {}).get("spec", {}).get("workflowTemplateRef") or {}).get("name"),
            "nodes": nodes_of(w or {})}
if mode == "show":
    out = []
    for name in sys.argv[3:]:
        rc, so, se = kc("get", "workflow", name, "-o", "json")
        out.append({"name": name, "error": se.strip()[:200]} if rc else summary(name, json.loads(so)))
else:
    name, prefix, exclude, until, terminate, timeout, container, tail = sys.argv[3:11]
    grace = int(sys.argv[11]) if len(sys.argv) > 11 else 60
    match = sys.argv[12] if len(sys.argv) > 12 else ""
    mkey, mval = match.split("=", 1) if match else ("", "")
    exclude, timeout, tail, terminate = set(x for x in exclude.split(",") if x), int(timeout), int(tail), terminate == "1"
    def param_of(w, key):
        for p in ((w.get("spec") or {}).get("arguments") or {}).get("parameters") or []:
            if p.get("name") == key and p.get("value") is not None: return str(p.get("value"))
        for n in nodes_of(w):
            if n["inputs"].get(key) is not None: return str(n["inputs"][key])
        return None
    t0, missing_since, not_found = time.time(), None, False
    while not name and time.time() - t0 < 300:
        _, so, _ = kc("get", "workflows", "--sort-by=.metadata.creationTimestamp", "-o", "name")
        names = [l.split("/")[-1] for l in so.split() if l.split("/")[-1].startswith(prefix) and l.split("/")[-1] not in exclude]
        if not match:
            name = names[-1] if names else ""
        for cand in reversed(names if match else []):
            rc, wo, _ = kc("get", "workflow", cand, "-o", "json")
            try:
                value = param_of(json.loads(wo), mkey) if not rc else None
            except ValueError:
                value = None
            if value == mval:
                name = cand; break
            if value is not None:
                exclude.add(cand)  # another site's or another upload's workflow: never this one
        if not name: time.sleep(3)
    print("watching", name or "(none appeared)", flush=True)
    seen, w, reached = set(), None, None
    while name and time.time() - t0 < timeout:
        rc, so, se = kc("get", "workflow", name, "-o", "json")
        if rc:
            print("get failed:", se.strip()[:200], flush=True)
            if "notfound" in se.lower().replace(" ", ""):
                missing_since = missing_since or time.time()
                if w is None and time.time() - missing_since >= grace:
                    not_found = True; print("not found for", grace, "s: giving up", flush=True); break
            else:
                missing_since = None
            time.sleep(5); continue
        missing_since = None
        w = json.loads(so)
        for n in nodes_of(w):
            key = (n["step"], n["phase"], (n["message"] or "")[:60])
            if key not in seen:
                seen.add(key); print(time.strftime("%H:%M:%S"), n["phase"], n["step"], (n["message"] or "")[:160], flush=True)
        if until and any((n["step"] or "").startswith(until) for n in nodes_of(w)):
            reached = until
            if terminate:
                kc("patch", "workflow", name, "--type", "merge", "-p", '{"spec":{"shutdown":"Terminate"}}')
                print(time.strftime("%H:%M:%S"), until, "scheduled: workflow terminated", flush=True)
            break
        if w.get("status", {}).get("phase") in ("Succeeded", "Failed", "Error"):
            break
        time.sleep(5)
    out = summary(name, w)
    out.update({"match": match or None, "until": until or None, "reached": reached, "terminated": bool(reached and terminate), "timed_out": time.time() - t0 >= timeout, "not_found": not_found, "logs": {}})
    for n in out["nodes"] if tail else []:
        if n.get("pod"):
            _, so, se = kc("logs", n["pod"], "-c", container, f"--tail={tail}")
            out["logs"][n["pod"]] = (so or se)[-6000:]
print("@BEGIN@"); print(json.dumps(out)); print("@END@")
'''


def configure(**values: object) -> None:
    """Set any of Settings' fields, then rebuild the markers and the script from them."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such argo_wf setting: {name}")
        setattr(settings, name, value)
    _apply()


def _apply() -> None:
    global BEGIN, END, WF_PY
    BEGIN, END = f"{settings.marker_prefix}_BEGIN__", f"{settings.marker_prefix}_END__"
    WF_PY = _WF_PY_TEMPLATE.replace("@BEGIN@", BEGIN).replace("@END@", END)


def remote_python(script: str, args: list[str]) -> str:
    """`python3 -c <script> args…` with the script base64-encoded (safe through any quoting): every small python
    that runs on a mgmt host (workflows, service smoke checks, templates)."""
    b64 = base64.b64encode(script.encode()).decode()
    return f'python3 -c "$(echo {b64} | base64 -d)" ' + " ".join(shlex.quote(a) for a in args)


def list_command(namespace: str) -> str:
    return (f"echo {BEGIN}; kubectl get workflows -n {shlex.quote(namespace)} -o {LIST_COLUMNS} --no-headers "
            f"--sort-by=.metadata.creationTimestamp; echo {END}")


def show_command(names: Iterable[str], namespace: str) -> str:
    return remote_python(WF_PY, ["show", namespace, *names])


def terminate_command(names: Iterable[str], namespace: str) -> str:
    """Argo graceful shutdown (not `kubectl delete workflow`). The same patch a run's `until` uses."""
    items = [n for n in names if n]
    if not items:
        raise ValueError("no workflow names to terminate")
    parts = [
        f"kubectl patch workflow {shlex.quote(n)} -n {shlex.quote(namespace)} "
        f'--type merge -p \'{{"spec":{{"shutdown":"Terminate"}}}}\''
        for n in items
    ]
    return " ; ".join(parts) + f" ; echo {BEGIN} ; echo done ; echo {END}"


def wait_command(namespace: str, name: str = "", *, prefix: str = "", exclude: Iterable[str] = (), until: Optional[str] = None,
                 terminate: bool = False, timeout: int = 3600, logs_container: str = "main", tail_lines: int = 40,
                 not_found_grace: int = NOT_FOUND_GRACE, match: str = "") -> str:
    """Wait for workflow `name`, or for the newest one starting with `prefix` that is not in `exclude` (and, with
    `match` = "KEY=VALUE", whose parameter KEY is VALUE); stop when it finishes or when a node whose name starts with
    `until` is scheduled (terminating the workflow if `terminate`).

    A prefix alone is not an identity: `app-full-x-foo` also matches `app-full-x-foo-bar`, and another run started meanwhile
    is just as new. So terminating a workflow found by prefix needs `match` (e.g. `id=<value>`).
    A workflow that kubectl reports NotFound for `not_found_grace` seconds (and was never seen) ends the wait at once
    with `not_found: true`, instead of retrying for the whole timeout."""
    if not name and not prefix:
        raise ValueError("a workflow name or a name prefix is needed")
    if until and not STEP_RE.match(until):
        raise ValueError(f"{until!r} is not a step name (e.g. enricher-ai)")
    if match and not MATCH_RE.match(match):
        raise ValueError(f"{match!r}: want KEY=VALUE, e.g. id=<uploadId>")
    if terminate and prefix and not name and not match:
        raise ValueError("terminating the newest workflow with a name prefix could stop another site's or upload's workflow: "
                         "give the parameter that identifies it (match KEY=VALUE, e.g. id=<uploadId>)")
    return remote_python(WF_PY, ["wait", namespace, name, prefix, ",".join(exclude), until or "", "1" if terminate else "0",
                                 str(int(timeout)), logs_container, str(int(tail_lines)), str(int(not_found_grace)), match])


_apply()


def between_markers(output: str) -> str:
    end = output.rfind(END)  # the echoed command line may carry the markers too: take the last pair
    start = output.rfind(BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        request_log.not_checked("the remote command's answer")
        raise ValueError("no workflow output markers found (remote command failed?)")
    return output[start + len(BEGIN):end].strip("\n")


def parse(output: str) -> Any:
    return json.loads(between_markers(output))


def parse_list(output: str) -> list[dict]:
    """Rows of list_command, oldest first: name, phase, started, finished, template (`<none>` where unset)."""
    rows = []
    for line in between_markers(output).splitlines():
        parts = line.split()
        if len(parts) >= 4:
            rows.append({"name": parts[0], "phase": parts[1], "started": parts[2], "finished": parts[3],
                         "template": parts[4] if len(parts) > 4 else ""})
    return rows


def first_input(result: dict, key: str) -> Optional[str]:
    """A parameter of the run, from the first pod node that has it (for a run started with an id parameter: `id`)."""
    return next((n["inputs"][key] for n in result.get("nodes") or [] if (n.get("inputs") or {}).get(key)), None)
