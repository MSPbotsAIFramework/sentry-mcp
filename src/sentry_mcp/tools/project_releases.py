"""Read project release metadata already visible through organization releases."""
import re
from typing import Annotated

from pydantic import Field

from ._common import SentryError, _next_cursor, compact, run_tool
from .reviewed import READ, Slug

Cursor = Annotated[str, Field(pattern=r"^[A-Za-z0-9_:=.-]{1,256}$")]
Text = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:/@+-]{1,100}$")]
PageSize = Annotated[int, Field(strict=True, ge=1, le=100)]


def require(ok):
    if not ok:
        raise SentryError(502, "Unexpected project release response")


def identifier(value):
    require(type(value) in (int, str) and re.fullmatch(r"[1-9][0-9]{0,18}", str(value)))
    return str(value)


def organization(row, slug):
    require(isinstance(row, dict))
    if "organization" in row:
        org = row["organization"]
        require(isinstance(org, dict) and org.get("slug") == slug)
    for key in ("organizationSlug", "organization_slug"):
        require(row.get(key, slug) == slug)


def records(rows, org, project, pid, bound):
    require(isinstance(rows, list) and len(rows) <= bound)
    result = {}
    for row in rows:
        organization(row, org)
        key = identifier(row.get("id"))
        require(key not in result)
        items = row.get("projects")
        require(isinstance(items, list) and 0 < len(items) <= 100)
        hits = 0
        for item in items:
            organization(item, org)
            if item.get("slug") == project or identifier(item.get("id")) == pid:
                require(item.get("slug") == project and identifier(item.get("id")) == pid)
                hits += 1
        require(hits == 1)
        result[key] = row
    return result


def summary(left, right):
    version = left.get("version")
    require(isinstance(version, str) and version == right.get("version"))
    require(re.fullmatch(r"[A-Za-z0-9_.:/@+-]{1,200}", version))
    result = {"version": version}
    for key in ("status", "dateCreated", "dateReleased", "commitCount", "deployCount"):
        val = left.get(key)
        other = right.get(key)
        if type(other) is not type(val) or other != val:
            continue
        if key == "status" and val in ("open", "archived"):
            result[key] = val
        elif key.startswith("date") and isinstance(val, str) and re.fullmatch(r"[0-9T:Z.+-]{10,40}", val):
            result[key] = val
        elif key.endswith("Count") and type(val) is int and 0 <= val <= 2**53 - 1:
            result[key] = val
    return result


def cursor(response):
    value = _next_cursor(response.headers.get("Link"))
    require(value is None or re.fullmatch(r"[A-Za-z0-9_:=.-]{1,256}", value))
    return value


def register(mcp, client_factory):
    @mcp.tool(annotations=READ, meta={"category": "releases", "tags": ["sentry", "projects"],
                                      "operationId": "listProjectReleases", "requiresExplicitGrant": False})
    async def sentry_list_project_releases(
        organization_slug: Slug, project_slug: Slug, query: Text | None = None, environment: Text | None = None,
        per_page: PageSize = 25, cursor_project: Cursor | None = None, cursor_organization: Cursor | None = None,
    ) -> str:
        """List project release versions, status, dates and counts visible on both pages.

        Only releases on the selected organization and project pages are shown. Each cursor
        advances its own page. Environment filters only the project page.
        """
        async def action(client):
            project_path = f"projects/{organization_slug}/{project_slug}/"
            try:
                project, response = await client.request("GET", project_path)
                require(response.status_code == 200)
                organization(project, organization_slug)
                require(project.get("slug") == project_slug and "organization" in project)
                pid = identifier(project.get("id"))
                old, first = await client.request(
                    "GET", f"organizations/{organization_slug}/releases/",
                    params=compact({"project": project_slug, "query": query, "cursor": cursor_organization}),
                )
                require(first.status_code == 200)
                visible = records(old, organization_slug, project_slug, pid, 100)
                if not visible:
                    return compact({"releases": [], "next_organization": cursor(first)})
                new, second = await client.request(
                    "GET", project_path + "releases/",
                    params=compact({"environment": environment, "query": query, "cursor": cursor_project, "per_page": per_page}),
                )
                require(second.status_code == 200)
                found = records(new, organization_slug, project_slug, pid, per_page)
                result = [summary(visible[k], v) for k, v in found.items() if k in visible]
                return compact({"releases": result, "next_project": cursor(second), "next_organization": cursor(first)})
            except SentryError as exc:
                raise SentryError(exc.status_code, "Project release lookup failed") from None
            except Exception:
                raise SentryError(502, "Project release lookup failed") from None

        return await run_tool("sentry_list_project_releases", client_factory, action)
