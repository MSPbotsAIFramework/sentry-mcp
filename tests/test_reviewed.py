import json
from unittest.mock import AsyncMock, call

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from sentry_mcp.tools.reviewed import register


@pytest.mark.asyncio
async def test_validated_detail():
    client = AsyncMock()
    mcp = FastMCP()
    register(mcp, lambda: client)
    name = "sentry_get_organization"
    args = {"organization_slug": "team"}
    with pytest.raises(ToolError):
        await mcp.call_tool(name, {"organization_slug": "../"})
    client.get.assert_not_called()
    expected = {"id": "team", "name": "Label"}
    row = {**expected, "raw": "hidden", "slug": "team"}
    expected["slug"] = "team"
    for mismatch in (True, False):
        data = {**row, "slug": "other" if mismatch else "team"}
        client.get.side_effect = [data]
        result = json.loads((await mcp.call_tool(name, args))[0][0].text)
        assert "error" in result if mismatch else result == expected
        assert client.get.call_args_list == [call("organizations/team/")]
        client.get.reset_mock()
