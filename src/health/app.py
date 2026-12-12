"""GET /health: liveness probe for uptime checks and smoke tests.

Deliberately dependency-free: it proves the API and Lambda path are up
without touching DynamoDB, so a table problem does not flap the probe and
the probe itself needs no table permissions. ``health`` is already a
reserved alias, so no short link can shadow this route.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
        "body": json.dumps(
            {
                "status": "ok",
                "service": "url-shortener",
                "time": datetime.now(timezone.utc).isoformat(),
            }
        ),
    }
