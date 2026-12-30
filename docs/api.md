# API reference

Base URL is the `ApiEndpoint` stack output, for example
`https://abc123.execute-api.us-east-1.amazonaws.com`. When the API is
deployed with a named stage, the stage is part of the base URL and of
every short link.

All JSON responses use `Content-Type: application/json`. Errors share one
shape: `{"error": "human readable message"}`.

## POST /shorten

Create a short link.

Request body:

| Field       | Type   | Required | Notes                                             |
|-------------|--------|----------|---------------------------------------------------|
| `url`       | string | yes      | Absolute `http(s)` URL, up to 2048 characters. Embedded credentials, whitespace, and invalid ports are rejected. DNS names may contain up to 253 ASCII characters after IDNA conversion, excluding the trailing root dot. Stored with a lowercase ASCII host (Punycode for international domain names), no trailing root dot, and no default port. URLs pointing back at this API are refused. |
| `alias`     | string | no       | Custom id, 3-32 characters of letters, numbers, `-`, `_`, starting and ending with a letter or number. Reserved words (`shorten`, `stats`, `health`, `api`, and similar) are rejected. |
| `expiresIn` | number | no       | Link lifetime in whole seconds, 60 to 31,536,000 (365 days). |
| `maxClicks` | number | no       | Click budget, 1 to 1,000,000. The link stops resolving once spent. |

Response `200`:

```json
{
  "shortId": "aB3xK9q",
  "shortUrl": "https://abc123.execute-api.us-east-1.amazonaws.com/aB3xK9q",
  "deleteToken": "one-time token, store it if you may delete the link",
  "expiresAt": 1798765432,
  "maxClicks": 100
}
```

`expiresAt` and `maxClicks` appear only when requested. The
`deleteToken` is returned exactly once; only its SHA-256 hash is stored,
so it cannot be recovered later.

Errors: `400` invalid URL, alias, expiry, or click budget, or a malformed
JSON body. `409` the alias is already taken. `500` storage failure, or
no unique id could be minted after several attempts (retry).

```bash
curl -s -X POST "$API/shorten" \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com/some/long/path", "alias": "my-link", "expiresIn": 604800, "maxClicks": 100}'
```

## GET /{id}

Redirect to the target with `302` and `Cache-Control: no-store`, counting
the click atomically. A permanent `301` is deliberately not used:
browsers would cache it, repeat visits would not count, and expired
links would keep working from cache.

- Query parameters on the short link are forwarded onto the target
  (`/aB3xK9q?utm_source=newsletter`), unless the target already carries
  that parameter.
- Link-preview crawlers (Slack, Discord, Twitter, WhatsApp, and similar)
  and `HEAD` requests receive the redirect without counting as clicks.
- Unknown, expired, or click-budget-spent ids return `404` JSON. Expiry
  is enforced at read time, not only by DynamoDB TTL deletion.

## GET /stats/{id}

Read-only statistics. Never increments the click counter.

Response `200`:

```json
{
  "shortId": "aB3xK9q",
  "targetUrl": "https://example.com/some/long/path",
  "clickCount": 42,
  "createdAt": "2026-09-15T12:00:00+00:00",
  "lastClickedAt": "2026-09-15T14:30:00+00:00",
  "expiresAt": 1798765432,
  "expiresInSeconds": 86400,
  "maxClicks": 100,
  "clicksRemaining": 58
}
```

`lastClickedAt` is `null` until the first counted click. The expiry and
click-budget fields appear only when the link has them. Unknown or
expired ids return `404`. Responses are `Cache-Control: no-store`.

## DELETE /{id}

Delete a link. Requires the `deleteToken` issued at creation, sent as an
`X-Delete-Token` header or `Authorization: Bearer <token>`.

Responses: `204` deleted (empty body), `403` missing or wrong token,
`404` unknown id. Links created before delete tokens existed have no
stored token hash and cannot be deleted through the API.

```bash
curl -s -X DELETE "$API/my-link" -H "X-Delete-Token: $TOKEN"
```

## GET /health

Liveness probe. Returns `200` with `{"status": "ok", "service":
"url-shortener", "time": "..."}` without touching DynamoDB, so it proves
the API and Lambda path are up and nothing more.

## Limits

The HTTP API throttles all routes together at 10 requests per second
sustained with a burst of 20 (see `DefaultRouteSettings` in
`template.yaml`). There is no authentication on creating, resolving, or
reading stats for links; treat short ids as public and keep the delete
token private.
