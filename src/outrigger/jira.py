"""Jira Cloud REST client (API v2: plain-text bodies).

Credentials: JIRA_EMAIL + JIRA_API_TOKEN (env, else the env file); the token comes from
id.atlassian.com/manage-profile/security/api-tokens. JIRA_URL overrides the site. What differs per user is a setting
(see configure()): the default site, the env file, the name of the tool in the hints, and the patterns for what a
ticket mentions.
"""
from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlsplit

import requests

from . import envfile

TOKEN_PAGE = "https://id.atlassian.com/manage-profile/security/api-tokens"
CONNECT_TIMEOUT, READ_TIMEOUT = 15, 30
_PROXY_ENV = ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
ISSUE_KEY = re.compile(r"^[A-Z][A-Z0-9]+-\d+$")
# My open tickets. Many projects close tickets without setting a resolution, so "resolution = Unresolved" keeps
# Done/Closed ones: go by status category.
MY_OPEN = "assignee = currentUser() AND statusCategory != Done ORDER BY updated DESC"
MY_ACTIVE = MY_OPEN
FILTER_ID_RE = re.compile(r"(?:[?&]filter=|^)(\d+)(?:$|[&#])")
ISSUE_FIELDS = ["summary", "status", "issuetype", "priority", "assignee", "reporter", "created", "updated",
                "labels", "components", "parent", "description", "comment"]
LIST_FIELDS = ["summary", "status", "issuetype", "priority", "assignee", "updated", "description"]


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.default_url = ""  # the site when JIRA_URL is not set (required then)
        self.tool = "jira"  # the name of the command-line tool in the hints
        self.env_file: Callable[[], Path] = lambda: Path.home() / ".env"  # where JIRA_EMAIL / JIRA_API_TOKEN may be
        self.mention_key = "mentions"  # the key of the mentions in Issue.as_dict()
        self.mention_pattern: Optional[re.Pattern] = None  # what a ticket mentions (site keys, ...); None = no mentions


settings = Settings()


def configure(**values: object) -> None:
    """Set any of Settings' fields."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such jira setting: {name}")
        setattr(settings, name, value)


class JiraError(Exception):
    pass


class JiraAuthError(JiraError):
    pass


def jira_url() -> str:
    url = (os.environ.get("JIRA_URL") or settings.default_url).rstrip("/")
    if not url:
        raise JiraError("no Jira site: set JIRA_URL")
    return url


def credentials() -> tuple[str, str]:
    path = settings.env_file()
    creds = envfile.load_env(["JIRA_EMAIL", "JIRA_API_TOKEN"], path)
    if not (creds["JIRA_EMAIL"] and creds["JIRA_API_TOKEN"]):
        raise JiraAuthError(f"JIRA_EMAIL / JIRA_API_TOKEN not set (env or {path}); run `{settings.tool} jira auth`")
    return creds["JIRA_EMAIL"], creds["JIRA_API_TOKEN"]


def issue_url(key: str) -> str:
    return f"{jira_url()}/browse/{key}"


def normalize_key(key: str) -> str:
    """CW-3220 from 'cw-3220', a browse URL, or 'CW-3220 something'."""
    text = key.strip()
    m = re.search(r"/browse/([A-Za-z][A-Za-z0-9]+-\d+)", text)
    if m:
        text = m.group(1)
    text = text.split()[0].upper() if text else text
    if not ISSUE_KEY.match(text):
        raise ValueError(f"not a Jira issue key: {key!r} (expected like CW-3220)")
    return text


def normalize_filter(filter_id_or_url: str) -> str:
    """Numeric filter ID from '16579' or 'https://<site>/issues/?filter=16579'."""
    text = filter_id_or_url.strip()
    m = FILTER_ID_RE.search(text)
    if not m:
        raise ValueError(f"not a Jira filter ID or URL: {filter_id_or_url!r} (expected like 16579 or ...?filter=16579)")
    return m.group(1)


@contextlib.contextmanager
def _without_proxy_env() -> Iterator[None]:
    """Drop tunnel proxy env for this call so nothing outside requests can inherit $ALL_PROXY."""
    saved = {k: os.environ[k] for k in _PROXY_ENV if k in os.environ}
    for k in saved:
        del os.environ[k]
    try:
        yield
    finally:
        os.environ.update(saved)


def _reach_hint(exc: requests.RequestException) -> str:
    tool, host = settings.tool, urlsplit(jira_url()).hostname
    if isinstance(exc, requests.exceptions.SSLError):
        return (f"Jira is public and {tool} ignores proxies; a TLS certificate error often means the process still "
                "inherited a region SOCKS tunnel ($ALL_PROXY / $HTTP(S)_PROXY) or another MITM on the path. "
                f"Try: env -u ALL_PROXY -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY {tool} jira auth --check")
    return (f"Jira is public and {tool} ignores proxies, so this is the network, most often slow DNS: "
            "`scutil --dns | head` shows the resolvers macOS tries, and a dead one costs 5s per lookup "
            f"before the fallback. Check with: dig +short {host}, then: {tool} jira auth --check")


def _send(method: str, url: str, **kwargs: Any) -> requests.Response:
    """Atlassian is public: never route it through a tunnel's proxy settings ($ALL_PROXY / $HTTPS_PROXY),
    which stall when the tunnel is down."""
    kwargs.setdefault("proxies", {})
    with _without_proxy_env():
        with requests.Session() as session:
            session.trust_env = False
            return session.request(method, url, **kwargs)


def _request(method: str, path: str, **kwargs: Any) -> Any:
    email, token = credentials()
    try:
        resp = _send(method, f"{jira_url()}/rest/api/2/{path.lstrip('/')}", auth=(email, token),
                     headers={"Accept": "application/json"}, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT), **kwargs)
    except requests.RequestException as exc:
        raise JiraError(f"could not reach {jira_url()} ({exc.__class__.__name__}). {_reach_hint(exc)}") from exc
    if resp.status_code in (401, 403):
        raise JiraAuthError(f"Jira rejected the credentials for {email} ({resp.status_code}); token page: {TOKEN_PAGE}")
    if resp.status_code == 404:
        raise JiraError(f"not found: {path}")
    if resp.status_code >= 400:
        detail = ""
        try:
            body = resp.json()
            detail = "; ".join(body.get("errorMessages") or []) or str(body.get("errors") or "")
        except ValueError:
            detail = resp.text[:300]
        raise JiraError(f"Jira {method} {path} -> {resp.status_code}: {detail}")
    return resp.json() if resp.content else None


# ---- models ---------------------------------------------------------------


@dataclass
class Comment:
    author: str
    created: str
    body: str


@dataclass
class Issue:
    key: str
    summary: str
    status: str
    status_category: str = ""  # new / indeterminate / done
    type: str = ""
    priority: str = ""
    assignee: str = ""
    reporter: str = ""
    created: str = ""
    updated: str = ""
    labels: list[str] = field(default_factory=list)
    components: list[str] = field(default_factory=list)
    parent: str = ""
    description: str = ""
    comments: list[Comment] = field(default_factory=list)

    @property
    def url(self) -> str:
        return issue_url(self.key)

    @property
    def mentions(self) -> list[str]:
        """Matches of the mention pattern (see configure()) anywhere in the ticket (summary, description, comments),
        first seen first; none when there is no pattern."""
        if settings.mention_pattern is None:
            return []
        text = "\n".join([self.summary, self.description, *(c.body for c in self.comments)])
        seen: list[str] = []
        for m in settings.mention_pattern.finditer(text):
            if m.group(0) not in seen:
                seen.append(m.group(0))
        return seen

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"key": self.key, "url": self.url, "summary": self.summary, "status": self.status,
                             "type": self.type, "priority": self.priority, "assignee": self.assignee, "reporter": self.reporter,
                             "created": self.created, "updated": self.updated, "labels": self.labels,
                             "components": self.components, "parent": self.parent}
        if settings.mention_pattern is not None:
            d[settings.mention_key] = self.mentions
        d.update({"description": self.description, "comments": [c.__dict__ for c in self.comments]})
        return d


def _name(obj: Optional[dict]) -> str:
    return (obj or {}).get("displayName") or (obj or {}).get("name") or ""


def _day(ts: str) -> str:
    return (ts or "")[:10]


def parse_issue(raw: dict) -> Issue:
    f = raw.get("fields") or {}
    comments = [Comment(author=_name(c.get("author")), created=_day(c.get("created", "")), body=c.get("body") or "")
                for c in (f.get("comment") or {}).get("comments") or []]
    return Issue(
        key=raw["key"], summary=f.get("summary") or "", status=_name(f.get("status")),
        status_category=((f.get("status") or {}).get("statusCategory") or {}).get("key") or "", type=_name(f.get("issuetype")),
        priority=_name(f.get("priority")), assignee=_name(f.get("assignee")) or "unassigned", reporter=_name(f.get("reporter")),
        created=_day(f.get("created", "")), updated=_day(f.get("updated", "")), labels=list(f.get("labels") or []),
        components=[_name(c) for c in f.get("components") or []], parent=(f.get("parent") or {}).get("key") or "",
        description=f.get("description") or "", comments=comments,
    )


# ---- calls ----------------------------------------------------------------


def whoami() -> str:
    me = _request("GET", "myself")
    return f"{me.get('displayName', '?')} <{me.get('emailAddress', '?')}>"


def get_issue(key: str) -> Issue:
    key = normalize_key(key)
    try:
        raw = _request("GET", f"issue/{key}", params={"fields": ",".join(ISSUE_FIELDS)})
    except JiraError as exc:
        if "not found" in str(exc):
            raise JiraError(f"no issue {key} at {jira_url()}") from exc
        raise
    return parse_issue(raw)


def search(jql: str = MY_OPEN, limit: int = 50, fields: Optional[list[str]] = None) -> list[Issue]:
    """Issues for a JQL query (newest updated first unless the JQL orders otherwise)."""
    issues: list[Issue] = []
    token: Optional[str] = None
    while len(issues) < limit:
        params: dict[str, Any] = {"jql": jql, "fields": ",".join(fields or LIST_FIELDS), "maxResults": min(100, limit - len(issues))}
        if token:
            params["nextPageToken"] = token
        page = _request("GET", "search/jql", params=params)
        issues.extend(parse_issue(r) for r in page.get("issues") or [])
        token = page.get("nextPageToken")
        if not token or page.get("isLast"):
            break
    return issues[:limit]


def add_comment(key: str, text: str) -> Comment:
    key = normalize_key(key)
    raw = _request("POST", f"issue/{key}/comment", json={"body": text})
    return Comment(author=_name(raw.get("author")), created=_day(raw.get("created", "")), body=raw.get("body") or text)


@dataclass
class LastComment:
    author: str
    author_id: str
    created: str  # full ISO timestamp, unlike Comment.created


def last_comment(key: str) -> Optional[LastComment]:
    """The newest comment on KEY (a search returns only the first 20 of a ticket's comments)."""
    raw = _request("GET", f"issue/{normalize_key(key)}/comment", params={"orderBy": "-created", "maxResults": 1})
    comments = (raw or {}).get("comments") or []
    if not comments:
        return None
    c = comments[0]
    return LastComment(author=_name(c.get("author")), author_id=(c.get("author") or {}).get("accountId") or "",
                       created=c.get("created") or "")


def account_id() -> str:
    """The logged-in user's accountId (Jira Cloud assigns by id, not by name)."""
    return _request("GET", "myself")["accountId"]


def create_issue(project: str, summary: str, *, issue_type: str = "Task", description: str = "",
                 labels: Optional[list[str]] = None, components: Optional[list[str]] = None,
                 priority: Optional[str] = None, parent: Optional[str] = None,
                 assignee_id: Optional[str] = None) -> str:
    """Create an issue and return its key. `description` is plain text / Jira wiki markup (API v2)."""
    fields: dict[str, Any] = {"project": {"key": project.upper()}, "issuetype": {"name": issue_type}, "summary": summary}
    if description:
        fields["description"] = description
    if labels:
        fields["labels"] = labels
    if components:
        fields["components"] = [{"name": c} for c in components]
    if priority:
        fields["priority"] = {"name": priority}
    if parent:
        fields["parent"] = {"key": normalize_key(parent)}
    if assignee_id:
        fields["assignee"] = {"accountId": assignee_id}
    return _request("POST", "issue", json={"fields": fields})["key"]


def update_issue(key: str, *, summary: Optional[str] = None, description: Optional[str] = None) -> None:
    """Replace the summary and/or the description (plain text / Jira wiki markup, API v2); None leaves it."""
    fields: dict[str, Any] = {}
    if summary is not None:
        fields["summary"] = summary
    if description is not None:
        fields["description"] = description
    if fields:
        _request("PUT", f"issue/{normalize_key(key)}", json={"fields": fields})


# ---- status moves ---------------------------------------------------------


@dataclass
class Transition:
    id: str
    name: str  # the move, e.g. "Start Progress"
    to_status: str  # where it lands, e.g. "In Progress"
    to_category: str  # new / indeterminate / done


def transitions(key: str) -> list[Transition]:
    """The status moves Jira allows on the ticket now (projects name their statuses differently)."""
    raw = _request("GET", f"issue/{normalize_key(key)}/transitions")
    return [Transition(id=str(t.get("id")), name=t.get("name") or "", to_status=_name(t.get("to")),
                       to_category=(((t.get("to") or {}).get("statusCategory") or {}).get("key") or ""))
            for t in (raw or {}).get("transitions") or []]


def pick_transition(moves: list[Transition], category: str, prefer: tuple[str, ...] = ()) -> Optional[Transition]:
    """The move into status category `category` (indeterminate = in progress, done = done); among several, the
    one whose target status is named like one in `prefer`, else Jira's first."""
    fits = [t for t in moves if t.to_category == category]
    for name in prefer:
        for t in fits:
            if t.to_status.lower() == name.lower():
                return t
    return fits[0] if fits else None


def move(key: str, transition: Transition) -> None:
    """Apply one status move. A move that needs fields (a resolution screen) fails here: do that one in Jira."""
    _request("POST", f"issue/{normalize_key(key)}/transitions", json={"transition": {"id": transition.id}})
