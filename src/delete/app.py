"""DELETE /{id}: remove a short link, authorized by its delete token.

Creating a link returns a one-time ``deleteToken``; only its SHA-256 hash
is stored. Deleting requires presenting the token (``X-Delete-Token``
header, or ``Authorization: Bearer <token>``), so knowing a short id is
not enough to kill someone else's link. Links created before tokens
existed have no stored hash and cannot be deleted through the API.

Responses: 204 deleted, 403 missing/wrong token, 404 unknown id.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from typing import Any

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


def _response(status: int, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    if payload is None:
        return {"statusCode": status, "headers": {}, "body": ""}
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(payload),
    }


def _presented_token(event: dict[str, Any]) -> str:
    headers = event.get("headers") or {}
    lowered = {str(k).lower(): str(v) for k, v in headers.items() if v is not None}
    token = lowered.get("x-delete-token", "").strip()
    if token:
        return token
    auth = lowered.get("authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    short_id = (event.get("pathParameters") or {}).get("id") or ""
    if not _ID_PATTERN.match(short_id):
        return _response(404, {"error": "Short link not found."})

    token = _presented_token(event)
    if not token:
        return _response(403, {"error": "A delete token is required."})

    table = _get_table()
    try:
        result = table.get_item(
            Key={"shortId": short_id},
            ConsistentRead=True,
            ProjectionExpression="deleteTokenHash",
        )
    except ClientError:
        log.exception("DynamoDB get_item failed")
        return _response(500, {"error": "Failed to delete the short link."})

    item = result.get("Item")
    if item is None:
        return _response(404, {"error": "Short link not found."})
    stored_hash = item.get("deleteTokenHash") or ""
    presented_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    if not stored_hash or not hmac.compare_digest(stored_hash, presented_hash):
        return _response(403, {"error": "Invalid delete token."})

    try:
        # Condition on the hash so a token cannot delete a link that was
        # recreated under the same id between the read and the delete.
        table.delete_item(
            Key={"shortId": short_id},
            ConditionExpression="deleteTokenHash = :hash",
            ExpressionAttributeValues={":hash": stored_hash},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return _response(403, {"error": "Invalid delete token."})
        log.exception("DynamoDB delete_item failed")
        return _response(500, {"error": "Failed to delete the short link."})

    log.info("Deleted short link %s", short_id)
    return _response(204)
