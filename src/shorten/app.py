"""POST /shorten — validate a URL, mint (or claim) a short id, persist the mapping.

Request body (JSON):
    {
      "url": "https://example.com/some/long/path",   // required
      "alias": "my-link",                             // optional custom short id
      "expiresIn": 86400,                             // optional TTL, seconds
      "maxClicks": 100                                // optional click budget
    }

Response (200):
    {"shortId": "aB3xK9q", "shortUrl": "https://<host>/aB3xK9q", "expiresAt": 1728...}

Environment:
    TABLE_NAME: DynamoDB table with partition key ``shortId``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger()
log.setLevel(logging.INFO)

MAX_URL_LENGTH = 2048
MAX_HOSTNAME_LENGTH = 253
ID_LENGTH = 7
# No 0/O or 1/l/I: short ids get read aloud and typed by hand, and those
# pairs are where transcription errors happen.
_ID_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"
_MAX_ID_ATTEMPTS = 5

# Custom aliases: 3-32 chars from the URL-safe set, starting and ending
# with a letter or digit so ids like "---" or "-link-" cannot be claimed.
_ALIAS_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,30}[A-Za-z0-9]$")

# Words that must never become a short id — they collide with real routes or
# would confuse visitors (e.g. /shorten, /health, /favicon.ico).
RESERVED_ALIASES = frozenset(
    {
        "shorten",
        "api",
        "health",
        "healthz",
        "stats",
        "metrics",
        "admin",
        "login",
        "logout",
        "signup",
        "register",
        "www",
        "static",
        "assets",
        "docs",
        "help",
        "support",
        "about",
        "contact",
        "pricing",
        "terms",
        "privacy",
        "status",
        "blog",
        "index",
        "index.html",
        "favicon.ico",
        "robots.txt",
        "sitemap.xml",
        ".well-known",
        "delete",
        "preview",
        "qr",
        "go",
        "link",
        "links",
        "create",
        "new",
        "edit",
        "remove",
        "dashboard",
        "account",
        "settings",
        "auth",
        "oauth",
        "callback",
        "webhook",
        "favicon",
    }
)

# Expiry window: 1 minute … 365 days, expressed in seconds.
MIN_EXPIRY_SECONDS = 60
MAX_EXPIRY_SECONDS = 365 * 24 * 3600
MAX_CLICKS_LIMIT = 1_000_000

_table = None


def _get_table():
    """Lazily resolve the DynamoDB table (keeps import time cheap and tests easy)."""
    global _table
    if _table is None:
        table_name = os.environ["TABLE_NAME"]
        _table = boto3.resource("dynamodb").Table(table_name)
    return _table


def _json(status: int, payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload),
    }


def _ascii_hostname(hostname: str) -> str:
    """Use the same ASCII labels for validation and storage."""
    return hostname.encode("idna").decode("ascii").lower().removesuffix(".")


def is_valid_url(raw: Any) -> bool:
    """A usable target: a non-empty http(s) URL with a real host.

    Beyond scheme and length this rejects shapes that urlsplit happily
    parses but browsers or the Location header would mangle: whitespace or
    control characters anywhere in the URL, backslashes (browsers treat
    them as slashes, so "https://example.com\\@evil.com" really goes to
    evil.com), embedded credentials (a classic phishing shape, and the
    password would end up in stats responses and logs), a missing
    hostname, and ports that are non-numeric, zero, or out of range.
    """
    if not isinstance(raw, str):
        return False
    url = raw.strip()
    if not url or len(url) > MAX_URL_LENGTH:
        return False
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        return False
    if "\\" in url:
        return False
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port  # raises ValueError for bad/out-of-range ports
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    if not hostname or parts.username or parts.password:
        return False
    if port is not None and not 1 <= port <= 65535:
        return False
    if ":" in hostname:  # IPv6 literal, already bracket-checked by urlsplit
        return True
    try:
        hostname = _ascii_hostname(hostname)
    except UnicodeError:
        return False
    if len(hostname) > MAX_HOSTNAME_LENGTH:
        return False
    if not re.fullmatch(
        r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)*",
        hostname,
    ):
        return False
    return True


def normalize_url(raw: str) -> str:
    """Canonical form of an already-validated URL, for storage.

    Scheme and host are case-insensitive, so they are lowercased (hosts go
    through IDNA so international names store as punycode), a default port
    (80/443) is dropped, and a trailing dot on the host is removed. Path,
    query, and fragment keep their exact bytes: they can be case-sensitive
    and re-encoding them would break signed URLs.
    """
    parts = urlsplit(raw.strip())
    scheme = parts.scheme.lower()
    hostname = parts.hostname or ""
    if ":" in hostname:  # IPv6 literal
        host = f"[{hostname.lower()}]"
    else:
        host = _ascii_hostname(hostname)
    port = parts.port
    if port is not None and (scheme, port) not in (("http", 80), ("https", 443)):
        host = f"{host}:{port}"
    return urlunsplit((scheme, host, parts.path or "/", parts.query, parts.fragment))


def is_valid_alias(raw: Any) -> bool:
    """A claimable custom short id: right charset/length and not reserved."""
    if not isinstance(raw, str):
        return False
    alias = raw.strip()
    if not _ALIAS_PATTERN.match(alias):
        return False
    return alias.lower() not in RESERVED_ALIASES


def parse_expires_in(raw: Any) -> int | None:
    """User-supplied TTL in seconds; ``None`` means no expiry.

    Raises ValueError when the value is present but out of range or not an int.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("expiresIn must be a number of seconds.")
    # JSON cannot spell Infinity/NaN, but Python's json parser accepts
    # both literals, and int(inf) raises OverflowError, not ValueError.
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError("expiresIn must be a finite number of seconds.")
    if raw > MAX_EXPIRY_SECONDS or raw < MIN_EXPIRY_SECONDS:
        raise ValueError(
            f"expiresIn must be between {MIN_EXPIRY_SECONDS} seconds and "
            f"{MAX_EXPIRY_SECONDS} seconds (365 days)."
        )
    seconds = int(raw)
    if seconds != raw:  # fractional seconds are not meaningful for TTL
        raise ValueError("expiresIn must be a whole number of seconds.")
    return seconds


def parse_max_clicks(raw: Any) -> int | None:
    """Optional click budget; ``None`` means unlimited.

    Raises ValueError when present but not a whole number in range. The
    redirect handler enforces the budget in its conditional update, so a
    link stops resolving once the budget is spent.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("maxClicks must be a whole number.")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise ValueError("maxClicks must be a finite whole number.")
    if raw != int(raw) or not 1 <= raw <= MAX_CLICKS_LIMIT:
        raise ValueError(f"maxClicks must be between 1 and {MAX_CLICKS_LIMIT}.")
    return int(raw)


def generate_short_id(length: int = ID_LENGTH) -> str:
    """Cryptographically random, URL-safe id over an unambiguous alphabet.

    A minted id must also never be a reserved word: at 7 characters the
    generator could otherwise produce e.g. "healthz" or "shorten" and
    shadow a real route, so those draws are simply re-rolled.
    """
    while True:
        candidate = "".join(secrets.choice(_ID_ALPHABET) for _ in range(length))
        if candidate.lower() not in RESERVED_ALIASES:
            return candidate


def _decode_body(event: dict[str, Any]) -> dict[str, Any]:
    """Decode the JSON request body, raising ValueError on anything malformed.

    API Gateway can deliver base64 bodies, and clients can send JSON that is
    not an object (a list, a string, a number). All of those are client
    errors, so they surface as ValueError for the handler to turn into a 400
    instead of crashing the Lambda with a 502.
    """
    body = event.get("body") or ""
    if not isinstance(body, str):
        raise ValueError("Request body must be a JSON object.")
    if event.get("isBase64Encoded"):
        try:
            body = base64.b64decode(body, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError) as exc:
            raise ValueError("Request body must be valid JSON.") from exc
    if not body.strip():
        return {}
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ValueError("Request body must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return payload


def _request_host(event: dict[str, Any]) -> str:
    """The host this API is being served on, lowercased, without any port."""
    headers = event.get("headers") or {}
    lowered = {str(k).lower(): v for k, v in headers.items()}
    host = lowered.get("host") or ""
    if not host:
        host = (event.get("requestContext") or {}).get("domainName") or ""
    host = str(host).strip().lower()
    if host.startswith("["):  # IPv6 literal, maybe with :port after the ]
        return host.split("]")[0] + "]"
    return host.split(":")[0].rstrip(".")


def _is_own_host(event: dict[str, Any], url: str) -> bool:
    """True when the target points back at this shortener itself.

    Shortening our own short links only creates redirect chains (and, with
    an alias, literal loops), so targets on the API host are refused.
    """
    own = _request_host(event)
    if not own:
        return False
    target_host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if ":" in target_host:
        target_host = f"[{target_host}]"
    return target_host == own


_HOST_HEADER_PATTERN = re.compile(
    r"^(\[[0-9A-Fa-f:]+\]|[A-Za-z0-9.-]+)(:\d{1,5})?$"
)


def _short_url_for(event: dict[str, Any], short_id: str) -> str:
    """Absolute short URL for the response, built from the request itself.

    Header casing varies by gateway flavour, x-forwarded-proto can carry a
    comma list ("https, http") or outright junk when a client sets it, and
    the Host header is client-controlled too. Anything that does not look
    like a plain host falls back to the gateway's own domainName, and if
    even that is missing the URL is returned path-only rather than as a
    broken "https:///id".
    """
    headers = event.get("headers") or {}
    lowered = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
    proto = lowered.get("x-forwarded-proto", "https").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "https"
    host = lowered.get("host", "").strip()
    if not _HOST_HEADER_PATTERN.match(host):
        host = str((event.get("requestContext") or {}).get("domainName") or "").strip()
    stage = str((event.get("requestContext") or {}).get("stage") or "")
    prefix = f"/{stage}" if stage and stage != "$default" and re.fullmatch(r"[A-Za-z0-9_-]+", stage) else ""
    if not host or not _HOST_HEADER_PATTERN.match(host):
        return f"{prefix}/{short_id}"
    return f"{proto}://{host}{prefix}/{short_id}"


def _conditional_failed(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    try:
        payload = _decode_body(event)
    except ValueError as exc:
        return _json(400, {"error": str(exc)})

    raw_url = payload.get("url")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not is_valid_url(url):
        return _json(
            400,
            {"error": "Provide a valid absolute http(s) URL up to 2048 characters, without embedded credentials."},
        )
    url = normalize_url(url)
    if _is_own_host(event, url):
        return _json(
            400,
            {"error": "That URL already points at this shortener; shorten the final destination instead."},
        )

    alias = payload.get("alias")
    if alias is not None:
        alias = alias.strip() if isinstance(alias, str) else alias
        if not is_valid_alias(alias):
            return _json(
                400,
                {
                    "error": (
                        "Alias must be 3-32 characters of letters, numbers, "
                        "'-' or '_' starting and ending with a letter or number, and not a reserved word."
                    )
                },
            )

    try:
        expires_in = parse_expires_in(payload.get("expiresIn"))
        max_clicks = parse_max_clicks(payload.get("maxClicks"))
    except ValueError as exc:
        return _json(400, {"error": str(exc)})

    table = _get_table()

    # One-time delete token: returned to the creator, only its hash stored,
    # so a table leak does not hand out the ability to delete links.
    delete_token = secrets.token_urlsafe(32)
    item = {
        "targetUrl": url,
        "clickCount": 0,
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "deleteTokenHash": hashlib.sha256(delete_token.encode("utf-8")).hexdigest(),
    }
    if max_clicks is not None:
        item["maxClicks"] = max_clicks
    expires_at = None
    if expires_in is not None:
        expires_at = int(time.time()) + expires_in
        item["expiresAt"] = expires_at  # DynamoDB TTL attribute (epoch seconds)

    if alias:
        # Custom alias: exactly one attempt; a taken alias is a 409, not a retry.
        item["shortId"] = alias
        try:
            table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(shortId)",
            )
        except ClientError as exc:
            if _conditional_failed(exc):
                return _json(409, {"error": f'Alias "{alias}" is already taken.'})
            log.exception("DynamoDB put_item failed")
            return _json(500, {"error": "Failed to store the short link."})
        short_id = alias
    else:
        short_id = ""
        for _ in range(_MAX_ID_ATTEMPTS):
            candidate = generate_short_id()
            item["shortId"] = candidate
            try:
                table.put_item(
                    Item=item,
                    ConditionExpression="attribute_not_exists(shortId)",
                )
            except ClientError as exc:
                if _conditional_failed(exc):
                    continue  # id collision: vanishingly rare, just mint another
                log.exception("DynamoDB put_item failed")
                return _json(500, {"error": "Failed to store the short link."})
            short_id = candidate
            break
        if not short_id:
            return _json(500, {"error": "Could not mint a unique short id; try again."})

    # Log the host only: full target URLs can carry signed query strings and
    # other secrets that do not belong in CloudWatch.
    log.info("Created short link %s -> %s", short_id, urlsplit(url).hostname)
    response: dict[str, Any] = {
        "shortId": short_id,
        "shortUrl": _short_url_for(event, short_id),
        "deleteToken": delete_token,
    }
    if expires_at is not None:
        response["expiresAt"] = expires_at
    if max_clicks is not None:
        response["maxClicks"] = max_clicks
    return _json(200, response)
