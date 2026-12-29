"""kubectl through a shell: the command builders and parsers the Unbxd tool uses, with nothing Unbxd in them.

The functions here build shell text (kubectl, jsonpath, a helper script) and parse what it prints. They do not run
anything, and they do not know which clusters exist: a caller passes the namespace, the deployment, the cluster's
kube context. The tool that uses them names its own clusters and its own marker strings.
"""

from __future__ import annotations

import json
import re
import shlex


PROXY_ENV = ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")

def shell_env(environ: dict[str, str]) -> dict[str, str]:
    """The environment for gcloud: no proxy variables (IAP must reach Google directly, see docs/connectivity.md)."""
    return {k: v for k, v in environ.items() if k not in PROXY_ENV}

PULL_POLICIES = ("Always", "IfNotPresent", "Never")

ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

def _container_prelude(dep: str, ns: str, container: str | None) -> str:
    """Shell that sets $c to the container name (given, or the deployment's first container)."""
    if container:
        return f"c={shlex.quote(container)}"
    return f"c=$(kubectl get deployment {dep} -n {ns} -o jsonpath='{{.spec.template.spec.containers[0].name}}')"

def _show(dep: str, ns: str, what: str, path: str) -> str:
    return f"kubectl get deployment {dep} -n {ns} -o jsonpath='{what}={{.spec.template.spec.containers[?(@.name==\"'\"$c\"'\")]{path}}} ready={{.status.readyReplicas}}/{{.status.replicas}}{{\"\\n\"}}'"  # noqa: E501

def _show_env(dep: str, ns: str, what: str, keys: list[str]) -> str:
    """Only the env vars being changed: the rest of a container's env can hold literal secrets."""
    vals = " ".join(f"{k}={{.spec.template.spec.containers[?(@.name==\"'\"$c\"'\")].env[?(@.name==\"{k}\")].value}}" for k in keys)
    return f"kubectl get deployment {dep} -n {ns} -o jsonpath='{what}: {vals} ready={{.status.readyReplicas}}/{{.status.replicas}}{{\"\\n\"}}'"  # noqa: E501

def _pull_policy_patch_arg(policy: str, container: str | None) -> str:
    """Strategic-merge patch for one container's imagePullPolicy. $c expands when container is omitted."""
    if container:
        if len(container) > 63 or not CONTAINER_NAME_RE.fullmatch(container):
            raise ValueError(f"{container!r} is not a valid container name")
        patch = json.dumps(
            {"spec": {"template": {"spec": {"containers": [{"name": container, "imagePullPolicy": policy}]}}}}
        )
        return shlex.quote(patch)
    return (
        f'"{{\\"spec\\":{{\\"template\\":{{\\"spec\\":{{\\"containers\\":'
        f'[{{\\"name\\":\\"$c\\",\\"imagePullPolicy\\":\\"{policy}\\"}}]}}}}}}}}"'
    )

REVISION_JSONPATH = r"{.metadata.annotations.deployment\.kubernetes\.io/revision}"

ROLLOUT_REVERTED_EXIT = 29

ROLLOUT_UNDO_FAILED_EXIT = 30

def rollout_revision_read(dep: str, ns: str) -> str:
    """Shell snippet that captures the current deployment revision into $rev (fails if empty)."""
    return (
        f"rev=$(kubectl get deployment {dep} -n {ns} -o jsonpath='{REVISION_JSONPATH}') && "
        f'if [ -z "$rev" ]; then echo "could not read deployment/{dep} revision in {ns}" >&2; exit 1; fi'
    )

IMAGE_RE = re.compile(r"^[A-Za-z0-9._/:@-]+$")

CONTAINER_NAME_RE = re.compile(r"^[a-z0-9](?:[-a-z0-9]*[a-z0-9])?$")

def with_tag(current: str, value: str) -> str:
    """A full image stays as given; a bare tag (PR_123, 3.9.0) goes on the current image's repository."""
    if any(ch in value for ch in "/:@"):
        return value
    repo = current.split("@", 1)[0]
    if ":" in repo.rsplit("/", 1)[-1]:
        repo = repo.rsplit(":", 1)[0]
    return f"{repo}:{value}"

FIND_KINDS = "deploy,sts,ds,job,cronjob"

PROBE_COMMAND = "hostname && whoami && echo 'users:' && ls /home"

KUBECTL_READS = {"get", "describe", "logs", "top", "explain", "api-resources", "api-versions", "version",
                 "events", "diff", "cluster-info", "wait"}

KUBECTL_VALUE_FLAGS = {"--context", "--namespace", "-n", "--kubeconfig", "--cluster", "--user", "-l", "--selector",
                       "-o", "--output", "-c", "--container", "-f", "--filename", "--as", "-L", "--field-selector"}

def normalize_kubectl_args(args: list[str]) -> list[str]:
    """Drop a redundant leading `kubectl` token (the CLI adds it)."""
    if not args:
        return args
    if len(args) == 1:
        tail = args[0].strip()
        if tail == "kubectl":
            return []
        if tail.startswith("kubectl "):
            return [tail[8:]]
        return args
    if args[0] == "kubectl":
        return args[1:]
    return args

SHELL_READS = {"grep", "egrep", "fgrep", "head", "tail", "sort", "uniq", "wc", "cut", "tr", "jq", "column", "cat",
               "echo", "less", "sed", "awk"}

def kubectl_writes(args: list[str]) -> bool:
    """Could these kubectl arguments change something? Anything not known to be a read counts as a write
    (exec, apply, delete, rollout restart, ...), so the CLI asks and the journal errs on recording it. One
    argument is a raw shell tail: a write in any part of it counts, as do output to a file and `$(...)`.
    `--dry-run=server|client` sends nothing that sticks."""
    args = normalize_kubectl_args(list(args))
    if not args:
        return False
    if len(args) > 1:  # each is quoted, so none of them is a shell operator
        return _kubectl_part_writes(args)
    if "`" in args[0] or "$(" in args[0]:
        return True
    try:
        parts = _shell_parts(args[0])
    except ValueError:
        return True  # can't tell: count it
    if parts is None:
        return True
    return any(_kubectl_part_writes(p) if n == 0 else _shell_part_writes(p) for n, p in enumerate(parts))

def _shell_parts(tail: str) -> list[list[str]] | None:
    """The words of each command in a shell line; None when its output goes to a file."""
    lex = shlex.shlex(tail.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lex.whitespace_split, lex.commenters = True, ""
    parts: list[list[str]] = [[]]
    tokens = iter(lex)
    for t in tokens:
        if not t or set(t) - set("();<>|&"):
            parts[-1].append(t)
        elif ">" in t or "<" in t:
            target = next(tokens, "")
            if ">" in t and target != "/dev/null" and not (t.endswith(">&") and target.isdigit()):
                return None
        else:
            parts.append([])
    return [p for p in parts if p]

def _shell_part_writes(tokens: list[str]) -> bool:
    """A command after the first one in a tail."""
    if "kubectl" in tokens:
        return _kubectl_part_writes(tokens[tokens.index("kubectl") + 1:])
    if tokens[0] == "xargs":
        tokens = [t for t in tokens[1:] if not t.startswith("-")] or ["echo"]
    name, rest = tokens[0], tokens[1:]
    if name == "sed" and any(t.startswith(("-i", "--in-place")) for t in rest):
        return True
    if name == "awk" and any("system(" in t or ">" in t for t in rest):
        return True
    return name not in SHELL_READS and name not in KUBECTL_READS

def _kubectl_part_writes(tokens: list[str]) -> bool:
    if any(t.startswith("--dry-run") and t != "--dry-run=none" for t in tokens):
        return False
    words, skip = [], False
    for t in tokens:
        if skip:
            skip = False
        elif t in KUBECTL_VALUE_FLAGS:
            skip = True  # its value is not the verb (`--context gke_... get pods`)
        elif not t.startswith("-"):
            words.append(t)
    if not words:
        return False
    if words[0] == "rollout":
        return len(words) < 2 or words[1] not in ("status", "history")
    if words[0] in ("auth", "config"):
        return len(words) > 1 and words[1] not in ("can-i", "whoami", "view", "get-contexts", "current-context")
    return words[0] not in KUBECTL_READS

def kubectl_command(args: list[str]) -> str:
    """`kubectl` + the given arguments. One argument containing spaces is taken as a raw shell tail
    (keeps pipes: -- 'get pods -A | grep mimir'); several are quoted individually."""
    args = normalize_kubectl_args(args)
    if not args:
        raise ValueError("give kubectl arguments after --, e.g. -- get pods -n platform (not kubectl get …)")
    tail = args[0] if len(args) == 1 else shlex.join(args)
    return f"kubectl {tail}"

FIND_REQUEST_TIMEOUT = "20s"

_NL = '{"\\n"}'

POD_DETAILS_JSONPATH = "".join(
    [
        f"started={{.status.startTime}}{_NL}",
        f"phase={{.status.phase}} qos={{.status.qosClass}} sa={{.spec.serviceAccountName}}{_NL}",
        f"node={{.spec.nodeName}} ip={{.status.podIP}}{_NL}",
        f"owner={{.metadata.ownerReferences[*].kind}}/{{.metadata.ownerReferences[*].name}}{_NL}",
        f"labels={{.metadata.labels}}{_NL}",
        f"images={{range .spec.containers[*]}}{{.name}}={{.image}} {{end}}{_NL}",
        f"ready={{range .status.containerStatuses[*]}}{{.name}}={{.ready}} {{end}}{_NL}",
        f"restarts={{range .status.containerStatuses[*]}}{{.name}}={{.restartCount}} {{end}}{_NL}",
        f"last-exit={{range .status.containerStatuses[*]}}{{.name}}={{.lastState.terminated.reason}}:{{.lastState.terminated.exitCode}}@{{.lastState.terminated.finishedAt}} {{end}}{_NL}",  # noqa: E501
        f"requests={{range .spec.containers[*]}}{{.name}}=cpu:{{.resources.requests.cpu}},mem:{{.resources.requests.memory}} {{end}}{_NL}",
        f"limits={{range .spec.containers[*]}}{{.name}}=cpu:{{.resources.limits.cpu}},mem:{{.resources.limits.memory}} {{end}}{_NL}",
    ]
)

HEALTH_GREP = "unhealthy|killing|started|back-off|oomkilled|liveness|readiness|failed"

_SHOW_SELECTOR = "{{range $k, $v := .spec.selector.matchLabels}}{{$k}}={{$v}},{{end}}"

_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")

def _pod_digests(pods: list[dict], container_names: set[str]) -> dict[str, set[str]]:
    """Unique image digests per container name across live pods."""
    out: dict[str, set[str]] = {n: set() for n in container_names}
    for pod in pods:
        for status in (pod.get("status") or {}).get("containerStatuses") or []:
            name = status.get("name")
            if name not in out:
                continue
            digest = _DIGEST_RE.search(status.get("imageID") or "")
            if digest:
                out[name].add(digest.group(0))
        for status in (pod.get("status") or {}).get("initContainerStatuses") or []:
            name = status.get("name")
            if name not in out:
                continue
            digest = _DIGEST_RE.search(status.get("imageID") or "")
            if digest:
                out[name].add(digest.group(0))
    return out

def services_for(dep: dict, services: list[dict]) -> list[dict]:
    """Services in the deployment's namespace whose selector matches its pod template labels."""
    labels = (((dep.get("spec") or {}).get("template") or {}).get("metadata") or {}).get("labels") or {}
    out: list[dict] = []
    for svc in services:
        spec = svc.get("spec") or {}
        selector = spec.get("selector") or {}
        if not selector or any(labels.get(k) != v for k, v in selector.items()):
            continue
        meta = svc.get("metadata") or {}
        name, ns = meta.get("name", ""), meta.get("namespace", "")
        ports = [
            {"name": p.get("name", ""), "port": p.get("port"), "targetPort": p.get("targetPort"),
             "nodePort": p.get("nodePort"), "protocol": p.get("protocol", "TCP")}
            for p in spec.get("ports") or []
        ]
        out.append({"name": name, "type": spec.get("type", "ClusterIP"), "clusterIP": spec.get("clusterIP", ""),
                    "dns": f"{name}.{ns}.svc.cluster.local" if name and ns else "", "ports": ports})
    return out

_INVENTORY_JSONPATH = (
    '{range .items[*]}{.kind}{"\\t"}{.metadata.namespace}{"\\t"}{.metadata.name}{"\\t"}'
    '{.metadata.labels.helm\\.toolkit\\.fluxcd\\.io/name}{"\\t"}'
    '{range .spec.template.spec.containers[*]}{.name}{","}{end}'
    '{range .spec.jobTemplate.spec.template.spec.containers[*]}{.name}{","}{end}{"\\n"}{end}'
)

def parse_inventory(output: str, region: str) -> list[dict]:
    """Rows from inventory_command output (`### <cluster> (<user>)` headers, then tab-separated lines)."""
    rows, cluster = [], None
    for line in output.splitlines():
        if line.startswith("### "):
            cluster = line.split()[1]
            continue
        parts = line.rstrip("\n").split("\t")
        if cluster is None or len(parts) < 3 or parts[0] not in ("Deployment", "StatefulSet", "CronJob", "WorkflowTemplate"):
            continue
        rows.append({"region": region, "cluster": cluster, "kind": parts[0], "namespace": parts[1], "name": parts[2],
                     "flux": parts[3] if len(parts) > 3 else "",
                     "containers": [c for c in (parts[4] if len(parts) > 4 else "").split(",") if c]})
    return rows

HEALTH_PY = r'''
import json, sys, datetime
prefixes = sys.argv[1:]
now = datetime.datetime.now(datetime.timezone.utc)
def age(ts):
    if not ts: return None
    t = datetime.datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    return int((now - t).total_seconds())
rows = []
for p in json.load(sys.stdin)["items"]:
    name = p["metadata"]["name"]
    if prefixes and not any(name.startswith(x) for x in prefixes):
        continue
    st = p.get("status", {})
    cs = st.get("containerStatuses") or []
    containers = []
    for c in cs:
        last = (c.get("lastState") or {}).get("terminated") or {}
        waiting = (c.get("state") or {}).get("waiting") or {}
        containers.append({"name": c["name"], "ready": c.get("ready"), "restarts": c.get("restartCount", 0),
                           "last_reason": last.get("reason"), "last_exit": last.get("exitCode"), "last_finished": last.get("finishedAt"),
                           "waiting": waiting.get("reason")})
    lim = {c["name"]: (c.get("resources") or {}).get("limits", {}) for c in p["spec"].get("containers", [])}
    req = {c["name"]: (c.get("resources") or {}).get("requests", {}) for c in p["spec"].get("containers", [])}
    owner = (p["metadata"].get("ownerReferences") or [{}])[0]
    rows.append({"pod": name, "namespace": p["metadata"]["namespace"], "phase": st.get("phase"), "node": p["spec"].get("nodeName"),
                 "age_s": age(p["metadata"].get("creationTimestamp")), "owner": owner.get("kind", "") + "/" + owner.get("name", ""),
                 "containers": containers, "limits": lim, "requests": req})
print(json.dumps(rows))
'''

def parse_health(output: str, region: str) -> list[dict]:
    rows, where = [], None
    for line in output.splitlines():
        if line.startswith("### "):
            where = line.split()[1:3]
            continue
        if where and line.startswith("["):
            for r in json.loads(line):
                r.update(region=region, cluster=where[0])
                rows.append(r)
    return rows
