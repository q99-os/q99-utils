from unittest.mock import AsyncMock

import pytest

from q99_utils.enums import IntegrationTypeEnum, SourceEnum
from q99_utils.integrations.core import IntegrationContext
from q99_utils.integrations.sources.webex import WebexIntegration
from q99_utils.models import OnboardingData


@pytest.mark.asyncio
async def test_personal_webex_uses_company_oauth_integration():
    provider = AsyncMock()
    provider.app_credentials.return_value = {"client_id": "personal-app", "client_secret": "personal-secret"}
    integration = WebexIntegration(
        SourceEnum.webex, um_sdk=AsyncMock(), context=IntegrationContext(company_app=provider)
    )
    credentials = OnboardingData(
        source=SourceEnum.webex, integration_type=IntegrationTypeEnum.bot,
        api_key="user-token", refresh_token="user-refresh",
        client_id="old-app", client_secret="old-secret",
    )

    client = await integration.client(credentials)

    provider.app_credentials.assert_awaited_once_with("webex_oauth_app")
    assert client.credentials.client_id == "personal-app"
    assert client.credentials.client_secret == "personal-secret"
    assert credentials.client_id == "old-app"
