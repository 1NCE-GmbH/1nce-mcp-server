"""Async HTTP client for the 1NCE Management API.

Handles OAuth token caching, retries and translation of HTTP errors into
readable ``ToolError`` messages. No tool code needs to know about tokens or
status codes.
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
from typing import Any

import httpx
from fastmcp.exceptions import ToolError

DEFAULT_API_URL = "https://api.1nce.com/management-api"
# Refresh the token this many seconds before it really expires.
TOKEN_EXPIRY_MARGIN = 60
MAX_ATTEMPTS = 3
RETRY_STATUS = {429, 500, 502, 503, 504}
# Only these methods are retried. POST writes (orders, top ups, SMS) have no
# idempotency key, so an ambiguous 429/5xx must never replay them.
IDEMPOTENT_METHODS = {"GET", "PUT", "DELETE"}

_ERROR_HINTS = {
    400: "The request was rejected as invalid.",
    401: "Authentication failed. Check ONCE_CLIENT_ID and ONCE_CLIENT_SECRET.",
    403: "Forbidden. The resource does not belong to this account or the API user lacks permission.",
    404: "Not found. Check the identifier (ICCID, order number, SMS id).",
    422: "The request could not be processed.",
    429: "Rate limit reached. Try again shortly.",
}


class OneNCEClient:
    """Thin wrapper around ``httpx.AsyncClient`` for the 1NCE API."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        base_url: str = DEFAULT_API_URL,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._base_url = base_url.rstrip("/")
        self._http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._lock = asyncio.Lock()

    @classmethod
    def from_env(cls) -> OneNCEClient:
        client_id = os.environ.get("ONCE_CLIENT_ID")
        client_secret = os.environ.get("ONCE_CLIENT_SECRET")
        if not client_id or not client_secret:
            raise ToolError(
                "1NCE credentials are missing. Set the environment variables ONCE_CLIENT_ID and ONCE_CLIENT_SECRET."
            )
        return cls(client_id, client_secret, os.environ.get("ONCE_API_URL", DEFAULT_API_URL))

    async def aclose(self) -> None:
        await self._http.aclose()

    # -- authentication ----------------------------------------------------

    async def _get_token(self, force_refresh: bool = False) -> str:
        async with self._lock:
            if not force_refresh and self._token and time.monotonic() < self._token_expires_at - TOKEN_EXPIRY_MARGIN:
                return self._token

            basic = base64.b64encode(f"{self._client_id}:{self._client_secret}".encode()).decode()
            response = None
            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    response = await self._http.post(
                        f"{self._base_url}/oauth/token",
                        headers={"Accept": "application/json", "Authorization": f"Basic {basic}"},
                        json={"grant_type": "client_credentials"},
                    )
                except httpx.HTTPError as exc:
                    if attempt < MAX_ATTEMPTS:
                        await asyncio.sleep(_backoff(attempt))
                        continue
                    raise ToolError(f"Could not reach the 1NCE authentication endpoint: {exc!r}") from exc
                # Requesting a token is safe to repeat.
                if response.status_code in RETRY_STATUS and attempt < MAX_ATTEMPTS:
                    await asyncio.sleep(_retry_delay(response, attempt))
                    continue
                break
            assert response is not None
            if response.status_code != 200:
                raise _to_tool_error(response, "Authentication with 1NCE failed.")
            try:
                data = response.json()
            except ValueError as exc:
                raise ToolError("1NCE authentication response was not valid JSON.") from exc
            if not isinstance(data, dict):
                raise ToolError("1NCE authentication response was not a JSON object.")
            token = data.get("access_token")
            if not isinstance(token, str) or not token:
                raise ToolError("1NCE authentication response did not contain an access token.")
            try:
                expires_in = float(data.get("expires_in", 3600))
            except (TypeError, ValueError):
                expires_in = 3600.0
            self._token = token
            self._token_expires_at = time.monotonic() + expires_in
            return token

    # -- requests ----------------------------------------------------------

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Send a request and return the decoded JSON body (or ``None``)."""
        data, _ = await self.request_with_headers(method, path, params=params, json=json)
        return data

    async def request_with_headers(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> tuple[Any, httpx.Headers]:
        """Like ``request`` but also return the response headers (pagination info)."""
        method = method.upper()
        params = {k: v for k, v in (params or {}).items() if v is not None}
        refreshed = False
        attempt = 0
        while True:
            attempt += 1
            token = await self._get_token()
            try:
                response = await self._http.request(
                    method,
                    f"{self._base_url}{path}",
                    params=params or None,
                    json=json,
                    headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
                )
            except httpx.TransportError as exc:
                if method in IDEMPOTENT_METHODS and attempt < MAX_ATTEMPTS:
                    await asyncio.sleep(_backoff(attempt))
                    continue
                raise ToolError(f"Network error calling 1NCE API: {exc!r}") from exc

            if response.status_code == 401 and not refreshed:
                refreshed = True
                await self._get_token(force_refresh=True)
                continue

            retryable = response.status_code in RETRY_STATUS and method in IDEMPOTENT_METHODS
            if retryable and attempt < MAX_ATTEMPTS:
                await asyncio.sleep(_retry_delay(response, attempt))
                continue

            if response.is_success:
                if response.status_code == 204 or not response.content:
                    return None, response.headers
                try:
                    return response.json(), response.headers
                except ValueError:
                    return {"raw": response.text}, response.headers
            raise _to_tool_error(response)


def _backoff(attempt: int) -> float:
    return min(0.5 * 2 ** (attempt - 1), 8.0)


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    retry_after = response.headers.get("Retry-After")
    if retry_after:
        try:
            return min(float(retry_after), 30.0)
        except ValueError:
            pass
    return _backoff(attempt)


def _to_tool_error(response: httpx.Response, prefix: str | None = None) -> ToolError:
    hint = _ERROR_HINTS.get(response.status_code)
    if hint is None:
        hint = "1NCE API server error." if response.status_code >= 500 else "Request failed."
    detail = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            detail = str(body.get("message") or body.get("error") or "")
    except ValueError:
        pass
    parts = [prefix, f"HTTP {response.status_code}: {hint}", detail]
    return ToolError(" ".join(p for p in parts if p))
