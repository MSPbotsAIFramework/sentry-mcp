"""The generic client call used by the generated tools: spec paths, Link-header pagination, path safety."""
import asyncio

import httpx
import pytest

from sentry_mcp.api_client import SentryClient, SentryCredentials


def _client(handler):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SentryClient(SentryCredentials("https://sentry.example.test", "tok"), http_client=http)


def test_list_payload_carries_next_cursor():
    def handler(req):
        assert req.method == "GET" and req.url.path == "/api/0/organizations/o/teams/"
        assert req.headers["Authorization"] == "Bearer tok"
        link = '<https://x/>; rel="previous"; results="false"; cursor="0:0:1", <https://x/>; rel="next"; results="true"; cursor="0:100:0"'
        return httpx.Response(200, json=[{"slug": "a"}], headers={"Link": link})

    out = asyncio.run(_client(handler).call("GET", "/organizations/o/teams/", params={"cursor": "0:0:0"}))
    assert out == {"items": [{"slug": "a"}], "next_cursor": "0:100:0"}


def test_object_payload_unchanged_and_body_sent():
    def handler(req):
        assert req.method == "PUT" and req.url.path == "/api/0/teams/o/t/"
        assert req.content == b'{"slug":"n"}'
        return httpx.Response(200, json={"slug": "n"})

    assert asyncio.run(_client(handler).call("PUT", "/teams/o/t/", json_body={"slug": "n"})) == {"slug": "n"}


@pytest.mark.parametrize("bad", ["organizations/o/", "https://evil.example/x", "/a/../b"])
def test_rejects_unsafe_paths(bad):
    with pytest.raises(ValueError):
        asyncio.run(_client(lambda r: httpx.Response(200, json={})).call("GET", bad))
