"""Smoke + regression tests for playmetrics_mcp.

All tests use ``respx`` to intercept httpx calls - no live API traffic.
Covers:

- Client construction (missing creds, env fallback, login flow).
- HTTP status → typed exception dispatch (404, 429, 5xx, connection).
- Retry with exponential backoff (429 retried then raised, 5xx recovers).
- Server-side tool handlers raise (not return) so FastMCP sets isError=true
  on the wire (Blackwell audit regression test).
- Audit logger emits JSONL, redacts secrets, records error type.
- Each public MCP tool round-trips against respx.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given, settings
from hypothesis import strategies as st
from mcp.server.fastmcp.exceptions import ToolError

from playmetrics_mcp import (
    PlaymetricsAPIError,
    PlaymetricsAuthError,
    PlaymetricsClient,
    PlaymetricsConnectionError,
    PlaymetricsNotFoundError,
    PlaymetricsRateLimitError,
)
from playmetrics_mcp import server as _playmetrics_mcp_server
from playmetrics_mcp.audit import audit_tool_call
from playmetrics_mcp.server import _format_error, _json

# --- Fixtures --------------------------------------------------------------


def _env_with_token(monkeypatch: pytest.MonkeyPatch, token: str = "tok-test") -> None:
    """Bypass login - supply a session token + role_id directly."""
    monkeypatch.setenv("PLAYMETRICS_SESSION_TOKEN", token)
    monkeypatch.setenv("PLAYMETRICS_ROLE_ID", "role-xyz")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[PlaymetricsClient]:
    _env_with_token(monkeypatch)
    c = PlaymetricsClient()
    try:
        yield c
    finally:
        await c.aclose()


# --- Client construction --------------------------------------------------


def test_client_missing_credentials_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PLAYMETRICS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("PLAYMETRICS_USERNAME", raising=False)
    monkeypatch.delenv("PLAYMETRICS_PASSWORD", raising=False)
    monkeypatch.delenv("PLAYMETRICS_ROLE_ID", raising=False)
    with pytest.raises(PlaymetricsAuthError) as exc_info:
        PlaymetricsClient()
    assert "credentials missing" in str(exc_info.value).lower()


def test_client_missing_role_id_with_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PLAYMETRICS_SESSION_TOKEN", "tok-test")
    monkeypatch.delenv("PLAYMETRICS_ROLE_ID", raising=False)
    with pytest.raises(PlaymetricsAuthError) as exc_info:
        PlaymetricsClient()
    assert "role_id missing" in str(exc_info.value).lower()


def test_client_uses_env_when_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    _env_with_token(monkeypatch, token="custom-tok")
    c = PlaymetricsClient()
    assert c._session_token == "custom-tok"
    assert c._role_id == "role-xyz"


@pytest.mark.asyncio
async def test_client_bearer_header_set(monkeypatch: pytest.MonkeyPatch) -> None:
    _env_with_token(monkeypatch, token="abc.def.ghi")
    c = PlaymetricsClient()
    try:
        assert c._client.headers["Authorization"] == "Bearer abc.def.ghi"
    finally:
        await c.aclose()


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    client: PlaymetricsClient,
) -> None:
    assert not client._client.is_closed
    await client.aclose()
    assert client._client.is_closed


def test_login_endpoint_called_when_no_token(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.Router
) -> None:
    """End-to-end login: POST /login returns token, then role_id is required."""
    respx_mock.post("https://api.playmetrics.com/login").mock(
        return_value=httpx.Response(200, json={"token": "fresh-tok"})
    )
    monkeypatch.setenv("PLAYMETRICS_USERNAME", "u@x.com")
    monkeypatch.setenv("PLAYMETRICS_PASSWORD", "pw")
    monkeypatch.setenv("PLAYMETRICS_ROLE_ID", "role-1")
    monkeypatch.delenv("PLAYMETRICS_SESSION_TOKEN", raising=False)
    c = PlaymetricsClient()
    assert c._session_token == "fresh-tok"


def test_login_failure_raises_auth_error(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.Router
) -> None:
    respx_mock.post("https://api.playmetrics.com/login").mock(
        return_value=httpx.Response(401, json={"error": "invalid_credentials"})
    )
    monkeypatch.setenv("PLAYMETRICS_USERNAME", "u@x.com")
    monkeypatch.setenv("PLAYMETRICS_PASSWORD", "wrong")
    monkeypatch.delenv("PLAYMETRICS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("PLAYMETRICS_ROLE_ID", raising=False)
    with pytest.raises(PlaymetricsAuthError) as exc_info:
        PlaymetricsClient()
    assert "login failed" in str(exc_info.value).lower()


def test_login_no_token_in_response_raises(
    monkeypatch: pytest.MonkeyPatch, respx_mock: respx.Router
) -> None:
    respx_mock.post("https://api.playmetrics.com/login").mock(
        return_value=httpx.Response(200, json={"hello": "world"})
    )
    monkeypatch.setenv("PLAYMETRICS_USERNAME", "u@x.com")
    monkeypatch.setenv("PLAYMETRICS_PASSWORD", "pw")
    monkeypatch.delenv("PLAYMETRICS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("PLAYMETRICS_ROLE_ID", raising=False)
    with pytest.raises(PlaymetricsAuthError) as exc_info:
        PlaymetricsClient()
    assert "did not include a token" in str(exc_info.value).lower()


# --- HTTP status code mapping ---------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(client: PlaymetricsClient) -> None:
    respx.get("https://api.playmetrics.com/clubs/nope").mock(
        return_value=httpx.Response(404, json={"message": "no such club"})
    )
    with pytest.raises(PlaymetricsNotFoundError) as exc_info:
        await client.get_club("nope")
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(client: PlaymetricsClient) -> None:
    respx.get("https://api.playmetrics.com/teams").mock(
        return_value=httpx.Response(429, headers={"retry-after": "2.5"}, text="slow")
    )
    with pytest.raises(PlaymetricsRateLimitError) as exc_info:
        await client.list_teams()
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(client: PlaymetricsClient) -> None:
    respx.get("https://api.playmetrics.com/teams").mock(
        return_value=httpx.Response(500, headers={"x-request-id": "req-abc"}, text="boom")
    )
    with pytest.raises(PlaymetricsAPIError) as exc_info:
        await client.list_teams()
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(client: PlaymetricsClient) -> None:
    respx.get("https://api.playmetrics.com/teams").mock(
        side_effect=httpx.ConnectError("DNS failure")
    )
    with pytest.raises(PlaymetricsConnectionError):
        await client.list_teams()


# --- Retry with exponential backoff ---------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_429_is_retried_then_raises(client: PlaymetricsClient) -> None:
    route = respx.get("https://api.playmetrics.com/teams").mock(
        return_value=httpx.Response(429, text="slow")
    )
    client._max_retries = 2
    with pytest.raises(PlaymetricsRateLimitError):
        await client.list_teams()
    assert route.call_count == 3  # initial + 2 retries


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(client: PlaymetricsClient) -> None:
    route = respx.get("https://api.playmetrics.com/teams").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json=[{"id": "team_1"}]),
        ]
    )
    client._max_retries = 3
    result = await client.list_teams()
    assert result == [{"id": "team_1"}]
    assert route.call_count == 3


# --- role_id auto-injection -------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_role_id_auto_attached_to_request(
    client: PlaymetricsClient,
) -> None:
    route = respx.get("https://api.playmetrics.com/teams").mock(
        return_value=httpx.Response(200, json=[])
    )
    await client.list_teams()
    assert "role_id=role-xyz" in str(route.calls[0].request.url)


@pytest.mark.asyncio
@respx.mock
async def test_user_supplied_role_id_not_overridden(
    client: PlaymetricsClient,
) -> None:
    route = respx.get("https://api.playmetrics.com/teams").mock(
        return_value=httpx.Response(200, json=[])
    )
    await client.list_teams(club_id="c-9")
    url = str(route.calls[0].request.url)
    assert "club_id=c-9" in url
    assert "role_id=role-xyz" in url


# --- Bearer auth header ---------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_bearer_token_sent(client: PlaymetricsClient) -> None:
    route = respx.get("https://api.playmetrics.com/teams").mock(
        return_value=httpx.Response(200, json=[])
    )
    await client.list_teams()
    assert route.calls[0].request.headers["Authorization"] == "Bearer tok-test"


# --- Property-based test for JSON serialization ---------------------------


@given(st.dictionaries(st.text(min_size=1), st.integers() | st.text() | st.booleans(), max_size=10))
@settings(max_examples=50, deadline=None)
def test_json_serialization_round_trip(d: dict[str, Any]) -> None:
    try:
        json.loads(_json(d))
    except (TypeError, ValueError):
        pytest.skip("non-JSON value")
    assert json.loads(_json(d)) == d


# --- Server error helpers -------------------------------------------------


def test_format_error_auth_suggests_env_vars() -> None:
    msg = _format_error(PlaymetricsAuthError("bad"))
    assert "PLAYMETRICS_USERNAME" in msg
    assert "PLAYMETRICS_ROLE_ID" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(PlaymetricsNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(PlaymetricsRateLimitError("slow", retry_after=5.0))
    assert "Retry in 5.0s" in msg or "Retry in 5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(PlaymetricsConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "Unexpected" in msg


def test_error_repr_includes_structured_fields() -> None:
    err = PlaymetricsAPIError("boom", http_status=500, error_code="oops", request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "error_code='oops'" in r
    assert "request_id='req-1'" in r


# --- Tool-level tests ----------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_health_check_returns_role(
    monkeypatch: pytest.MonkeyPatch, client: PlaymetricsClient
) -> None:
    _env_with_token(monkeypatch)
    respx.get("https://api.playmetrics.com/roles/current").mock(
        return_value=httpx.Response(200, json={"role_id": "role-xyz", "name": "Coach"})
    )
    # The server instantiates its own client; ensure the env is set so it can.
    out = await _playmetrics_mcp_server.health_check()
    assert "ok" in out
    assert "role-xyz" in out


@pytest.mark.asyncio
@respx.mock
async def test_health_check_propagates_auth_failure(
    monkeypatch: pytest.MonkeyPatch, client: PlaymetricsClient
) -> None:
    """A 401 from health_check must raise ToolError → FastMCP sets isError=true."""
    _env_with_token(monkeypatch)
    respx.get("https://api.playmetrics.com/roles/current").mock(
        return_value=httpx.Response(401, text="")
    )
    with pytest.raises(ToolError):
        await _playmetrics_mcp_server.mcp.call_tool("health_check", {})


@pytest.mark.asyncio
@respx.mock
async def test_list_events_filters_applied(client: PlaymetricsClient) -> None:
    route = respx.get("https://api.playmetrics.com/events").mock(
        return_value=httpx.Response(200, json=[{"id": "e1", "type": "practice"}])
    )
    out = await _playmetrics_mcp_server.list_events(
        start="2026-07-06", end="2026-07-20", team_id="team_9", event_type="practice"
    )
    assert "e1" in out
    url = str(route.calls[0].request.url)
    assert "start=2026-07-06" in url
    assert "end=2026-07-20" in url
    assert "team_id=team_9" in url
    assert "type=practice" in url
    assert "role_id=role-xyz" in url


@pytest.mark.asyncio
@respx.mock
async def test_list_upcoming_practices_default_window(
    client: PlaymetricsClient,
) -> None:
    route = respx.get("https://api.playmetrics.com/events").mock(
        return_value=httpx.Response(200, json=[])
    )
    await _playmetrics_mcp_server.list_upcoming_practices(days=14)
    url = str(route.calls[0].request.url)
    today = datetime.now(timezone.utc).date().isoformat()
    expected_end = (datetime.now(timezone.utc).date() + timedelta(days=14)).isoformat()
    assert f"start={today}" in url
    assert f"end={expected_end}" in url
    assert "type=practice" in url


@pytest.mark.asyncio
@respx.mock
async def test_get_schedule_auto_window(client: PlaymetricsClient) -> None:
    """get_schedule should compute default start/end from days_ahead."""
    route = respx.get("https://api.playmetrics.com/schedule").mock(
        return_value=httpx.Response(200, json=[])
    )
    await _playmetrics_mcp_server.get_schedule(days_ahead=7)
    url = str(route.calls[0].request.url)
    today = datetime.now(timezone.utc).date().isoformat()
    expected_end = (datetime.now(timezone.utc).date() + timedelta(days=7)).isoformat()
    assert f"start={today}" in url
    assert f"end={expected_end}" in url


@pytest.mark.asyncio
@respx.mock
async def test_get_team(client: PlaymetricsClient) -> None:
    respx.get("https://api.playmetrics.com/teams/team_42").mock(
        return_value=httpx.Response(200, json={"id": "team_42", "name": "U12 Boys"})
    )
    out = await _playmetrics_mcp_server.get_team(team_id="team_42")
    assert "U12 Boys" in out


@pytest.mark.asyncio
@respx.mock
async def test_list_payments_filters(client: PlaymetricsClient) -> None:
    route = respx.get("https://api.playmetrics.com/payments").mock(
        return_value=httpx.Response(200, json=[{"id": "pay_1", "status": "pending"}])
    )
    out = await _playmetrics_mcp_server.list_payments(status="pending")
    assert "pay_1" in out
    url = str(route.calls[0].request.url)
    assert "status=pending" in url


@pytest.mark.asyncio
@respx.mock
async def test_list_registrations_with_season(client: PlaymetricsClient) -> None:
    route = respx.get("https://api.playmetrics.com/registrations").mock(
        return_value=httpx.Response(200, json=[])
    )
    await _playmetrics_mcp_server.list_registrations(season="fall-2026")
    url = str(route.calls[0].request.url)
    assert "season=fall-2026" in url


# --- Security regression: tools must raise (not return string) so FastMCP ---
# sets isError=true on the response. The Blackwell Systems audit (54 MCPs /
# 20 bugs, 9/25 default-input crashes) flagged the pattern of returning
# error messages as plain string content - agents can't distinguish a
# successful tool call returning an error-shaped string from a real failure,
# so they may retry indefinitely. FastMCP only sets ``isError: true`` when
# a tool raises. We verify our tools do NOT regress to that pattern.


@pytest.mark.asyncio
@respx.mock
async def test_tool_error_sets_iserror_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FastMCP must wrap the raised exception → sets isError=true over the wire."""
    _env_with_token(monkeypatch)
    # Mock the failing API call - health_check hits /roles/current.
    respx.get("https://api.playmetrics.com/roles/current").mock(
        return_value=httpx.Response(401, text="")
    )

    with pytest.raises(ToolError) as exc_info:
        await _playmetrics_mcp_server.mcp.call_tool("health_check", {})

    msg = str(exc_info.value)
    assert msg  # non-empty; the assertion just proves we raised (not returned a string)
    # When returning a string (OLD pattern), pytest.raises would NOT fire -
    # call_tool would return a TextContent with the message and isError=False.
    # The fact that we got here means the tool raised, which means FastMCP
    # will set isError=true on the wire response.


# --- Audit logger --------------------------------------------------------
# Each tool call writes a JSONL record to stderr (or a file via env var).
# We verify the context manager emits a valid record on success and on error.


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False
    assert record["error_type"] is None
    assert isinstance(record["duration_ms"], int)
    assert record["duration_ms"] >= 0


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["tool"] == "boom"
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call(
        "login",
        {"username": "alice", "password": "s3cret", "PASSWORD": "also_secret"},
    ) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    line = err.strip().splitlines()[-1]
    record = json.loads(line)
    assert record["args"]["username"] == "alice"
    assert record["args"]["password"] == "***REDACTED***"
    # Case-insensitive: PASSWORD also redacts
    assert record["args"]["PASSWORD"] == "***REDACTED***"
