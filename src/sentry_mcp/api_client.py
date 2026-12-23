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
import logging
import time
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any

import httpx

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


class SentryError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(f"Sentry API error {status_code}: {message}")

    def to_envelope(self) -> str:
        code, retryable = classify_status(self.status_code)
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
        headers: dict[str, str] | None = None,
        **_unused: Any,
    ) -> Any:
        """Generic call for spec-generated tools; paths come from the spec ("/organizations/...")."""
        if not path.startswith("/") or "://" in path or ".." in path.split("/"):
            raise ValueError("path must be a spec path starting with /")
        payload, resp = await self._send(method, path, params=params, body=json_body)
        if isinstance(payload, list):  # Sentry paginates through the Link header: surface the cursor
            from .tools._common import _next_cursor

            nxt = _next_cursor(resp.headers.get("Link"))
            return {"items": payload, **({"next_cursor": nxt} if nxt else {})}
        return payload

    request = call  # name expected by the generated-tool registrar

    async def _send(
        self, method: str, path: str, params: dict[str, Any] | None = None, body: Any = None
    ) -> tuple[Any, httpx.Response]:
        http = self._http or _get_shared_http_client()
        url = f"{self.base_url}/{path.lstrip('/')}"
        query = {k: _param_value(v) for k, v in (params or {}).items() if v is not None}
        headers = self._headers()
        started = time.monotonic()
        attempt = 0
        while True:
            t0 = time.monotonic()
            resp: httpx.Response | None = None
            error: SentryError | None = None
            try:
                resp = await http.request(method, url, params=query, json=body, headers=headers)
                status = resp.status_code
            except httpx.TimeoutException:
                status, error = 0, SentryError(0, f"Timed out calling Sentry ({method} {path})")
            except httpx.RequestError as e:
                status, error = 0, SentryError(0, f"Network error calling Sentry ({method} {path}): {type(e).__name__}")

            logger.info(
                "sentry_api method=%s path=%s status=%s ms=%d attempt=%d remaining=%s",
                method, path, status, (time.monotonic() - t0) * 1000, attempt,
                resp.headers.get("X-Sentry-Rate-Limit-Remaining") if resp is not None else "-",
            )

            # A write (PUT/POST) is never retried, on any status: retrying it could
            # double-apply an issue update or create a duplicate deploy record.
            # Sentry's own create-release is upsert-by-version (annotated
            # WRITES_IDEMPOTENT at the tool layer), but the HTTP layer still never
            # retries it -- a client-side retry after a real timeout is a judgment
            # call left to the caller, not something this client does silently.
            retryable = method == "GET" and (status == 429 or status == 0 or status >= 500)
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
                raise SentryError(resp.status_code, _error_message(resp, path))
            if not resp.content or not resp.content.strip():
                return None, resp
            try:
                return resp.json(), resp
            except ValueError:
                return {"raw_response": resp.text[:2000]}, resp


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
