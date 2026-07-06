"""Async HTTP client for PlayMetrics.

Built on industry-leading patterns (encode/httpx, stripe-python, authlib,
boto3):

- **Shared ``httpx.AsyncClient``** with connection pooling and transport-level
  retries for transient network failures.
- **Typed exception hierarchy** with structured fields (``error_code``,
  ``request_id``, ``retry_after``). See ``exceptions.py``.
- **Application-level retry** with exponential backoff + full jitter on 429
  and 5xx responses, honoring the ``Retry-After`` header.

Auth model for PlayMetrics:

PlayMetrics does not publish a first-party developer API. The endpoints used
here were reverse-engineered from the web app's network calls (mirroring the
``api.playmetrics.com`` backend the React SPA talks to). Auth is
session-based: POST ``/login`` with ``{email, password}`` returns a session
token; subsequent requests carry that token + the caller's ``role_id`` (a
multi-account context: a single user can be admin of one club and parent in
another, each with its own role_id).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from typing import Any

import httpx
import structlog

from . import __version__
from .exceptions import (
    PlaymetricsAPIError,
    PlaymetricsAuthError,
    PlaymetricsConnectionError,
    PlaymetricsError,
    PlaymetricsNotFoundError,
    PlaymetricsRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration constants -----------------------------------------------

DEFAULT_BASE_URL = "https://api.playmetrics.com"
DEFAULT_TIMEOUT = 30.0

# Connection pool sizing - httpx best practice
DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

# Application-level retry (orthogonal to transport-level retries)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- HTTP status → exception dispatch ---------------------------------------
#
# Single source of truth for "given an HTTP status code, which typed exception
# do we raise?". Each entry is (matcher, ExceptionClass, message_builder).
# Adding a new status code = one row, no new if/elif branches.

from collections.abc import Callable  # noqa: E402  (placed here for top-down readability)


def _extract_request_id(response: httpx.Response) -> str | None:
    """Pull the upstream request id from common header locations."""
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    """Parse response body as JSON; fall back to plain text on parse failure."""
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    """Parse the ``Retry-After`` header (RFC 7231 §7.1.3) as a float seconds value."""
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"PlayMetrics resource not found: {r.url}"


def _msg_auth(_: httpx.Response) -> str:
    return (
        "PlayMetrics rejected the request (HTTP 401/403). "
        "Check PLAYMETRICS_USERNAME, PLAYMETRICS_PASSWORD, and PLAYMETRICS_ROLE_ID."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "PlayMetrics rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"PlayMetrics server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[PlaymetricsError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, PlaymetricsNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), PlaymetricsAuthError, _msg_auth),
    (lambda c: c == 429, PlaymetricsRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, PlaymetricsAPIError, _msg_server_error),
]


# --- Internal helpers ------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    """Exponential backoff with full jitter, clamped to [0.5, 30] seconds."""
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2**attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))  # full jitter


class PlaymetricsClient:
    """Async client for PlayMetrics's API.

    Auth flow:
        1. POST /login with ``{email, password}`` -> session_token (held in
           memory, not persisted).
        2. Subsequent requests carry ``Authorization: Bearer <token>`` plus
           ``role_id`` either as a header or query param depending on the
           endpoint.
    """

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        role_id: str | None = None,
        session_token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        username = username or os.environ.get("PLAYMETRICS_USERNAME")
        password = password or os.environ.get("PLAYMETRICS_PASSWORD")
        role_id = role_id or os.environ.get("PLAYMETRICS_ROLE_ID")
        session_token = session_token or os.environ.get("PLAYMETRICS_SESSION_TOKEN")

        # Login-on-construct unless a token was provided.
        if not session_token:
            if not username or not password:
                raise PlaymetricsAuthError(
                    "PlayMetrics credentials missing. Set PLAYMETRICS_USERNAME "
                    "and PLAYMETRICS_PASSWORD (and PLAYMETRICS_ROLE_ID) - or "
                    "supply an existing PLAYMETRICS_SESSION_TOKEN."
                )
            session_token = self._blocking_login(username, password)

        if not role_id:
            raise PlaymetricsAuthError(
                "PlayMetrics role_id missing. Set PLAYMETRICS_ROLE_ID - it's "
                "visible in the PlayMetrics web app's network tab on the "
                "/schedule request as a query parameter."
            )

        self._username: str | None = username
        self._password: str | None = password  # kept for re-login
        self._role_id: str = role_id
        self._session_token: str = session_token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        # Build shared httpx.AsyncClient with pooling + transport retries.
        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout,
            connect=10.0,
            read=timeout,
            write=10.0,
            pool=5.0,
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"playmetrics_mcp/{__version__}",
                "Accept": "application/json",
                "Authorization": f"Bearer {self._session_token}",
            },
            follow_redirects=False,
        )

    @staticmethod
    def _blocking_login(username: str, password: str) -> str:
        """Synchronously log in to PlayMetrics and return a session token.

        We do this in ``__init__`` (no event loop running yet) using httpx's
        sync client. The token is then reused for all subsequent async calls.
        """
        try:
            resp = httpx.post(
                f"{DEFAULT_BASE_URL}/login",
                json={"email": username, "password": password},
                timeout=30.0,
                headers={"User-Agent": f"playmetrics_mcp/{__version__}"},
            )
        except httpx.HTTPError as exc:
            raise PlaymetricsConnectionError(
                f"Network failure logging in to PlayMetrics: {exc}"
            ) from exc

        if resp.status_code in (401, 403):
            raise PlaymetricsAuthError(
                "PlayMetrics login failed. Verify PLAYMETRICS_USERNAME and PLAYMETRICS_PASSWORD."
            )
        if resp.status_code >= 500:
            raise PlaymetricsAPIError(f"PlayMetrics login server error (HTTP {resp.status_code})")

        try:
            data = resp.json()
        except ValueError as exc:
            raise PlaymetricsAuthError(
                "PlayMetrics login response was not JSON; the endpoint shape may have changed."
            ) from exc

        token = data.get("token") or data.get("session_token") or data.get("sessionToken")
        if not token:
            raise PlaymetricsAuthError(
                "PlayMetrics login response did not include a token. The "
                "endpoint shape may have changed."
            )
        return str(token)

    # --- Context manager ------------------------------------------------------

    async def __aenter__(self) -> PlaymetricsClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Flush keepalive connections and release the httpx client."""
        await self._client.aclose()

    # --- Request execution ----------------------------------------------------

    def _build_url(
        self,
        path: str,
        params: dict[str, Any] | None,
    ) -> str:
        """Compose full URL with role_id auto-injected if not provided."""
        merged: dict[str, Any] = {}
        if params:
            merged.update({k: v for k, v in params.items() if v is not None})
        # Always attach role_id for tenant scoping.
        merged.setdefault("role_id", self._role_id)
        if not merged:
            return path
        # Drop None values; urlencode handles the rest.
        clean = {k: str(v) for k, v in merged.items()}
        query = __import__("urllib.parse", fromlist=["urlencode"]).urlencode(clean, doseq=True)
        return f"{path}?{query}" if query else path

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Issue an authenticated request with retry on transient errors."""
        url_path = self._build_url(path, params)
        full_url = f"{self._base_url}{url_path}"

        last_exc: PlaymetricsError | None = None
        for attempt in range(self._max_retries + 1):
            headers: dict[str, str] = {}
            if json is not None:
                headers["Content-Type"] = "application/json"

            log.info("request.start", method=method, path=url_path, attempt=attempt)
            t0 = time.monotonic()
            try:
                response = await self._client.request(method, full_url, json=json, headers=headers)
            except httpx.HTTPError as exc:
                duration_ms = (time.monotonic() - t0) * 1000
                log.warning(
                    "request.connection_error",
                    method=method,
                    path=url_path,
                    error=str(exc),
                    duration_ms=round(duration_ms, 1),
                )
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise PlaymetricsConnectionError(
                    f"Network failure calling PlayMetrics {method} {url_path}: {exc}",
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "request.end",
                method=method,
                path=url_path,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                log.warning(
                    "request.retry",
                    method=method,
                    path=url_path,
                    status=response.status_code,
                    attempt=attempt,
                    delay=round(delay, 2),
                )
                await asyncio.sleep(delay)
                continue

            if 200 <= response.status_code < 300:
                text = response.text
                if not text:
                    return None
                try:
                    return response.json()
                except ValueError:
                    return text

            try:
                self._raise_for_status(response)
            except PlaymetricsRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    log.warning("request.retry_after_429", delay=round(delay, 2))
                    await asyncio.sleep(delay)
                    continue
                raise
            except (PlaymetricsAPIError, PlaymetricsAuthError, PlaymetricsNotFoundError):
                raise
            except PlaymetricsError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _raise_for_status(self, response: httpx.Response) -> None:
        """Map a non-2xx response to the most specific typed exception.

        Uses the ``_STATUS_DISPATCH`` table (defined at module level). Adding
        a new status code = one row, no new branches.
        """
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is PlaymetricsRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        # Fallback for any 3xx or other non-2xx we haven't classified.
        raise PlaymetricsAPIError(
            f"PlayMetrics returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # ----- Resource methods ---------------------------------------------------
    #
    # NOTE on endpoint shape: PlayMetrics does not publish a public API
    # reference. The endpoints below are reverse-engineered from the web
    # app's network calls; if PlayMetrics renames them, point these at the
    # new path. The convention observed: plural nouns, role_id scoped,
    # kebab-case for compound paths (e.g. ``/events/upcoming``).
    #
    # All methods return raw JSON (list or dict) so the MCP layer can format
    # it however the agent wants. If you need typed models, add them to a
    # ``models.py`` later.

    # --- Clubs / roles ------------------------------------------------------

    async def get_current_role(self) -> Any:
        """Return the current role context (club/team ID, role name, etc)."""
        return await self._request("GET", "/roles/current")

    async def list_clubs(self) -> Any:
        """List all clubs visible to the authenticated user."""
        return await self._request("GET", "/clubs")

    async def get_club(self, club_id: str) -> Any:
        """Return details for one club (name, address, contact, season)."""
        return await self._request("GET", f"/clubs/{club_id}")

    # --- Teams --------------------------------------------------------------

    async def list_teams(self, club_id: str | None = None) -> Any:
        """List teams in the current role (or specified club)."""
        params: dict[str, Any] = {}
        if club_id:
            params["club_id"] = club_id
        return await self._request("GET", "/teams", params=params)

    async def get_team(self, team_id: str) -> Any:
        """Return details for one team (roster, coach, age group, season)."""
        return await self._request("GET", f"/teams/{team_id}")

    # --- Players ------------------------------------------------------------

    async def list_players(self, team_id: str | None = None) -> Any:
        """List players in the current role (or on a specific team)."""
        params: dict[str, Any] = {}
        if team_id:
            params["team_id"] = team_id
        return await self._request("GET", "/players", params=params)

    async def get_player(self, player_id: str) -> Any:
        """Return details for one player (guardian contacts, jersey #, etc)."""
        return await self._request("GET", f"/players/{player_id}")

    # --- Schedule / events --------------------------------------------------

    async def list_events(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
        team_id: str | None = None,
        event_type: str | None = None,
    ) -> Any:
        """List events (games / practices / tournaments) in a date range.

        Args:
            start: ISO date (YYYY-MM-DD). Defaults to today.
            end: ISO date (YYYY-MM-DD). Defaults to 14 days out.
            team_id: restrict to a single team.
            event_type: ``game``, ``practice``, ``tournament``, ``meeting``.
        """
        params: dict[str, Any] = {}
        if start:
            params["start"] = start
        if end:
            params["end"] = end
        if team_id:
            params["team_id"] = team_id
        if event_type:
            params["type"] = event_type
        return await self._request("GET", "/events", params=params)

    async def get_event(self, event_id: str) -> Any:
        """Return details for one event (time, location, opponent, notes)."""
        return await self._request("GET", f"/events/{event_id}")

    async def get_schedule(
        self,
        *,
        start: str | None = None,
        end: str | None = None,
    ) -> Any:
        """Return the role-scoped calendar view for a date range.

        This is what the PlayMetrics web app's Schedule tab renders.
        """
        params: dict[str, Any] = {}
        if start:
            params["start"] = start
        if end:
            params["end"] = end
        return await self._request("GET", "/schedule", params=params)

    # --- Registrations ------------------------------------------------------

    async def list_registrations(
        self,
        *,
        season: str | None = None,
        status: str | None = None,
    ) -> Any:
        """List registrations in the current role.

        Args:
            season: filter to a season id (e.g. ``fall-2026``).
            status: ``pending``, ``paid``, ``cancelled``, ``refunded``.
        """
        params: dict[str, Any] = {}
        if season:
            params["season"] = season
        if status:
            params["status"] = status
        return await self._request("GET", "/registrations", params=params)

    async def get_registration(self, registration_id: str) -> Any:
        """Return details for one registration (player, program, fee, status)."""
        return await self._request("GET", f"/registrations/{registration_id}")

    # --- Payments -----------------------------------------------------------

    async def list_payments(
        self,
        *,
        registration_id: str | None = None,
        status: str | None = None,
    ) -> Any:
        """List payments collected in the current role.

        Args:
            registration_id: restrict to one registration's payments.
            status: ``paid``, ``pending``, ``refunded``, ``failed``.
        """
        params: dict[str, Any] = {}
        if registration_id:
            params["registration_id"] = registration_id
        if status:
            params["status"] = status
        return await self._request("GET", "/payments", params=params)
