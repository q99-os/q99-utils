from __future__ import annotations

import httpx

from q99_utils.integrations.core import SourceIntegrationInterface, register
from q99_utils.logger import get_logger
from q99_utils.enums import SourceEnum
from q99_utils.models import OnboardingData

logger = get_logger(__name__)

SLACK_API_BASE_URL = "https://slack.com/api"
SLACK_AUTH_TEST_URL = f"{SLACK_API_BASE_URL}/auth.test"
SLACK_USER_AUTHORIZE_URL = "https://slack.com/oauth/v2_user/authorize"
SLACK_USER_TOKEN_URL = f"{SLACK_API_BASE_URL}/oauth.v2.user.access"
SLACK_BOT_AUTHORIZE_URL = "https://slack.com/oauth/v2/authorize"
SLACK_BOT_TOKEN_URL = f"{SLACK_API_BASE_URL}/oauth.v2.access"
SLACK_MCP_URL = "https://mcp.slack.com/mcp"
SLACK_BOT_SCOPES = ("chat:write", "im:write")
SLACK_USER_SCOPES = (
    "search:read.public", "search:read.private", "search:read.mpim", "search:read.im",
    "search:read.files", "search:read.users", "files:read", "files:write", "pins:read",
    "channels:history", "groups:history", "mpim:history", "im:history",
    "channels:read", "groups:read", "mpim:read", "im:read",
    "chat:write",
)


class SlackOAuthError(Exception):
    """A Slack OAuth error code, without the credential-bearing response body."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


async def request_slack_user_token(
    *, client_id: str, client_secret: str, code: str | None = None,
    refresh_token: str | None = None, redirect_uri: str | None = None,
    code_verifier: str | None = None,
) -> dict:
    """Exchange a user consent code or rotate a user token through Slack OAuth."""
    return await _request_slack_token(
        SLACK_USER_TOKEN_URL, client_id=client_id, client_secret=client_secret,
        code=code, refresh_token=refresh_token, redirect_uri=redirect_uri,
        code_verifier=code_verifier,
    )


async def request_slack_bot_token(
    *, client_id: str, client_secret: str, code: str | None = None,
    refresh_token: str | None = None, redirect_uri: str | None = None,
) -> dict:
    """Install or rotate the company's Slack bot, independent of personal grants."""
    return await _request_slack_token(
        SLACK_BOT_TOKEN_URL, client_id=client_id, client_secret=client_secret,
        code=code, refresh_token=refresh_token, redirect_uri=redirect_uri,
        code_verifier=None,
    )


async def _request_slack_token(
    token_url: str, *, client_id: str, client_secret: str, code: str | None,
    refresh_token: str | None, redirect_uri: str | None, code_verifier: str | None,
) -> dict:
    if (code is None) == (refresh_token is None):
        raise ValueError("Provide exactly one of code or refresh_token")
    if code_verifier is not None and (code is None or token_url != SLACK_USER_TOKEN_URL):
        raise ValueError("PKCE is only valid for a user authorization code")
    form = {
        "grant_type": "authorization_code" if code is not None else "refresh_token",
        "code" if code is not None else "refresh_token": code or refresh_token,
    }
    if redirect_uri:
        form["redirect_uri"] = redirect_uri
    if code_verifier is not None:
        form["client_id"] = client_id
        form["code_verifier"] = code_verifier
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(
            token_url, data=form, auth=None if code_verifier else (client_id, client_secret)
        )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("ok"):
        raise SlackOAuthError(str(payload.get("error", "oauth_failed")) if isinstance(payload, dict) else "oauth_failed")
    if not payload.get("access_token"):
        raise SlackOAuthError("missing_access_token")
    if token_url == SLACK_BOT_TOKEN_URL and payload.get("token_type") != "bot":
        raise SlackOAuthError("missing_bot_token")
    return payload


@register(SourceEnum.slack)
class SlackIntegration(SourceIntegrationInterface):

    async def api_status(self, data: OnboardingData) -> bool:
        """Whether the token authenticates against Slack.

        Slack answers most auth failures with HTTP 200 and ``ok: false``, so the
        status code alone isn't enough.
        """
        headers = {"Authorization": f"Bearer {data.api_key}"}

        try:
            async with httpx.AsyncClient(timeout=120) as client:
                response = await client.post(SLACK_AUTH_TEST_URL, headers=headers)
                response.raise_for_status()
                payload = response.json()
        except httpx.HTTPError:
            logger.warning("Slack auth.test request failed", exc_info=True)
            return False
        except ValueError:  # json.JSONDecodeError — non-JSON body
            logger.warning("Slack auth.test returned a non-JSON body", exc_info=True)
            return False

        if not payload.get("ok"):
            logger.warning("Slack rejected the token: %s", payload.get("error"))
            return False

        return True


@register(SourceEnum.slack_oauth_app)
class SlackOAuthAppIntegration(SourceIntegrationInterface):
    """Company-owned app credentials are verified when a user completes OAuth."""


__all__ = [
    "SLACK_API_BASE_URL",
    "SLACK_AUTH_TEST_URL",
    "SLACK_USER_AUTHORIZE_URL",
    "SLACK_USER_TOKEN_URL",
    "SLACK_BOT_AUTHORIZE_URL",
    "SLACK_BOT_TOKEN_URL",
    "SLACK_BOT_SCOPES",
    "SLACK_MCP_URL",
    "SLACK_USER_SCOPES",
    "SlackOAuthError",
    "request_slack_user_token",
    "request_slack_bot_token",
    "SlackIntegration",
    "SlackOAuthAppIntegration",
]
