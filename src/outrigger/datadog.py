"""Read-only Datadog API: monitors and metric queries.

Keys from the environment or the env file (see configure()): DD_API_KEY (the org) and DD_APP_KEY (an application key;
reading monitors needs `monitors_read`, metrics `timeseries_query`). DD_SITE overrides api.datadoghq.com.
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from . import envfile

TIMEOUT = (15, 90)


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.env_file: Callable[[], Path] = lambda: Path.home() / ".env"  # where DD_API_KEY / DD_APP_KEY may be


settings = Settings()


def configure(**values: object) -> None:
    """Set any of Settings' fields."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such datadog setting: {name}")
        setattr(settings, name, value)


class DatadogError(RuntimeError):
    pass


def _base() -> str:
    return f"https://api.{os.environ.get('DD_SITE') or 'datadoghq.com'}"


def _headers() -> dict[str, str]:
    path = settings.env_file()
    keys = envfile.load_env(["DD_API_KEY", "DD_APP_KEY"], path)
    if not (keys["DD_API_KEY"] and keys["DD_APP_KEY"]):
        raise DatadogError(f"DD_API_KEY / DD_APP_KEY not set (env or {path})")
    return {"DD-API-KEY": keys["DD_API_KEY"], "DD-APPLICATION-KEY": keys["DD_APP_KEY"]}


def get(path: str, params: Optional[dict] = None) -> Any:
    with requests.Session() as session:
        session.trust_env = False  # public API: never through a proxy from the environment
        try:
            got = session.get(_base() + path, headers=_headers(), params=params, timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise DatadogError(f"could not reach {_base()} ({exc.__class__.__name__})") from exc
    if got.status_code == 403:
        raise DatadogError(f"Datadog 403 on {path}: the application key lacks the scope for it")
    if got.status_code >= 400:
        raise DatadogError(f"Datadog {got.status_code} on {path}: {got.text[:200]}")
    return got.json()


def monitors(query: str) -> list[dict]:
    """Monitors matching a manage-page query (e.g. `notification:slack-ai-alerts`), with per-group state."""
    found = get("/api/v1/monitor/search", {"query": query, "per_page": 100}).get("monitors", [])
    return [get(f"/api/v1/monitor/{m['id']}", {"group_states": "all"}) for m in found]


def query(metric_query: str, days: float) -> list[dict]:
    """Timeseries for a metric query over the last `days`; each series as {scope, total, days_with_data}."""
    now = int(time.time())
    data = get("/api/v1/query", {"from": now - int(days * 86400), "to": now, "query": metric_query})
    out = []
    for s in data.get("series", []):
        points = [p[1] for p in s.get("pointlist", []) if p[1]]
        out.append({"scope": s.get("scope", ""), "total": sum(points), "days_with_data": len(points)})
    return sorted(out, key=lambda s: -s["total"])


def scope_tags(scope: str) -> dict[str, str]:
    """`a:1,b:2,region:x,region:y` -> {a: 1, b: 2, region: x} (first value wins)."""
    tags: dict[str, str] = {}
    for part in scope.split(","):
        key, _, value = part.partition(":")
        tags.setdefault(key.strip(), value.strip())
    return tags


def monitor_service(monitor: dict, services: list[str]) -> Optional[str]:
    """Which of `services` a monitor is about: its `service:` tag, else the metric name's first segment."""
    tags = ",".join(monitor.get("tags", []))
    for svc in services:
        if f"service:{svc}" in tags:
            return svc
    head = monitor.get("query", "").split("{", 1)[0]
    return next((svc for svc in services if svc in head), None)
