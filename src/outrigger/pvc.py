"""Shell access to a Kubernetes PersistentVolumeClaim through a small helper pod.

The commands here build a pod that mounts the PVC at MOUNT (read-only for ls / cat, read-write for write / exec), then
run a command inside it with `kubectl exec`. The caller runs them on a cluster's management host (k8s.py's commands).
The pod runs as uid POD_UID, so the files it writes match those written by other pods of the same uid, and it deletes
itself after POD_TTL_SECONDS.

Paths may be relative to the PVC root, or use MOUNT or one of the settings' mount_aliases (other paths the same PVC is
mounted at in other pods).

The names that differ per user (markers, pod and label names, the default PVC and the diff presets) are settings: see
configure().
"""
from __future__ import annotations

import base64
import json
import re
import shlex

from typing import Any

from . import k8s, request_log

DEFAULT_PVC = ""  # set by configure(default_pvc=...)
MOUNT = "/data"
IMAGE = "python:3.12-slim"  # coreutils (ls --full-time) + python3 for the scripts run in the pod
POD_UID = 1000  # the uid the helper pod runs as: owner of the files it writes
POD_TTL_SECONDS = 3600
DEFAULT_MEMORY = "256Mi"  # the helper pod's limit; a big `cp -a` can be OOM-killed at it: pass a bigger memory
MAX_MEMORY_MI = 8 * 1024
MAX_WRITE_BYTES = 256 * 1024  # content travels inside the ssh command line


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.marker_prefix = "__PVC"  # the output markers: {prefix}_BEGIN__, {prefix}_CP_BEGIN__, ...
        self.name_prefix = "pvc"  # helper pod names, their label and the stage directories: {prefix}-...
        self.temp_suffix = ".tmp"  # a file written atomically is first staged at {target}{temp_suffix}
        self.mount_aliases: tuple = ()  # other paths the same PVC is mounted at (besides MOUNT)
        self.default_pvc = ""  # the PVC a command uses when none is given
        self.diff_presets: dict[str, dict[str, Any]] = {}  # named rules for `diff`: {name: {pair_ext, pair_key, ignore, ...}}, passed to diff_script's arguments  # noqa: E501


settings = Settings()


def configure(**values: Any) -> None:
    """Set any of Settings' fields, then rebuild the markers, names and presets from them."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such pvc setting: {name}")
        setattr(settings, name, value)
    _apply()


def _apply() -> None:
    global BEGIN, END, CP_BEGIN, CP_END, DIFF_BEGIN, DIFF_END, LS_BEGIN, LS_END, DIFF_PY, DEFAULT_PVC, DIFF_PRESETS
    p = settings.marker_prefix
    BEGIN, END = f"{p}_BEGIN__", f"{p}_END__"
    CP_BEGIN, CP_END = f"{p}_CP_BEGIN__", f"{p}_CP_END__"
    DIFF_BEGIN, DIFF_END = f"{p}_DIFF_BEGIN__", f"{p}_DIFF_END__"
    LS_BEGIN, LS_END = f"{p}_LS_BEGIN__", f"{p}_LS_END__"
    DIFF_PY = _DIFF_PY_TEMPLATE.replace("@DIFF_BEGIN@", DIFF_BEGIN).replace("@DIFF_END@", DIFF_END)
    DEFAULT_PVC = settings.default_pvc
    DIFF_PRESETS = settings.diff_presets


def memory_limit(memory: str | None) -> str:
    """A memory limit for the helper pod, as Kubernetes writes it (512Mi, 2Gi); None = DEFAULT_MEMORY."""
    m = re.fullmatch(r"\s*(\d+)\s*([MG])i?\s*", memory or DEFAULT_MEMORY, re.I)
    if not m or int(m.group(1)) == 0:
        raise ValueError(f"{memory!r}: give a size like 512Mi or 2Gi")
    n, unit = int(m.group(1)), m.group(2).upper()
    if n * (1024 if unit == "G" else 1) > MAX_MEMORY_MI:
        raise ValueError(f"{memory}: at most {MAX_MEMORY_MI // 1024}Gi")
    return f"{n}{unit}i"


def pod_name(pvc: str, read_only: bool = False, memory: str | None = None) -> str:
    """Helper pod name: one per PVC and mode, so a read-only pod never gets reused for writes, and one per memory
    limit other than the default, so a bigger pod never replaces one another session is using."""
    slug = re.sub(r"[^a-z0-9-]+", "-", pvc.lower()).strip("-")
    mem = memory_limit(memory)
    suffix = ("" if mem == DEFAULT_MEMORY else f"-{mem.lower()}") + ("-ro" if read_only else "")
    return f"{settings.name_prefix}-{slug}"[: 63 - len(suffix)].rstrip("-") + suffix


def pvc_path(path: str) -> str:
    """Absolute path inside the helper pod for a PVC path: relative, or under MOUNT or a mount alias."""
    p = path.strip() or "."
    for root in (MOUNT, *settings.mount_aliases):
        if p == root or p.startswith(root + "/"):
            p = p[len(root):]
            break
    else:
        if p.startswith("/"):
            raise ValueError(f"{path} is not on the PVC; give a path relative to its root or under {', '.join((MOUNT, *settings.mount_aliases))}")  # noqa: E501
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"{path}: '..' is not allowed")
    return "/".join([MOUNT, *parts])


def pod_manifest(pvc: str, namespace: str, read_only: bool = False, memory: str | None = None) -> dict:
    mem = memory_limit(memory)
    # The default pod requests little; a bigger one requests what it may use, so the node has it for the copy.
    request = "32Mi" if mem == DEFAULT_MEMORY else mem
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": pod_name(pvc, read_only, memory), "namespace": namespace, "labels": {"app": f"{settings.name_prefix}-shell"}},
        "spec": {
            "restartPolicy": "Never",
            "activeDeadlineSeconds": POD_TTL_SECONDS,
            "securityContext": {"runAsUser": POD_UID, "runAsGroup": POD_UID},
            "containers": [
                {
                    "name": "shell",
                    "image": IMAGE,
                    "command": ["sleep", str(POD_TTL_SECONDS)],
                    "workingDir": MOUNT,
                    "volumeMounts": [{"name": "pvc", "mountPath": MOUNT, "readOnly": read_only}],
                    "resources": {"requests": {"cpu": "10m", "memory": request}, "limits": {"memory": mem}},
                }
            ],
            "volumes": [{"name": "pvc", "persistentVolumeClaim": {"claimName": pvc, "readOnly": read_only}}],
        },
    }


def ensure_pod_command(pvc: str, namespace: str, read_only: bool = False, memory: str | None = None) -> str:
    """Reuse the helper pod if Running, else (re)create it; then wait until Ready."""
    pod, ns = shlex.quote(pod_name(pvc, read_only, memory)), shlex.quote(namespace)
    manifest = shlex.quote(json.dumps(pod_manifest(pvc, namespace, read_only, memory)))
    return (
        f"if [ \"$(kubectl get pod {pod} -n {ns} -o jsonpath='{{.status.phase}}' 2>/dev/null)\" != Running ]; then "
        f"kubectl delete pod {pod} -n {ns} --ignore-not-found --wait=true >/dev/null && "
        f"printf '%s' {manifest} | kubectl apply -f - >/dev/null; fi && "
        f"kubectl wait --for=condition=Ready pod/{pod} -n {ns} --timeout=180s >/dev/null"
    )


def exec_command(pvc: str, namespace: str, script: str, read_only: bool = False, memory: str | None = None) -> str:
    """Ensure the helper pod (read-only mount if `read_only`, `memory` limit), then run `script` with sh in it
    (cwd = PVC root)."""
    pod, ns = shlex.quote(pod_name(pvc, read_only, memory)), shlex.quote(namespace)
    return f"{ensure_pod_command(pvc, namespace, read_only, memory)} && kubectl exec -n {ns} {pod} -- sh -c {shlex.quote(script)}"


def delete_pod_command(pvc: str, namespace: str, memory: str | None = None) -> str:
    """Delete both helper pods (read-write and read-only) for the PVC, of the default size or of `memory`."""
    pods = " ".join(shlex.quote(pod_name(pvc, ro, memory)) for ro in (False, True))
    return f"kubectl delete pod {pods} -n {shlex.quote(namespace)} --ignore-not-found"


def ls_script(path: str) -> str:
    return f"ls -la --full-time {shlex.quote(pvc_path(path))}"


def cat_script(path: str, max_bytes: int) -> str:
    return f"head -c {int(max_bytes)} {shlex.quote(pvc_path(path))}"


def cp_script(src: str, dst: str, force: bool = False) -> str:
    """Copy a file or directory inside the PVC (`cp -a`), then print md5 of every file on both sides between markers
    so the caller can verify the copy. Refuses a destination that exists unless `force` (check-before-write)."""
    s, d = pvc_path(src), pvc_path(dst)
    if MOUNT in (s, d) or d == s or d.startswith(s + "/"):
        raise ValueError("source and destination must be distinct paths below the PVC root, the destination not inside the source")
    qs, qd = shlex.quote(s), shlex.quote(d)
    guard = "" if force else f'if [ -e {qd} ]; then echo "destination {d} exists (--force to overwrite)"; exit 3; fi; '
    copy = (f'if [ -d {qs} ]; then mkdir -p {qd} && cp -a {qs}/. {qd}/; '
            f'elif [ -f {qs} ]; then mkdir -p "$(dirname {qd})" && cp -a {qs} {qd}; '
            f'else echo "no such file or directory: {s}"; exit 2; fi')
    sums = (f'echo {CP_BEGIN}; for side in {qs} {qd}; do echo "== $side"; '
            f'if [ -d "$side" ]; then (cd "$side" && find . -type f | sort | xargs -r md5sum); else md5sum "$side" | sed "s#  .*/#  ./#"; fi; done; echo {CP_END}')  # noqa: E501
    return f"{guard}{copy} && {sums}"


def parse_cp(output: str) -> tuple[dict[str, str], dict[str, str]]:
    """({relative file: md5} of the source, same of the destination) from cp_script output."""
    end = output.rfind(CP_END)
    start = output.rfind(CP_BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        raise ValueError("no cp output markers found (copy failed?)")
    sides: list[dict[str, str]] = []
    for line in output[start + len(CP_BEGIN):end].splitlines():
        if line.startswith("== "):
            sides.append({})
        elif sides and "  " in line:
            digest, name = line.split("  ", 1)
            sides[-1][name.strip()] = digest.strip()
    if len(sides) != 2:
        raise ValueError("cp output did not list both sides")
    return sides[0], sides[1]


def write_script(path: str, data: bytes) -> str:
    """Write `data` to `path` atomically (tmp + mv), creating parent dirs; prints the result with ls."""
    if len(data) > MAX_WRITE_BYTES:
        raise ValueError(f"{len(data)} bytes is over the {MAX_WRITE_BYTES}-byte limit for pvc write")
    target = pvc_path(path)
    if target == MOUNT:
        raise ValueError("give a file path, not the PVC root")
    q, tmp = shlex.quote(target), shlex.quote(target + settings.temp_suffix)
    parent = shlex.quote(target.rsplit("/", 1)[0])
    b64 = base64.b64encode(data).decode()
    return f"mkdir -p {parent} && printf '%s' {b64} | base64 -d > {tmp} && mv -f {tmp} {q} && ls -la --full-time {q}"


def between_markers(output: str) -> str:
    """The part of captured mgmt-exec output that a script printed between BEGIN and END."""
    start, end = output.find(BEGIN), output.rfind(END)
    if start < 0 or end < start:
        request_log.not_checked("the remote command's answer")
        raise ValueError("no pvc output markers found (remote command failed?)")
    return output[start + len(BEGIN):end].strip("\n")


# ---- diff two directories on the PVC ---------------------------------------------------------------------------
# Runs in the read-only helper pod: python3 - A B PREFIX PAIR_EXT PAIR_KEY IGNORE. md5 per file (streamed); JSON files
# with extension PAIR_EXT are paired by the value at PAIR_KEY (dotted) instead of by name and compared as JSON with the
# dotted IGNORE keys dropped. JSON between markers.
_DIFF_PY_TEMPLATE = r'''
import hashlib, json, os, sys
a, b, prefix, pair_ext, pair_key, ignore = sys.argv[1:7]
ignore = [k for k in ignore.split(",") if k]
def md5(p):
    h = hashlib.md5()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""): h.update(chunk)
    return h.hexdigest()
def get(d, path):
    for k in path.split("."):
        d = d.get(k) if isinstance(d, dict) else None
    return d
def drop(d, path):
    # a dotted path; a list on the way applies the rest of the path to each element (warning.trace)
    if isinstance(d, list):
        for x in d: drop(x, path)
        return
    if not isinstance(d, dict): return
    head, _, rest = path.partition(".")
    if rest: drop(d.get(head), rest)
    else: d.pop(head, None)
def side(d):
    files, paired = {}, {}
    for n in sorted(os.listdir(d)):
        p = os.path.join(d, n)
        if not os.path.isfile(p) or (prefix and not n.startswith(prefix) and not (pair_ext and n.endswith(pair_ext))): continue
        if pair_ext and n.endswith(pair_ext) and pair_key:
            doc = json.load(open(p)); key = json.dumps(get(doc, pair_key), sort_keys=True)
            if prefix and prefix not in key: continue
            for k in ignore: drop(doc, k)
            paired[key] = doc
        else:
            files[n] = [md5(p), os.path.getsize(p)]
    return files, paired
def flat(d, p=""):
    if isinstance(d, dict):
        out = {}
        for k, v in d.items(): out.update(flat(v, f"{p}.{k}" if p else k))
        return out
    if isinstance(d, list):
        out = {}
        for i, v in enumerate(d): out.update(flat(v, f"{p}[{i}]"))
        return out
    return {p: d}
def keys_differing(x, y, limit=10):
    fx, fy = flat(x), flat(y)
    diff = [k for k in sorted(set(fx) | set(fy)) if fx.get(k, "<absent>") != fy.get(k, "<absent>")]
    show = lambda v: v if v == "<absent>" else json.dumps(v)[:80]
    return len(diff), [[k, show(fx.get(k, "<absent>")), show(fy.get(k, "<absent>"))] for k in diff[:limit]]
fa, pa = side(a); fb, pb = side(b)
paired = {}
for k in sorted(set(pa) | set(pb)):
    m = {"same": pa.get(k) == pb.get(k), "in_a": k in pa, "in_b": k in pb}
    if m["in_a"] and m["in_b"] and not m["same"]:
        m["n_keys"], m["keys"] = keys_differing(pa[k], pb[k])
    paired[k] = m
out = {"files": {n: {"a": fa.get(n), "b": fb.get(n)} for n in sorted(set(fa) | set(fb))}, "paired": paired}
print("@DIFF_BEGIN@"); print(json.dumps(out)); print("@DIFF_END@")
'''


def diff_script(dir_a: str, dir_b: str, prefix: str = "", pair_ext: str = "", pair_key: str = "", ignore: tuple = ()) -> str:
    b64 = base64.b64encode(DIFF_PY.encode()).decode()
    args = [pvc_path(dir_a), pvc_path(dir_b), prefix, pair_ext, pair_key, ",".join(ignore)]
    return f'python3 -c "$(echo {b64} | base64 -d)" ' + " ".join(shlex.quote(x) for x in args)


def parse_diff(output: str) -> dict:
    end = output.rfind(DIFF_END)
    start = output.rfind(DIFF_BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        request_log.not_checked("the remote command's answer")
        raise ValueError("no diff output markers found (remote command failed?)")
    return json.loads(output[start + len(DIFF_BEGIN):end])


def diff_problems(result: dict) -> list[str]:
    """[] = identical: every file on both sides with the same md5, every paired JSON equal after the ignored keys."""
    problems = []
    for name, s in result["files"].items():
        if not s["a"] or not s["b"]:
            problems.append(f"{name}: only in {'a' if s['a'] else 'b'}")
        elif s["a"][0] != s["b"][0]:
            problems.append(f"{name}: md5 differs ({s['a'][1]} vs {s['b'][1]} bytes)")
    for key, m in result["paired"].items():
        if not (m["in_a"] and m["in_b"]):
            problems.append(f"paired {key}: only in {'a' if m['in_a'] else 'b'}")
        elif not m["same"]:
            keys = [k for k, _, _ in m.get("keys") or []]
            more = m.get("n_keys", len(keys)) - len(keys)
            problems.append(f"paired {key}: differs" + (f" in {', '.join(keys)}" + (f" (+{more} more)" if more > 0 else "") if keys else ""))  # noqa: E501
    return problems


def pack_script(path: str, tgz: str) -> str:
    """tar.gz a directory (or file) into tgz inside the helper pod and print its md5 between markers."""
    target = pvc_path(path)
    parent, base = target.rsplit("/", 1)
    return (f"tar czf {shlex.quote(tgz)} -C {shlex.quote(parent)} {shlex.quote(base)} && "
            f"echo {BEGIN}; md5sum {shlex.quote(tgz)}; du -sh {shlex.quote(target)}; echo {END}")


# ---- put / get: a file between your machine and the PVC, staged on the mgmt host ----------------------------------
# scp runs as your login user and kubectl as the cluster's OS user (`sudo su -`; another $HOME on each cluster),
# so the file is staged in a fresh /tmp directory both can reach, and every hop runs from the login shell, which
# switches user only for the kubectl part (k8s.as_user) and removes the directory afterwards.

def stage_dir(kind: str, token: str) -> str:
    """/tmp/<name_prefix>-<kind>-<token>: one fresh directory per transfer (`mkdir` fails if it exists)."""
    if kind not in ("put", "get") or not re.fullmatch(r"[0-9a-f]{8,32}", token):
        raise ValueError(f"bad stage dir {kind!r}/{token!r}")
    return f"/tmp/{settings.name_prefix}-{kind}-{token}"


def staged_name(name: str) -> str:
    """A local file name made safe for scp's remote path (no spaces, quotes or shell characters)."""
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "file"
    return safe[:100]


def put_prepare_command(stage: str) -> str:
    """Login user: the stage directory, readable by the cluster user (judge it by the exit code)."""
    return f"mkdir -m 755 {shlex.quote(stage)}"


def put_command(staged: str, target: str, claim: str, namespace: str, user: str | None, force: bool = False,
                gke: str = "") -> str:
    """Login user: make `staged` readable, `kubectl cp` it into the helper pod at `target` as the cluster's user,
    print the copy's md5, remove the stage directory (whatever happened). `target` is a pod path (pvc_path)."""
    pod, ns, tgt = pod_name(claim), shlex.quote(namespace), shlex.quote(target)
    guard = "" if force else f"if [ -e {tgt} ]; then echo destination {tgt} exists, --force overwrites it; exit 3; fi; "
    parent = shlex.quote(target.rsplit("/", 1)[0])
    script = (f"{ensure_pod_command(claim, namespace)} && kubectl exec -n {ns} {shlex.quote(pod)} -- sh -c {shlex.quote(guard + 'mkdir -p ' + parent)} && "  # noqa: E501
              f"kubectl cp -n {ns} {shlex.quote(staged)} {shlex.quote(pod + ':' + target)} && "
              f"kubectl exec -n {ns} {shlex.quote(pod)} -- md5sum {tgt}")
    stage = shlex.quote(staged.rsplit("/", 1)[0])
    return f"chmod 644 {shlex.quote(staged)} && {k8s.as_user(user, script, gke)}; rc=$?; rm -rf {stage}; exit $rc"


def get_command(path: str, stage: str, name: str, claim: str, namespace: str, user: str | None, gke: str = "",
                pack=None) -> str:
    """Login user: a stage directory the cluster user can write into; as that user, pack `path` in the helper pod,
    `kubectl cp` the archive into the directory (readable for scp) and print both md5s. The directory stays for the
    scp home; remove it with stage_cleanup_command (here only when this fails)."""
    pod, ns = pod_name(claim), shlex.quote(namespace)
    inside, staged = f"/tmp/{name}", f"{stage}/{name}"
    packing = pack(inside) if pack else pack_script(path, inside)  # pack(tgz): another way to make the archive
    script = (f"( {exec_command(claim, namespace, packing)} && "
              f"kubectl cp -n {ns} {shlex.quote(pod + ':' + inside)} {shlex.quote(staged)} && chmod a+r {shlex.quote(staged)} && "
              f"md5sum {shlex.quote(staged)} ); rc=$?; kubectl exec -n {ns} {shlex.quote(pod)} -- rm -f {shlex.quote(inside)} >/dev/null 2>&1; exit $rc")  # noqa: E501
    q = shlex.quote(stage)
    return f"mkdir -m 1777 {q} && {k8s.as_user(user, script, gke)}; rc=$?; [ $rc -eq 0 ] || rm -rf {q}; exit $rc"


def stage_cleanup_command(stage: str) -> str:
    return f"rm -rf {shlex.quote(stage)}"


_LS_LINE = re.compile(
    r"^(?P<mode>\S+)\s+(?P<links>\d+)\s+(?P<owner>\S+)\s+(?P<group>\S+)\s+(?P<size>\d+)\s+"
    r"(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<time>\d{2}:\d{2}:\d{2}(?:\.\d+)?)\s+(?P<zone>[+-]\d{4})\s+(?P<name>.+)$"
)


def ls_json_script(path: str) -> str:
    """ls_script between markers, so the listing can be cut from the helper pod's output."""
    return f"echo {LS_BEGIN}; {ls_script(path)}; echo {LS_END}"


def parse_ls(text: str) -> list[dict]:
    """Rows from `ls -la --full-time` printed between LS_BEGIN / LS_END (the last pair: the echoed line holds them too)."""
    end = text.rfind(LS_END)
    start = text.rfind(LS_BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        raise ValueError("no listing markers in the output (ls failed?)")
    rows = []
    for line in text[start + len(LS_BEGIN):end].splitlines():
        if not line.strip() or line.startswith("total "):
            continue
        m = _LS_LINE.match(line.strip())
        if not m:
            continue  # a line that is not an ls row: skip rather than invent a field
        rows.append({
            "name": m["name"], "mode": m["mode"], "owner": m["owner"], "group": m["group"],
            "size": int(m["size"]), "modified": f"{m['date']} {m['time']} {m['zone']}",
        })
    return rows


_apply()
