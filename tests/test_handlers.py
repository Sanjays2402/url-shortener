"""Unit tests for the URL shortener Lambda handlers (boto3/DynamoDB mocked).

Run:  python -m pytest tests/ -v
"""

import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent


def _cfn_unknown(loader, tag_suffix, node):
    """CloudFormation/SAM templates use intrinsic tags (!Ref, !Sub, !GetAtt…).

    Treat them as their underlying scalar/sequence/mapping so the template
    parses for smoke-check purposes.
    """
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


yaml.SafeLoader.add_multi_constructor("!", _cfn_unknown)


def _load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


shorten_app = _load_module("shorten_app", ROOT / "src" / "shorten" / "app.py")
redirect_app = _load_module("redirect_app", ROOT / "src" / "redirect" / "app.py")
stats_app = _load_module("stats_app", ROOT / "src" / "stats" / "app.py")
health_app = _load_module("health_app", ROOT / "src" / "health" / "app.py")
delete_app = _load_module("delete_app", ROOT / "src" / "delete" / "app.py")


@pytest.fixture
def mock_table(monkeypatch):
    table = MagicMock()
    monkeypatch.setattr(shorten_app, "_table", table)
    monkeypatch.setattr(redirect_app, "_table", table)
    monkeypatch.setattr(stats_app, "_table", table)
    monkeypatch.setattr(delete_app, "_table", table)
    monkeypatch.setenv("TABLE_NAME", "test-links")
    return table


def _post_event(url, host="abc123.execute-api.us-east-1.amazonaws.com", **extra):
    body = {"url": url}
    body.update(extra)
    return {
        "body": json.dumps(body),
        "isBase64Encoded": False,
        "headers": {"host": host, "x-forwarded-proto": "https"},
        "requestContext": {"stage": "$default"},
    }


def _cond_check_failed():
    return ClientError(
        {"Error": {"Code": "ConditionalCheckFailedException", "Message": "nope"}},
        "PutItem",
    )


# ----------------------------------------------------------------------
# URL validation
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://example.com", True),
        ("http://example.com/a/b?x=1#frag", True),
        ("https://sub.domain.co.uk/path", True),
        ("ftp://example.com/file", False),
        ("example.com/no-scheme", False),
        ("javascript:alert(1)", False),
        ("", False),
        (None, False),
        (123, False),
        ("https://" + "a" * 2048, False),  # over the length limit
    ],
)
def test_is_valid_url(url, expected):
    assert shorten_app.is_valid_url(url) is expected


def test_generate_short_id_shape():
    ids = {shorten_app.generate_short_id() for _ in range(200)}
    assert len(ids) == 200  # no duplicates in a small sample
    assert all(len(i) == 7 and i.isalnum() for i in ids)


# ----------------------------------------------------------------------
# POST /shorten
# ----------------------------------------------------------------------
def test_shorten_happy_path(mock_table):
    resp = shorten_app.lambda_handler(_post_event("https://example.com/long"), None)

    assert resp["statusCode"] == 200
    payload = json.loads(resp["body"])
    short_id = payload["shortId"]
    assert payload["shortUrl"] == f"https://abc123.execute-api.us-east-1.amazonaws.com/{short_id}"

    kwargs = mock_table.put_item.call_args.kwargs
    item = kwargs["Item"]
    assert item["shortId"] == short_id
    assert item["targetUrl"] == "https://example.com/long"
    assert item["clickCount"] == 0
    assert item["createdAt"]  # ISO timestamp recorded at creation
    assert "expiresAt" not in item  # no TTL unless requested
    assert kwargs["ConditionExpression"] == "attribute_not_exists(shortId)"


def test_shorten_rejects_bad_input(mock_table):
    for body in ['{"url": "not-a-url"}', '{"url": "ftp://x.com"}', "{}", "not-json{{"]:
        resp = shorten_app.lambda_handler({**_post_event(""), "body": body}, None)
        assert resp["statusCode"] == 400
    mock_table.put_item.assert_not_called()


def test_shorten_retries_on_id_collision(mock_table):
    mock_table.put_item.side_effect = [_cond_check_failed(), None]

    resp = shorten_app.lambda_handler(_post_event("https://example.com/x"), None)

    assert resp["statusCode"] == 200
    assert mock_table.put_item.call_count == 2


def test_shorten_returns_500_on_dynamodb_error(mock_table):
    mock_table.put_item.side_effect = ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "boom"}}, "PutItem"
    )

    resp = shorten_app.lambda_handler(_post_event("https://example.com/x"), None)

    assert resp["statusCode"] == 500


def test_short_url_includes_named_stage():
    event = _post_event("https://example.com/x")
    event["requestContext"]["stage"] = "prod"
    mock_table = MagicMock()
    shorten_app._table = mock_table

    resp = shorten_app.lambda_handler(event, None)

    short_id = json.loads(resp["body"])["shortId"]
    assert json.loads(resp["body"])["shortUrl"].endswith(f"/prod/{short_id}")


# ----------------------------------------------------------------------
# GET /{id}
# ----------------------------------------------------------------------
def test_redirect_happy_path(mock_table):
    mock_table.update_item.return_value = {
        "Attributes": {"targetUrl": "https://example.com/long", "clickCount": 3}
    }
    event = {"pathParameters": {"id": "aB3xK9q"}}

    resp = redirect_app.lambda_handler(event, None)

    assert resp["statusCode"] == 302  # never 301: browsers would cache it forever
    assert resp["headers"]["Location"] == "https://example.com/long"
    assert resp["headers"]["Cache-Control"] == "no-store"

    kwargs = mock_table.update_item.call_args.kwargs
    assert kwargs["Key"] == {"shortId": "aB3xK9q"}
    assert kwargs["ConditionExpression"] == (
        "attribute_exists(shortId) AND "
        "(attribute_not_exists(expiresAt) OR expiresAt > :now) AND "
        "(attribute_not_exists(maxClicks) OR "
        "attribute_not_exists(clickCount) OR clickCount < maxClicks)"
    )
    update = kwargs["UpdateExpression"]
    assert "clickCount = if_not_exists(clickCount, :zero) + :one" in update
    assert "lastClickedAt = :now_iso" in update
    values = kwargs["ExpressionAttributeValues"]
    assert values[":one"] == 1
    assert values[":now_iso"]  # timestamp of this click


def test_redirect_unknown_id_404(mock_table):
    mock_table.update_item.side_effect = _cond_check_failed()
    event = {"pathParameters": {"id": "nope123"}}

    resp = redirect_app.lambda_handler(event, None)

    assert resp["statusCode"] == 404
    assert "not found" in json.loads(resp["body"])["error"]


@pytest.mark.parametrize("bad_id", ["", "../etc", "a b", "x" * 33, None])
def test_redirect_rejects_malformed_ids(mock_table, bad_id):
    resp = redirect_app.lambda_handler({"pathParameters": {"id": bad_id}}, None)
    assert resp["statusCode"] == 404
    mock_table.update_item.assert_not_called()


def test_redirect_returns_500_on_dynamodb_error(mock_table):
    mock_table.update_item.side_effect = ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "boom"}}, "UpdateItem"
    )
    resp = redirect_app.lambda_handler({"pathParameters": {"id": "aB3xK9q"}}, None)
    assert resp["statusCode"] == 500


# ----------------------------------------------------------------------
# Custom aliases
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "alias, expected",
    [
        ("my-link", True),
        ("abc", True),
        ("A1-_x" * 6, True),  # 30 chars, mixed case + symbols
        ("ab", False),  # too short
        ("x" * 33, False),  # too long
        ("has space", False),
        ("semi;colon", False),
        ("shorten", False),  # reserved route
        ("SHORTEN", False),  # reserved, case-insensitive
        ("favicon.ico", False),  # reserved static file
        ("api", False),
        ("", False),
        (None, False),
        (123, False),
    ],
)
def test_is_valid_alias(alias, expected):
    assert shorten_app.is_valid_alias(alias) is expected


def test_shorten_custom_alias_happy_path(mock_table):
    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/long", alias="my-link"), None
    )

    assert resp["statusCode"] == 200
    payload = json.loads(resp["body"])
    assert payload["shortId"] == "my-link"
    assert payload["shortUrl"].endswith("/my-link")

    kwargs = mock_table.put_item.call_args.kwargs
    assert kwargs["Item"]["shortId"] == "my-link"
    assert kwargs["ConditionExpression"] == "attribute_not_exists(shortId)"


def test_shorten_alias_collision_returns_409(mock_table):
    mock_table.put_item.side_effect = _cond_check_failed()

    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/x", alias="taken"), None
    )

    assert resp["statusCode"] == 409
    assert "already taken" in json.loads(resp["body"])["error"]


@pytest.mark.parametrize("bad_alias", ["ab", "x" * 33, "has space", "shorten", "API", ""])
def test_shorten_rejects_bad_alias(mock_table, bad_alias):
    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/x", alias=bad_alias), None
    )
    assert resp["statusCode"] == 400
    mock_table.put_item.assert_not_called()


def test_shorten_alias_whitespace_is_trimmed(mock_table):
    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/x", alias="  padded  "), None
    )
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["shortId"] == "padded"


# ----------------------------------------------------------------------
# Link expiry (DynamoDB TTL)
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, None),
        ("", None),
        (60, 60),  # minimum
        (86400, 86400),
        (31536000, 31536000),  # 365 days, maximum
    ],
)
def test_parse_expires_in_valid(raw, expected):
    assert shorten_app.parse_expires_in(raw) == expected


@pytest.mark.parametrize("bad", [0, -5, 59, 31536001, "3600", 1.5, True, [3600]])
def test_parse_expires_in_invalid(bad):
    with pytest.raises(ValueError):
        shorten_app.parse_expires_in(bad)


def test_shorten_with_expiry_sets_ttl_attribute(mock_table):
    before = __import__("time").time()
    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/x", expiresIn=3600), None
    )
    after = __import__("time").time()

    assert resp["statusCode"] == 200
    payload = json.loads(resp["body"])

    item = mock_table.put_item.call_args.kwargs["Item"]
    assert int(before) <= item["expiresAt"] - 3600 <= int(after) + 1
    assert payload["expiresAt"] == item["expiresAt"]


@pytest.mark.parametrize("bad", [0, -60, 59, 99999999, "soon", 1.5])
def test_shorten_rejects_bad_expiry(mock_table, bad):
    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/x", expiresIn=bad), None
    )
    assert resp["statusCode"] == 400
    mock_table.put_item.assert_not_called()


# ----------------------------------------------------------------------
# Expired redirects
# ----------------------------------------------------------------------
def test_redirect_expired_link_404s(mock_table):
    # DynamoDB's TTL sweeper can lag, so an expired item fails the condition
    # check and must read as "not found" rather than redirecting.
    mock_table.update_item.side_effect = _cond_check_failed()
    resp = redirect_app.lambda_handler({"pathParameters": {"id": "oldlink1"}}, None)
    assert resp["statusCode"] == 404
    assert "expired" in json.loads(resp["body"])["error"]


# ----------------------------------------------------------------------
# GET /stats/{id}
# ----------------------------------------------------------------------
def test_stats_happy_path(mock_table):
    mock_table.get_item.return_value = {
        "Item": {
            "targetUrl": "https://example.com/long",
            "clickCount": 42,
            "createdAt": "2026-09-15T12:00:00+00:00",
            "lastClickedAt": "2026-09-15T14:30:00+00:00",
        }
    }
    resp = stats_app.lambda_handler({"pathParameters": {"id": "aB3xK9q"}}, None)

    assert resp["statusCode"] == 200
    payload = json.loads(resp["body"])
    assert payload["shortId"] == "aB3xK9q"
    assert payload["targetUrl"] == "https://example.com/long"
    assert payload["clickCount"] == 42
    assert payload["lastClickedAt"] == "2026-09-15T14:30:00+00:00"
    assert "expiresAt" not in payload  # absent when the link never expires

    kwargs = mock_table.get_item.call_args.kwargs
    assert kwargs["Key"] == {"shortId": "aB3xK9q"}
    # stats must never mutate the item — a get_item, not an update_item
    assert "ProjectionExpression" in kwargs


def test_stats_link_never_clicked(mock_table):
    mock_table.get_item.return_value = {
        "Item": {"targetUrl": "https://example.com/x", "createdAt": "2026-09-15"}
    }
    resp = stats_app.lambda_handler({"pathParameters": {"id": "abc1234"}}, None)

    payload = json.loads(resp["body"])
    assert resp["statusCode"] == 200
    assert payload["clickCount"] == 0
    assert payload["lastClickedAt"] is None


def test_stats_includes_expiry(mock_table):
    expires = __import__("time").time() + 3600
    mock_table.get_item.return_value = {
        "Item": {"targetUrl": "https://example.com/x", "expiresAt": int(expires)}
    }
    resp = stats_app.lambda_handler({"pathParameters": {"id": "abc1234"}}, None)

    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["expiresAt"] == int(expires)


def test_stats_unknown_id_404(mock_table):
    mock_table.get_item.return_value = {}
    resp = stats_app.lambda_handler({"pathParameters": {"id": "nope123"}}, None)
    assert resp["statusCode"] == 404
    mock_table.update_item.assert_not_called()  # read-only: no click counted


def test_stats_expired_link_404s(mock_table):
    mock_table.get_item.return_value = {
        "Item": {
            "targetUrl": "https://example.com/old",
            "expiresAt": int(__import__("time").time()) - 10,
        }
    }
    resp = stats_app.lambda_handler({"pathParameters": {"id": "oldlink1"}}, None)

    assert resp["statusCode"] == 404
    assert "expired" in json.loads(resp["body"])["error"]


@pytest.mark.parametrize("bad_id", ["", "../etc", "a b", "x" * 33, None])
def test_stats_rejects_malformed_ids(mock_table, bad_id):
    resp = stats_app.lambda_handler({"pathParameters": {"id": bad_id}}, None)
    assert resp["statusCode"] == 404
    mock_table.get_item.assert_not_called()


def test_stats_returns_500_on_dynamodb_error(mock_table):
    mock_table.get_item.side_effect = ClientError(
        {"Error": {"Code": "InternalServerError", "Message": "boom"}}, "GetItem"
    )
    resp = stats_app.lambda_handler({"pathParameters": {"id": "aB3xK9q"}}, None)
    assert resp["statusCode"] == 500


# ----------------------------------------------------------------------
# Template smoke check
# ----------------------------------------------------------------------
def test_template_parses_and_has_required_resources():
    with open(ROOT / "template.yaml") as fh:
        template = yaml.safe_load(fh)

    assert template["Transform"] == "AWS::Serverless-2016-10-31"
    resources = template["Resources"]
    assert resources["ShortenFunction"]["Type"] == "AWS::Serverless::Function"
    assert resources["RedirectFunction"]["Type"] == "AWS::Serverless::Function"
    assert resources["StatsFunction"]["Type"] == "AWS::Serverless::Function"
    assert resources["UrlTable"]["Type"] == "AWS::DynamoDB::Table"
    assert resources["UrlHttpApi"]["Type"] == "AWS::Serverless::HttpApi"
    assert resources["FrontendBucket"]["Type"] == "AWS::S3::Bucket"

    stats = resources["StatsFunction"]["Properties"]
    assert stats["Handler"] == "app.lambda_handler"
    stats_events = list(stats["Events"].values())[0]["Properties"]
    assert stats_events["Path"] == "/stats/{id}"
    assert stats_events["Method"] == "GET"
    # stats is read-only: GetItem only, not a broad read/CRUD policy
    assert "dynamodb:GetItem" in str(stats["Policies"])

    handlers = {
        resources["ShortenFunction"]["Properties"]["Handler"],
        resources["RedirectFunction"]["Properties"]["Handler"],
    }
    assert handlers == {"app.lambda_handler"}
    assert "ApiEndpoint" in template["Outputs"]


def test_template_enables_ttl_and_throttling():
    with open(ROOT / "template.yaml") as fh:
        template = yaml.safe_load(fh)
    resources = template["Resources"]

    ttl = resources["UrlTable"]["Properties"]["TimeToLiveSpecification"]
    assert ttl["AttributeName"] == "expiresAt"
    assert ttl["Enabled"] is True

    route_settings = resources["UrlHttpApi"]["Properties"]["DefaultRouteSettings"]
    assert route_settings["ThrottlingBurstLimit"] > 0
    assert route_settings["ThrottlingRateLimit"] > 0


@pytest.mark.parametrize(
    "body",
    [
        '["https://example.com"]',  # JSON array, not an object
        '"https://example.com"',  # JSON string
        "42",
        "null",
        '{"url": 123}',
        '{"url": ["https://example.com"]}',
        '{"url": {"href": "https://example.com"}}',
        '{"url": true}',
    ],
)
def test_shorten_rejects_non_object_bodies_and_non_string_urls(mock_table, body):
    resp = shorten_app.lambda_handler({**_post_event(""), "body": body}, None)
    assert resp["statusCode"] == 400
    mock_table.put_item.assert_not_called()


def test_shorten_rejects_invalid_base64_body(mock_table):
    event = {**_post_event(""), "body": "!!!not-base64!!!", "isBase64Encoded": True}
    resp = shorten_app.lambda_handler(event, None)
    assert resp["statusCode"] == 400
    mock_table.put_item.assert_not_called()


def test_shorten_accepts_valid_base64_body(mock_table):
    import base64

    body = base64.b64encode(json.dumps({"url": "https://example.com/x"}).encode()).decode()
    event = {**_post_event(""), "body": body, "isBase64Encoded": True}
    resp = shorten_app.lambda_handler(event, None)
    assert resp["statusCode"] == 200


@pytest.mark.parametrize(
    "url",
    [
        "https://exa mple.com/path",  # space in host
        "https://example.com/a b",  # space in path must be percent-encoded
        "https://example.com/\nSet-Cookie: x",  # header injection shape
        "https://example.com\\@evil.com/",  # backslash authority trick
        "https://user:pass@example.com/",  # embedded credentials
        "https://trusted.example@evil.example/",  # phishing authority shape
        "https://example.com:99999/",  # port out of range
        "https://example.com:abc/",  # non-numeric port
        "https://example.com:0/",  # port zero
        "https:///path-only",  # no host
        "https://?query=1",  # no host
        "https://under_score.example/",  # underscore host does not resolve
        "https://-leading-hyphen.example/",
        "https://example..com/",
    ],
)
def test_is_valid_url_rejects_mangled_shapes(url):
    assert shorten_app.is_valid_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:8443/path",
        "http://127.0.0.1:8000/local",
        "https://[2001:db8::1]/ipv6",
        "https://example.com/path?x=1&y=2#frag",
        "HTTPS://EXAMPLE.COM/Case/Path",
    ],
)
def test_is_valid_url_accepts_legitimate_shapes(url):
    assert shorten_app.is_valid_url(url) is True


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("HTTPS://EXAMPLE.COM/Case/Path", "https://example.com/Case/Path"),
        ("https://example.com:443/a", "https://example.com/a"),
        ("http://example.com:80/a", "http://example.com/a"),
        ("https://example.com:8443/a", "https://example.com:8443/a"),
        ("https://example.com./a", "https://example.com/a"),
        ("https://example.com", "https://example.com/"),
        ("https://m\u00fcnchen.example/a", "https://xn--mnchen-3ya.example/a"),
        ("https://[2001:DB8::1]:443/a", "https://[2001:db8::1]/a"),
        (
            "https://example.com/a%20b?Sig=AbC%2F123#Frag",
            "https://example.com/a%20b?Sig=AbC%2F123#Frag",
        ),
    ],
)
def test_normalize_url(raw, expected):
    assert shorten_app.normalize_url(raw) == expected


def test_shorten_stores_normalized_url(mock_table):
    resp = shorten_app.lambda_handler(_post_event("HTTPS://EXAMPLE.COM:443/Long"), None)
    assert resp["statusCode"] == 200
    item = mock_table.put_item.call_args.kwargs["Item"]
    assert item["targetUrl"] == "https://example.com/Long"


@pytest.mark.parametrize(
    "raw, stored",
    [
        ("https://m\u00fcnchen.de/x", "https://xn--mnchen-3ya.de/x"),
        ("https://example.com./", "https://example.com/"),
        ("https://t\u0435st.example.:443/Case?Q=A#B", "https://xn--tst-rdd.example/Case?Q=A#B"),
    ],
)
def test_shorten_and_stats_use_the_ascii_hostname(mock_table, raw, stored):
    response = shorten_app.lambda_handler(_post_event(raw), None)
    assert response["statusCode"] == 200
    item = mock_table.put_item.call_args.kwargs["Item"]
    assert item["targetUrl"] == stored

    mock_table.get_item.return_value = {"Item": item}
    event = {"pathParameters": {"id": json.loads(response["body"])["shortId"]}}
    stats = stats_app.lambda_handler(event, None)
    assert stats["statusCode"] == 200
    assert json.loads(stats["body"])["targetUrl"] == stored


@pytest.mark.parametrize(
    "host",
    ["example.com..", "x" * 64 + ".example", "\u00fc" * 60 + ".example"],
)
def test_shorten_refuses_invalid_idna_labels(mock_table, host):
    response = shorten_app.lambda_handler(_post_event(f"https://{host}/"), None)
    assert response["statusCode"] == 400
    mock_table.put_item.assert_not_called()


def test_shorten_rejects_own_short_links(mock_table):
    # _post_event serves the API from abc123.execute-api.us-east-1.amazonaws.com
    for url in [
        "https://abc123.execute-api.us-east-1.amazonaws.com/aB3xK9q",
        "https://ABC123.execute-api.us-east-1.amazonaws.com:443/stats/aB3xK9q",
        "http://abc123.execute-api.us-east-1.amazonaws.com/shorten",
    ]:
        resp = shorten_app.lambda_handler(_post_event(url), None)
        assert resp["statusCode"] == 400, url
    mock_table.put_item.assert_not_called()


def test_shorten_allows_other_hosts(mock_table):
    resp = shorten_app.lambda_handler(
        _post_event("https://other.execute-api.us-east-1.amazonaws.com/aB3xK9q"), None
    )
    assert resp["statusCode"] == 200


def test_generate_short_id_avoids_ambiguous_characters():
    assert not set(shorten_app._ID_ALPHABET) & set("0O1lI")
    ids = [shorten_app.generate_short_id() for _ in range(500)]
    assert all(not set(i) & set("0O1lI") for i in ids)


def test_generate_short_id_never_mints_reserved_words(monkeypatch):
    draws = iter("healthz" + "aB3xK9q")  # first draw is a reserved word
    monkeypatch.setattr(shorten_app.secrets, "choice", lambda alphabet: next(draws))
    assert shorten_app.generate_short_id() == "aB3xK9q"


def test_short_url_header_casing_and_proto_list(mock_table):
    event = _post_event("https://example.com/x")
    event["headers"] = {"Host": "sho.rt", "X-Forwarded-Proto": "https, http"}
    resp = shorten_app.lambda_handler(event, None)
    assert json.loads(resp["body"])["shortUrl"].startswith("https://sho.rt/")


def test_short_url_ignores_junk_proto_and_host(mock_table):
    event = _post_event("https://example.com/x")
    event["headers"] = {"host": "evil.example/path", "x-forwarded-proto": "javascript"}
    event["requestContext"] = {"stage": "$default", "domainName": "api.example.com"}
    resp = shorten_app.lambda_handler(event, None)
    short_url = json.loads(resp["body"])["shortUrl"]
    assert short_url.startswith("https://api.example.com/")
    assert "evil" not in short_url


def test_short_url_path_only_without_any_host(mock_table):
    event = _post_event("https://example.com/x")
    event["headers"] = {}
    event["requestContext"] = {"stage": "$default"}
    resp = shorten_app.lambda_handler(event, None)
    payload = json.loads(resp["body"])
    assert payload["shortUrl"] == f"/{payload['shortId']}"


@pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan"), 1e100, 3600.5])
def test_parse_expires_in_rejects_non_finite_and_fractional(bad):
    with pytest.raises(ValueError):
        shorten_app.parse_expires_in(bad)


def test_shorten_rejects_infinity_expiry_from_json(mock_table):
    # Python json accepts the Infinity literal even though strict JSON does not.
    body = '{"url": "https://example.com/x", "expiresIn": Infinity}'
    resp = shorten_app.lambda_handler({**_post_event(""), "body": body}, None)
    assert resp["statusCode"] == 400
    mock_table.put_item.assert_not_called()


def test_parse_expires_in_accepts_whole_float():
    assert shorten_app.parse_expires_in(3600.0) == 3600


@pytest.mark.parametrize(
    "alias", ["---", "___", "-link", "link-", "_link_", "delete", "preview", "QR", "auth"]
)
def test_is_valid_alias_rejects_symbol_edges_and_new_reserved(alias):
    assert shorten_app.is_valid_alias(alias) is False


@pytest.mark.parametrize("alias", ["a-b", "a_b", "my--link", "123abc"])
def test_is_valid_alias_still_accepts_inner_symbols(alias):
    assert shorten_app.is_valid_alias(alias) is True


@pytest.mark.parametrize(
    "user_agent",
    [
        "Slackbot-LinkExpanding 1.0",
        "Twitterbot/1.0",
        "facebookexternalhit/1.1",
        "Mozilla/5.0 (compatible; Discordbot/2.0)",
        "WhatsApp/2.23",
    ],
)
def test_redirect_preview_bots_do_not_count_as_clicks(mock_table, user_agent):
    mock_table.get_item.return_value = {"Item": {"targetUrl": "https://example.com/long"}}
    event = {"pathParameters": {"id": "aB3xK9q"}, "headers": {"user-agent": user_agent}}
    resp = redirect_app.lambda_handler(event, None)
    assert resp["statusCode"] == 302
    assert resp["headers"]["Location"] == "https://example.com/long"
    mock_table.update_item.assert_not_called()


def test_redirect_head_request_does_not_count(mock_table):
    mock_table.get_item.return_value = {"Item": {"targetUrl": "https://example.com/long"}}
    event = {
        "pathParameters": {"id": "aB3xK9q"},
        "requestContext": {"http": {"method": "HEAD"}},
        "headers": {"user-agent": "curl/8.0"},
    }
    resp = redirect_app.lambda_handler(event, None)
    assert resp["statusCode"] == 302
    mock_table.update_item.assert_not_called()


def test_redirect_preview_bot_unknown_id_404(mock_table):
    mock_table.get_item.return_value = {}
    event = {"pathParameters": {"id": "nope123"}, "headers": {"User-Agent": "Slackbot"}}
    resp = redirect_app.lambda_handler(event, None)
    assert resp["statusCode"] == 404
    mock_table.update_item.assert_not_called()


def test_redirect_normal_browser_still_counts(mock_table):
    mock_table.update_item.return_value = {"Attributes": {"targetUrl": "https://example.com/x"}}
    event = {
        "pathParameters": {"id": "aB3xK9q"},
        "headers": {"user-agent": "Mozilla/5.0 (Macintosh) AppleWebKit/605 Safari/605"},
    }
    resp = redirect_app.lambda_handler(event, None)
    assert resp["statusCode"] == 302
    mock_table.update_item.assert_called_once()


def _redirect_event(**extra):
    event = {"pathParameters": {"id": "aB3xK9q"}}
    event.update(extra)
    return event


def test_redirect_forwards_query_params(mock_table):
    mock_table.update_item.return_value = {"Attributes": {"targetUrl": "https://example.com/landing"}}
    resp = redirect_app.lambda_handler(
        _redirect_event(queryStringParameters={"utm_source": "newsletter", "utm_medium": "email"}),
        None,
    )
    assert resp["headers"]["Location"] == (
        "https://example.com/landing?utm_source=newsletter&utm_medium=email"
    )


def test_redirect_target_params_win_over_forwarded(mock_table):
    mock_table.update_item.return_value = {
        "Attributes": {"targetUrl": "https://example.com/landing?ref=fixed&sig=Ab%2F123#top"}
    }
    resp = redirect_app.lambda_handler(
        _redirect_event(queryStringParameters={"ref": "visitor", "utm_source": "x y"}), None
    )
    # stored query stays byte-identical, new params append before the fragment
    assert resp["headers"]["Location"] == (
        "https://example.com/landing?ref=fixed&sig=Ab%2F123&utm_source=x+y#top"
    )


def test_redirect_forwards_multi_value_params(mock_table):
    mock_table.update_item.return_value = {"Attributes": {"targetUrl": "https://example.com/x"}}
    resp = redirect_app.lambda_handler(
        _redirect_event(multiValueQueryStringParameters={"tag": ["a", "b"]}), None
    )
    assert resp["headers"]["Location"] == "https://example.com/x?tag=a&tag=b"


def test_redirect_without_query_is_unchanged(mock_table):
    mock_table.update_item.return_value = {"Attributes": {"targetUrl": "https://example.com/x?a=1"}}
    resp = redirect_app.lambda_handler(_redirect_event(queryStringParameters=None), None)
    assert resp["headers"]["Location"] == "https://example.com/x?a=1"


@pytest.mark.parametrize(
    "attributes",
    [
        {},
        {"targetUrl": None},
        {"targetUrl": "javascript:alert(1)"},
        {"targetUrl": "https://example.com/\r\nSet-Cookie: x"},
        {"targetUrl": "not a url"},
        {"targetUrl": 42},
    ],
)
def test_redirect_corrupt_target_is_500_not_crash(mock_table, attributes):
    mock_table.update_item.return_value = {"Attributes": attributes}
    resp = redirect_app.lambda_handler({"pathParameters": {"id": "aB3xK9q"}}, None)
    assert resp["statusCode"] == 500
    assert "Location" not in resp["headers"]


def test_redirect_missing_attributes_is_500(mock_table):
    mock_table.update_item.return_value = {}
    resp = redirect_app.lambda_handler({"pathParameters": {"id": "aB3xK9q"}}, None)
    assert resp["statusCode"] == 500


def test_stats_read_is_strongly_consistent_and_uncached(mock_table):
    mock_table.get_item.return_value = {"Item": {"targetUrl": "https://example.com/x"}}
    resp = stats_app.lambda_handler({"pathParameters": {"id": "abc1234"}}, None)
    assert mock_table.get_item.call_args.kwargs["ConsistentRead"] is True
    assert resp["headers"]["Cache-Control"] == "no-store"


def test_stats_reports_seconds_until_expiry(mock_table):
    expires = int(__import__("time").time()) + 600
    mock_table.get_item.return_value = {
        "Item": {"targetUrl": "https://example.com/x", "expiresAt": expires}
    }
    resp = stats_app.lambda_handler({"pathParameters": {"id": "abc1234"}}, None)
    payload = json.loads(resp["body"])
    assert 590 <= payload["expiresInSeconds"] <= 600


def test_stats_corrupt_numeric_fields_do_not_crash(mock_table):
    mock_table.get_item.return_value = {
        "Item": {
            "targetUrl": "https://example.com/x",
            "clickCount": "lots",
            "expiresAt": "never",
        }
    }
    resp = stats_app.lambda_handler({"pathParameters": {"id": "abc1234"}}, None)
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["clickCount"] == 0


def test_stats_missing_target_is_500(mock_table):
    mock_table.get_item.return_value = {"Item": {"clickCount": 3}}
    resp = stats_app.lambda_handler({"pathParameters": {"id": "abc1234"}}, None)
    assert resp["statusCode"] == 500


def test_health_endpoint_reports_ok():
    resp = health_app.lambda_handler({}, None)
    assert resp["statusCode"] == 200
    payload = json.loads(resp["body"])
    assert payload["status"] == "ok"
    assert payload["service"] == "url-shortener"
    assert payload["time"]


def test_template_has_health_route():
    with open(ROOT / "template.yaml") as fh:
        template = yaml.safe_load(fh)
    health = template["Resources"]["HealthFunction"]["Properties"]
    events = list(health["Events"].values())[0]["Properties"]
    assert events["Path"] == "/health"
    assert events["Method"] == "GET"
    # liveness only: the probe must not need table permissions
    assert "Policies" not in health


@pytest.mark.parametrize("bad", [0, -1, 1.5, "10", True, float("inf"), 1_000_001])
def test_parse_max_clicks_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        shorten_app.parse_max_clicks(bad)


def test_shorten_with_max_clicks_stores_budget(mock_table):
    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/x", maxClicks=5), None
    )
    assert resp["statusCode"] == 200
    assert json.loads(resp["body"])["maxClicks"] == 5
    assert mock_table.put_item.call_args.kwargs["Item"]["maxClicks"] == 5


def test_shorten_rejects_bad_max_clicks(mock_table):
    resp = shorten_app.lambda_handler(
        _post_event("https://example.com/x", maxClicks=0), None
    )
    assert resp["statusCode"] == 400
    mock_table.put_item.assert_not_called()


def test_stats_reports_click_budget(mock_table):
    mock_table.get_item.return_value = {
        "Item": {"targetUrl": "https://example.com/x", "clickCount": 3, "maxClicks": 5}
    }
    resp = stats_app.lambda_handler({"pathParameters": {"id": "abc1234"}}, None)
    payload = json.loads(resp["body"])
    assert payload["maxClicks"] == 5
    assert payload["clicksRemaining"] == 2


def test_preview_of_spent_link_404s(mock_table):
    mock_table.get_item.return_value = {
        "Item": {"targetUrl": "https://example.com/x", "clickCount": 5, "maxClicks": 5}
    }
    event = {"pathParameters": {"id": "abc1234"}, "headers": {"user-agent": "Slackbot"}}
    resp = redirect_app.lambda_handler(event, None)
    assert resp["statusCode"] == 404


def test_shorten_returns_delete_token_and_stores_only_hash(mock_table):
    import hashlib

    resp = shorten_app.lambda_handler(_post_event("https://example.com/x"), None)
    payload = json.loads(resp["body"])
    token = payload["deleteToken"]
    assert len(token) >= 32
    item = mock_table.put_item.call_args.kwargs["Item"]
    assert item["deleteTokenHash"] == hashlib.sha256(token.encode()).hexdigest()
    assert token not in json.dumps(item)


def _delete_event(token=None, short_id="aB3xK9q"):
    headers = {}
    if token is not None:
        headers["x-delete-token"] = token
    return {"pathParameters": {"id": short_id}, "headers": headers}


def test_delete_with_correct_token(mock_table):
    import hashlib

    token = "s3cret-token"
    mock_table.get_item.return_value = {
        "Item": {"deleteTokenHash": hashlib.sha256(token.encode()).hexdigest()}
    }
    resp = delete_app.lambda_handler(_delete_event(token), None)
    assert resp["statusCode"] == 204
    kwargs = mock_table.delete_item.call_args.kwargs
    assert kwargs["Key"] == {"shortId": "aB3xK9q"}
    assert kwargs["ConditionExpression"] == "deleteTokenHash = :hash"


def test_delete_with_bearer_token(mock_table):
    import hashlib

    token = "s3cret-token"
    mock_table.get_item.return_value = {
        "Item": {"deleteTokenHash": hashlib.sha256(token.encode()).hexdigest()}
    }
    event = {"pathParameters": {"id": "aB3xK9q"}, "headers": {"Authorization": f"Bearer {token}"}}
    assert delete_app.lambda_handler(event, None)["statusCode"] == 204


@pytest.mark.parametrize("token", [None, "", "wrong-token"])
def test_delete_rejects_missing_or_wrong_token(mock_table, token):
    import hashlib

    mock_table.get_item.return_value = {
        "Item": {"deleteTokenHash": hashlib.sha256(b"right-token").hexdigest()}
    }
    resp = delete_app.lambda_handler(_delete_event(token), None)
    assert resp["statusCode"] == 403
    mock_table.delete_item.assert_not_called()


def test_delete_legacy_link_without_token_hash(mock_table):
    mock_table.get_item.return_value = {"Item": {}}
    resp = delete_app.lambda_handler(_delete_event("any-token"), None)
    assert resp["statusCode"] == 403
    mock_table.delete_item.assert_not_called()


def test_delete_unknown_id_404(mock_table):
    mock_table.get_item.return_value = {}
    resp = delete_app.lambda_handler(_delete_event("any-token", "nope123"), None)
    assert resp["statusCode"] == 404


def test_template_has_delete_route():
    with open(ROOT / "template.yaml") as fh:
        template = yaml.safe_load(fh)
    delete = template["Resources"]["DeleteFunction"]["Properties"]
    events = list(delete["Events"].values())[0]["Properties"]
    assert events["Path"] == "/{id}"
    assert events["Method"] == "DELETE"


def test_template_policies_are_least_privilege():
    text = (ROOT / "template.yaml").read_text()
    assert "DynamoDBCrudPolicy" not in text
    assert "DynamoDBReadPolicy" not in text
    with open(ROOT / "template.yaml") as fh:
        resources = yaml.safe_load(fh)["Resources"]

    def actions(name):
        return str(resources[name]["Properties"].get("Policies", ""))

    assert "dynamodb:PutItem" in actions("ShortenFunction")
    assert "dynamodb:DeleteItem" not in actions("ShortenFunction")
    assert "dynamodb:UpdateItem" in actions("RedirectFunction")
    assert "dynamodb:PutItem" not in actions("RedirectFunction")
    assert "dynamodb:GetItem" in actions("StatsFunction")
    assert "dynamodb:UpdateItem" not in actions("StatsFunction")
    assert "dynamodb:DeleteItem" in actions("DeleteFunction")
    assert "dynamodb:PutItem" not in actions("DeleteFunction")
    assert "Policies" not in resources["HealthFunction"]["Properties"]
    # no wildcard actions anywhere
    assert "dynamodb:*" not in text


def test_template_outputs_include_named_stage():
    with open(ROOT / "template.yaml") as fh:
        template = yaml.safe_load(fh)
    assert "IsDefaultStage" in template["Conditions"]
    for output in ("ApiEndpoint", "ShortenEndpoint"):
        value = template["Outputs"][output]["Value"]
        # !If [condition, default-stage URL, named-stage URL]
        assert value[0] == "IsDefaultStage"
        assert "${StageName}" in value[2]
        assert "${StageName}" not in value[1]
    assert template["Outputs"]["ShortenEndpoint"]["Value"][2].endswith("/shorten")


def test_template_hardening_logging_encryption_retention():
    with open(ROOT / "template.yaml") as fh:
        resources = yaml.safe_load(fh)["Resources"]

    # every function and the API log to groups that expire
    for name in (
        "ShortenFunction", "RedirectFunction", "StatsFunction",
        "DeleteFunction", "HealthFunction",
    ):
        group = resources[f"{name}LogGroup"]["Properties"]
        assert group["RetentionInDays"] == 14
        assert resources[name]["DependsOn"] == f"{name}LogGroup"
    assert resources["ApiLogGroup"]["Properties"]["RetentionInDays"] == 14
    assert "AccessLogSettings" in resources["UrlHttpApi"]["Properties"]

    bucket = resources["FrontendBucket"]["Properties"]
    sse = bucket["BucketEncryption"]["ServerSideEncryptionConfiguration"][0]
    assert sse["ServerSideEncryptionByDefault"]["SSEAlgorithm"] == "AES256"
    assert bucket["VersioningConfiguration"]["Status"] == "Enabled"
    rules = bucket["LifecycleConfiguration"]["Rules"]
    assert any("AbortIncompleteMultipartUpload" in r for r in rules)

    table = resources["UrlTable"]["Properties"]
    assert table["SSESpecification"]["SSEEnabled"] is True


def test_logs_do_not_contain_target_query_secrets(mock_table, caplog):
    import logging

    with caplog.at_level(logging.INFO):
        shorten_app.lambda_handler(
            _post_event("https://example.com/reset?token=SUPERSECRET"), None
        )
        mock_table.update_item.return_value = {
            "Attributes": {"targetUrl": "https://example.com/reset?token=SUPERSECRET"}
        }
        redirect_app.lambda_handler({"pathParameters": {"id": "aB3xK9q"}}, None)
    assert "SUPERSECRET" not in caplog.text
    assert "example.com" in caplog.text


@pytest.mark.parametrize("length,status", [(63, 200), (64, 400)])
def test_shorten_hostname_label_boundary(mock_table, length, status):
    url = "https://sub." + "a" * length + ".example/path"
    resp = shorten_app.lambda_handler(_post_event(url), None)
    assert resp["statusCode"] == status
    if status == 400:
        mock_table.put_item.assert_not_called()


@pytest.mark.parametrize("suffix,status", [
    ("b" * 61, 200),          # 253 ASCII characters
    ("b" * 61 + ".", 200),    # the root dot is not counted
    ("b" * 62, 400),          # 254 ASCII characters
    ("b" * 54 + ".ü", 400),   # 248 characters, 254 after IDNA
])
def test_shorten_hostname_total_length(mock_table, suffix, status):
    host = ("a" * 63 + ".") * 3 + suffix
    resp = shorten_app.lambda_handler(_post_event("https://" + host + "/path"), None)
    assert resp["statusCode"] == status
    if status == 400:
        mock_table.put_item.assert_not_called()
