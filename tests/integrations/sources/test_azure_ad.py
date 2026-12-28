"""AzureADIntegration.test_connection.

It used to raise ``fastapi.HTTPException`` directly, tying the library to a web
framework. Now it raises ``CredentialValidationError`` and the host maps it.
"""

from __future__ import annotations

import httpx
import pytest

from q99_utils.integrations.core.exceptions import CredentialValidationError
from q99_utils.integrations.core.registry import get_integration_class
from q99_utils.integrations.sources.azure_ad import GRAPH_GROUPS_URL, AzureADIntegration
from q99_utils.enums import SourceEnum
from q99_utils.models import OnboardingData
from tests.integrations.fakes import replay_http

@pytest.fixture
def integration() -> AzureADIntegration:
    return AzureADIntegration(source=SourceEnum.azure_ad, um_sdk=None)


@pytest.fixture
def credentials() -> OnboardingData:
    return OnboardingData(
        source=SourceEnum.azure_ad,
        tenant_id="tenant",
        client_id="client",
        client_secret="secret",
    )


async def test_valid_credentials_pass_silently(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"access_token": "tok"}), (200, {"value": []}))

    assert await integration.test_connection(credentials) is None
    assert requests[0].url.host == "login.microsoftonline.com"
    assert requests[1].method == "GET"
    assert str(requests[1].url).startswith(f"{GRAPH_GROUPS_URL}?")


async def test_bad_secret_raises_credential_validation_error(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (401, {"error": "invalid_client"}))

    with pytest.raises(CredentialValidationError) as exc_info:
        await integration.test_connection(credentials)

    assert "could not acquire access token" in exc_info.value.message
    assert exc_info.value.source == "azure_ad"


async def test_missing_graph_permission_raises_credential_validation_error(
    monkeypatch, integration, credentials
):
    replay_http(monkeypatch, (200, {"access_token": "tok"}), (403, {"error": "Forbidden"}))

    with pytest.raises(CredentialValidationError) as exc_info:
        await integration.test_connection(credentials)

    assert "Group.Read.All" in exc_info.value.message


async def test_network_failure_is_a_credential_error_not_a_raw_httpx_error(
    monkeypatch, integration, credentials
):
    # Previously only HTTPStatusError was caught, so a timeout escaped as a
    # raw httpx error and surfaced to the caller as a 500.
    replay_http(monkeypatch, httpx.ConnectTimeout("unreachable"))

    with pytest.raises(CredentialValidationError):
        await integration.test_connection(credentials)


async def test_error_is_framework_agnostic(monkeypatch, integration, credentials):
    replay_http(monkeypatch, httpx.ConnectError("down"))

    with pytest.raises(CredentialValidationError) as exc_info:
        await integration.test_connection(credentials)

    # The library must not leak a transport/framework type to its callers.
    assert not any(
        base.__module__.startswith("fastapi") or base.__module__.startswith("starlette")
        for base in type(exc_info.value).__mro__
    )


def test_serves_azure_ad_sso_and_the_oauth_app():
    assert get_integration_class(SourceEnum.azure_ad) is AzureADIntegration
    assert get_integration_class(SourceEnum.microsoft_sso) is AzureADIntegration
    assert get_integration_class(SourceEnum.microsoft_oauth_app) is AzureADIntegration
