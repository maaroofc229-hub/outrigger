"""Kubernetes object and Helm release diffing: normalise two manifests and show what differs.

The questions it answers:
  1. Is an object in one cluster configured like the same object in another? Both sides are normalised with the server
     noise and the defaults removed, so only what a person set shows up.
  2. Does a release's values and every rendered template match what is running? The values and each template in
     `helm get manifest` (or a local `helm template`) are compared against the live object.

Remote side: `kubectl get KIND NAME -n NS -o yaml` between markers (see the k8s module), or a single-hop script for a
whole Helm release. Local side: PyYAML normalisation (keys sorted, so ordering never shows up) and a unified diff;
optional host tools `difft` (difftastic) or `dyff` when a tool is asked for (`emit_pair_diff`).

Settings: `configure(...)` names the marker prefix that brackets the remote output and the console that prints the
results (any object with a rich-style `print(text, highlight=...)`). The defaults print plain text.
"""

from __future__ import annotations

import copy
import difflib
import re
import shlex
import shutil
from pathlib import Path
from typing import Any, Optional

import yaml

from . import request_log


# What kubectl / the API server / helm / controllers add; none of it is configuration.
class Settings:
    """What the caller tells this module about itself."""

    marker_prefix = "__K8S_MANIFEST"  # brackets the remote output: {prefix}_BEGIN__ and {prefix}_END__
    console = None  # set below; anything with print(text, highlight=...) works


class _PlainConsole:
    """Prints without the [tag] markup a rich console would render."""

    def print(self, text: object = "", highlight: bool = True, **_: object) -> None:  # noqa: ARG002
        print(re.sub(r"\[/?[a-z ]+\]", "", str(text)))


Settings.console = _PlainConsole()
settings = Settings()
BEGIN = END = ""


def configure(**values: object) -> None:
    """Set any of Settings' fields; the markers are rebuilt from the prefix."""
    for name, value in values.items():
        if not hasattr(Settings, name):
            raise TypeError(f"no such k8s_diff setting: {name}")
        setattr(settings, name, value)
    _apply_markers()


def _apply_markers() -> None:
    global BEGIN, END
    BEGIN, END = f"{settings.marker_prefix}_BEGIN__", f"{settings.marker_prefix}_END__"


_apply_markers()


VOLATILE_METADATA = ("managedFields", "uid", "resourceVersion", "creationTimestamp", "generation", "selfLink")
VOLATILE_ANNOTATIONS = (
    "kubectl.kubernetes.io/last-applied-configuration",
    "kubectl.kubernetes.io/restartedAt",
    "deployment.kubernetes.io/revision",
    "deprecated.daemonset.template.generation",
    "meta.helm.sh/release-name",
    "meta.helm.sh/release-namespace",
    "cloud.google.com/neg-status",
    "autoscaling.alpha.kubernetes.io/conditions",
    "autoscaling.alpha.kubernetes.io/current-metrics",
)
FLUX_LABELS = (
    "helm.toolkit.fluxcd.io/name",
    "helm.toolkit.fluxcd.io/namespace",
    "kustomize.toolkit.fluxcd.io/name",
    "kustomize.toolkit.fluxcd.io/namespace",
)
_WORKLOAD_DEFAULTS = {
    "progressDeadlineSeconds": 600,
    "revisionHistoryLimit": 10,
    "podManagementPolicy": "OrderedReady",
    "persistentVolumeClaimRetentionPolicy": {"whenDeleted": "Retain", "whenScaled": "Retain"},
}
_POD_SPEC_DEFAULTS = {
    "dnsPolicy": "ClusterFirst",
    "restartPolicy": "Always",
    "schedulerName": "default-scheduler",
    "securityContext": {},
    "terminationGracePeriodSeconds": 30,
    "enableServiceLinks": True,
}
_CONTAINER_DEFAULTS = {
    "terminationMessagePath": "/dev/termination-log",
    "terminationMessagePolicy": "File",
    "resources": {},
}
_PROBE_DEFAULTS = {
    "timeoutSeconds": 1,
    "periodSeconds": 10,
    "successThreshold": 1,
    "failureThreshold": 3,
}
_SERVICE_SPEC_DEFAULTS = {
    "type": "ClusterIP",
    "sessionAffinity": "None",
    "internalTrafficPolicy": "Cluster",
    "ipFamilies": ["IPv4"],
    "ipFamilyPolicy": "SingleStack",
}
_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9.\-]*[a-z0-9])?$")  # kubectl kinds, names and namespaces
_KIND_RE = re.compile(r"^[a-z0-9]([a-z0-9.\-]*[a-z0-9])?(/[a-z0-9]([a-z0-9.\-]*[a-z0-9])?)?$")  # also deploy/name


def manifest_command(kind: str, name: str, namespace: str) -> str:
    """`kubectl get KIND NAME -n NS -o yaml` between the markers. Rejects anything that is not a plain
    Kubernetes name: the three go into a shell command on the mgmt host."""
    for value, pattern, what in ((kind, _KIND_RE, "kind"), (name, _NAME_RE, "name"), (namespace, _NAME_RE, "namespace")):
        if not pattern.match(value):
            raise ValueError(f"{value!r} is not a Kubernetes {what}")
    return f"echo {BEGIN}; kubectl get {shlex.quote(kind)} {shlex.quote(name)} -n {shlex.quote(namespace)} -o yaml 2>&1; echo {END}"


def between_markers(output: str) -> str:
    """The YAML a manifest_command printed. The echoed command line holds both markers too: take the last pair."""
    end = output.rfind(END)
    start = output.rfind(BEGIN, 0, end) if end >= 0 else -1
    if start < 0:
        request_log.not_checked("the remote command's answer")
        raise ValueError("no manifest markers found (remote command failed?)")
    return output[start + len(BEGIN):end].strip("\n")


def load_manifest(text: str) -> dict:
    """The object kubectl printed, or ValueError with kubectl's message: an error line ("the server doesn't
    have a resource type …") is what lands between the markers when the get fails."""
    try:
        doc = yaml.safe_load(text) if text.strip() else None
    except yaml.YAMLError:
        doc = None
    if not isinstance(doc, dict) or "kind" not in doc:
        raise ValueError(text.strip()[:300] or "nothing printed (object not found?)")
    return doc


def load_manifests(text: str) -> list[dict]:
    """Every Kubernetes object in a multi-document YAML string (e.g. `helm get manifest` or `helm template`)."""
    try:
        docs = list(yaml.safe_load_all(text or ""))
    except yaml.YAMLError:
        return []
    return [d for d in docs if isinstance(d, dict) and d.get("kind") and (d.get("metadata") or {}).get("name")]


def object_key(doc: dict) -> str:
    """`Kind/name` of a Kubernetes object dict."""
    return f"{doc.get('kind', '?')}/{(doc.get('metadata') or {}).get('name', '?')}"


def object_from_file(text: str, name: str) -> str:
    """The document called `name` in a YAML file (one or several documents), or the file's only object, as YAML;
    ValueError naming what the file holds otherwise."""
    try:
        docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict) and d.get("kind")]
    except yaml.YAMLError as exc:
        raise ValueError(f"not YAML: {exc}") from exc
    found = [d for d in docs if (d.get("metadata") or {}).get("name") == name] or (docs if len(docs) == 1 else [])
    if len(found) != 1:
        held = ", ".join(f"{d['kind']}/{(d.get('metadata') or {}).get('name')}" for d in docs) or "no Kubernetes objects"
        raise ValueError(f"{'several objects' if found else 'no object'} named {name!r} ({held})")
    return yaml.safe_dump(found[0])


def _clean_metadata(meta: dict) -> None:
    for key in VOLATILE_METADATA:
        meta.pop(key, None)
    annotations = meta.get("annotations")
    if isinstance(annotations, dict):
        for key in VOLATILE_ANNOTATIONS:
            annotations.pop(key, None)
        if not annotations:
            meta.pop("annotations", None)
    elif "annotations" in meta and not annotations:
        meta.pop("annotations", None)


def _pod_templates(spec: dict) -> list[dict]:
    out = []
    if isinstance(spec.get("template"), dict):
        out.append(spec["template"])
    job_tmpl = (spec.get("jobTemplate") or {}).get("spec") if isinstance(spec.get("jobTemplate"), dict) else None
    if isinstance(job_tmpl, dict) and isinstance(job_tmpl.get("template"), dict):
        out.append(job_tmpl["template"])
    return out


def _strip_nulls(obj: Any) -> Any:
    if isinstance(obj, dict):
        for k in [k for k, v in obj.items() if v is None]:
            obj.pop(k, None)
        for v in obj.values():
            _strip_nulls(v)
    elif isinstance(obj, list):
        for item in obj:
            _strip_nulls(item)
    return obj


def _normalize_container_spec(c: dict) -> None:
    res = c.get("resources")
    if isinstance(res, dict):
        for section in ("limits", "requests"):
            sec = res.get(section)
            if isinstance(sec, dict):
                for k, v in list(sec.items()):
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        sec[k] = str(v)
    for vm in c.get("volumeMounts") or []:
        if isinstance(vm, dict) and vm.get("readOnly") is False:
            vm.pop("readOnly", None)


def _clean_doc(doc: dict, keep_status: bool = False) -> dict:
    doc = copy.deepcopy(doc)
    if isinstance(doc.get("metadata"), dict):
        _clean_metadata(doc["metadata"])
        _strip_nulls(doc["metadata"])
    spec = doc.get("spec")
    if isinstance(spec, dict):
        _strip_nulls(spec)
        for tmpl in _pod_templates(spec):
            if isinstance(tmpl.get("metadata"), dict):
                _clean_metadata(tmpl["metadata"])
                if not tmpl["metadata"]:
                    tmpl.pop("metadata", None)
            t_spec = tmpl.get("spec")
            if isinstance(t_spec, dict):
                for key in ("containers", "initContainers"):
                    for c in t_spec.get(key) or []:
                        if isinstance(c, dict):
                            _normalize_container_spec(c)
        if doc.get("kind") == "Service":
            if spec.get("clusterIP") and spec.get("clusterIP") != "None":
                spec.pop("clusterIP", None)
            if spec.get("clusterIPs") and spec.get("clusterIPs") != ["None"]:
                spec.pop("clusterIPs", None)
    if not keep_status:
        doc.pop("status", None)
    return doc


def _dump(doc: Any) -> str:
    return yaml.safe_dump(doc, sort_keys=True, default_flow_style=False, width=120)


def clean_doc(doc: str | dict, keep_status: bool = False) -> dict:
    """Copy of `doc` with volatile server metadata and status removed."""
    d = doc if isinstance(doc, dict) else load_manifest(doc)
    return _clean_doc(d, keep_status=keep_status)


def dump_manifest(doc: str | dict, keep_status: bool = False) -> str:
    """Sorted YAML of a Kubernetes object dict (or YAML string), with volatile metadata stripped."""
    if isinstance(doc, str):
        return strip_manifest(doc, keep_status=keep_status)
    return _dump(_clean_doc(doc, keep_status=keep_status))


def dump_values(values: dict) -> str:
    """Sorted YAML of a Helm values dict."""
    return _dump(values or {})


def strip_manifest(text: str | dict, keep_status: bool = False) -> str:
    """The object without server bookkeeping, as sorted YAML. Not an object (kubectl error): ValueError."""
    doc = copy.deepcopy(text) if isinstance(text, dict) else load_manifest(text)
    if not isinstance(doc, dict) or "kind" not in doc:
        raise ValueError("not a Kubernetes object")
    return _dump(_clean_doc(doc, keep_status=keep_status))


def _pop_defaults(live: dict, tmpl: dict, defaults: dict[str, Any]) -> None:
    for k, default_val in defaults.items():
        if k not in tmpl and live.get(k) == default_val:
            live.pop(k, None)


def _strip_labels(live_meta: dict, tmpl_meta: dict) -> None:
    live_labels = live_meta.get("labels")
    tmpl_labels = tmpl_meta.get("labels") if isinstance(tmpl_meta.get("labels"), dict) else {}
    if isinstance(live_labels, dict):
        for key in (*FLUX_LABELS, "app.kubernetes.io/managed-by", "helm.sh/chart"):
            if key not in tmpl_labels:
                live_labels.pop(key, None)
        if not live_labels and "labels" not in tmpl_meta:
            live_meta.pop("labels", None)


def _reconcile_containers(live_list: list, tmpl_list: list) -> None:
    by_name = {c.get("name"): c for c in tmpl_list if isinstance(c, dict) and c.get("name")}
    for i, c in enumerate(live_list):
        if not isinstance(c, dict):
            continue
        tc = by_name.get(c.get("name")) or (tmpl_list[i] if i < len(tmpl_list) and isinstance(tmpl_list[i], dict) else {})
        _pop_defaults(c, tc, _CONTAINER_DEFAULTS)
        if "imagePullPolicy" not in tc and c.get("imagePullPolicy") in ("IfNotPresent", "Always"):
            c.pop("imagePullPolicy", None)
        t_ports = tc.get("ports") if isinstance(tc.get("ports"), list) else []
        for j, p in enumerate(c.get("ports") or []):
            tp = t_ports[j] if j < len(t_ports) and isinstance(t_ports[j], dict) else {}
            if isinstance(p, dict) and "protocol" not in tp and p.get("protocol") == "TCP":
                p.pop("protocol", None)
        for probe_key in ("livenessProbe", "readinessProbe", "startupProbe"):
            probe = c.get(probe_key)
            t_probe = tc.get(probe_key) if isinstance(tc.get(probe_key), dict) else None
            if isinstance(probe, dict) and t_probe is not None:
                _pop_defaults(probe, t_probe, _PROBE_DEFAULTS)
                http_get, t_http = probe.get("httpGet"), t_probe.get("httpGet")
                if isinstance(http_get, dict) and isinstance(t_http, dict):
                    if "scheme" not in t_http and http_get.get("scheme") == "HTTP":
                        http_get.pop("scheme", None)


def _reconcile_pod_spec(live_pod: dict, tmpl_pod: dict) -> None:
    _pop_defaults(live_pod, tmpl_pod, _POD_SPEC_DEFAULTS)
    if "serviceAccount" not in tmpl_pod and live_pod.get("serviceAccount") in (live_pod.get("serviceAccountName"), "default"):
        live_pod.pop("serviceAccount", None)
    if "serviceAccountName" not in tmpl_pod and live_pod.get("serviceAccountName") == "default":
        live_pod.pop("serviceAccountName", None)
    for key in ("containers", "initContainers"):
        if isinstance(live_pod.get(key), list):
            _reconcile_containers(live_pod[key], tmpl_pod.get(key) if isinstance(tmpl_pod.get(key), list) else [])
    t_vols = {v.get("name"): v for v in (tmpl_pod.get("volumes") or []) if isinstance(v, dict) and v.get("name")}
    for v in live_pod.get("volumes") or []:
        if not isinstance(v, dict):
            continue
        tv = t_vols.get(v.get("name")) or {}
        for src in ("configMap", "secret"):
            if isinstance(v.get(src), dict) and isinstance(tv.get(src), dict):
                if "defaultMode" not in tv[src] and v[src].get("defaultMode") == 420:
                    v[src].pop("defaultMode", None)


def reconcile_chart_values(declared: dict, live_all: dict, live_user: dict | None = None) -> tuple[dict, dict]:
    """Prepare `(declared, live_all)` for chart-fallback values diffing:
    - Drops `None` keys from `declared` when absent/None in `live_all` (Helm coalesces `null` values by deleting keys).
    - Filters `live_all` (`helm get values -a`) to keys present in `declared` or `live_user` (`helm get values`),
      so subchart default trees (e.g. `redis.*` from `charts/redis-*.tgz`) not in the chart's own `values.yaml`
      or user overrides do not flood the diff."""
    user = live_user if isinstance(live_user, dict) else {}

    def walk_decl(d: Any, la: Any) -> Any:
        if not isinstance(d, dict):
            return copy.deepcopy(d)
        la_dict = la if isinstance(la, dict) else {}
        out = {}
        for k, v in d.items():
            if v is None and la_dict.get(k) is None:
                continue
            out[k] = walk_decl(v, la_dict.get(k))
        return out

    def walk_live(la: Any, d: Any, u: Any) -> Any:
        if not isinstance(la, dict):
            return copy.deepcopy(la)
        d_dict = d if isinstance(d, dict) else {}
        u_dict = u if isinstance(u, dict) else {}
        if not d_dict and not u_dict:
            return copy.deepcopy(la)
        out = {}
        for k, v in la.items():
            if k not in d_dict and k not in u_dict:
                continue
            if v is None and d_dict.get(k) is None and u_dict.get(k) is None:
                continue
            if isinstance(v, dict) and (isinstance(d_dict.get(k), dict) or isinstance(u_dict.get(k), dict)):
                out[k] = walk_live(v, d_dict.get(k), u_dict.get(k))
            else:
                out[k] = copy.deepcopy(v)
        return out

    return walk_decl(declared, live_all), walk_live(live_all, declared, user)


def strip_for_template(live_doc: str | dict, template_doc: str | dict) -> dict:
    """Clean `live_doc` for comparing against a rendered template (`helm get manifest`, `helm template`, or `-f FILE`).
    Drops Kubernetes API server defaults and Flux/Helm controller labels from `live_doc` when `template_doc` did not
    set them, while keeping any real drift on the cluster."""
    tmpl = _clean_doc(template_doc if isinstance(template_doc, dict) else load_manifest(template_doc))
    live = _clean_doc(live_doc if isinstance(live_doc, dict) else load_manifest(live_doc))
    t_meta = tmpl.get("metadata") if isinstance(tmpl.get("metadata"), dict) else {}
    l_meta = live.get("metadata") if isinstance(live.get("metadata"), dict) else {}
    if "namespace" not in t_meta:
        l_meta.pop("namespace", None)
    _strip_labels(l_meta, t_meta)

    t_spec = tmpl.get("spec") if isinstance(tmpl.get("spec"), dict) else {}
    l_spec = live.get("spec") if isinstance(live.get("spec"), dict) else {}
    kind = live.get("kind")
    if kind in ("Deployment", "StatefulSet", "DaemonSet"):
        _pop_defaults(l_spec, t_spec, _WORKLOAD_DEFAULTS)
        default_strat = {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}}
        if "strategy" not in t_spec and l_spec.get("strategy") == default_strat:
            l_spec.pop("strategy", None)
        elif isinstance(t_spec.get("strategy"), dict) and isinstance(l_spec.get("strategy"), dict):
            if "rollingUpdate" not in t_spec["strategy"] and l_spec["strategy"].get("rollingUpdate") == default_strat["rollingUpdate"]:
                l_spec["strategy"].pop("rollingUpdate", None)
        if "updateStrategy" not in t_spec and l_spec.get("updateStrategy") in (
            {"type": "RollingUpdate"},
            {"type": "RollingUpdate", "rollingUpdate": {"partition": 0}},
        ):
            l_spec.pop("updateStrategy", None)
        if kind == "StatefulSet" and isinstance(l_spec.get("volumeClaimTemplates"), list):
            t_vcts = t_spec.get("volumeClaimTemplates") if isinstance(t_spec.get("volumeClaimTemplates"), list) else []
            for i, l_vct in enumerate(l_spec["volumeClaimTemplates"]):
                t_vct = t_vcts[i] if i < len(t_vcts) and isinstance(t_vcts[i], dict) else {}
                if not isinstance(l_vct, dict):
                    continue
                l_vct.pop("status", None)
                if "apiVersion" not in t_vct and l_vct.get("apiVersion") == "v1":
                    l_vct.pop("apiVersion", None)
                if "kind" not in t_vct and l_vct.get("kind") == "PersistentVolumeClaim":
                    l_vct.pop("kind", None)
                if isinstance(l_vct.get("metadata"), dict):
                    _clean_metadata(l_vct["metadata"])
                    _strip_labels(l_vct["metadata"], t_vct.get("metadata") if isinstance(t_vct.get("metadata"), dict) else {})
                l_vs = l_vct.get("spec") if isinstance(l_vct.get("spec"), dict) else {}
                t_vs = t_vct.get("spec") if isinstance(t_vct.get("spec"), dict) else {}
                if "volumeMode" not in t_vs and l_vs.get("volumeMode") == "Filesystem":
                    l_vs.pop("volumeMode", None)
    for l_pt, t_pt in zip(_pod_templates(l_spec), _pod_templates(t_spec)):
        if isinstance(l_pt.get("metadata"), dict):
            _strip_labels(l_pt["metadata"], t_pt.get("metadata") if isinstance(t_pt.get("metadata"), dict) else {})
            if not l_pt["metadata"] and "metadata" not in t_pt:
                l_pt.pop("metadata", None)
        if isinstance(l_pt.get("spec"), dict):
            _reconcile_pod_spec(l_pt["spec"], t_pt.get("spec") if isinstance(t_pt.get("spec"), dict) else {})
    if kind == "Service":
        _pop_defaults(l_spec, t_spec, _SERVICE_SPEC_DEFAULTS)
        if "clusterIPs" not in t_spec and l_spec.get("clusterIPs") == ["None"]:
            l_spec.pop("clusterIPs", None)
        t_ports = t_spec.get("ports") if isinstance(t_spec.get("ports"), list) else []
        for i, p in enumerate(l_spec.get("ports") or []):
            tp = t_ports[i] if i < len(t_ports) and isinstance(t_ports[i], dict) else {}
            if not isinstance(p, dict):
                continue
            if "protocol" not in tp and p.get("protocol") == "TCP":
                p.pop("protocol", None)
            if "targetPort" not in tp and p.get("targetPort") == p.get("port"):
                p.pop("targetPort", None)
    if kind == "ServiceAccount" and "secrets" not in t_spec and "secrets" not in tmpl:
        live.pop("secrets", None)
    return live


def diff_paths(a: Any, b: Any, prefix: str = "", limit: int = 8) -> list[str]:
    """Dotted paths where `a` and `b` differ (up to `limit`), for one-line drift summaries."""
    out: list[str] = []

    def walk(x: Any, y: Any, path: str) -> None:
        if len(out) >= limit or x == y:
            return
        if isinstance(x, dict) and isinstance(y, dict):
            for k in sorted(set(x) | set(y)):
                walk(x.get(k, "__missing__"), y.get(k, "__missing__"), f"{path}.{k}" if path else str(k))
            return
        if isinstance(x, list) and isinstance(y, list) and len(x) == len(y):
            for i, (xi, yi) in enumerate(zip(x, y)):
                walk(xi, yi, f"{path}[{i}]")
            return
        out.append(path or ".")

    walk(a, b, prefix)
    return out


def unified_diff(a: str, b: str, label_a: str, label_b: str) -> str:
    """Unified diff of two normalised manifests ('' when identical)."""
    lines = difflib.unified_diff(a.splitlines(keepends=True), b.splitlines(keepends=True), fromfile=label_a, tofile=label_b, n=3)
    return "".join(lines)


_DIFF_TOOLS = frozenset({"auto", "difft", "dyff", "unified"})


def parse_diff_tool(tool: str) -> str:
    """Resolve ``auto|difft|dyff|unified`` to a concrete renderer (raises ValueError when invalid or missing binary)."""
    name = (tool or "auto").strip().lower()
    if name not in _DIFF_TOOLS:
        raise ValueError(f"--tool must be one of auto, difft, dyff, unified (got {tool!r})")
    if name == "auto":
        return "difft" if shutil.which("difft") else "unified"
    if name == "difft" and not shutil.which("difft"):
        raise ValueError("difft (difftastic) is not on PATH; install it or use --tool unified")
    if name == "dyff" and not shutil.which("dyff"):
        raise ValueError("dyff is not on PATH; install with `brew install dyff` or use --tool unified")
    return name


def emit_pair_diff(
    path_a: Path,
    text_a: str,
    label_a: str,
    path_b: Path,
    text_b: str,
    label_b: str,
    tool: str,
    *,
    is_tty: bool = True,
) -> None:
    """Write two YAML/text files and print a side-by-side or unified diff (difft, dyff, or built-in unified)."""
    path_a.parent.mkdir(parents=True, exist_ok=True)
    path_b.parent.mkdir(parents=True, exist_ok=True)
    path_a.write_text(text_a)
    path_b.write_text(text_b)
    renderer = parse_diff_tool(tool)
    color = "always" if is_tty else "never"
    if renderer == "difft":
        request_log.call(["difft", "--color", color, str(path_a), str(path_b)])
    elif renderer == "dyff":
        request_log.call(["dyff", "between", "--omit-header", f"--color={color}", str(path_a), str(path_b)])
    else:
        print(unified_diff(text_a, text_b, label_a, label_b), end="")
    console = settings.console

    console.print(f"[dim]saved: {path_a}  {path_b}[/dim]")


def emit_release_manifest_diffs(
    templates: list[dict],
    base_dir: Path,
    *,
    manifest_source: str,
    live_label: str,
    tool: str,
    raw: bool,
    is_tty: bool = True,
    missing_note: Optional[str] = None,
) -> bool:
    """Per-object template vs live files under ``base_dir``; print diffs for drifted or missing objects."""
    console = settings.console

    has_diff = False
    base_dir.mkdir(parents=True, exist_ok=True)
    for t in templates:
        key = t["object"]
        slug = key.replace("/", "_")
        st = t.get("status", "ok")
        if st == "ok" and not raw:
            console.print(f"[green]template identical[/green]: {manifest_source} {key} == live {key}", highlight=False)
            continue
        if st == "missing":
            has_diff = True
            note = missing_note or f"(present in {manifest_source})"
            console.print(f"[red]template missing in cluster[/red]: {key} {note}", highlight=False)
            tmpl_doc = t.get("template") or {}
            live_doc = t.get("live") or {}
            s_tmpl = dump_manifest(tmpl_doc, keep_status=raw)
            s_live = dump_manifest(live_doc, keep_status=raw) if live_doc else ""
            emit_pair_diff(
                base_dir / f"{slug}-template.yaml",
                s_tmpl,
                f"{manifest_source} {key}",
                base_dir / f"{slug}-live.yaml",
                s_live or "{}",
                f"{live_label} {key}",
                tool,
                is_tty=is_tty,
            )
            continue
        tmpl_doc = t.get("template") or {}
        live_doc = t.get("live") or {}
        s_tmpl = dump_manifest(tmpl_doc, keep_status=raw)
        s_live = dump_manifest(live_doc, keep_status=raw)
        if s_tmpl == s_live:
            console.print(f"[green]template identical[/green]: {manifest_source} {key} == live {key}", highlight=False)
            continue
        has_diff = True
        emit_pair_diff(
            base_dir / f"{slug}-template.yaml",
            s_tmpl,
            f"{manifest_source} {key}",
            base_dir / f"{slug}-live.yaml",
            s_live,
            f"{live_label} {key}",
            tool,
            is_tty=is_tty,
        )
    return has_diff


def env_map(container: dict) -> dict[str, str]:
    """Plain env values and `<secret:…>` / `<ref:…>` placeholders for valueFrom entries."""
    env: dict[str, str] = {}
    for e in container.get("env") or []:
        name = e.get("name")
        if not name:
            continue
        if "value" in e:
            env[name] = str(e["value"])
            continue
        ref = (e.get("valueFrom") or {}).get("secretKeyRef") or (e.get("valueFrom") or {}).get("configMapKeyRef") or {}
        kind = "secret" if "secretKeyRef" in (e.get("valueFrom") or {}) else "ref"
        env[name] = f"<{kind}:{ref.get('name', '?')}/{ref.get('key', '?')}>"
    return env


def env_of(manifest: str) -> dict[str, dict[str, str]]:
    """{container or template step: {ENV: value}} from a Deployment / WorkflowTemplate manifest, secrets as
    <secret:NAME/KEY>: a quick "what does it run with" without reading the whole YAML."""
    try:
        doc = load_manifest(manifest)
    except ValueError:
        return {}
    out: dict[str, dict[str, str]] = {}
    spec = doc.get("spec") or {}
    containers: list[tuple[str, dict]] = []
    for t in spec.get("templates") or []:  # Argo WorkflowTemplate
        c = t.get("container") or t.get("script")
        if c:
            containers.append((t.get("name", "?"), c))
    pod_spec = ((spec.get("template") or {}).get("spec") or {})
    for c in pod_spec.get("initContainers") or []:
        containers.append((c.get("name", "?"), c))
    for c in pod_spec.get("containers") or []:
        containers.append((c.get("name", "?"), c))
    for name, c in containers:
        out[name] = env_map(c)
    return out



def object_diff_json(kind: str, name: str, namespace: str, labels: list[str], a: str, b: str) -> dict:
    """The object diff as one record: identical flag, the two labels and a unified diff (empty when identical)."""
    import difflib

    unified = "".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), labels[0], labels[1]))
    return {"kind": kind, "name": name, "namespace": namespace, "labels": labels, "identical": a == b, "diff": unified}
