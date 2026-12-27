"""Print the HTTP requests a command would make, as curl commands, without sending them.

So someone without the tool can replay the same call. A host whose URL path carries an API key can be listed
in `key_hosts`: its first path segment is printed as <API_KEY>, so a printed command can be pasted into a chat
or a doc without the key in it. No host is listed by default.
"""

from __future__ import annotations

import shlex
from typing import Iterable
from urllib.parse import urlsplit, urlunsplit

API_KEY_PLACEHOLDER = "<API_KEY>"

SECRET_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization", "x-api-key"})
REDACTED = "<redacted>"


def mask_api_key(url: str, key_hosts: Iterable[str] = ()) -> str:
    """https://host/<apiKey>/... -> the same URL with the apiKey replaced, for hosts in `key_hosts`.

    Other hosts are returned unchanged.
    """
    parts = urlsplit(url)
    if parts.hostname not in set(key_hosts):
        return url
    segments = parts.path.split("/")
    if len(segments) > 2 and segments[1]:
        segments[1] = API_KEY_PLACEHOLDER
    return urlunsplit((parts.scheme, parts.netloc, "/".join(segments), parts.query, parts.fragment))


def curl_command(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: str | None = None,
    key_hosts: Iterable[str] = (),
) -> str:
    """One shell line that makes the request. Secret headers are redacted; the URL is quoted for the shell."""
    parts = ["curl", "-s", "-X", method, mask_api_key(url, key_hosts)]
    for name, value in (headers or {}).items():
        shown = REDACTED if name.lower() in SECRET_HEADERS else value
        parts += ["-H", f"{name}: {shown}"]
    if body is not None:
        parts += ["-d", body]
    return " ".join(shlex.quote(part) for part in parts)
