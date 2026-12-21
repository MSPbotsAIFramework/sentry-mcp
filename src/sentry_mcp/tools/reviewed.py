# Copyright 2026 MSPbots.ai
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
from typing import Annotated

from mcp.types import ToolAnnotations
from pydantic import Field

Slug = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
from ._common import SentryError, run_tool


def register(mcp, client_factory):
    @mcp.tool(
        annotations=READ,
        meta={
            "category": "organizations",
            "tags": ["sentry", "organizations"],
            "requiresExplicitGrant": False,
        },
    )
    async def sentry_get_organization(organization_slug: Slug) -> str:
        """Read one organization summary matching the requested slug."""

        async def action(client):
            try:
                row = await client.get(f"organizations/{organization_slug}/")
                if not isinstance(row, dict) or row.get("slug") != organization_slug:
                    raise ValueError
            except (SentryError, ValueError):
                raise SentryError(502, "Invalid organization response") from None
            summary = {
                k: row[k] for k in "id name slug".split() if type(row.get(k)) is str
            }
            return summary

        return await run_tool("sentry_get_organization", client_factory, action)
