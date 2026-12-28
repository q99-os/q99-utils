"""SlackIntegration.api_status.

Covers the failure modes the old implementation got wrong: it caught an
exception httpx never raises, and trusted the status code even though Slack
reports auth failures with 200 + ``ok: false``.
"""

from __future__ import annotations

import base64

import httpx
import pytest

from q99_utils.integrations.sources.slack import (
    SLACK_AUTH_TEST_URL, SLACK_BOT_TOKEN_URL, SLACK_USER_SCOPES, SLACK_USER_TOKEN_URL,
    SlackIntegration, SlackOAuthError, request_slack_bot_token, request_slack_user_token,
)
from q99_utils.enums import SourceEnum
from q99_utils.models import OnboardingData
from tests.integrations.fakes import replay_http


def test_personal_consent_covers_file_upload_and_pinned_messages():
    assert {"files:write", "pins:read"} <= set(SLACK_USER_SCOPES)


@pytest.fixture
def integration() -> SlackIntegration:
    return SlackIntegration(source=SourceEnum.slack, um_sdk=None)


@pytest.fixture
def credentials() -> OnboardingData:
    return OnboardingData(source=SourceEnum.slack, api_key="xoxp-token")


async def test_valid_token_is_accepted(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"ok": True, "team": "q99"}))
    assert await integration.api_status(credentials) is True
    assert str(requests[0].url) == SLACK_AUTH_TEST_URL


async def test_invalid_token_reported_as_200_with_ok_false(monkeypatch, integration, credentials):
    # Slack's actual behaviour for a bad token — the status code is 200, so
    # only the body reveals the failure.
    replay_http(monkeypatch, (200, {"ok": False, "error": "invalid_auth"}))
    assert await integration.api_status(credentials) is False


async def test_http_error_status_is_reported_as_false(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (401, {"ok": False}))
    assert await integration.api_status(credentials) is False


async def test_network_failure_is_reported_as_false(monkeypatch, integration, credentials):
    replay_http(monkeypatch, httpx.ConnectError("dns down"))
    assert await integration.api_status(credentials) is False


async def test_timeout_is_reported_as_false(monkeypatch, integration, credentials):
    replay_http(monkeypatch, httpx.ReadTimeout("slow"))
    assert await integration.api_status(credentials) is False


async def test_non_json_body_is_reported_as_false(monkeypatch, integration, credentials):
    replay_http(monkeypatch, httpx.Response(200, text="<html>maintenance</html>"))
    assert await integration.api_status(credentials) is False


async def test_user_oauth_uses_basic_auth_and_checks_slack_ok(monkeypatch):
    requests = replay_http(monkeypatch, (200, {"ok": True, "access_token": "xoxp-test"}))
    result = await request_slack_user_token(
        client_id="id", client_secret="secret", code="single-use-code", redirect_uri="https://example.test/callback"
    )
    assert result["access_token"] == "xoxp-test"
    form = httpx.QueryParams(requests[0].content.decode())
    assert str(requests[0].url) == SLACK_USER_TOKEN_URL
    assert requests[0].headers["Authorization"] == "Basic " + base64.b64encode(b"id:secret").decode()
    assert form["code"] == "single-use-code"
    assert "client_secret" not in form


async def test_user_pkce_exchange_sends_verifier_without_client_secret(monkeypatch):
    requests = replay_http(monkeypatch, (200, {"ok": True, "access_token": "xoxp-test"}))
    await request_slack_user_token(
        client_id="id", client_secret="secret", code="single-use-code",
        code_verifier="verifier", redirect_uri="http://localhost/callback",
    )
    form = httpx.QueryParams(requests[0].content.decode())
    assert "Authorization" not in requests[0].headers
    assert form["client_id"] == "id"
    assert form["code_verifier"] == "verifier"
    assert "client_secret" not in form

    with pytest.raises(ValueError, match="PKCE is only valid"):
        await request_slack_user_token(
            client_id="id", client_secret="secret", refresh_token="refresh",
            code_verifier="verifier",
        )


async def test_user_oauth_rejects_slack_error_body(monkeypatch):
    replay_http(monkeypatch, (200, {"ok": False, "error": "invalid_refresh_token"}))
    with pytest.raises(SlackOAuthError, match="invalid_refresh_token"):
        await request_slack_user_token(client_id="id", client_secret="secret", refresh_token="old")


async def test_bot_oauth_requires_a_bot_token(monkeypatch):
    requests = replay_http(
        monkeypatch,
        (200, {"ok": True, "token_type": "bot", "access_token": "xoxb-test"}),
        (200, {"ok": True, "token_type": "user", "access_token": "xoxp-test"}),
    )
    result = await request_slack_bot_token(client_id="id", client_secret="secret", code="once")
    assert result["access_token"] == "xoxb-test"
    assert str(requests[0].url) == SLACK_BOT_TOKEN_URL
    assert httpx.QueryParams(requests[0].content.decode())["code"] == "once"

    with pytest.raises(SlackOAuthError, match="missing_bot_token"):
        # A successful user grant must never become the shared bot identity.
        await request_slack_bot_token(client_id="id", client_secret="secret", refresh_token="old")
