"""kubectl through a shell: the command builders and parsers a CLI uses, with no site or product names in them.

The functions here build shell text (kubectl, jsonpath, a helper script) and parse what it prints. They do not run
anything, and they do not know which clusters exist: a caller passes the namespace, the deployment, the cluster's
kube context. The tool that uses them names its own clusters and its own marker strings.
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from . import request_log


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


class Settings:
    """What the caller tells this module about itself. The defaults are kubectl's own and name nothing outside."""

    tool = "k8s"  # the command that prints the messages, e.g. "mytool"
    default_namespace = "default"  # used when a command is given no namespace
    default_timeout = "5m"  # rollout wait when none is given
    marker_prefix = "__K8S"  # markers in remote output: {prefix}_JSON_BEGIN__ and so on
    image_mark = "__k8s_image__"
    shell_prefix = "__k8s"  # names of the shell variables pin_context uses
    commands_file_glob = "*commands*.txt"


settings = Settings()
JSON_BEGIN = JSON_END = SHOW_BEGIN = SHOW_SEP = SHOW_END = SHOW_SEP2 = IMAGE_MARK = COMMANDS_FILE_GLOB = ""


def configure(**values: object) -> None:
    """Set any of Settings' fields. Markers are rebuilt from them, so the commands and the parsers agree."""
    for name, value in values.items():
        if not hasattr(Settings, name):
            raise TypeError(f"no such k8s setting: {name}")
        setattr(settings, name, value)
    _apply_markers()


def _apply_markers() -> None:
    global JSON_BEGIN, JSON_END, SHOW_BEGIN, SHOW_SEP, SHOW_END, SHOW_SEP2, IMAGE_MARK, COMMANDS_FILE_GLOB
    p = settings.marker_prefix
    JSON_BEGIN, JSON_END = f"{p}_JSON_BEGIN__", f"{p}_JSON_END__"
    SHOW_BEGIN, SHOW_SEP, SHOW_END = f"{p}_SHOW_BEGIN__", f"{p}_SHOW_SEP__", f"{p}_SHOW_END__"
    SHOW_SEP2 = f"{p}_SHOW_SEP2__"
    IMAGE_MARK = settings.image_mark
    COMMANDS_FILE_GLOB = settings.commands_file_glob


_apply_markers()


GKE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")

def pin_context(gke: str) -> str:
    """Shell to run first, as the cluster's OS user: select the kube context of GKE cluster `gke` (any context
    whose name ends in `_<gke>`, as gcloud names them, or is `gke`) through a temporary KUBECONFIG, so kubectl,
    helm and scripts all reach that cluster whatever the user's current context is. No such context: exit 97,
    and nothing runs on another cluster. "" = no pinning."""
    if not gke:
        return ""
    if not GKE_NAME_RE.match(gke):
        raise ValueError(f"not a GKE cluster name: {gke!r}")
    return (
        f'{settings.shell_prefix}_ctx=""; for {settings.shell_prefix}_c in $(kubectl config get-contexts -o name 2>/dev/null); do '
        f'case "${settings.shell_prefix}_c" in {gke}|*_{gke}) {settings.shell_prefix}_ctx=${settings.shell_prefix}_c; break;; esac; done; '
        f'if [ -z "${settings.shell_prefix}_ctx" ]; then echo "{settings.tool}: $(whoami) has no kube context for GKE cluster {gke} '
        f'(kubectl config get-contexts); not running on another cluster" >&2; exit 97; fi; '
        f'{settings.shell_prefix}_kc=$(mktemp) && kubectl config view --raw --minify --flatten --context="${settings.shell_prefix}_ctx" > "${settings.shell_prefix}_kc" '  # noqa: E501
        f'&& export KUBECONFIG="${settings.shell_prefix}_kc" || exit 97; trap \'rm -f "${settings.shell_prefix}_kc"\' EXIT; '
    )

def restart_command(deployment: str, namespace: str | None = None, timeout: str | None = None) -> str:
    """Rollout-restart a deployment (same image) and wait for it, printing the image before and ready count after."""
    if namespace is None:
        namespace = settings.default_namespace
    if timeout is None:
        timeout = settings.default_timeout
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    image = "{.spec.template.spec.containers[0].image}"
    ready = "{.status.readyReplicas}/{.status.replicas}"
    return " && ".join(
        [
            f"kubectl get deployment {dep} -n {ns} -o jsonpath='image={image}{{\"\\n\"}}'",
            f"kubectl rollout restart deployment/{dep} -n {ns}",
            f"kubectl rollout status deployment/{dep} -n {ns} --timeout={shlex.quote(timeout)}",
            f"kubectl get deployment {dep} -n {ns} -o jsonpath='ready={ready}{{\"\\n\"}}'",
        ]
    )

def set_with_rollout_guard(
    dep: str,
    ns: str,
    prelude: list[str],
    write: str,
    after_show: str,
    timeout: str | None = None,
    rollback: bool = True,
) -> str:
    """Run prelude, capture revision, apply `write`, wait for rollout status, and print `after_show`.
    When `rollback` is True (default), if rollout status fails because the rollout failed (not a still-running
    timeout), undo to the captured revision, wait for the undo rollout, print `after_show`, and exit
    ROLLOUT_REVERTED_EXIT (or ROLLOUT_UNDO_FAILED_EXIT if the undo fails)."""
    if timeout is None:
        timeout = settings.default_timeout
    t = shlex.quote(timeout)
    status_cmd = f"kubectl rollout status deployment/{dep} -n {ns} --timeout={t}"
    if not rollback:
        return " && ".join([*prelude, write, status_cmd, after_show])
    guard = (
        f"if ! {status_cmd}; then "
        f"cond=$(kubectl get deployment {dep} -n {ns} -o jsonpath='{{.status.conditions[?(@.type==\"Progressing\")].reason}}' 2>/dev/null || true); "  # noqa: E501
        f"pods_bad=$(kubectl get pods -n {ns} -o jsonpath='{{range .items[*]}}{{.metadata.ownerReferences[0].name}} {{range .status.containerStatuses[*]}}{{.state.waiting.reason}} {{.state.terminated.reason}} {{end}}{{range .status.initContainerStatuses[*]}}{{.state.waiting.reason}} {{.state.terminated.reason}} {{end}}{{\"\\n\"}}{{end}}' 2>/dev/null "  # noqa: E501
        f'| grep -E "^{dep}-.*(ImagePullBackOff|ErrImagePull|CrashLoopBackOff|CreateContainerConfigError|InvalidImageName|CreateContainerError|RunContainerError|OOMKilled|Error)" || true); '  # noqa: E501
        f'if [ "$cond" != "ProgressDeadlineExceeded" ] && [ -z "$pods_bad" ]; then '
        f'echo "rollout timed out while still progressing on deployment/{dep} in {ns}; leaving spec as-is (not rolling back)" >&2; exit 1; fi; '  # noqa: E501
        f'echo "rollout failed on deployment/{dep} in {ns}; reverting to revision $rev..." >&2; '
        f'if kubectl rollout undo deployment/{dep} -n {ns} --to-revision="$rev" && {status_cmd}; then '
        f'{after_show}; echo "reverted deployment/{dep} in {ns} to revision $rev" >&2; exit {ROLLOUT_REVERTED_EXIT}; '
        f'else echo "ERROR: rollback to revision $rev failed on deployment/{dep} in {ns}" >&2; exit {ROLLOUT_UNDO_FAILED_EXIT}; fi; '
        f"fi"
    )
    return " && ".join([*prelude, rollout_revision_read(dep, ns), write, guard, after_show])

def pull_policy_command(
    deployment: str,
    policy: str,
    namespace: str | None = None,
    container: str | None = None,
    timeout: str | None = None,
    rollback: bool = True,
) -> str:
    """Set one container's imagePullPolicy (any deployment, any namespace) and wait for the rollout.
    Always: every new pod pulls the tag again (testing a component's latest image); IfNotPresent: cached."""
    if namespace is None:
        namespace = settings.default_namespace
    if timeout is None:
        timeout = settings.default_timeout
    wanted = {p.lower(): p for p in PULL_POLICIES}.get(policy.lower())
    if not wanted:
        raise ValueError(f"{policy!r}: use one of {', '.join(PULL_POLICIES)}")
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    patch_arg = _pull_policy_patch_arg(wanted, container)
    return set_with_rollout_guard(
        dep,
        ns,
        [_container_prelude(dep, ns, container), _show(dep, ns, "before imagePullPolicy", ".imagePullPolicy")],
        f"kubectl patch deployment {dep} -n {ns} --type=strategic -p {patch_arg}",
        _show(dep, ns, "after imagePullPolicy", ".imagePullPolicy"),
        timeout=timeout,
        rollback=rollback,
    )

def image_read_command(deployment: str, namespace: str | None = None, container: str | None = None) -> str:
    """Print one container's current image between markers (read-only), for the before -> after of `k8s set image`."""
    if namespace is None:
        namespace = settings.default_namespace
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    path = "{.spec.template.spec.containers[?(@.name==\"'\"$c\"'\")].image}"
    return " && ".join([
        _container_prelude(dep, ns, container),
        f"echo {IMAGE_MARK}$c {IMAGE_MARK}$(kubectl get deployment {dep} -n {ns} -o jsonpath='{path}'){IMAGE_MARK}",
    ])

def parse_image(output: str) -> tuple[str, str] | None:
    """(container, image) from image_read_command's output, None when it isn't there."""
    pattern = re.compile(rf"{re.escape(IMAGE_MARK)}(\S*) {re.escape(IMAGE_MARK)}(\S+){re.escape(IMAGE_MARK)}")
    matches = pattern.findall(output or "")
    if not matches:
        return None
    name, image = matches[-1]
    return (name, image) if image else None

def set_image_command(
    deployment: str,
    image: str,
    namespace: str | None = None,
    container: str | None = None,
    timeout: str | None = None,
    rollback: bool = True,
) -> str:
    """kubectl set image on one container of a deployment, wait for the rollout, print the image before and after."""
    if namespace is None:
        namespace = settings.default_namespace
    if timeout is None:
        timeout = settings.default_timeout
    if not IMAGE_RE.match(image):
        raise ValueError(f"{image!r} is not an image reference (repo/name:tag or @sha256:...)")
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    return set_with_rollout_guard(
        dep,
        ns,
        [_container_prelude(dep, ns, container), _show(dep, ns, "before image", ".image")],
        f'kubectl set image deployment/{dep} -n {ns} "$c={image}"',
        _show(dep, ns, "after image", ".image"),
        timeout=timeout,
        rollback=rollback,
    )

def init_image_read_command(deployment: str, namespace: str, container: str) -> str:
    """Print a named init container's image between markers (read-only)."""
    if len(container) > 63 or not CONTAINER_NAME_RE.fullmatch(container):
        raise ValueError(f"{container!r} is not a valid container name")
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    path = "{.spec.template.spec.initContainers[?(@.name==\"'\"$c\"'\")].image}"
    return " && ".join([
        f"c={shlex.quote(container)}",
        f"echo {IMAGE_MARK}$c {IMAGE_MARK}$(kubectl get deployment {dep} -n {ns} -o jsonpath='{path}'){IMAGE_MARK}",
    ])

def init_set_image_command(
    deployment: str,
    image: str,
    namespace: str,
    container: str,
    timeout: str | None = None,
    rollback: bool = True,
) -> str:
    """Patch one named init container's image and wait for the deployment rollout."""
    if timeout is None:
        timeout = settings.default_timeout
    if not IMAGE_RE.fullmatch(image):
        raise ValueError(f"{image!r} is not an image reference (repo/name:tag or @sha256:...)")
    if len(container) > 63 or not CONTAINER_NAME_RE.fullmatch(container):
        raise ValueError(f"{container!r} is not a valid container name")
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    patch = '{"spec":{"template":{"spec":{"initContainers":[{"name":"%s","image":"%s"}]}}}}' % (container, image)
    before = '{.spec.template.spec.initContainers[?(@.name=="%s")].image}' % container
    return set_with_rollout_guard(
        dep,
        ns,
        [f"kubectl get deployment {dep} -n {ns} -o jsonpath='before image={before}{{\"\\n\"}}'"],
        f"kubectl patch deployment {dep} -n {ns} --type=strategic -p '{patch}'",
        f"kubectl get deployment {dep} -n {ns} -o jsonpath='after image={before} ready={{.status.readyReplicas}}/{{.status.replicas}}{{\"\\n\"}}'",  # noqa: E501
        timeout=timeout,
        rollback=rollback,
    )

def set_env_command(
    deployment: str,
    pairs: list[str],
    namespace: str | None = None,
    container: str | None = None,
    timeout: str | None = None,
    rollback: bool = True,
) -> str:
    """kubectl set env KEY=VALUE... (KEY- unsets) on one container of a deployment, then wait for the rollout
    and print those keys' values before and after (not the rest of the env). Rejects keys that are not identifiers."""
    if namespace is None:
        namespace = settings.default_namespace
    if timeout is None:
        timeout = settings.default_timeout
    if not pairs:
        raise ValueError("give at least one KEY=VALUE (or KEY- to unset)")
    keys = []
    for kv in pairs:
        key = kv[:-1] if kv.endswith("-") and "=" not in kv else kv.split("=", 1)[0]
        if "=" not in kv and not kv.endswith("-"):
            raise ValueError(f"{kv!r}: want KEY=VALUE or KEY-")
        if not ENV_KEY_RE.match(key):
            raise ValueError(f"{key!r} is not an env var name")
        keys.append(key)
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    envs = " ".join(shlex.quote(kv) for kv in pairs)
    return set_with_rollout_guard(
        dep,
        ns,
        [_container_prelude(dep, ns, container), _show_env(dep, ns, "before env", keys)],
        f'kubectl set env deployment/{dep} -n {ns} -c "$c" {envs}',
        _show_env(dep, ns, "after env", keys),
        timeout=timeout,
        rollback=rollback,
    )

def list_commands_files(ci_dir: Path) -> list[str]:
    """Command files in the caller's CI folder, by name (for completion)."""
    return sorted(p.name for p in ci_dir.glob(settings.commands_file_glob))

def resolve_commands_file(file: str, ci_dir: Path) -> Path:
    """A path as given, else a file of that name in the CI folder."""
    for candidate in (Path(file).expanduser(), ci_dir / file):
        if candidate.is_file():
            return candidate.resolve()
    known = ", ".join(list_commands_files(ci_dir)) or "none"
    raise FileNotFoundError(f"no command file {file!r} (as a path or in {ci_dir}); shipped: {known}")

def logs_command(
    name: str | None,
    namespace: str | None = None,
    selector: str | None = None,
    container: str | None = None,
    tail: int = 100,
    follow: bool = False,
) -> str:
    """Fetch logs for all pods matching a name prefix or selector.
    Uses 'stern' if available on the remote host for better streaming/coloring,
    otherwise falls back to 'kubectl logs' loops."""
    if namespace is None:
        namespace = settings.default_namespace
    if not name and not selector:
        raise ValueError("give a pod name (or prefix) or -l SELECTOR")
    ns = shlex.quote(namespace)

    # Stern setup
    if selector:
        stern_query = f"-l {shlex.quote(selector)}"
    else:
        stern_query = shlex.quote(name)

    c_flag_stern = f"-c {shlex.quote(container)}" if container else ""
    t_flag_stern = f"--tail={int(tail)}" if tail else ""
    no_follow = "" if follow else "--no-follow"
    stern_cmd = f"stern {stern_query} -n {ns} {c_flag_stern} {t_flag_stern} {no_follow}"

    # Kubectl fallback setup
    if selector:
        sel = shlex.quote(selector)
        find = f'pods=$(kubectl get pods -n "{ns}" -l {sel} -o name 2>/dev/null | sed "s#^pod/##")'
    else:
        q = shlex.quote(name)
        find = (
            f'if kubectl get pod {q} -n "{ns}" >/dev/null 2>&1; then pods={q}; '
            f'else pods=$(kubectl get pods -n "{ns}" -o name 2>/dev/null | sed "s#^pod/##" | grep -- "^{q}" || true); fi'
        )

    c_flag = f'-c {shlex.quote(container)}' if container else '--all-containers'
    f_flag = '-f --prefix' if follow else ''
    t_flag = f'--tail={int(tail)}' if tail else ''

    script = rf"""if command -v stern >/dev/null 2>&1; then
    echo "=== Running: {stern_cmd} ==="
    {stern_cmd}
else
    {find}
    if [ -z "$pods" ]; then
        echo "No pods found."
        exit 1
    fi
"""

    if follow:
        script += rf"""    for p in $pods; do
        kubectl logs "$p" -n "{ns}" {c_flag} {t_flag} {f_flag} &
    done
    wait
fi"""
    else:
        script += rf"""    for p in $pods; do
        echo "== pod $p =="
        kubectl logs "$p" -n "{ns}" {c_flag} {t_flag}
    done
fi"""

    return script

def between_json_markers(output: str) -> str:
    """The JSON between the last JSON_BEGIN / JSON_END pair (the echoed command line carries the markers too)."""
    end = output.rfind(JSON_END)
    start = output.rfind(JSON_BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        request_log.not_checked("the remote command's answer")
        raise ValueError("no JSON markers in the output (remote command failed?)")
    return output[start + len(JSON_BEGIN):end].strip()

def history_json_command(workload: str, namespace: str | None = None) -> str:
    """The Deployment and every ReplicaSet in the namespace, as JSON between markers (history_rows picks the owned ones)."""
    if namespace is None:
        namespace = settings.default_namespace
    ref = shlex.quote(f"deployment/{workload}")
    ns = shlex.quote(namespace)
    return (f"echo {JSON_BEGIN}; kubectl get {ref} -n {ns} -o json; "
            f"echo {JSON_END}; echo {JSON_BEGIN}; kubectl get replicasets -n {ns} -o json; echo {JSON_END}")

def between_all_json_markers(output: str) -> list[str]:
    """Every JSON_BEGIN..JSON_END body in order; the echoed command line carries the markers too, so pairs whose
    body is not JSON are dropped by the caller."""
    bodies, pos = [], 0
    while True:
        start = output.find(JSON_BEGIN, pos)
        if start < 0:
            return bodies
        end = output.find(JSON_END, start)
        if end < 0:
            return bodies
        bodies.append(output[start + len(JSON_BEGIN):end].strip())
        pos = end + len(JSON_END)

def _find_json_part(label: str) -> str:
    """Workloads then pods, all namespaces, as two JSON bodies tagged with `label` (the cluster name)."""
    t = f"--request-timeout={FIND_REQUEST_TIMEOUT}"
    return (f"echo '{JSON_BEGIN} {label}'; kubectl get {FIND_KINDS} -A -o json {t}; echo {JSON_END}; "
            f"echo '{JSON_BEGIN} {label}'; kubectl get pods -A -o json {t}; echo {JSON_END}")

def find_json_command(clusters: list[tuple[str, ...]] | None = None, label: str = "cluster") -> str:
    """`find` as JSON: the same reads as find_command, in one hop; with `clusters`, each one as its OS user."""
    if not clusters:
        return _find_json_part(label)
    return "; ".join(as_user(c[1], _find_json_part(c[0]), c[2] if len(c) > 2 else "") for c in clusters)

def find_rows(output: str, name: str) -> dict:
    """{"matches": rows, "unreadable": clusters} from find_json_command's output: rows for every cluster whose
    workloads or pods contain `name` (case-insensitive); a cluster whose two reads did not both parse is listed as unreadable."""
    import re

    q = name.lower()
    pattern = re.compile(re.escape(JSON_BEGIN) + r" (\S+)(.*?)" + re.escape(JSON_END), re.DOTALL)
    per: dict[str, list[dict]] = {}
    for m in pattern.finditer(output):
        label, body = m.group(1), m.group(2).strip()
        try:
            raw = json.loads(body)
        except (ValueError, json.JSONDecodeError):
            continue  # the echoed command line, not output
        per.setdefault(label, []).append(raw)
    rows: list[dict] = []
    unreadable = sorted(label for label, bodies in per.items() if len(bodies) < 2)
    for label, bodies in per.items():
        if len(bodies) < 2:
            continue
        workloads, pods = bodies[0], bodies[1]
        for item in (workloads or {}).get("items") or []:
            meta = item.get("metadata") or {}
            if q in str(meta.get("name", "")).lower():
                rows.append({"cluster": label, "kind": item.get("kind"), "namespace": meta.get("namespace"),
                             "name": meta.get("name")})
        for item in (pods or {}).get("items") or []:
            meta = item.get("metadata") or {}
            if q in str(meta.get("name", "")).lower():
                rows.append({"cluster": label, "kind": "Pod", "namespace": meta.get("namespace"),
                             "name": meta.get("name"), "phase": (item.get("status") or {}).get("phase"),
                             "node": (item.get("spec") or {}).get("nodeName")})
    return {"matches": rows, "unreadable": unreadable}

def pods_json_command(namespace: str | None = None, all_namespaces: bool = False) -> str:
    """`kubectl get pods -o json` between markers, so the JSON can be cut from the gcp_mgmt_exec header."""
    if namespace is None:
        namespace = settings.default_namespace
    scope = "-A" if all_namespaces else f"-n {shlex.quote(namespace)}"
    return f"echo {JSON_BEGIN}; kubectl get pods {scope} -o json; echo {JSON_END}"

def pods_command(namespace: str | None = None, selector: str | None = None, all_namespaces: bool = False) -> str:
    if namespace is None:
        namespace = settings.default_namespace
    scope = "-A" if all_namespaces else f"-n {shlex.quote(namespace)}"
    cmd = f"kubectl get pods {scope} -o wide"
    return f"{cmd} -l {shlex.quote(selector)}" if selector else cmd

def probe_json_command() -> str:
    """PROBE_COMMAND between JSON markers (probe_rows parses the lines)."""
    return f"echo {JSON_BEGIN}; {PROBE_COMMAND}; echo {JSON_END}"

def probe_rows(output: str) -> dict:
    """{host, login_user, users[]} from the PROBE_COMMAND lines inside the markers; a line-based read, not JSON."""
    end = output.rfind(JSON_END)
    start = output.rfind(JSON_BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        raise ValueError("no probe markers in the output (the hop failed?)")
    lines = [ln.strip() for ln in output[start + len(JSON_BEGIN):end].splitlines() if ln.strip()]
    host = lines[0] if lines else None
    login = lines[1] if len(lines) > 1 else None
    users: list[str] = []
    if "users:" in lines:
        users = lines[lines.index("users:") + 1:]
    return {"host": host, "login_user": login, "users": users}

def _as_user_loop(clusters: list[tuple[str, ...]], script: str) -> str:
    """Run `script` once per (name, OS user[, GKE cluster]) in one SSH hop, as the login user (sudo su per
    cluster, its context pinned; user "" = the login user itself, run directly)."""
    parts = []
    for c in clusters:
        name, user, gke = c[0], c[1], c[2] if len(c) > 2 else ""
        parts.append(f"echo '### {name} ({user or 'login user'})' && {as_user(user, script, gke)}; echo")
    return "; ".join(parts)

def as_user(user: str | None, script: str, gke: str = "") -> str:
    """`script` as a cluster's OS user, from the login shell (`sudo su -`), with GKE cluster `gke`'s context
    pinned (pin_context); user ""/None = the login user itself."""
    script = pin_context(gke) + script
    if user and "@" in user:
        user = user.split("@")[0]
    return f"sudo su - {shlex.quote(user)} -c {shlex.quote(script)}" if user else f"bash -c {shlex.quote(script)}"

def find_command(name: str, clusters: list[tuple[str, str]] | None = None) -> str:
    """Workloads (deploy/sts/ds/job/cronjob) and pods in every namespace whose line contains `name`
    (case-insensitive, header kept). With `clusters`, loops over them in one hop (see _as_user_loop)."""
    q = shlex.quote(name.lower())
    match = f"awk -v q={q} 'NR == 1 || index(tolower($0), q)'"
    # --request-timeout: a cluster whose API doesn't answer (seen on pilot) costs seconds, not minutes per call
    script = (
        f"echo '-- workloads'; kubectl get deploy,sts,ds,job,cronjob -A --request-timeout={FIND_REQUEST_TIMEOUT} 2>&1 | {match}; "
        f"echo '-- pods'; kubectl get pods -A -o wide --request-timeout={FIND_REQUEST_TIMEOUT} 2>&1 | {match}"
    )
    return _as_user_loop(clusters, script) if clusters else script

def pod_command(
    name: str | None,
    namespace: str | None = None,
    selector: str | None = None,
    describe: bool = False,
    yaml: bool = False,
    logs: int = 0,
    history: bool = False,
) -> str:
    """Details of every pod named `name` or starting with it (so a deployment name shows all its
    replicas), or matching the label `selector` (e.g. app.kubernetes.io/name=gliner-ner): `get -o wide`,
    start time / owner / images / restarts / last exit / resources, recent events, and the health lines
    of `describe` (unhealthy, killing, back-off, OOM, probes); optionally the full `describe` and the
    last `logs` lines of every container, per pod, and once the YAML and/or rollout history of the
    workload that owns the first one (Deployment via its ReplicaSet, else StatefulSet / DaemonSet / Job,
    else the pod itself)."""
    if namespace is None:
        namespace = settings.default_namespace
    if not name and not selector:
        raise ValueError("give a pod name (or prefix) or -l SELECTOR")
    ns = shlex.quote(namespace)
    per_pod = [
        'echo "== pod $p ($ns)"; kubectl get pod "$p" -n "$ns" -o wide',
        "echo; echo '== details'; kubectl get pod \"$p\" -n \"$ns\" -o jsonpath=" + shlex.quote(POD_DETAILS_JSONPATH),
        'echo; echo "== events (last 20)"; kubectl get events -n "$ns" --field-selector "involvedObject.name=$p" --sort-by=.lastTimestamp 2>/dev/null | tail -n 20',  # noqa: E501
        f'echo; echo "== health (describe | grep -iE {HEALTH_GREP})"; kubectl describe pod "$p" -n "$ns" | grep -iE {shlex.quote(HEALTH_GREP)} || true',  # noqa: E501
    ]
    if describe:
        per_pod.append('echo; echo "== describe"; kubectl describe pod "$p" -n "$ns"')
    if logs:
        per_pod.append(f'echo; echo "== logs (last {int(logs)} lines, all containers)"; kubectl logs "$p" -n "$ns" --all-containers --tail={int(logs)}')  # noqa: E501
    if selector:
        sel = shlex.quote(selector)
        find = (
            f"ns={ns}; q={sel}; "
            'm=$(kubectl get pods -n "$ns" -l "$q" -o name 2>/dev/null | sed "s#^pod/##")'
        )
        missing = 'no pod with labels $q in $ns'
    else:
        find = (
            f"ns={ns}; q={shlex.quote(name)}; "
            'if kubectl get pod "$q" -n "$ns" >/dev/null 2>&1; then m=$q; '
            'else m=$(kubectl get pods -n "$ns" -o name 2>/dev/null | sed "s#^pod/##" | grep -- "^$q" || true); fi'
        )
        missing = f'no pod named or starting with $q in $ns (try -n / -c, or: {settings.tool} k8s find $q)'
    steps = [
        find,
        f'if [ -z "$m" ]; then echo "{missing}" >&2; exit 1; fi',
        "for p in $m; do " + "; ".join(per_pod) + "; echo; done",
    ]
    if yaml or history:
        steps.append(
            'p=${m%%[[:space:]]*}; '
            'kind=$(kubectl get pod "$p" -n "$ns" -o jsonpath="{.metadata.ownerReferences[0].kind}"); '
            'owner=$(kubectl get pod "$p" -n "$ns" -o jsonpath="{.metadata.ownerReferences[0].name}"); '
            'if [ "$kind" = ReplicaSet ]; then dep=$(kubectl get rs "$owner" -n "$ns" -o jsonpath="{.metadata.ownerReferences[0].name}" 2>/dev/null); '  # noqa: E501
            'if [ -n "$dep" ]; then kind=Deployment; owner=$dep; fi; fi'
        )
    if history:
        steps.append(
            'if [ "$kind" = Deployment ] || [ "$kind" = StatefulSet ] || [ "$kind" = DaemonSet ]; then '
            'echo "== rollout history $kind/$owner"; kubectl rollout history "$kind/$owner" -n "$ns"; '
            'else echo "== no rollout history: owner is ${kind:-none}"; fi'
        )
    if yaml:
        steps.append(
            'if [ -n "$kind" ]; then echo "== $kind/$owner yaml"; kubectl get "$kind" "$owner" -n "$ns" -o yaml; '
            'else echo "== pod yaml (no owner)"; kubectl get pod "$p" -n "$ns" -o yaml; fi'
        )
    return "; ".join(steps)

def history_command(workload: str, namespace: str | None = None, revision: int | None = None) -> str:
    """`kubectl rollout history` of a deployment (or sts/ds as kind/name), with its current image and
    ready count first; `revision` shows that revision's pod template instead of the list."""
    if namespace is None:
        namespace = settings.default_namespace
    kind, _, name = workload.rpartition("/")
    ref = shlex.quote(f"{kind or 'deployment'}/{name}")
    ns = shlex.quote(namespace)
    image = "{.spec.template.spec.containers[*].image}"
    ready = "{.status.readyReplicas}/{.status.replicas}"
    cmd = f"kubectl get {ref} -n {ns} -o jsonpath='image={image} ready={ready}{{\"\\n\"}}' && kubectl rollout history {ref} -n {ns}"
    return cmd + (f" --revision={int(revision)}" if revision else "")

def show_command(deployment: str, namespace: str | None = None) -> str:
    """Deployment JSON and its pods' JSON, between markers (`parse_show`)."""
    if namespace is None:
        namespace = settings.default_namespace
    dep, ns = shlex.quote(deployment), shlex.quote(namespace)
    tmpl = shlex.quote(_SHOW_SELECTOR)
    return (
        f"dep={dep}; ns={ns}; "
        f"sel=$(kubectl get deployment $dep -n $ns -o go-template={tmpl} | sed 's/,$//'); "
        f"echo {SHOW_BEGIN}; kubectl get deployment $dep -n $ns -o json; echo {SHOW_SEP}; "
        f'kubectl get pods -n $ns -l "$sel" -o json 2>/dev/null; echo {SHOW_SEP2}; '
        f"kubectl get svc -n $ns -o json 2>/dev/null; echo {SHOW_END}"
    )

def format_show(report: dict, where: str = "", where_region: str = "") -> str:
    """Human-readable lines for the show report."""
    lines = [f"deployment/{report['deployment']} -n {report['namespace']}" + (f" on {where}" if where else "")]
    lines.append(f"  ready {report['ready']}/{report['replicas']}" + (f"  revision {report['revision']}" if report.get("revision") else ""))
    for block in report["containers"]:
        label = block["role"]
        lines.append(f"  {label} {block['name']}")
        lines.append(f"    image   {block['image']}")
        if block.get("digest"):
            lines.append(f"    digest  {block['digest']}")
        elif block.get("digests"):
            lines.append(f"    digest  {', '.join(block['digests'][:3])}" + (" …" if len(block["digests"]) > 3 else ""))
        if block.get("digest_note"):
            lines.append(f"            ({block['digest_note']})")
        if block.get("imagePullPolicy"):
            lines.append(f"    pull    {block['imagePullPolicy']}")
        if block.get("env"):
            lines.append("    env")
            for key, val in sorted(block["env"].items()):
                lines.append(f"      {key}={val}")
    for svc in report.get("services") or []:
        lines.append(f"  service {svc['name']}  {svc['type']}  {svc['clusterIP']}")
        for p in svc["ports"]:
            node = f" nodePort {p['nodePort']}" if p.get("nodePort") else ""
            lines.append(f"    port    {p['port']} -> {p['targetPort']}/{p['protocol']}{node}" + (f" ({p['name']})" if p.get("name") else ""))  # noqa: E501
        lines.append(f"    dns     {svc['dns']}")
        port = svc["ports"][0]["port"] if svc["ports"] else "PORT"
        lines.append(f"    connect {settings.tool} k8s forward {svc['name']} {port} -n {report['namespace']}" + (f" -R {where_region}" if where_region else ""))  # noqa: E501
    return "\n".join(lines)

def inventory_command(clusters: list[tuple[str, ...]]) -> str:
    """Deployments, StatefulSets, CronJobs and Argo WorkflowTemplates of every cluster, one SSH hop."""
    script = (
        f"kubectl get deploy,sts,cronjob -A -o jsonpath={shlex.quote(_INVENTORY_JSONPATH)} 2>/dev/null; "
        "kubectl get workflowtemplates -A --no-headers 2>/dev/null | awk '{print \"WorkflowTemplate\\t\"$1\"\\t\"$2\"\\t\\t\"}'"
    )
    return _as_user_loop(clusters, script)

def health_command(clusters: list[tuple]) -> str:
    """(cluster name, OS user, namespaces, pod name prefixes[, GKE cluster]) -> one hop printing `### cluster ns` + JSON per namespace.
    User "" = the login user itself (ssdev). A namespace that can't be read (no kubeconfig, a kubectl error: the JSON
    parse fails) prints `!!! cluster ns failed` and makes the hop exit 1, so a failure never reads as zero pods."""
    import base64

    b64 = base64.b64encode(HEALTH_PY.encode()).decode()
    parts = ["rc=0"]
    for c in clusters:
        name, user, namespaces, prefixes = c[:4]
        gke = c[4] if len(c) > 4 else ""
        for ns in namespaces:
            script = (f"echo '### {name} {ns}'; kubectl get pods -n {shlex.quote(ns)} -o json | "
                      f'python3 -c "$(echo {b64} | base64 -d)" ' + " ".join(shlex.quote(x) for x in prefixes))
            failed = shlex.quote(f"!!! {name} {ns} failed")
            parts.append(f"{as_user(user, script, gke)} || {{ rc=1; echo {failed}; }}")
    return "; ".join([*parts, "exit $rc"])
