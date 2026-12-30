"""Post to Slack as a bot, and read Slack Lists: channels by name or ID, direct messages, and the rows of a List.

Credentials: SLACK_BOT_TOKEN (a bot token with chat:write + im:write + lists:read for Slack Lists) and SLACK_USER_ID
(your member ID: Slack profile -> ⋮ -> Copy member ID), from the environment or the env file (see configure()).
A List's id starts with F…; share the List with the bot app. Posting to a user ID opens the DM with the bot.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from . import envfile

API = "https://slack.com/api"
TIMEOUT = (10, 30)


class Settings:
    """What differs per user of this module (see configure())."""

    def __init__(self) -> None:
        self.env_file: Callable[[], Path] = lambda: Path.home() / ".env"  # where the credentials may be
        # Turns a Jira-style ticket URL found in a List row into its key; None keeps the URL as it is.
        self.ticket_key: Optional[Callable[[str], str]] = None


settings = Settings()


def configure(**values: object) -> None:
    """Set any of Settings' fields."""
    for name, value in values.items():
        if not hasattr(settings, name):
            raise TypeError(f"no such slack setting: {name}")
        setattr(settings, name, value)


class SlackError(Exception):
    pass


def _env(keys: list[str]) -> dict[str, Optional[str]]:
    return envfile.load_env(keys, settings.env_file())


def credentials() -> tuple[str, str]:
    env = _env(["SLACK_BOT_TOKEN", "SLACK_USER_ID"])
    missing = [k for k, v in env.items() if not v]
    if missing:
        raise SlackError(f"{' / '.join(missing)} not set (env or {settings.env_file()}); SLACK_USER_ID is your member ID: "
                         "Slack profile -> ⋮ -> Copy member ID")
    return env["SLACK_BOT_TOKEN"], env["SLACK_USER_ID"]


def _call(method: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Slack is public: never route it through a proxy from the environment, which may be down."""
    try:
        with requests.Session() as session:
            session.trust_env = False
            resp = session.post(f"{API}/{method}", json=payload, timeout=TIMEOUT,
                                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=utf-8"})
    except requests.RequestException as exc:
        raise SlackError(f"could not reach slack.com ({exc.__class__.__name__}); check the network / DNS") from exc
    try:
        body = resp.json() if resp.content else {}
    except ValueError:  # an HTML error page from a proxy / captive portal / Slack outage
        raise SlackError(f"Slack {method}: HTTP {resp.status_code}, not JSON ({resp.text[:80].strip()!r}); "
                         "check the network, then https://slack-status.com") from None
    if not isinstance(body, dict):
        raise SlackError(f"Slack {method}: HTTP {resp.status_code}, unexpected reply {str(body)[:80]!r}")
    if not body.get("ok"):
        error = body.get("error") or f"HTTP {resp.status_code}"
        hint = {"invalid_auth": "SLACK_BOT_TOKEN is wrong or revoked", "not_authed": "SLACK_BOT_TOKEN is empty",
                "channel_not_found": "not a channel or member ID (C012AB3CD / U012AB3CD), or a private channel the bot isn't in",
                "not_in_channel": "invite the bot to the channel first (/invite @bot)",
                "missing_scope": f"the bot needs the scope {body.get('needed', '?')}"}.get(error, "")
        raise SlackError(f"Slack {method}: {error}" + (f" ({hint})" if hint else ""))
    return body


def post_dm(text: str, blocks: Optional[list[dict]] = None) -> str:
    """DM SLACK_USER_ID; `text` is the notification preview (and the fallback). Returns the message ts."""
    return post(credentials()[1], text, blocks)


def _token() -> str:
    token = _env(["SLACK_BOT_TOKEN"])["SLACK_BOT_TOKEN"]
    if not token:
        raise SlackError(f"SLACK_BOT_TOKEN not set (env or {settings.env_file()})")
    return token


def post(channel: str, text: str, blocks: Optional[list[dict]] = None, thread_ts: Optional[str] = None) -> str:
    """Post to a channel ID (C…), or a member ID (U…) for a DM; `thread_ts` replies in that thread. Returns the
    message ts."""
    payload: dict[str, Any] = {"channel": channel, "text": text, "unfurl_links": False, "unfurl_media": False}
    if blocks:
        payload["blocks"] = blocks
    if thread_ts:
        payload["thread_ts"] = thread_ts
    return _call("chat.postMessage", _token(), payload)["ts"]


ID = re.compile(r"[CGDU][A-Z0-9]{6,}")


def resolve_channel(channel: str) -> tuple[str, str]:
    """'devops', '#devops' or an ID (C… channel, G… private, D… DM, U… member) -> (id, '#name' or the ID).
    A name is looked up with conversations.list (channels:read; groups:read for private ones the bot is in)."""
    channel = channel.strip()
    if ID.fullmatch(channel):
        return channel, channel
    name = channel.lstrip("#").lower()
    if not name:
        raise SlackError("empty channel name")
    token, cursor = _token(), ""
    while True:
        payload: dict[str, Any] = {"types": "public_channel,private_channel", "exclude_archived": True, "limit": 1000}
        if cursor:
            payload["cursor"] = cursor
        try:
            body = _call("conversations.list", token, payload)
        except SlackError as exc:
            if "missing_scope" in str(exc):
                raise SlackError(f"{exc}; or pass the channel ID instead of #{name} (channel name -> "
                                 "View channel details -> the ID at the bottom)") from None
            raise
        for conv in body.get("channels") or []:
            if (conv.get("name") or "").lower() == name:
                return conv["id"], f"#{conv['name']}"
        cursor = (body.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            raise SlackError(f"no channel #{name} the bot can see (a private one needs the bot invited: /invite @bot); "
                             "or pass its ID")


LIST_ID = re.compile(r"F[A-Z0-9]{8,}")
LIST_URL = re.compile(r"/lists/(T[A-Z0-9]+/)?(F[A-Z0-9]+)", re.I)


def parse_list_id(value: str) -> str:
    """An F… id or a https://….slack.com/lists/T…/F… URL -> the list id."""
    value = value.strip()
    if not value:
        return ""
    if LIST_ID.fullmatch(value):
        return value
    match = LIST_URL.search(value)
    if match:
        return match.group(2).upper()
    raise SlackError("list id must be F… or a https://….slack.com/lists/…/F… URL")


def list_item_label(item: dict) -> str:
    """A short label for one List row (the name/title column when Slack sends it)."""
    fields = item.get("fields") or []
    for prefer in ("name", "title", "task", "item"):
        for field in fields:
            key = (field.get("key") or field.get("column_id") or "").lower()
            if prefer in key:
                text = _field_text(field)
                if text:
                    return text
    for field in fields:
        if (field.get("key") or "").lower() in ("todo_completed", "done", "complete", "checkbox"):
            continue
        text = _field_text(field)
        if text:
            return text
    return ""


def _rich_text_plain(blocks: Any) -> str:
    parts: list[str] = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        for el in block.get("elements") or []:
            if el.get("type") == "rich_text_section":
                for piece in el.get("elements") or []:
                    if piece.get("type") == "text" and piece.get("text"):
                        parts.append(str(piece["text"]))
    return "".join(parts).strip()


def _field_text(field: dict) -> str:
    text = field.get("text")
    if text is not None and str(text).strip():
        return str(text).strip()
    plain = _rich_text_plain(field.get("rich_text"))
    if plain:
        return plain
    value = field.get("value")
    if isinstance(value, str) and value.strip():
        if value.strip().startswith("{"):
            try:
                parsed_obj = json.loads(value)
            except ValueError:
                parsed_obj = None
            if isinstance(parsed_obj, dict):
                url = parsed_obj.get("originalUrl") or parsed_obj.get("url") or ""
                if url:
                    if settings.ticket_key is None:
                        return str(url).strip()
                    try:
                        return settings.ticket_key(url)
                    except ValueError:
                        return str(url).strip()
        if value.strip().startswith("["):
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                plain = _rich_text_plain(parsed)
                if plain:
                    return plain
        else:
            return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def list_item_complete(item: dict) -> bool:
    """True when the row looks done (checkbox / completed reminder / archived)."""
    if item.get("archived"):
        return True
    saved = item.get("saved") or {}
    if saved.get("state") == "completed" or saved.get("date_completed"):
        return True
    for field in item.get("fields") or []:
        key = (field.get("key") or "").lower()
        if "done" in key or "complete" in key or key.endswith("_completed"):
            if field.get("value") is True or field.get("checkbox") is True:
                return True
    return False


def list_rows(items: list[dict], *, skip_done: bool = True, skip_blank: bool = True,
                    limit: int = 20) -> list[tuple[str, bool]]:
    """List rows as (label, done), in list order."""
    rows: list[tuple[str, bool]] = []
    for item in items:
        done = list_item_complete(item)
        if skip_done and done:
            continue
        label = list_item_label(item)
        if skip_blank and not label:
            continue
        rows.append((label or "(empty)", done))
        if len(rows) >= limit:
            break
    return rows


def list_items(list_id: str, *, limit: int = 100) -> tuple[list[dict], Optional[dict]]:
    """Rows from a Slack List, in list order. Needs lists:read on the bot token."""
    token = _token()
    items: list[dict] = []
    list_meta: Optional[dict] = None
    cursor = ""
    while len(items) < limit:
        payload: dict[str, Any] = {"list_id": list_id, "limit": min(100, limit - len(items))}
        if cursor:
            payload["cursor"] = cursor
        elif not list_meta:
            payload["include_list"] = True
        body = _call("slackLists.items.list", token, payload)
        if body.get("list"):
            list_meta = body["list"]
        items.extend(body.get("items") or [])
        cursor = (body.get("response_metadata") or {}).get("next_cursor") or ""
        if not cursor:
            break
    return items[:limit], list_meta
