"""GET /{id} — resolve a short id, count the click atomically, 302 redirect.

Success: 302 with ``Location: <targetUrl>``.
Unknown/expired id: 404 JSON.

The click counter increments with a single conditional UpdateItem so the
lookup and the increment are one atomic DynamoDB operation — no read/modify/
write race under concurrent clicks. The same operation stamps
``lastClickedAt`` and refuses expired links (DynamoDB TTL deletes them
eventually, but the item can linger — so expiry is enforced here too).

The redirect is a 302 with ``Cache-Control: no-store``, never a 301:
browsers cache permanent redirects indefinitely, so repeat visits would
skip this handler entirely, click counts would under-report, and expired
links would keep working from cache.

Environment:
    TABLE_NAME: DynamoDB table with partition key ``shortId``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

_table = None


def _get_table():
    """Lazily resolve the DynamoDB table (keeps import time cheap and tests easy)."""
    global _table
    if _table is None:
        table_name = os.environ["TABLE_NAME"]
        _table = boto3.resource("dynamodb").Table(table_name)
    return _table


def _not_found(message: str) -> dict[str, Any]:
    return {
        "statusCode": 404,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"error": message}),
    }


# Link-preview crawlers fetch the short URL to build an unfurl card when
# someone pastes it into a chat. That fetch is not a click, so it must not
# inflate clickCount or stamp lastClickedAt.
_PREVIEW_USER_AGENTS = (
    "slackbot",
    "twitterbot",
    "facebookexternalhit",
    "discordbot",
    "whatsapp",
    "telegrambot",
    "linkedinbot",
    "skypeuripreview",
    "applebot",
    "bingpreview",
    "googlebot",
    "duckduckbot",
    "baiduspider",
    "yandexbot",
    "pinterestbot",
    "redditbot",
    "embedly",
    "iframely",
    "vkshare",
    "w3c_validator",
)


def _is_preview_request(event: dict[str, Any]) -> bool:
    """HEAD requests and known preview crawlers do not count as clicks."""
    context = event.get("requestContext") or {}
    method = ((context.get("http") or {}).get("method") or event.get("httpMethod") or "GET")
    if str(method).upper() == "HEAD":
        return True
    headers = event.get("headers") or {}
    lowered = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
    user_agent = lowered.get("user-agent", "").lower()
    return any(token in user_agent for token in _PREVIEW_USER_AGENTS)


def _redirect(target: str) -> dict[str, Any]:
    return {
        "statusCode": 302,
        "headers": {"Location": target, "Cache-Control": "no-store"},
        "body": "",
    }


def _usable_target(raw: Any) -> str | None:
    """The stored target if it is safe to put in a Location header.

    Rows written before validation tightened (or by hand in the console)
    could hold a javascript: URL, a string with header-breaking
    whitespace, or no target at all. Those must 500 as corrupt data, not
    crash the handler or bounce visitors somewhere dangerous.
    """
    if not isinstance(raw, str) or not raw:
        return None
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    return raw


def _server_error() -> dict[str, Any]:
    return {
        "statusCode": 500,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps({"error": "Failed to resolve the short link."}),
    }


def _with_forwarded_query(target: str, event: dict[str, Any]) -> str:
    """Forward query params from the short link onto the target.

    ``sho.rt/abc?utm_source=newsletter`` lands on the target with the UTM
    tags attached, which is how campaign links are usually shared. Params
    already present on the stored target win, so a visitor cannot override
    a signed or fixed parameter, and the target string itself is never
    re-encoded (signed URLs stay byte-identical apart from the append).
    """
    incoming: list[tuple[str, str]] = []
    multi = event.get("multiValueQueryStringParameters") or {}
    if multi:
        for key, values in multi.items():
            for value in values or [""]:
                incoming.append((str(key), "" if value is None else str(value)))
    else:
        single = event.get("queryStringParameters") or {}
        incoming = [(str(k), "" if v is None else str(v)) for k, v in single.items()]
    if not incoming:
        return target
    existing = {key for key, _ in parse_qsl(urlsplit(target).query, keep_blank_values=True)}
    extra = [(k, v) for k, v in incoming if k not in existing]
    if not extra:
        return target
    base, _, fragment = target.partition("#")
    separator = "&" if "?" in base else "?"
    merged = f"{base}{separator}{urlencode(extra)}"
    return f"{merged}#{fragment}" if fragment else merged


def _preview_redirect(table, short_id: str, now: int, event: dict[str, Any]) -> dict[str, Any]:
    """Resolve a preview/HEAD request read-only, without counting a click."""
    try:
        result = table.get_item(
            Key={"shortId": short_id},
            ProjectionExpression="targetUrl, expiresAt, clickCount, maxClicks",
        )
    except ClientError:
        log.exception("DynamoDB get_item failed")
        return _server_error()
    item = result.get("Item")
    if item is None or ("expiresAt" in item and item["expiresAt"] <= now):
        return _not_found("Short link not found or expired.")
    max_clicks = item.get("maxClicks")
    if max_clicks is not None and (item.get("clickCount") or 0) >= max_clicks:
        return _not_found("Short link not found or expired.")
    target = _usable_target(item.get("targetUrl"))
    if target is None:
        log.error("Short link %s has an unusable targetUrl", short_id)
        return _server_error()
    return _redirect(_with_forwarded_query(target, event))


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    short_id = (event.get("pathParameters") or {}).get("id") or ""

    if not _ID_PATTERN.match(short_id):
        return _not_found("Short link not found.")

    now = int(time.time())
    now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat()

    table = _get_table()
    if _is_preview_request(event):
        return _preview_redirect(table, short_id, now, event)
    try:
        response = table.update_item(
            Key={"shortId": short_id},
            UpdateExpression=(
                "SET clickCount = if_not_exists(clickCount, :zero) + :one, "
                "lastClickedAt = :now_iso"
            ),
            # Expired links 404 even before DynamoDB's TTL sweeper removes them.
            ConditionExpression=(
                "attribute_exists(shortId) AND "
                "(attribute_not_exists(expiresAt) OR expiresAt > :now) AND "
                "(attribute_not_exists(maxClicks) OR "
                "attribute_not_exists(clickCount) OR clickCount < maxClicks)"
            ),
            ExpressionAttributeValues={
                ":zero": 0,
                ":one": 1,
                ":now": now,
                ":now_iso": now_iso,
            },
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return _not_found("Short link not found or expired.")
        log.exception("DynamoDB update_item failed")
        return _server_error()

    target = _usable_target((response.get("Attributes") or {}).get("targetUrl"))
    if target is None:
        log.error("Short link %s has an unusable targetUrl", short_id)
        return _server_error()
    log.info("Redirect %s -> %s", short_id, urlsplit(target).hostname)
    return _redirect(_with_forwarded_query(target, event))
