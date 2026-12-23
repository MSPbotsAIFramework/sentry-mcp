"""Writes are sent once, never followed, never retried; secret path ids are masked."""

import asyncio
import json
import logging

import httpx
import pytest

from sentry_mcp.api_client import SentryClient, SentryCredentials, SentryError, mask_path
from sentry_mcp.tools._common import run_tool

TOKEN = "tok-secret-value"


def _client(handler):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SentryClient(SentryCredentials("https://sentry.example", TOKEN), http_client=http)


def _err(coro):
    with pytest.raises(SentryError) as e:
        asyncio.run(coro)
    return e.value


def _env(exc):
    return json.loads(exc.to_envelope())["error"]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
@pytest.mark.parametrize("status", [500, 502, 408, 301, 302, 307])
def test_write_outcome_unknown_sent_once(method, status):
    calls = []

    def handler(req):
        calls.append(req.url)
        return httpx.Response(status, headers={"Location": "https://other.example/x"}, content=b"")

    exc = _err(_client(handler).call(method, "/organizations/o/x/", json_body={"a": 1}))
    err = _env(exc)
    assert len(calls) == 1
    assert err["retryable"] is False and "may already have been carried out" in err["message"]


def test_redirect_not_followed():
    seen = []

    def handler(req):
        seen.append(str(req.url))
        if "other" in str(req.url):
            return httpx.Response(200, json={"ok": 1})
        return httpx.Response(302, headers={"Location": "https://other.example/x"})

    _err(_client(handler).call("POST", "/a/", json_body={}))
    assert len(seen) == 1


def test_timeout_and_network_error_unknown():
    for e in (httpx.ReadTimeout("t"), httpx.ConnectError("c")):
        n = []

        def handler(req, e=e):
            n.append(1)
            raise e

        exc = _err(_client(handler).call("DELETE", "/a/"))
        assert len(n) == 1
        assert _env(exc)["retryable"] is False and "may already" in _env(exc)["message"]


def test_429_not_run_retryable_once():
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(429, json={"detail": "slow"}, headers={"Retry-After": "0"})

    exc = _err(_client(handler).call("POST", "/a/", json_body={}))
    env = _env(exc)
    assert len(n) == 1 and env["retryable"] is True and env["code"] == "rate_limited"
    assert env["message"].startswith("Not carried out")


def test_other_4xx_real_reason():
    exc = _err(_client(lambda r: httpx.Response(400, json={"detail": "bad status value"})).call("PUT", "/a/", json_body={}))
    env = _env(exc)
    assert env["retryable"] is False and "bad status value" in env["message"] and env["code"] == "invalid_argument"


def test_non_json_200_and_empty_200_write_unknown():
    for resp in (httpx.Response(200, text="<html>ok</html>"), httpx.Response(200, content=b"")):
        exc = _err(_client(lambda r, resp=resp: resp).call("POST", "/a/", json_body={}))
        assert _env(exc)["retryable"] is False and "may already" in _env(exc)["message"]


def test_204_write_ok():
    assert asyncio.run(_client(lambda r: httpx.Response(204)).call("DELETE", "/a/")) is None


def test_get_side_effect_is_a_write():
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(503)

    exc = _err(_client(handler).call("GET", "/a/", side_effect=True))
    assert len(n) == 1 and _env(exc)["retryable"] is False


def test_plain_get_keeps_retry_and_retryable(monkeypatch):
    async def nosleep(_):
        return None

    monkeypatch.setattr("sentry_mcp.api_client.asyncio.sleep", nosleep)
    n = []

    def handler(req):
        n.append(1)
        return httpx.Response(503)

    exc = _err(_client(handler).call("GET", "/a/"))
    assert len(n) == 3 and _env(exc)["retryable"] is True


def test_get_envelope_unchanged():
    assert json.loads(SentryError(500, "boom").to_envelope())["error"]["retryable"] is True


def test_old_write_tool_path_matches():
    """run_tool (old tools) and the generated mapping read the same SentryError."""
    client = _client(lambda r: httpx.Response(500, text="boom"))
    out = json.loads(asyncio.run(run_tool("t", lambda: client, lambda c: c.post("organizations/o/releases/", {"v": 1}), write=True)))
    assert out["error"]["retryable"] is False and "may already" in out["error"]["message"]
    client = _client(lambda r: httpx.Response(302, headers={"Location": "https://x"}))
    out = json.loads(asyncio.run(run_tool("t", lambda: client, lambda c: c.put("organizations/o/issues/1/", {"v": 1}), write=True)))
    assert out["error"]["retryable"] is False and "may already" in out["error"]["message"]
    client = _client(lambda r: httpx.Response(404, json={"detail": "nope"}))
    out = json.loads(asyncio.run(run_tool("t", lambda: client, lambda c: c.put("organizations/o/issues/1/", {"v": 1}), write=True)))
    assert out["error"]["code"] == "not_found" and "nope" in out["error"]["message"]

    async def boom(c):
        raise RuntimeError("x")

    out = json.loads(asyncio.run(run_tool("t", lambda: client, boom, write=True)))
    assert out["error"]["retryable"] is False


def test_call_kwargs_sent():
    seen = {}

    def handler(req):
        seen["h"], seen["body"], seen["url"] = req.headers, req.content, str(req.url)
        return httpx.Response(200, json={"ok": 1})

    c = _client(handler)
    asyncio.run(c.call("POST", "/a/", form_body={"x": "1"}, headers={"Authorization": "Bearer evil", "X-Y": "z"}, scopes=["a"]))
    assert seen["body"] == b"x=1" and seen["h"]["authorization"] == f"Bearer {TOKEN}" and seen["h"]["x-y"] == "z"
    asyncio.run(c.call("POST", "/a/", multipart_body={"file": "abc", "file_name": "f.txt", "k": {"a": 1}}))
    assert seen["h"]["content-type"].startswith("multipart/form-data") and b'filename="f.txt"' in seen["body"] and b'{"a": 1}' in seen["body"]
    asyncio.run(c.call("PUT", "/a/", content="hello", content_type="text/plain"))
    assert seen["body"] == b"hello" and seen["h"]["content-type"] == "text/plain"
    asyncio.run(c.call("POST", "/a/", json_body={"a": 1}, headers={"Content-Type": "application/json-patch+json"}))
    assert seen["h"]["content-type"] == "application/json-patch+json"


SHARE = "abcd1234sharetoken"
SPATH = f"/organizations/o/shared/issues/{SHARE}/"


def test_mask_path():
    assert mask_path(SPATH) == "/organizations/o/shared/issues/***/"
    assert mask_path("/organizations/o/issues/123/") == "/organizations/o/issues/123/"


def test_share_id_never_in_log_or_errors(caplog, monkeypatch):
    # other tests may leave the logger disabled / non-propagating; pin its state for this test
    lg = logging.getLogger("sentry_mcp.api")
    monkeypatch.setattr(lg, "disabled", False)
    monkeypatch.setattr(lg, "propagate", True)
    logging.disable(logging.NOTSET)
    caplog.set_level(logging.INFO, logger="sentry_mcp.api")
    for resp in (httpx.Response(404, json={"detail": f"no shared issue {SHARE}"}), httpx.Response(500, text=f"oops {SHARE}")):
        exc = _err(_client(lambda r, resp=resp: resp).call("GET", SPATH))
        assert SHARE not in str(exc) and SHARE not in exc.to_envelope() and "***" in exc.message
    exc = _err(_client(lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("t"))).call("GET", SPATH))
    assert SHARE not in str(exc)
    # only the client's own logger: httpx's INFO request line (third-party) logs the raw URL once root is at INFO
    mine = "\n".join(r.getMessage() for r in caplog.records if r.name == "sentry_mcp.api")
    assert SHARE not in mine and "/shared/issues/***/" in mine


def test_secret_body_untruncated_by_client():
    big = "k" * 5000
    out = asyncio.run(_client(lambda r: httpx.Response(200, json={"token": big})).call("POST", "/a/", json_body={}))
    assert out["token"] == big
