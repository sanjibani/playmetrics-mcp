"""playmetrics_mcp MCP server.

Exposes PlayMetrics's API as MCP tools so Claude / Cursor / any MCP client
can read youth-sports data (clubs, teams, players, schedule, registrations,
payments).

Quick start:
    pip install -e .
    export PLAYMETRICS_USERNAME=...
    export PLAYMETRICS_PASSWORD=...
    export PLAYMETRICS_ROLE_ID=...
    playmetrics_mcp
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import PlaymetricsClient
from .exceptions import (
    PlaymetricsAPIError,
    PlaymetricsAuthError,
    PlaymetricsConnectionError,
    PlaymetricsError,
    PlaymetricsNotFoundError,
    PlaymetricsRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any PlayMetrics error as a human-readable MCP tool response."""
    if isinstance(e, PlaymetricsAuthError):
        return (
            "Authentication failed against PlayMetrics. "
            "Check PLAYMETRICS_USERNAME, PLAYMETRICS_PASSWORD, and "
            f"PLAYMETRICS_ROLE_ID. Details: {e}"
        )
    if isinstance(e, PlaymetricsNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, PlaymetricsRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"PlayMetrics rate limit hit.{wait} Slow down."
    if isinstance(e, PlaymetricsConnectionError):
        return f"Network failure talking to PlayMetrics: {e}"
    if isinstance(e, PlaymetricsAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"PlayMetrics API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, PlaymetricsError):
        return f"PlayMetrics error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "playmetrics_mcp",
    instructions=(
        "Tools for PlayMetrics - the youth-sports club management platform "
        "(clubs, teams, players, schedule, registrations, payments). "
        "Read-only by design: this server surfaces the same data the "
        "PlayMetrics web app shows admins, directors, coaches, and parents. "
        "Auth is session-based via PLAYMETRICS_USERNAME + PLAYMETRICS_PASSWORD "
        "+ PLAYMETRICS_ROLE_ID. "
        "All API calls go to https://api.playmetrics.com; results are JSON."
    ),
)


def _client() -> PlaymetricsClient:
    return PlaymetricsClient()


# --- Diagnostic ------------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify credentials work against PlayMetrics. If this fails, all other tools will too.

    Use when: starting a new session, after a credential change, or when
    downstream tools start returning auth errors.
    """
    with audit_tool_call("health_check", {}):
        try:
            data = await _client().get_current_role()
            out = _json({"status": "ok", "role": data})
        except PlaymetricsError:
            # Re-raise so FastMCP sets isError=true on the wire response.
            # Returning the error string (OLD pattern) makes the agent
            # retry indefinitely because it can't tell the tool failed.
            raise
        else:
            log.info("health_check.ok")
            return out


# --- Clubs / roles --------------------------------------------------------


@mcp.tool()
async def get_current_role() -> str:
    """Return the role context PlayMetrics is currently scoped to.

    Use when: confirming which club / team / season the other tools are
    reading from, or after switching ``PLAYMETRICS_ROLE_ID``.
    Example: returns ``{"role_id": "abc123", "name": "Coach", "club": "..."}``.
    """
    with audit_tool_call("get_current_role", {}):
        try:
            return _json(await _client().get_current_role())
        except PlaymetricsError:
            raise


@mcp.tool()
async def list_clubs() -> str:
    """List all clubs visible to the authenticated user.

    Use when: an admin user is associated with more than one club and you
    need to pick the right ``role_id`` for the next batch of queries.
    """
    with audit_tool_call("list_clubs", {}):
        try:
            return _json(await _client().list_clubs())
        except PlaymetricsError:
            raise


@mcp.tool()
async def get_club(club_id: str) -> str:
    """Return details for one club (name, address, contact, current season).

    Use when: you need a club's full address or contact info for a parent
    email, or to confirm a season id before filtering registrations.
    Example: ``club_id="club_abc123"``.
    """
    with audit_tool_call("get_club", {"club_id": club_id}):
        try:
            return _json(await _client().get_club(club_id))
        except PlaymetricsError:
            raise


# --- Teams ----------------------------------------------------------------


@mcp.tool()
async def list_teams(club_id: str | None = None) -> str:
    """List teams in the current role (or in a specific club).

    Use when: building a roster view, looking for a team by age group, or
    confirming the team id before fetching a schedule.
    Example: ``club_id="club_abc123"`` returns all teams for that club.
    """
    with audit_tool_call("list_teams", {"club_id": club_id}):
        try:
            return _json(await _client().list_teams(club_id=club_id))
        except PlaymetricsError:
            raise


@mcp.tool()
async def get_team(team_id: str) -> str:
    """Return details for one team (roster, coach, age group, current season).

    Use when: you need the full roster or coach contact for one team.
    Example: ``team_id="team_987"``.
    """
    with audit_tool_call("get_team", {"team_id": team_id}):
        try:
            return _json(await _client().get_team(team_id))
        except PlaymetricsError:
            raise


# --- Players -------------------------------------------------------------


@mcp.tool()
async def list_players(team_id: str | None = None) -> str:
    """List players in the current role (or on a specific team).

    Use when: building a roster, looking up a player by name, or filtering
    by team before iterating events. Pass ``team_id`` to narrow the result.
    """
    with audit_tool_call("list_players", {"team_id": team_id}):
        try:
            return _json(await _client().list_players(team_id=team_id))
        except PlaymetricsError:
            raise


@mcp.tool()
async def get_player(player_id: str) -> str:
    """Return details for one player (guardian contacts, jersey #, birthdate).

    Use when: you need to contact a player's parent or confirm a jersey
    number for a roster export.
    Example: ``player_id="player_42"``.
    """
    with audit_tool_call("get_player", {"player_id": player_id}):
        try:
            return _json(await _client().get_player(player_id))
        except PlaymetricsError:
            raise


# --- Schedule / events ---------------------------------------------------


@mcp.tool()
async def list_events(
    start: str | None = None,
    end: str | None = None,
    team_id: str | None = None,
    event_type: str | None = None,
) -> str:
    """List events (games / practices / tournaments / meetings) in a date range.

    Args:
        start: ISO date (YYYY-MM-DD). Defaults to today.
        end: ISO date (YYYY-MM-DD). Defaults to 14 days after start.
        team_id: restrict to one team.
        event_type: one of ``game``, ``practice``, ``tournament``, ``meeting``.

    Use when: answering "what games do we have this weekend?", building a
    weekly digest for parents, or counting practices per team per week.
    """
    with audit_tool_call(
        "list_events",
        {"start": start, "end": end, "team_id": team_id, "event_type": event_type},
    ):
        try:
            return _json(
                await _client().list_events(
                    start=start,
                    end=end,
                    team_id=team_id,
                    event_type=event_type,
                )
            )
        except PlaymetricsError:
            raise


@mcp.tool()
async def get_event(event_id: str) -> str:
    """Return details for one event (time, location, opponent, notes, status).

    Use when: a parent asks about a specific game/practice and you need
    the exact location, opponent, or any cancellation notice.
    Example: ``event_id="evt_555"``.
    """
    with audit_tool_call("get_event", {"event_id": event_id}):
        try:
            return _json(await _client().get_event(event_id))
        except PlaymetricsError:
            raise


@mcp.tool()
async def get_schedule(
    start: str | None = None,
    end: str | None = None,
    days_ahead: int = 14,
) -> str:
    """Return the role-scoped calendar view for a date range.

    Args:
        start: ISO date (YYYY-MM-DD). Defaults to today.
        end: ISO date (YYYY-MM-DD). Defaults to today + ``days_ahead``.
        days_ahead: used only when ``end`` is not supplied (default 14).

    Use when: building a calendar widget, summarizing the next two weeks
    of activity, or feeding a "this week in our club" newsletter. This is
    the same data the PlayMetrics Schedule tab renders.
    """
    effective_start = start or datetime.now(timezone.utc).date().isoformat()
    effective_end = (
        end or (datetime.now(timezone.utc).date() + timedelta(days=days_ahead)).isoformat()
    )
    with audit_tool_call(
        "get_schedule",
        {"start": effective_start, "end": effective_end, "days_ahead": days_ahead},
    ):
        try:
            return _json(
                await _client().get_schedule(
                    start=effective_start,
                    end=effective_end,
                )
            )
        except PlaymetricsError:
            raise


@mcp.tool()
async def list_upcoming_practices(team_id: str | None = None, days: int = 14) -> str:
    """Convenience: list practices (no games) coming up in the next N days.

    Args:
        team_id: restrict to one team. Omit for all teams in the role.
        days: look-ahead window (default 14).

    Use when: a coach asks "when's our next practice?" or a parent wants
    a quick read-only summary of the next two weeks.
    """
    start = datetime.now(timezone.utc).date().isoformat()
    end = (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()
    with audit_tool_call(
        "list_upcoming_practices",
        {"team_id": team_id, "days": days},
    ):
        try:
            return _json(
                await _client().list_events(
                    start=start,
                    end=end,
                    team_id=team_id,
                    event_type="practice",
                )
            )
        except PlaymetricsError:
            raise


# --- Registrations -------------------------------------------------------


@mcp.tool()
async def list_registrations(
    season: str | None = None,
    status: str | None = None,
) -> str:
    """List registrations in the current role (optionally filtered).

    Args:
        season: filter to a season id (e.g. ``fall-2026``).
        status: ``pending``, ``paid``, ``cancelled``, ``refunded``.

    Use when: reviewing who has registered for the upcoming season, finding
    pending payments to chase, or building an export for a board meeting.
    """
    with audit_tool_call(
        "list_registrations",
        {"season": season, "status": status},
    ):
        try:
            return _json(await _client().list_registrations(season=season, status=status))
        except PlaymetricsError:
            raise


@mcp.tool()
async def get_registration(registration_id: str) -> str:
    """Return details for one registration (player, program, fee, status).

    Use when: a parent asks about a specific registration's status or you
    need the program fee for an invoice lookup.
    Example: ``registration_id="reg_777"``.
    """
    with audit_tool_call("get_registration", {"registration_id": registration_id}):
        try:
            return _json(await _client().get_registration(registration_id))
        except PlaymetricsError:
            raise


# --- Payments ------------------------------------------------------------


@mcp.tool()
async def list_payments(
    registration_id: str | None = None,
    status: str | None = None,
) -> str:
    """List payments collected in the current role (optionally filtered).

    Args:
        registration_id: restrict to one registration's payments.
        status: ``paid``, ``pending``, ``refunded``, ``failed``.

    Use when: reconciling a day's deposits, chasing outstanding balances,
    or pulling a payment summary for a treasurer report.
    """
    with audit_tool_call(
        "list_payments",
        {"registration_id": registration_id, "status": status},
    ):
        try:
            return _json(
                await _client().list_payments(
                    registration_id=registration_id,
                    status=status,
                )
            )
        except PlaymetricsError:
            raise


def main() -> None:
    try:
        mcp.run()
    except PlaymetricsAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
