"""SlackIntegration.api_status.

Covers the failure modes the old implementation got wrong: it caught an
exception httpx never raises, and trusted the status code even though Slack
reports auth failures with 200 + ``ok: false``.
"""

from __future__ import annotations

import httpx
import pytest

from q99_utils.integrations.sources.slack import (
    SLACK_AUTH_TEST_URL, SLACK_BOT_TOKEN_URL, SLACK_USER_SCOPES, SLACK_USER_TOKEN_URL,
    SlackIntegration, SlackOAuthError, request_slack_bot_token, request_slack_user_token,
)
from q99_utils.enums import SourceEnum
from q99_utils.models import OnboardingData


def test_personal_consent_covers_file_upload_and_pinned_messages():
    assert {"files:write", "pins:read"} <= set(SLACK_USER_SCOPES)


def _response(status_code: int, *, json=None, text=None) -> httpx.Response:
    request = httpx.Request("POST", SLACK_AUTH_TEST_URL)
    if text is not None:
        return httpx.Response(status_code, text=text, request=request)
    return httpx.Response(status_code, json=json, request=request)


def _patch_transport(monkeypatch, *, response=None, exc=None) -> None:
    """Swap httpx.AsyncClient for one that replays a canned response/error."""

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def post(self, url, **kwargs):
            if exc is not None:
                raise exc
            return response

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)


@pytest.fixture
def integration() -> SlackIntegration:
    return SlackIntegration(source=SourceEnum.slack, um_sdk=None)


@pytest.fixture
def credentials() -> OnboardingData:
    return OnboardingData(source=SourceEnum.slack, api_key="xoxp-token")


async def test_valid_token_is_accepted(monkeypatch, integration, credentials):
    _patch_transport(monkeypatch, response=_response(200, json={"ok": True, "team": "q99"}))
    assert await integration.api_status(credentials) is True


async def test_invalid_token_reported_as_200_with_ok_false(monkeypatch, integration, credentials):
    # Slack's actual behaviour for a bad token — the status code is 200, so
    # only the body reveals the failure.
    _patch_transport(monkeypatch, response=_response(200, json={"ok": False, "error": "invalid_auth"}))
    assert await integration.api_status(credentials) is False


async def test_http_error_status_is_reported_as_false(monkeypatch, integration, credentials):
    _patch_transport(monkeypatch, response=_response(401, json={"ok": False}))
    assert await integration.api_status(credentials) is False


async def test_network_failure_is_reported_as_false(monkeypatch, integration, credentials):
    _patch_transport(monkeypatch, exc=httpx.ConnectError("dns down"))
    assert await integration.api_status(credentials) is False


async def test_timeout_is_reported_as_false(monkeypatch, integration, credentials):
    _patch_transport(monkeypatch, exc=httpx.ReadTimeout("slow"))
    assert await integration.api_status(credentials) is False


async def test_non_json_body_is_reported_as_false(monkeypatch, integration, credentials):
    _patch_transport(monkeypatch, response=_response(200, text="<html>maintenance</html>"))
    assert await integration.api_status(credentials) is False


async def test_user_oauth_uses_basic_auth_and_checks_slack_ok(monkeypatch):
    observed = {}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            observed.update(url=url, **kwargs)
            return httpx.Response(
                200, json={"ok": True, "access_token": "xoxp-test"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    result = await request_slack_user_token(
        client_id="id", client_secret="secret", code="single-use-code", redirect_uri="https://example.test/callback"
    )
    assert result["access_token"] == "xoxp-test"
    assert observed["url"] == SLACK_USER_TOKEN_URL
    assert observed["auth"] == ("id", "secret")
    assert observed["data"]["code"] == "single-use-code"
    assert "client_secret" not in observed["data"]


async def test_user_pkce_exchange_sends_verifier_without_client_secret(monkeypatch):
    observed = {}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            observed.update(kwargs)
            return httpx.Response(
                200, json={"ok": True, "access_token": "xoxp-test"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    await request_slack_user_token(
        client_id="id", client_secret="secret", code="single-use-code",
        code_verifier="verifier", redirect_uri="http://localhost/callback",
    )
    assert observed["auth"] is None
    assert observed["data"]["client_id"] == "id"
    assert observed["data"]["code_verifier"] == "verifier"
    assert "client_secret" not in observed["data"]

    with pytest.raises(ValueError, match="PKCE is only valid"):
        await request_slack_user_token(
            client_id="id", client_secret="secret", refresh_token="refresh",
            code_verifier="verifier",
        )


async def test_user_oauth_rejects_slack_error_body(monkeypatch):
    _patch_transport(monkeypatch, response=_response(200, json={"ok": False, "error": "invalid_refresh_token"}))
    with pytest.raises(SlackOAuthError, match="invalid_refresh_token"):
        await request_slack_user_token(client_id="id", client_secret="secret", refresh_token="old")


async def test_bot_oauth_requires_a_bot_token(monkeypatch):
    observed = {}

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def post(self, url, **kwargs):
            observed.update(url=url, **kwargs)
            return httpx.Response(
                200, json={"ok": True, "token_type": "bot", "access_token": "xoxb-test"},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    result = await request_slack_bot_token(client_id="id", client_secret="secret", code="once")
    assert result["access_token"] == "xoxb-test"
    assert observed["url"] == SLACK_BOT_TOKEN_URL
    assert observed["data"]["code"] == "once"

    with pytest.raises(SlackOAuthError, match="missing_bot_token"):
        # A successful user grant must never become the shared bot identity.
        class UserClient(Client):
            async def post(self, url, **kwargs):
                return httpx.Response(200, json={"ok": True, "token_type": "user", "access_token": "xoxp-test"},
                                      request=httpx.Request("POST", url))

        monkeypatch.setattr(httpx, "AsyncClient", UserClient)
        await request_slack_bot_token(client_id="id", client_secret="secret", refresh_token="old")
