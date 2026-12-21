import asyncio
import json

import httpx
import pytest

from sentry_mcp import server
from sentry_mcp.api_client import SentryClient, SentryCredentials


@pytest.mark.parametrize("case", [
    "good", "wrong-org", "wrong-page", "extra", "overflow", "duplicate", "project", "empty",
    "no-parent", "denied", "wrong-id", "bool", "changed", "mismatch", "duplicate-project",
])
def test_release_projection(monkeypatch, case):
    calls = []
    def mock(request):
        calls.append(request)
        assert request.method == "GET"
        row = dict(id=4, version="v2.1", commitCount=2, deployCount=True, status="open",
                   projects=[{"id": 20, "slug": "proj"}], authors=["hidden"])
        if len(calls) == 1:
            obj = dict(id="20", slug="proj", organization={"slug": "other" if case == "wrong-org" else "team"})
            if case == "no-parent":
                del obj["organization"]
            return httpx.Response(200, json=obj)
        if len(calls) == 2:
            assert request.url.params["project"] == "proj"
            if case == "wrong-page":
                row["organization"] = {"slug": "other"}
            return httpx.Response(200, json=[] if case == "empty" else [row])
        assert request.url.path.endswith("/projects/team/proj/releases/")
        assert request.url.params["query"] == "v2" and request.url.params["environment"] == "prod"
        assert request.url.params["cursor"] == "1:2:0"
        if case == "denied":
            return httpx.Response(403, json={"detail": "hidden"})
        if case == "project":
            row["projects"][0]["slug"] = "other"
        if case == "wrong-id":
            row["projects"][0]["id"] = "21"
        if case == "duplicate-project":
            row["projects"] *= 2
        if case == "bool":
            row["id"] = True
        if case == "extra":
            row["id"] = 5
        if case == "changed":
            row["commitCount"] = 3
        if case == "mismatch":
            row["version"] = "hidden"
        return httpx.Response(200, json=[row] * ({"duplicate": 2, "overflow": 3}.get(case, 1)),
                              headers={"Link": '<ignored>; rel="next"; results="true"; cursor="1:4:0"'})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock)) as http:
            client = SentryClient(SentryCredentials(base_url="https://example.invalid", auth_token="fixture"), http)
            monkeypatch.setattr(server, "get_client_from_context", lambda: client)
            content, _ = await server.create_mcp_server().call_tool(
                "sentry_list_project_releases", dict(organization_slug="team", project_slug="proj",
                    environment="prod", query="v2", per_page=2, cursor_project="1:2:0"))
            return json.loads(content[0].text)
    out = asyncio.run(check())
    assert "hidden" not in str(out)
    if case in ("good", "changed"):
        obj = {"version": "v2.1", "status": "open"}
        if case == "good":
            obj["commitCount"] = 2
        assert out == {"releases": [obj], "next_project": "1:4:0"}
    elif case in ("empty", "extra"):
        assert out["releases"] == []
    else:
        assert "error" in out
    if case in ("wrong-org", "no-parent", "wrong-page", "empty"):
        assert len(calls) < 3
