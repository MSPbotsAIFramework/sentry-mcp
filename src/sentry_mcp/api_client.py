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
"""Async client for the Sentry REST API (v0)."""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx
from urllib.parse import quote

from ._json import error_envelope
from .config import API_PATH

logger = logging.getLogger("sentry_mcp.api")

_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_MAX_RETRIES = 2
_MAX_BACKOFF_SECONDS = 20.0
# Whole-call budget including retries; the gateway times a tool call out at 120s.
_CALL_BUDGET_SECONDS = 100.0

# One connection pool for the process. It never holds credentials: the
# Authorization header is built per request from the caller's own token, so
# sharing the pool across tenants is safe.
_shared_http_client: httpx.AsyncClient | None = None


class _RejectAllCookies(DefaultCookiePolicy):
    """Never store or send a cookie: the HTTP client is shared by every tenant."""

    def set_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False

    def return_ok(self, cookie, request) -> bool:  # noqa: ANN001 - stdlib signature
        return False


def _no_cookies() -> CookieJar:
    # A plain CookieJar: httpx uses it as is (an httpx.Cookies would be copied into a default jar).
    return CookieJar(policy=_RejectAllCookies())


def _get_shared_http_client() -> httpx.AsyncClient:
    global _shared_http_client
    if _shared_http_client is None:
        _shared_http_client = httpx.AsyncClient(cookies=_no_cookies(), timeout=_TIMEOUT)
    return _shared_http_client


# status_code -> (error code, retryable). 0 means no HTTP response at all
# (connection error or timeout).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    409: ("invalid_argument", False),  # Sentry returns 409 on some conflicting-state updates
    429: ("rate_limited", True),
}


def classify_status(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    if status_code >= 400:
        return "invalid_argument", False
    return "upstream_error", True


# Path parameters that are themselves secrets (a share id grants access to an
# issue without authentication). Other path parameters are ids or slugs.
_SECRET_PATH = re.compile(r"(/shared/issues/)([^/?#]+)")

UNKNOWN = (
    "Result unknown: the change may already have been carried out. "
    "Check in Sentry first; do not run it again before that."
)
NOT_RUN = (
    "Not carried out: Sentry is rate limiting (HTTP 429). Nothing was changed. "
    "Wait a moment, then it can be sent again."
)


def mask_path(path: str) -> str:
    """The path with secret path parameters replaced by ***."""
    return _SECRET_PATH.sub(r"\1***", path)


def _secrets_in(path: str) -> list[str]:
    return [m.group(2) for m in _SECRET_PATH.finditer(path) if m.group(2) and m.group(2) != "***"]


def _scrub(text: str, path: str) -> str:
    for secret in _secrets_in(path):
        for form in {secret, quote(secret, safe="")}:
            text = text.replace(form, "***")
    return text


class SentryError(Exception):
    """An API failure. ``write`` marks a change sent once: its outcome is then
    worded as unknown unless Sentry refused it or rate limited it."""

    def __init__(self, status_code: int, message: str, *, write: bool = False, refused: bool | None = None):
        self.status_code = status_code
        self.message = message
        self.write = write
        if refused is None:
            refused = 400 <= status_code < 500 and status_code not in (408, 429)
        self.refused = refused
        super().__init__(f"Sentry API error {status_code}: {message}")

    @property
    def retryable(self) -> bool:
        if self.write:
            return self.status_code == 429
        return classify_status(self.status_code)[1]

    def to_envelope(self) -> str:
        code, retryable = classify_status(self.status_code)
        if self.write:
            if self.status_code == 429:
                return error_envelope("rate_limited", NOT_RUN, True)
            if not self.refused:
                return error_envelope("upstream_error", UNKNOWN, False)
            return error_envelope(code, self.message, False)
        return error_envelope(code, self.message, retryable)


@dataclass(frozen=True)
class SentryCredentials:
    base_url: str
    auth_token: str

    def __repr__(self) -> str:  # never leak the token into logs or tracebacks
        return f"SentryCredentials(base_url={self.base_url!r}, auth_token=<redacted>)"


class SentryClient:
    """Thin wrapper over the Sentry API for one caller's auth token."""

    def __init__(self, credentials: SentryCredentials, http_client: httpx.AsyncClient | None = None):
        self._credentials = credentials
        self._http = http_client
        self.instance_url = credentials.base_url.rstrip("/")
        self.base_url = f"{self.instance_url}{API_PATH}"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._credentials.auth_token}", "Accept": "application/json"}

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return (await self._send("GET", path, params=params))[0]

    async def post(self, path: str, body: Any = None) -> Any:
        return (await self._send("POST", path, body=body))[0]

    async def put(self, path: str, body: Any = None) -> Any:
        return (await self._send("PUT", path, body=body))[0]

    async def call(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        form_body: dict[str, Any] | None = None,
        multipart_body: dict[str, Any] | None = None,
        content: str | bytes | None = None,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
        side_effect: bool = False,
        scopes: Any = None,
        **_unused: Any,
    ) -> Any:
        """Generic call for spec-generated tools; paths come from the spec ("/organizations/...").

        A change (non-GET, or a GET passed ``side_effect=True``) is sent once, never retried.
        """
        if not path.startswith("/") or "://" in path or ".." in path.split("/"):
            raise ValueError("path must start with /")
        extra: dict[str, Any] = {}
        if form_body is not None:
            extra["data"] = form_body
        elif multipart_body is not None:
            extra["files"] = {
                k: (None, json.dumps(v) if isinstance(v, (dict, list, bool)) else str(v))
                for k, v in multipart_body.items()
                if k != "file_name"
            }
            if "file" in multipart_body:  # a file part needs a file name
                extra["files"]["file"] = (str(multipart_body.get("file_name") or "attachment"), str(multipart_body["file"]))
        elif content is not None:
            extra["content"] = content.encode() if isinstance(content, str) else content
            if content_type:
                headers = {**(headers or {}), "Content-Type": content_type}
        payload, resp = await self._send(
            method, path, params=params, body=json_body, extra_headers=headers, once=side_effect, **extra
        )
        if isinstance(payload, list):  # Sentry paginates through the Link header: surface the cursor
            from .tools._common import _next_cursor

            nxt = _next_cursor(resp.headers.get("Link"))
            return {"items": payload, **({"next_cursor": nxt} if nxt else {})}
        return payload

    request = call  # name expected by the generated-tool registrar

    async def _send(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: Any = None,
        *,
        extra_headers: dict[str, str] | None = None,
        once: bool = False,
        **send_kwargs: Any,
    ) -> tuple[Any, httpx.Response]:
        http = self._http or _get_shared_http_client()
        url = f"{self.base_url}/{path.lstrip('/')}"
        shown = mask_path(path)
        write = once or method.upper() != "GET"
        query = {k: _param_value(v) for k, v in (params or {}).items() if v is not None}
        headers = self._headers()
        for k, v in (extra_headers or {}).items():
            if k.lower() not in ("authorization", "host"):
                headers[k] = str(v)
        if body is not None:
            send_kwargs["json"] = body
        started = time.monotonic()
        attempt = 0
        while True:
            t0 = time.monotonic()
            resp: httpx.Response | None = None
            error: SentryError | None = None
            try:
                resp = await http.request(
                    method, url, params=query, headers=headers, follow_redirects=False, **send_kwargs
                )
                status = resp.status_code
            except httpx.TimeoutException:
                status, error = 0, SentryError(0, f"Timed out calling Sentry ({method} {shown})", write=write, refused=False)
            except httpx.RequestError as e:
                status, error = 0, SentryError(
                    0, f"Network error calling Sentry ({method} {shown}): {type(e).__name__}", write=write, refused=False
                )

            logger.info(
                "sentry_api method=%s path=%s status=%s ms=%d attempt=%d remaining=%s",
                method, shown, status, (time.monotonic() - t0) * 1000, attempt,
                resp.headers.get("X-Sentry-Rate-Limit-Remaining") if resp is not None else "-",
            )

            # A change is never retried, on any status: retrying could double-apply an
            # issue update or create a duplicate deploy record. Only GETs are retried.
            retryable = not write and (status == 429 or status == 0 or status >= 500)
            if retryable and attempt < _MAX_RETRIES:
                delay = _retry_delay(resp, attempt)
                if time.monotonic() - started + delay < _CALL_BUDGET_SECONDS:
                    attempt += 1
                    await asyncio.sleep(delay)
                    continue
            if error is not None:
                raise error
            assert resp is not None
            if resp.status_code >= 400:
                raise SentryError(resp.status_code, _error_message(resp, path), write=write)
            if write and 300 <= resp.status_code < 400:  # never followed: what the target did is not known
                raise SentryError(resp.status_code, f"Sentry redirected the request (HTTP {resp.status_code}) for {shown}", write=True, refused=False)
            if not resp.content or not resp.content.strip():
                if write and resp.status_code in (200, 201):  # no confirmation of what was done
                    raise SentryError(resp.status_code, f"Sentry answered {resp.status_code} without a body for {shown}", write=True, refused=False)
                return None, resp
            try:
                return resp.json(), resp
            except ValueError:
                if write:  # a 200 that is not JSON confirms nothing
                    raise SentryError(resp.status_code, f"Sentry answered with something that is not JSON for {shown}", write=True, refused=False) from None
                return {"raw_response": resp.text[:2000]}, resp  # non-JSON text is clipped to 2000 characters


def _param_value(value: Any) -> Any:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return value
    return value


def _retry_delay(resp: httpx.Response | None, attempt: int) -> float:
    if resp is not None:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return max(0.0, min(float(retry_after), _MAX_BACKOFF_SECONDS))
            except ValueError:
                pass
        reset = resp.headers.get("X-Sentry-Rate-Limit-Reset")
        if reset:
            try:
                return max(0.0, min(float(reset) - time.time(), _MAX_BACKOFF_SECONDS))
            except ValueError:
                pass
    return min(float(2**attempt), _MAX_BACKOFF_SECONDS)


def _error_message(resp: httpx.Response, path: str) -> str:
    return _scrub(_error_message_raw(resp, mask_path(path)), path)


def _error_message_raw(resp: httpx.Response, path: str) -> str:
    fallback = f"Sentry returned HTTP {resp.status_code} for {path}"
    try:
        payload = resp.json()
    except ValueError:
        text = resp.text.strip()
        if text.lower().startswith("<"):
            return fallback  # an HTML error page, not useful to the agent
        return f"{fallback}: {text[:300]}" if text else fallback
    if isinstance(payload, dict):
        message = payload.get("detail") or payload.get("error") or payload.get("message")
        if isinstance(message, dict):
            message = "; ".join(f"{k} {', '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in message.items())
        elif isinstance(message, list):
            message = "; ".join(map(str, message))
        if message:
            return f"{fallback}: {str(message)[:500]}"
    return fallback
