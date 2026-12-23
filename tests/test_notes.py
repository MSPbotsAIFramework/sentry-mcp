"""Offline tests for the Sentry-specific settings in generated_notes.py: withheld secret fields, plain-text secret tools,
effect texts and annotations. The upstream is an httpx.MockTransport; nothing touches the network."""
import json
import logging

import httpx
import pytest

try:
    from mcp.server.fastmcp import FastMCP
    _V1 = True
except ImportError:  # standalone fastmcp>=2
    from fastmcp import FastMCP
    _V1 = False

from sentry_mcp.api_client import SentryClient, SentryCredentials
from sentry_mcp.tools import generated as G
from sentry_mcp.tools import generated_notes as N
from sentry_mcp.tools.generated_ops import OPS

BY = {o["name"]: o for o in OPS}
LONG = "sntrys_" + "A1b2C3d4" * 90  # 727 characters, longer than the 600 character string cap
SEC = "SUPERSECRETVALUE0123456789"
_STATE = {"handler": lambda req: httpx.Response(200, json={})}


def _factory():
    transport = httpx.MockTransport(lambda req: _STATE["handler"](req))
    return SentryClient(SentryCredentials("https://sentry.example.test", "bearer-xyz"), http_client=httpx.AsyncClient(transport=transport))


APP = FastMCP("t")
G.register(APP, _factory, check_grant=lambda n: True)


def _answer(payload, status=200, **kw):
    _STATE["handler"] = lambda req: httpx.Response(status, json=payload, **kw)


def _val(p):
    if p["type"] == "array":
        return [p["enum"][0]] if p.get("enum") else ["a"]
    if p.get("enum"):
        return p["enum"][0]
    return {"string": "v1", "integer": 7, "number": 1.5, "boolean": True, "object": {"k": "v"}}[p["type"]]


def _args(op):
    a = {p["py"]: _val(p) for p in op["params"] if p["req"] or p["loc"] == "path"}
    if op["body"]:
        a["body"] = "<x/>" if op["body"]["kind"] == "text" else {"k": "v"}
    return a


def _text(res):
    content = getattr(res, "content", None) or (res[0] if isinstance(res, tuple) else res)
    return "\n".join(getattr(c, "text", str(c)) for c in content)


async def _call(name, args=None):
    return _text(await APP.call_tool(name, args if args is not None else _args(BY[name])))


async def _tool(name):
    return APP._tool_manager.get_tool(name) if _V1 else await APP.get_tool(name)


# --- secret fields never leave through a normal tool -------------------------------------------------------------

SECRET_PAYLOAD = {
    "id": "7", "label": "Default", "public": "pubkey123",
    "secret": SEC + "-secret", "clientSecret": SEC + "-client", "client_secret": SEC + "-client2",
    "token": SEC + "-token", "tokenLastCharacters": "tail" + SEC, "securityToken": SEC + "-sec",
    "password": SEC + "-pw", "private_key": SEC + "-pk", "secret_key": SEC + "-sk", "access_key": SEC + "-ak",
    "appconnectPrivateKey": SEC + "-apk", "write_key": SEC + "-wk", "webhookHeaders": {"Authorization": SEC + "-wh"},
    "dsn": {"public": "https://pubkey123@o1.ingest.example/7", "secret": "https://pubkey123:" + SEC + "-dsn@o1.ingest.example/7"},
    "hidden-secret": True,
    "config": {"api_key": SEC + "-apikey", "Authorization": SEC + "-auth", "keep": "yes"},
    "inputTokens": 12, "totalTokens": 30, "hasPasswordAuth": True,
}


def _must_not_leak(text):
    assert SEC not in text, text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(n for n in BY if n not in N.SECRET_TOOLS))
async def test_normal_tools_drop_secret_fields(name):
    _answer(SECRET_PAYLOAD)
    out = await _call(name)
    _must_not_leak(out)
    assert "pubkey123" in out or "error" in out  # public values survive
    if "error" not in out:
        assert '"inputTokens":12' in out and "hasPasswordAuth" in out  # counters and flags are not secrets


@pytest.mark.asyncio
async def test_nested_list_and_pair_forms_dropped():
    payload = {
        "items": [{"id": "1", "secret": SEC + "-a", "dsn": {"secret": SEC + "-b", "public": "https://p@h/1"}},
                  {"id": "2", "nested": {"deeper": [{"tokenLastCharacters": SEC, "token": SEC, "ok": 1}]}}],
        "fields": [{"name": "API Token", "value": SEC + "-pair"}, {"name": "auth_token", "display": SEC + "-disp"},
                   {"name": "region", "value": "eu"}],
        "entries": [{"type": "request", "data": {"headers": [["Authorization", "Bearer " + SEC]], "cookies": SEC,
                                                 "env": {"X": SEC}, "url": "https://app.example/x"}},
                    {"type": "exception", "data": {"values": [{"stacktrace": {"frames": [{"vars": {"pw": SEC}, "lineNo": 3}]}}]}}],
    }
    _answer(payload)
    out = await _call("sentry_list_organization_issues", {"organization_id_or_slug": "acme"})
    _must_not_leak(out)
    data = json.loads(out)
    assert data["items"][0]["dsn"] == {"public": "https://p@h/1"}
    assert {"name": "region", "value": "eu"} in data["fields"]
    assert "https://app.example/x" in out and '"lineNo":3' in out


@pytest.mark.asyncio
async def test_list_org_auth_tokens_hides_token_and_tail():
    _answer([{"id": "1", "name": "ci", "scopes": ["org:ci"], "token": LONG, "tokenLastCharacters": LONG[-4:]}])
    out = await _call("sentry_list_organization_auth_tokens", {"organization_id_or_slug": "acme"})
    assert LONG not in out and LONG[-4:] not in out and '"name":"ci"' in out


def test_pattern_does_not_hit_ordinary_keys():
    for k in ("id", "slug", "public", "dsn", "inputTokens", "outputTokens", "totalTokens", "cacheReadTokens", "hasPasswordAuth",
              "environment", "key", "label", "status", "publicKey", "webhookUrl", "keyId", "sessionCount", "crashFreeSessions"):
        assert not G.DROP_PATTERN.search(k) and k.lower() not in G.DROP_FIELDS, k
    for k in ("secret", "clientSecret", "token", "tokenLastCharacters", "Password", "private_key", "api_token", "API-Key", "securityToken",
              "Authorization", "Set-Cookie", "hidden-secret", "access_key"):
        assert G.DROP_PATTERN.search(k) or k.lower() in G.DROP_FIELDS, k


# --- secret tools return the whole secret ------------------------------------------------------------------------

def test_secret_tools_are_registered_names_in_allowed_classes():
    assert not G.NEVER_SERVED
    missing = sorted(n for n in N.SECRET_TOOLS if n not in BY)
    assert not missing, f"SECRET_TOOLS names without an operation: {missing}"
    for n in N.SECRET_TOOLS:
        assert BY[n]["cls"] in ("restricted_read", "high_risk"), (n, BY[n]["cls"])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(N.SECRET_TOOLS & set(BY)))
async def test_secret_tool_description_meta_and_full_value(name):
    tool = await _tool(name)
    assert tool.description.startswith("Returns a password / secret in plain text.")
    assert tool.description.count("Returns a password / secret in plain text") == 1
    assert (tool.meta or {}).get("requiresExplicitGrant") is True
    assert "[not yet tested with a live account]" in tool.description
    _answer({"token": LONG, "secret": LONG + "-s", "clientSecret": LONG + "-c", "dsn": {"secret": "https://k:" + LONG + "@h/1"},
             "webhookHeaders": {"Authorization": LONG + "-h"}})
    out = await _call(name)
    data = json.loads(out)
    assert len(out) < G.MAX_CHARS and "truncated" not in data
    shown = json.dumps(data)
    assert LONG in shown or LONG + "-s" in shown or LONG + "-c" in shown
    for k in ("token", "secret", "clientSecret"):
        if k in data:
            assert len(data[k]) >= 700 and "…" not in data[k]


@pytest.mark.asyncio
async def test_create_project_key_returns_secret_whole():
    _answer({"id": "9", "public": "pub", "secret": LONG, "dsn": {"public": "https://pub@h/1", "secret": "https://pub:" + LONG + "@h/1"}}, 201)
    out = json.loads(await _call("sentry_create_project_key", {"organization_id_or_slug": "o", "project_id_or_slug": "p", "body": {"name": "k"}}))
    assert out["secret"] == LONG and out["dsn"]["secret"].endswith(LONG + "@h/1")


@pytest.mark.asyncio
async def test_oversize_secret_answer_says_it_is_cut():
    _answer({"secret": "x" * (G.MAX_CHARS + 10)})
    out = json.loads(await _call("sentry_get_project_key", {"organization_id_or_slug": "o", "project_id_or_slug": "p", "key_id": "1"}))
    assert out["truncated"] is True and "note" in out


@pytest.mark.asyncio
async def test_secret_tools_keep_secret_out_of_errors_and_logs(caplog):
    name = "sentry_update_project_key"
    args = {"organization_id_or_slug": "o", "project_id_or_slug": "p", "key_id": "1", "body": {"name": "k"}}
    caplog.set_level(logging.DEBUG)
    # unknown outcomes: 5xx with the secret in the body, 200 that is not JSON, redirect, empty 200
    for resp in (httpx.Response(500, text="boom " + LONG), httpx.Response(200, text="ok " + LONG),
                 httpx.Response(302, headers={"Location": "https://x/" + LONG}), httpx.Response(200, content=b"")):
        _STATE["handler"] = lambda req, r=resp: r
        out = await _call(name, args)
        assert LONG not in out and "may already have been carried out" in out and json.loads(out)['error']['retryable'] is False
    # rate limit: not carried out, retryable
    _STATE["handler"] = lambda req: httpx.Response(429, json={"detail": "slow down"})
    out = await _call(name, args)
    assert LONG not in out and json.loads(out)['error']['retryable'] is True
    # a successful call shows the secret only in its result, never in logs
    _answer({"secret": LONG, "id": "1"})
    assert LONG in await _call(name, args)
    assert LONG not in caplog.text and "bearer-xyz" not in caplog.text


@pytest.mark.asyncio
async def test_read_secret_tool_error_does_not_echo_body():
    _STATE["handler"] = lambda req: httpx.Response(404, text="<html>" + LONG + "</html>")
    out = await _call("sentry_get_sentry_app", {"sentry_app_id_or_slug": "app"})
    assert LONG not in out and "not_found" in out


# --- effects, flags, tags -----------------------------------------------------------------------------------------

CHANGING = sorted(n for n, o in BY.items() if o["cls"] in ("write", "high_risk"))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", CHANGING)
async def test_change_tool_description(name):
    tool = await _tool(name)
    desc = tool.description
    assert N.EFFECTS[name] in desc
    assert "[not yet tested with a live account]" in desc
    assert (tool.meta or {}).get("requiresExplicitGrant") is True
    if BY[name]["method"] == "DELETE":
        assert "cannot be undone" in N.EFFECTS[name] or "can be" in N.EFFECTS[name] or "again" in N.EFFECTS[name]
    assert not any(p["py"] == "confirm" for p in BY[name]["params"])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sentry_delete_project", "sentry_delete_team", "sentry_delete_organization_issue"])
async def test_scheduled_deletions_say_so(name):
    assert "asynchronously" in N.EFFECTS[name] and "cannot be undone" in N.EFFECTS[name]


def test_annotations():
    def ann(n):
        return G._ann(BY[n])
    assert ann("sentry_delete_project_key").destructiveHint and ann("sentry_delete_project_key").idempotentHint
    assert not ann("sentry_create_organization_team").destructiveHint
    assert ann("sentry_restore_organization_dashboard_revision").destructiveHint  # OVERWRITES
    assert not ann("sentry_update_organization_member").idempotentHint  # NOT_IDEMPOTENT
    assert ann("sentry_list_project_keys").readOnlyHint
    for n in N.OVERWRITES | N.NOT_IDEMPOTENT:
        assert n in BY, n


def test_every_read_tool_carries_untested_tag_and_none_is_unserved():
    assert N.UNTESTED is True and G.UNTESTED is True
    assert not N.__dict__.get("NEVER_SERVED") and not G.EXCLUDED
