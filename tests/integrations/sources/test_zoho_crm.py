import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from q99_utils.enums import IntegrationTypeEnum, SourceEnum
from q99_utils.integrations.discovery import ChangeKind
from q99_utils.integrations.sources.zoho_crm import (
    ZohoCrmClient, ZohoCrmIntegration, accounts_host, api_host, authorization_url, exchange_code,
)
from q99_utils.integrations.core import (
    AccessDenied, AppCredentialExpired, CredentialExpired, IntegrationError, ResourceNotFound,
)
from q99_utils.models import OnboardingData, PermissionTokens


def credentials():
    return OnboardingData(
        source=SourceEnum.zoho_crm, integration_type=IntegrationTypeEnum.bot,
        api_key="old", refresh_token="refresh", client_id="app", client_secret="secret",
        api_base="https://www.zohoapis.com", zoho_accounts_url="https://accounts.zoho.com",
    )


def test_oauth_is_scoped_and_hosts_are_allowlisted():
    url = authorization_url(accounts_url="https://accounts.zoho.com", client_id="app",
                            redirect_uri="https://quantos.test/callback", state="nonce")
    params = parse_qs(urlparse(url).query)
    assert params["state"] == ["nonce"]
    assert "ZohoCRM.modules.contacts.READ" in params["scope"][0]
    assert "ZohoCRM.modules.contacts.UPDATE" not in params["scope"][0]
    with pytest.raises(ValueError):
        accounts_host("https://attacker.example")
    with pytest.raises(ValueError):
        api_host("https://www.zohoapis.com.attacker.example")


def test_index_text_ignores_detail_only_metadata():
    listed = {"id": "42", "First_Name": "Ana", "Last_Name": "García", "Email": "ana@example.com"}
    detailed = {**listed, "$approved": True, "internal_only": "ignore"}
    assert ZohoCrmIntegration._document("Contacts", listed) == ZohoCrmIntegration._document("Contacts", detailed)
    assert "internal_only" not in ZohoCrmIntegration._document("Contacts", detailed)


@pytest.mark.asyncio
async def test_exchange_uses_callback_data_center_and_api_domain():
    def respond(request):
        assert request.url.host == "accounts.zoho.eu"
        assert request.method == "POST"
        return httpx.Response(200, json={
            "access_token": "access", "refresh_token": "refresh",
            "api_domain": "https://sandbox.zohoapis.eu",
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await exchange_code(http, accounts_url="https://accounts.zoho.eu", client_id="app",
                                     client_secret="secret", code="code",
                                     redirect_uri="https://quantos.test/callback")
    assert result["api_domain"] == "https://sandbox.zohoapis.eu"


@pytest.mark.asyncio
async def test_refresh_keeps_refresh_token_and_pagination_sends_required_fields():
    saved = []
    queries = []

    async def persist(token):
        saved.append(token)

    def respond(request):
        if request.url.host == "accounts.zoho.com":
            return httpx.Response(200, json={"access_token": "new", "api_domain": "https://www.zohoapis.com"})
        if request.headers["Authorization"] == "Zoho-oauthtoken old":
            return httpx.Response(401)
        queries.append(dict(request.url.params))
        return httpx.Response(200, json={"data": [{"id": "1"}], "info": {"more_records": False}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ZohoCrmClient(http, credentials(), persist)
        pages = [page async for page in client.iter_records("Contacts")]
    assert pages == [[{"id": "1"}]]
    assert saved == ["new"]
    assert client.credentials.refresh_token == "refresh"
    assert queries[0]["fields"].startswith("First_Name,Last_Name")


@pytest.mark.asyncio
async def test_org_response_must_identify_one_organization():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"org": [{"id": "123"}]})
    )) as http:
        client = ZohoCrmClient(http, credentials(), lambda *_: asyncio.sleep(0))
        assert (await client.organization())["id"] == "123"


@pytest.mark.asyncio
async def test_company_discovery_indexes_records_for_admin_only():
    integration = ZohoCrmIntegration(SourceEnum.zoho_crm_archive, AsyncMock())
    integration.credential_id = "company"
    integration.get_credentials = AsyncMock(return_value=SimpleNamespace(root_folders=["Contacts"], zoho_org_id="org-a"))
    integration.context.file_store = SimpleNamespace(indexed_files=AsyncMock(return_value={}))
    client = SimpleNamespace()

    async def pages(module):
        assert module == "Contacts"
        yield [{"id": "42", "Last_Name": "García"}]

    client.iter_records = pages
    client.organization = AsyncMock(return_value={"id": "org-a"})

    @asynccontextmanager
    async def session(*_):
        yield client

    integration.session = session
    changes, _ = await integration.files_discovery()
    assert [(row.reference, row.change_kind, row.permissions) for row in changes] == [
        ("Contacts/42", ChangeKind.ADDED, [PermissionTokens.ADMIN_ONLY]),
    ]


@pytest.mark.asyncio
async def test_personal_credentials_cannot_use_legacy_rest_client():
    integration = ZohoCrmIntegration(SourceEnum.zoho_crm, AsyncMock())
    with pytest.raises(AccessDenied, match="official MCP"):
        async with integration.session():
            pass


@pytest.mark.asyncio
async def test_missing_scope_does_not_trigger_token_refresh():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(401, json={"code": "OAUTH_SCOPE_MISMATCH"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ZohoCrmClient(http, credentials(), lambda *_: asyncio.sleep(0))
        with pytest.raises(AccessDenied):
            await client.records("Contacts")
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error", [
    (403, AccessDenied), (404, ResourceNotFound), (500, IntegrationError),
])
async def test_company_http_errors_are_reported_without_refresh(status, error):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ZohoCrmClient(http, credentials(), AsyncMock())
        with pytest.raises(error) as raised:
            await client.request("Contacts")
    assert len(requests) == 1
    if status == 404:
        assert raised.value.source == SourceEnum.zoho_crm_archive


@pytest.mark.asyncio
async def test_company_no_content_response_is_empty():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(204)
    )) as http:
        client = ZohoCrmClient(http, credentials(), AsyncMock())
        assert await client.request("Contacts") == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("code,error", [
    ("invalid_client", AppCredentialExpired), ("invalid_code", CredentialExpired),
])
async def test_company_refresh_rejection_identifies_the_right_connection(code, error):
    def respond(request):
        if request.url.host == "accounts.zoho.com":
            return httpx.Response(400, json={"error": code})
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ZohoCrmClient(http, credentials(), AsyncMock())
        with pytest.raises(error) as raised:
            await client.request("Contacts")
    assert raised.value.source == SourceEnum.zoho_crm_archive


@pytest.mark.asyncio
async def test_company_second_unauthorized_response_requires_reconnection():
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.host == "accounts.zoho.com":
            return httpx.Response(200, json={"access_token": "new"})
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ZohoCrmClient(http, credentials(), AsyncMock())
        with pytest.raises(CredentialExpired) as raised:
            await client.request("Contacts")
    assert raised.value.source == SourceEnum.zoho_crm_archive
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_malformed_refresh_response_is_an_integration_error():
    def respond(request):
        if request.url.host == "accounts.zoho.com":
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = ZohoCrmClient(http, credentials(), AsyncMock())
        with pytest.raises(IntegrationError, match="invalid access token"):
            await client.request("Contacts")
