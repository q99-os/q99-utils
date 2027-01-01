import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import (
    AccessDenied,
    AppCredentialExpired,
    CredentialExpired,
    IntegrationError,
    ResourceNotFound,
)
from q99_utils.integrations.discovery import ChangeKind
from q99_utils.integrations.sources.quickbooks import (
    QuickBooksClient,
    QuickBooksIntegration,
    authorization_url,
    exchange_code,
)
from q99_utils.models import OnboardingData


def client(http, persist):
    return QuickBooksClient(
        http, realm_id="123", client_id="app", client_secret="secret",
        access_token="old", refresh_token="old-refresh", persist_tokens=persist,
    )


def test_authorization_url_has_accounting_scope_and_csrf_state():
    url = authorization_url(client_id="app", redirect_uri="https://quantos.test/callback", state="nonce")
    parsed = urlparse(url)
    assert parsed.netloc == "appcenter.intuit.com"
    assert parse_qs(parsed.query) == {
        "client_id": ["app"], "response_type": ["code"],
        "scope": ["com.intuit.quickbooks.accounting"],
        "redirect_uri": ["https://quantos.test/callback"], "state": ["nonce"],
    }


@pytest.mark.asyncio
async def test_exchange_code_uses_basic_auth_and_returns_rotatable_tokens():
    def respond(request):
        assert request.url.path.endswith("/tokens/bearer")
        assert request.headers["Authorization"].startswith("Basic ")
        assert b"grant_type=authorization_code" in request.content
        return httpx.Response(200, json={"access_token": "access", "refresh_token": "refresh"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        tokens = await exchange_code(
            http, client_id="app", client_secret="secret", code="code",
            redirect_uri="https://quantos.test/callback",
        )
    assert tokens == {"access_token": "access", "refresh_token": "refresh"}


@pytest.mark.asyncio
async def test_query_pages_are_bounded_and_use_the_selected_company():
    queries = []

    def respond(request):
        assert request.url.host == "quickbooks.api.intuit.com"
        assert request.url.path == "/v3/company/123/query"
        query = request.url.params["query"]
        queries.append(query)
        rows = [{"Id": "1"}, {"Id": "2"}] if "STARTPOSITION 1" in query else [{"Id": "3"}]
        return httpx.Response(200, json={"QueryResponse": {"Invoice": rows}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        qb = client(http, lambda *_: None)
        pages = [page async for page in qb.query_pages("Invoice", limit=2)]
        assert [row["Id"] for page in pages for row in page] == ["1", "2", "3"]
    assert queries == [
        "SELECT * FROM Invoice STARTPOSITION 1 MAXRESULTS 2",
        "SELECT * FROM Invoice STARTPOSITION 3 MAXRESULTS 2",
    ]


@pytest.mark.asyncio
async def test_refresh_persists_rotated_pair_before_retry():
    saved = []
    refreshes = 0

    async def persist(access, refresh):
        saved.append((access, refresh))

    def respond(request):
        nonlocal refreshes
        if request.url.path.endswith("/tokens/bearer"):
            refreshes += 1
            assert request.headers["Authorization"].startswith("Basic ")
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "new-refresh"})
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401)
        assert saved == [("new", "new-refresh")]
        return httpx.Response(200, json={"CompanyInfo": {"Id": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        qb = client(http, persist)
        await asyncio.gather(qb.company_info(), qb.company_info())
        assert qb.refresh_token == "new-refresh"
    assert refreshes == 1


@pytest.mark.asyncio
async def test_runtime_refresh_uses_the_central_rotation_instead_of_intuit():
    exchanged = AsyncMock(return_value={"access_token": "new", "refresh_token": "new-refresh"})

    def respond(request):
        assert not request.url.path.endswith("/tokens/bearer")
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401)
        return httpx.Response(200, json={"CompanyInfo": {"Id": "1"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        qb = client(http, AsyncMock())
        qb.refresh_tokens = exchanged
        await asyncio.gather(qb.company_info(), qb.company_info())
    exchanged.assert_awaited_once_with("old")
    assert qb.refresh_token == "new-refresh"


@pytest.mark.asyncio
async def test_stored_session_wires_the_user_manager_refresh():
    sdk = AsyncMock()
    sdk.get_credential.return_value = {
        "source": "quickbooks", "integration_type": "file_system", "realm_id": "123",
        "client_id": "app", "client_secret": "secret",
        "api_key": "old", "refresh_token": "old-refresh",
    }
    sdk.refresh_quickbooks_tokens.return_value = {"access_token": "new", "refresh_token": "new-refresh"}
    integration = QuickBooksIntegration(SourceEnum.quickbooks, sdk)
    integration.credential_id = "credential-1"
    async with integration.session() as client:
        await client._refresh("old")
        assert client.access_token == "new"
    sdk.refresh_quickbooks_tokens.assert_awaited_once_with("credential-1", "old")
    sdk.update_credentials.assert_not_awaited()


@pytest.mark.asyncio
async def test_stored_session_rejects_a_connection_deactivated_after_listing():
    sdk = AsyncMock()
    sdk.get_credential.return_value = {
        "source": "quickbooks", "integration_type": "file_system", "realm_id": "123",
        "client_id": "app", "client_secret": "secret", "api_key": "old",
        "refresh_token": "old-refresh", "is_active": False,
    }
    integration = QuickBooksIntegration(SourceEnum.quickbooks, sdk)
    integration.credential_id = "credential-1"
    with pytest.raises(AccessDenied, match="inactive"):
        async with integration.session():
            pytest.fail("An inactive company must not reach QuickBooks")


@pytest.mark.asyncio
async def test_reactivation_persists_rotated_tokens_before_enabling_connection(monkeypatch):
    sdk = AsyncMock()
    integration = QuickBooksIntegration(SourceEnum.quickbooks, sdk)
    integration.credential_id = "credential-1"
    data = OnboardingData(
        source=SourceEnum.quickbooks, integration_type="file_system", realm_id="123",
        client_id="app", client_secret="secret",
        api_key="old", refresh_token="old-refresh",
    )

    def respond(request):
        if request.url.path.endswith("/tokens/bearer"):
            assert b"refresh_token=old-refresh" in request.content
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "new-refresh"})
        if request.headers["Authorization"] == "Bearer old":
            return httpx.Response(401)
        assert request.headers["Authorization"] == "Bearer new"
        return httpx.Response(200, json={"CompanyInfo": {"Id": "1"}})

    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: original_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    await integration.test_connection(data)

    saved = sdk.update_credentials.await_args.kwargs["data"]
    assert sdk.update_credentials.await_args.kwargs["credential_id"] == "credential-1"
    assert (saved.api_key, saved.refresh_token) == ("new", "new-refresh")


@pytest.mark.asyncio
async def test_invalid_app_is_distinct_from_expired_company_grant():
    def respond(request):
        if request.url.path.endswith("/tokens/bearer"):
            return httpx.Response(400, json={"error": "invalid_client"})
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(AppCredentialExpired):
            await client(http, lambda *_: None).company_info()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error", [
    (403, AccessDenied), (404, ResourceNotFound), (500, IntegrationError),
])
async def test_company_errors_do_not_refresh_token(status, error):
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(error):
            await client(http, AsyncMock()).company_info()
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_repeated_unauthorized_response_requires_reconnection():
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/tokens/bearer"):
            return httpx.Response(200, json={"access_token": "new", "refresh_token": "new-refresh"})
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(CredentialExpired):
            await client(http, AsyncMock()).company_info()
    assert len(requests) == 3


@pytest.mark.asyncio
async def test_rate_limit_waits_then_retries_without_refreshing(monkeypatch):
    requests = []
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429)
        return httpx.Response(200, json={"CompanyInfo": {"Id": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        assert (await client(http, AsyncMock()).company_info())["Id"] == "123"
    assert len(requests) == 2
    sleep.assert_awaited_once_with(60)


@pytest.mark.asyncio
async def test_malformed_refresh_response_is_not_saved():
    def respond(request):
        if request.url.path.endswith("/tokens/bearer"):
            return httpx.Response(200, content=b"not JSON")
        return httpx.Response(401)

    persist = AsyncMock()
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(IntegrationError, match="invalid token response"):
            await client(http, persist).company_info()
    persist.assert_not_awaited()


@pytest.mark.asyncio
async def test_company_info_object_id_differs_from_realm_id():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"CompanyInfo": {"Id": "1", "CompanyName": "Sandbox"}})
    )) as http:
        assert (await client(http, lambda *_: None).company_info())["Id"] == "1"


@pytest.mark.asyncio
async def test_malformed_company_info_and_faults_are_rejected():
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"CompanyInfo": {"CompanyName": "Sandbox"}})
    )) as http:
        with pytest.raises(IntegrationError, match="invalid company information"):
            await client(http, lambda *_: None).company_info()

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json={"QueryResponse": {"Fault": {"Error": []}}})
    )) as http:
        with pytest.raises(IntegrationError, match="could not complete"):
            await client(http, lambda *_: None).query_page("Customer")

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(400, json={"Fault": {"Error": [{"Message": "Invalid amount"}]}})
    )) as http:
        with pytest.raises(IntegrationError, match="Invalid amount"):
            await client(http, lambda *_: None).create_customer("Acme")


@pytest.mark.asyncio
async def test_record_read_checks_entity_and_id():
    def respond(request):
        assert request.url.path == "/v3/company/123/invoice/42"
        return httpx.Response(200, json={"Invoice": {"Id": "42", "TotalAmt": 7}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        qb = client(http, lambda *_: None)
        assert (await qb.record("Invoice", "42"))["TotalAmt"] == 7
        with pytest.raises(ValueError):
            await qb.record("Invoice", "../companyinfo/123")


@pytest.mark.asyncio
async def test_deleted_record_fault_610_is_not_found():
    response = httpx.Response(400, json={"Fault": {"Error": [{"code": "610", "Message": "Object Not Found"}]}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as http:
        with pytest.raises(ResourceNotFound):
            await client(http, lambda *_: None).record("Invoice", "42")


@pytest.mark.asyncio
async def test_untrusted_query_names_and_expired_cdc_window_never_make_requests():
    def fail(_):
        pytest.fail("Invalid input reached QuickBooks")

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
        qb = client(http, lambda *_: None)
        with pytest.raises(ValueError):
            await qb.query_page("Invoice; DELETE")
        with pytest.raises(ValueError):
            await qb.changes(["Invoice"], since=datetime.now(UTC) - timedelta(days=31))


@pytest.mark.asyncio
async def test_full_sync_indexes_selected_categories_and_removes_deselected_ones():
    qb = QuickBooksIntegration(SourceEnum.quickbooks, AsyncMock())
    qb.credential_id = "credential"
    qb.get_credentials = AsyncMock(return_value=SimpleNamespace(root_folders=["Customer"], realm_id="123"))
    qb.load_sync_cursors = AsyncMock(return_value={})
    qb.context.file_store = SimpleNamespace(indexed_files=AsyncMock(return_value={"Invoice/9": object()}))
    client = SimpleNamespace()

    async def pages(entity):
        assert entity == "Customer"
        yield [{"Id": "7", "DisplayName": "Acme"}]

    client.query_pages = pages

    @asynccontextmanager
    async def session(*_):
        yield client

    qb.session = session
    changes, state = await qb.files_discovery()
    assert {(row.reference, row.change_kind) for row in changes} == {
        ("Customer/7", ChangeKind.ADDED), ("Invoice/9", ChangeKind.REMOVED),
    }
    assert state["quickbooks_roots"] == ["Customer"]
    assert state["quickbooks_last_full_scan_at"] == state["quickbooks_last_scan_at"]
    assert next(row for row in changes if row.reference == "Customer/7").source_owner == "quickbooks:123"


@pytest.mark.asyncio
async def test_cdc_removes_deleted_record_without_full_scan():
    qb = QuickBooksIntegration(SourceEnum.quickbooks, AsyncMock())
    qb.credential_id = "credential"
    qb.get_credentials = AsyncMock(return_value=SimpleNamespace(root_folders=["Customer"]))
    qb.load_sync_cursors = AsyncMock(return_value={
        "quickbooks_last_scan_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "quickbooks_last_full_scan_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "quickbooks_roots": ["Customer"],
    })
    qb.context.file_store = SimpleNamespace(indexed_files=AsyncMock(return_value={"Customer/7": object()}))
    client = SimpleNamespace(changes=AsyncMock(return_value={
        "CDCResponse": [{"QueryResponse": [{"Customer": [{"Id": "7", "status": "Deleted"}]}]}],
    }))

    @asynccontextmanager
    async def session(*_):
        yield client

    qb.session = session
    changes, _ = await qb.files_discovery()
    assert [(row.reference, row.change_kind) for row in changes] == [("Customer/7", ChangeKind.REMOVED)]


@pytest.mark.asyncio
async def test_full_scan_verifies_missing_records_before_removing_them():
    qb = QuickBooksIntegration(SourceEnum.quickbooks, AsyncMock())
    qb.credential_id = "credential"
    qb.get_credentials = AsyncMock(return_value=SimpleNamespace(root_folders=["Customer"], realm_id="123"))
    qb.load_sync_cursors = AsyncMock(return_value={})
    known = {"Customer/7": object(), "Customer/8": object()}
    qb.context.file_store = SimpleNamespace(indexed_files=AsyncMock(return_value=known))
    qb._discovered = lambda entity, row, known: None

    async def pages(entity):
        yield [{"Id": "8", "DisplayName": "Another customer"}]

    client = SimpleNamespace(query_pages=pages, record=AsyncMock(return_value={
        "Id": "7", "DisplayName": "Still present",
    }))

    @asynccontextmanager
    async def session(*_):
        yield client

    qb.session = session
    changes, _ = await qb.files_discovery()
    assert changes == []
    client.record.assert_awaited_once_with("Customer", "7")


@pytest.mark.asyncio
async def test_incremental_sync_keeps_full_scan_due_date():
    qb = QuickBooksIntegration(SourceEnum.quickbooks, AsyncMock())
    qb.credential_id = "credential"
    qb.get_credentials = AsyncMock(return_value=SimpleNamespace(root_folders=["Customer"]))
    full_scan_at = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    qb.load_sync_cursors = AsyncMock(return_value={
        "quickbooks_last_scan_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        "quickbooks_last_full_scan_at": full_scan_at,
        "quickbooks_roots": ["Customer"],
    })
    qb.context.file_store = SimpleNamespace(indexed_files=AsyncMock(return_value={"Customer/7": object()}))
    client = SimpleNamespace(changes=AsyncMock(return_value={"CDCResponse": [{"QueryResponse": []}] }))

    @asynccontextmanager
    async def session(*_):
        yield client

    qb.session = session
    _, state = await qb.files_discovery()
    assert state["quickbooks_last_full_scan_at"] == full_scan_at
    client.changes.assert_awaited_once()


@pytest.mark.asyncio
async def test_invoice_write_requires_existing_item_and_uses_selected_realm():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"Invoice": {"Id": "12"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        qb = client(http, lambda *_: None)
        with pytest.raises(ValueError, match="item ID"):
            await qb.create_invoice("5", [{"amount": 12.5}])
        assert requests == []
        result = await qb.create_invoice("5", [{"item_id": "7", "amount": "12.50"}])
    assert result["Id"] == "12"
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/v3/company/123/invoice"
    assert requests[0].url.params["requestid"]
    assert requests[0].headers["Authorization"] == "Bearer old"
    assert b'"CustomerRef":{"value":"5"}' in requests[0].content


@pytest.mark.asyncio
async def test_a_retried_write_uses_the_same_intuit_request_id():
    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            raise httpx.ReadTimeout("response lost")
        return httpx.Response(200, json={"Customer": {"Id": "42"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        qb = client(http, lambda *_: None)
        with pytest.raises(httpx.ReadTimeout):
            await qb.create_customer("Acme", request_id="same-confirmed-form")
        assert (await qb.create_customer("Acme", request_id="same-confirmed-form"))["Id"] == "42"
    assert [request.url.params["requestid"] for request in requests] == [
        "same-confirmed-form", "same-confirmed-form",
    ]


@pytest.mark.asyncio
async def test_customer_sparse_update_uses_latest_sync_token():
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"Customer": {"Id": "5", "SyncToken": "9"}})
        return httpx.Response(200, json={"Customer": {"Id": "5", "SyncToken": "10"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        result = await client(http, lambda *_: None).update_customer("5", display_name="New name")
    assert result["SyncToken"] == "10"
    assert json.loads(requests[1].content) == {"Id": "5", "SyncToken": "9", "sparse": True, "DisplayName": "New name"}


@pytest.mark.asyncio
async def test_invoice_sparse_update_uses_latest_sync_token_and_validates_before_read():
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"Invoice": {"Id": "12", "SyncToken": "3"}})
        return httpx.Response(200, json={"Invoice": {"Id": "12", "SyncToken": "4"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        qb = client(http, lambda *_: None)
        with pytest.raises(ValueError, match="too long"):
            await qb.update_invoice("12", private_note="x" * 4001)
        assert requests == []
        result = await qb.update_invoice("12", due_date=date(2027, 1, 15))
    assert result["SyncToken"] == "4"
    assert json.loads(requests[1].content) == {
        "Id": "12", "SyncToken": "3", "sparse": True, "DueDate": "2027-01-15",
    }


def test_index_document_keeps_business_text_without_intuit_metadata():
    invoice = {
        "Id": "12", "DocNumber": "INV-12", "CustomerRef": {"value": "5", "name": "Acme"},
        "TotalAmt": 120, "Balance": 0, "MetaData": {"LastUpdatedTime": "2026-12-01"},
        "SyncToken": "9", "domain": "QBO", "Line": [
            {"Description": "Consulting", "Amount": 120,
             "SalesItemLineDetail": {"ItemRef": {"value": "7", "name": "Services"}, "Qty": 2}},
        ],
    }
    text = QuickBooksIntegration._document("Invoice", invoice)
    assert "Acme (5)" in text and "Consulting" in text and "Services (7)" in text
    assert "TotalAmt: 120" in text and "Balance: 0" in text
    assert "MetaData" not in text and "SyncToken" not in text and "domain" not in text

    old = QuickBooksIntegration._discovered("Invoice", invoice, {})
    changed_metadata = {**invoice, "SyncToken": "10", "MetaData": {"LastUpdatedTime": "2026-12-02"}}
    new = QuickBooksIntegration._discovered("Invoice", changed_metadata, {})
    assert old.content_hash == new.content_hash
