import asyncio
import hashlib
import httpx
import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from q99_utils.enums import IntegrationTypeEnum, SourceEnum
from q99_utils.integrations.core import AppCredentialExpired, CredentialExpired
from q99_utils.integrations.core import AccessDenied
from q99_utils.integrations.sources import smartsheet
from q99_utils.integrations.core.context import IntegrationContext
from q99_utils.integrations.discovery import ChangeKind
from q99_utils.models import PermissionTokens
from q99_utils.models import OnboardingData


def _credentials():
    return OnboardingData(
        source=SourceEnum.smartsheet_archive,
        integration_type=IntegrationTypeEnum.file_system,
        api_key="old-access",
        refresh_token="old-refresh",
        client_id="app-id",
        client_secret="app-secret",
        api_base="https://api.smartsheet.eu/2.0",
    )


def _transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        smartsheet.httpx, "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )


def test_region_is_fixed_to_smartsheet_hosts():
    assert smartsheet.region_urls("https://api.smartsheet.au/2.0")[2] == "https://mcp.smartsheet.au"
    with pytest.raises(ValueError):
        smartsheet.region_urls("https://internal.example/2.0")


async def test_expired_token_rotates_pair_and_persists_before_retry(monkeypatch):
    calls = []
    saved = []

    def answer(request):
        calls.append(request)
        if request.url.path == "/2.0/token":
            assert request.method == "POST"
            assert b"grant_type=refresh_token" in request.content
            return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh"})
        if request.headers["Authorization"] == "Bearer old-access":
            return httpx.Response(401)
        assert saved and saved[0].api_key == "new-access"
        return httpx.Response(200, json={"id": 123})

    _transport(monkeypatch, answer)

    async def persist(data):
        saved.append(data)

    client = smartsheet.SmartsheetClient(_credentials(), on_refresh=persist)
    assert await client.me() == {"id": 123}
    assert client.credentials.refresh_token == "new-refresh"
    assert [call.url.path for call in calls] == ["/2.0/users/me", "/2.0/token", "/2.0/users/me"]


async def test_concurrent_rejections_refresh_one_token_pair(monkeypatch):
    old_reads = 0
    refreshes = 0
    both_rejected = asyncio.Event()
    saved = []

    async def answer(request):
        nonlocal old_reads, refreshes
        if request.url.path == "/2.0/token":
            refreshes += 1
            return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh"})
        if request.headers["Authorization"] == "Bearer old-access":
            old_reads += 1
            if old_reads == 2:
                both_rejected.set()
            await both_rejected.wait()
            return httpx.Response(401)
        return httpx.Response(200, json={"id": request.url.path})

    _transport(monkeypatch, answer)
    client = smartsheet.SmartsheetClient(_credentials(), on_refresh=AsyncMock(side_effect=saved.append))

    first, second = await asyncio.gather(client.get("sheets/1"), client.get("sheets/2"))

    assert {first["id"], second["id"]} == {"/2.0/sheets/1", "/2.0/sheets/2"}
    assert (old_reads, refreshes, len(saved)) == (2, 1, 1)


async def test_other_client_refresh_does_not_expire_same_grant(monkeypatch):
    persisted = _credentials()
    refreshes = 0
    second_rejected = asyncio.Event()

    def answer(request):
        nonlocal refreshes
        if request.url.path == "/2.0/token":
            refreshes += 1
            if refreshes == 1:
                return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh"})
            second_rejected.set()
            return httpx.Response(400, json={"error": "invalid_grant"})
        if request.headers["Authorization"] == "Bearer old-access":
            return httpx.Response(401)
        return httpx.Response(200, json={"id": 123})

    _transport(monkeypatch, answer)

    async def save(data):
        nonlocal persisted
        await second_rejected.wait()
        persisted = data

    async def reload():
        return persisted

    first = smartsheet.SmartsheetClient(_credentials(), on_refresh=save, reload_credentials=reload)
    second = smartsheet.SmartsheetClient(_credentials(), on_refresh=save, reload_credentials=reload)
    assert await asyncio.gather(first.me(), second.me()) == [{"id": 123}, {"id": 123}]
    assert refreshes == 2


async def test_separate_clients_share_one_refresh_lease(monkeypatch):
    persisted = _credentials()
    refreshes = 0
    lease_held = False
    both_rejected = asyncio.Event()
    old_reads = 0

    async def answer(request):
        nonlocal refreshes, old_reads
        if request.url.path == "/2.0/token":
            refreshes += 1
            return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh"})
        if request.headers["Authorization"] == "Bearer old-access":
            old_reads += 1
            if old_reads == 2:
                both_rejected.set()
            await both_rejected.wait()
            return httpx.Response(401)
        return httpx.Response(200, json={"id": 123})

    async def save(data):
        nonlocal persisted
        persisted = data

    async def reload():
        return persisted

    async def acquire():
        nonlocal lease_held
        if lease_held:
            return None
        lease_held = True
        return "lease"

    async def release(token):
        nonlocal lease_held
        assert token == "lease"
        lease_held = False

    _transport(monkeypatch, answer)
    clients = [smartsheet.SmartsheetClient(
        _credentials(), on_refresh=save, reload_credentials=reload,
        acquire_refresh_lease=acquire, release_refresh_lease=release,
    ) for _ in range(2)]
    assert await asyncio.gather(*(client.me() for client in clients)) == [{"id": 123}] * 2
    assert refreshes == 1
    assert persisted.refresh_token == "new-refresh"


async def test_exhausted_429_is_a_distinct_temporary_error(monkeypatch):
    _transport(monkeypatch, lambda request: httpx.Response(429, headers={"Retry-After": "0"}))
    sleep = AsyncMock()
    monkeypatch.setattr(smartsheet.asyncio, "sleep", sleep)
    with pytest.raises(smartsheet.SmartsheetRateLimited):
        await smartsheet.SmartsheetClient(_credentials()).get("shares")
    assert sleep.await_count == 5


async def test_unavailable_company_app_is_transient_for_personal_grant():
    provider = SimpleNamespace(app_credentials=AsyncMock(return_value=None))
    integration = smartsheet.SmartsheetIntegration(
        SourceEnum.smartsheet, um_sdk=AsyncMock(), context=IntegrationContext(company_app=provider),
    )
    personal = OnboardingData(
        source=SourceEnum.smartsheet, integration_type=IntegrationTypeEnum.bot,
        api_key="personal-access", refresh_token="personal-refresh",
    )
    with pytest.raises(smartsheet.IntegrationError, match="company OAuth app is unavailable"):
        await integration.client(personal)


@pytest.mark.parametrize("provider_error,exception", [
    ("invalid_grant", CredentialExpired),
    ("invalid_client", AppCredentialExpired),
])
async def test_refresh_failure_identifies_who_can_repair_it(monkeypatch, provider_error, exception):
    def answer(request):
        if request.url.path == "/2.0/token":
            return httpx.Response(400, json={"error": provider_error})
        return httpx.Response(401)

    _transport(monkeypatch, answer)
    with pytest.raises(exception):
        await smartsheet.SmartsheetClient(_credentials()).me()


def _indexer(*, roots, indexed=None, versions=None):
    um = AsyncMock()
    store = SimpleNamespace(indexed_files=AsyncMock(return_value=indexed or {}))
    integration = smartsheet.SmartsheetIntegration(
        SourceEnum.smartsheet_archive, um_sdk=um, context=IntegrationContext(file_store=store)
    )
    integration.credential_id = "credential-1"

    async def credentials():
        integration.credentials = {"is_active": True}
        return _credentials().model_copy(update={"root_folders": roots})

    integration.get_credentials = credentials
    integration.load_sync_cursors = AsyncMock(return_value={"sheet_versions": versions or {}})
    return integration


def _sheet(rows, *, name="Budget"):
    return {
        "name": name, "totalRowCount": len(rows),
        "columns": [{"id": 7, "title": "Amount"}],
        "rows": [{"id": row_id, "rowNumber": index, "cells": [{"columnId": 7, "value": row_id}]}
                 for index, row_id in enumerate(rows, 1)],
    }


async def test_selected_sheet_is_indexed_in_pages_for_its_smartsheet_readers():
    integration = _indexer(roots=["123"])
    first = _sheet(range(1, 101))
    first["owner"] = "owner@example.com"
    first["totalRowCount"] = 101
    second = _sheet([101])
    client = SimpleNamespace(
        get=AsyncMock(side_effect=[{"version": 3}, {"version": 3}]),
        sheet_page=AsyncMock(side_effect=[first, second]),
        sheet_permissions=AsyncMock(return_value=[PermissionTokens.email("reader@example.com")]),
    )
    integration.client = AsyncMock(return_value=client)

    found, cursors = await integration.files_discovery()

    assert [item.reference for item in found] == ["sheets/123/pages/1", "sheets/123/pages/2"]
    assert all(item.change_kind == ChangeKind.ADDED for item in found)
    assert all(item.permissions == [PermissionTokens.email("reader@example.com")] for item in found)
    assert all(item.source_owner == "owner@example.com" for item in found)
    assert cursors == {"sheet_versions": {"123": 3}}
    assert client.sheet_page.await_count == 2


async def test_deselected_sheet_removes_its_indexed_pages():
    stored = {"sheets/123/pages/1": SimpleNamespace(content_hash="old", permissions=[PermissionTokens.email("reader@example.com")])}
    integration = _indexer(roots=[], indexed=stored, versions={"123": 3})
    integration.client = AsyncMock()

    found, cursors = await integration.files_discovery()

    assert [(item.reference, item.change_kind) for item in found] == [
        ("sheets/123/pages/1", ChangeKind.REMOVED)
    ]
    assert cursors == {"sheet_versions": {}}


async def test_sheet_access_loss_removes_stale_index():
    ref = "sheets/123/pages/1"
    stored = {ref: SimpleNamespace(content_hash="old", permissions=[PermissionTokens.email("reader@example.com")])}
    integration = _indexer(roots=["123"], indexed=stored, versions={"123": 3})
    integration.client = AsyncMock(return_value=SimpleNamespace(
        get=AsyncMock(side_effect=smartsheet.SheetUnavailable())
    ))

    found, cursors = await integration.files_discovery()

    assert [(item.reference, item.change_kind) for item in found] == [(ref, ChangeKind.REMOVED)]
    assert cursors == {"sheet_versions": {}}


async def test_unchecked_sheet_revokes_its_index_without_blocking_other_sheets():
    ref = "sheets/123/pages/1"
    stored = {ref: SimpleNamespace(content_hash="old", permissions=[PermissionTokens.email("reader@example.com")])}
    integration = _indexer(roots=["123", "456"], indexed=stored, versions={"123": 3})
    async def page(sheet_id, page_number):
        if sheet_id == "123":
            raise smartsheet.IntegrationError("Temporary provider failure")
        return _sheet([7419])
    client = SimpleNamespace(
        get=AsyncMock(return_value={"version": 4}),
        sheet_page=AsyncMock(side_effect=page),
        sheet_permissions=AsyncMock(return_value=[PermissionTokens.email("reader@example.com")]),
    )
    integration.client = AsyncMock(return_value=client)

    found, cursors = await integration.files_discovery()
    assert {(item.reference, item.change_kind) for item in found} == {
        (ref, ChangeKind.PERMISSIONS_CHANGED), ("sheets/456/pages/1", ChangeKind.ADDED),
    }
    assert next(item for item in found if item.reference == ref).permissions == [PermissionTokens.UNVERIFIED_SOURCE_ACL]
    assert cursors == {"sheet_versions": {"123": 3, "456": 4}}


async def test_share_lookup_failure_quarantines_old_readers():
    ref = "sheets/123/pages/1"
    stored = {ref: SimpleNamespace(
        content_hash="old", permissions=[PermissionTokens.email("former@example.com")], status="success"
    )}
    integration = _indexer(roots=["123"], indexed=stored, versions={"123": 3})
    client = SimpleNamespace(
        get=AsyncMock(return_value={"version": 3}),
        sheet_page=AsyncMock(return_value=_sheet([7419])),
        sheet_permissions=AsyncMock(side_effect=smartsheet.IntegrationError("Shares unavailable")),
    )
    integration.client = AsyncMock(return_value=client)

    found, cursors = await integration.files_discovery()

    assert [(item.reference, item.change_kind) for item in found] == [(ref, ChangeKind.PERMISSIONS_CHANGED)]
    assert found[0].permissions == [PermissionTokens.UNVERIFIED_SOURCE_ACL]
    assert cursors == {"sheet_versions": {"123": 3}}

    # The next successful ACL check restores readers without downloading or
    # embedding an unchanged page again.
    stored[ref].permissions = found[0].permissions
    integration.load_sync_cursors = AsyncMock(return_value=cursors)
    client.sheet_permissions = AsyncMock(return_value=[PermissionTokens.email("current@example.com")])
    restored, _ = await integration.files_discovery()
    assert [(item.reference, item.change_kind, item.permissions) for item in restored] == [
        (ref, ChangeKind.PERMISSIONS_CHANGED, [PermissionTokens.email("current@example.com")])
    ]


async def test_rate_limit_before_acl_verification_quarantines_old_pages():
    ref = "sheets/123/pages/1"
    stored = {ref: SimpleNamespace(
        content_hash="old", permissions=[PermissionTokens.email("reader@example.com")], status="success"
    )}
    integration = _indexer(roots=["123"], indexed=stored, versions={"123": 3})
    integration.client = AsyncMock(return_value=SimpleNamespace(
        get=AsyncMock(side_effect=smartsheet.SmartsheetRateLimited("429")),
    ))
    found, cursors = await integration.files_discovery()
    assert [(item.change_kind, item.permissions) for item in found] == [
        (ChangeKind.PERMISSIONS_CHANGED, [PermissionTokens.UNVERIFIED_SOURCE_ACL])
    ]
    assert cursors == {"sheet_versions": {"123": 3}}


@pytest.mark.parametrize("error", [CredentialExpired, AppCredentialExpired])
async def test_permission_lookup_rejected_grant_requires_reconnect(error):
    integration = _indexer(roots=["123"])
    integration.client = AsyncMock(return_value=SimpleNamespace(
        get=AsyncMock(return_value={"version": 3}),
        sheet_page=AsyncMock(return_value=_sheet([7419])),
        sheet_permissions=AsyncMock(side_effect=error("Reconnect Smartsheet", source="smartsheet")),
    ))

    with pytest.raises(error):
        await integration.files_discovery()


async def test_edit_during_sync_preserves_old_page_and_updates_its_acl():
    ref = "sheets/123/pages/1"
    stored = {ref: SimpleNamespace(
        content_hash="old", permissions=[PermissionTokens.email("former@example.com")], status="success"
    )}
    integration = _indexer(roots=["123"], indexed=stored, versions={"123": 3})
    client = SimpleNamespace(
        get=AsyncMock(side_effect=[{"version": 4}, {"version": 5}]),
        sheet_page=AsyncMock(return_value={**_sheet([7419]), "owner": "owner@example.com"}),
        sheet_permissions=AsyncMock(return_value=[PermissionTokens.email("new@example.com")]),
    )
    integration.client = AsyncMock(return_value=client)

    found, cursors = await integration.files_discovery()

    assert [(item.reference, item.change_kind) for item in found] == [
        (ref, ChangeKind.PERMISSIONS_CHANGED)
    ]
    assert found[0].permissions == [PermissionTokens.email("new@example.com")]
    assert cursors == {"sheet_versions": {"123": 3}}


async def test_failed_page_is_not_reingested_when_sheet_version_is_unchanged():
    ref = "sheets/123/pages/1"
    sheet = _sheet([7419])
    digest = hashlib.sha256(smartsheet._row_document(sheet).encode("utf-8")).hexdigest()
    stored = {ref: SimpleNamespace(
        content_hash=digest, permissions=[PermissionTokens.email("reader@example.com")], status="failed"
    )}
    integration = _indexer(roots=["123"], indexed=stored, versions={"123": 3})
    client = SimpleNamespace(
        get=AsyncMock(side_effect=[{"version": 3}, {"version": 3}]),
        sheet_page=AsyncMock(return_value=sheet),
        sheet_permissions=AsyncMock(return_value=[PermissionTokens.email("reader@example.com")]),
    )
    integration.client = AsyncMock(return_value=client)

    found, _ = await integration.files_discovery()

    assert found == []
    client.sheet_page.assert_awaited_once()


async def test_unchanged_successful_sheet_skips_page_download():
    ref = "sheets/123/pages/1"
    stored = {ref: SimpleNamespace(
        content_hash="old", permissions=[PermissionTokens.email("reader@example.com")], status="success"
    )}
    integration = _indexer(roots=["123"], indexed=stored, versions={"123": 3})
    client = SimpleNamespace(
        get=AsyncMock(return_value={"version": 3}),
        sheet_page=AsyncMock(return_value=_sheet([7419])),
        sheet_permissions=AsyncMock(return_value=[PermissionTokens.email("reader@example.com")]),
    )
    integration.client = AsyncMock(return_value=client)

    found, cursors = await integration.files_discovery()

    assert found == []
    assert cursors == {"sheet_versions": {"123": 3}}
    client.sheet_page.assert_awaited_once()


async def test_share_changes_update_acl_without_sheet_content_change():
    ref = "sheets/123/pages/1"
    stored = {ref: SimpleNamespace(
        content_hash="old", permissions=[PermissionTokens.email("former@example.com")], status="success"
    )}
    integration = _indexer(roots=["123"], indexed=stored, versions={"123": 3})
    client = SimpleNamespace(
        get=AsyncMock(return_value={"version": 3}),
        sheet_page=AsyncMock(return_value={**_sheet([7419]), "owner": "owner@example.com"}),
        sheet_permissions=AsyncMock(return_value=[PermissionTokens.email("new@example.com")]),
    )
    integration.client = AsyncMock(return_value=client)

    found, _ = await integration.files_discovery()

    assert [(item.reference, item.change_kind, item.permissions) for item in found] == [
        (ref, ChangeKind.PERMISSIONS_CHANGED, [PermissionTokens.email("new@example.com")])
    ]
    assert found[0].source_owner == "owner@example.com"


async def test_shares_include_direct_workspace_paginated_and_group_members():
    client = smartsheet.SmartsheetClient(_credentials())

    async def get(path, *, params=None):
        if path == "groups/9":
            return {"members": [{"email": "group@example.com"}]}
        if params.get("lastKey"):
            return {"items": [{"type": "GROUP", "groupId": 9}]}
        assert params["sharingInclude"] == "WORKSPACE"
        return {"items": [
            {"type": "USER", "email": "direct@example.com"},
            {"type": "USER", "email": "workspace@example.com"},
        ], "lastKey": "next"}

    client.get = AsyncMock(side_effect=get)
    permissions = await client.sheet_permissions("123", {"owner": "Owner@example.com"})

    assert permissions == sorted(PermissionTokens.email(email) for email in (
        "owner@example.com", "direct@example.com", "workspace@example.com", "group@example.com"
    ))
    assert client.get.await_count == 3


async def test_download_renders_column_names_and_rejects_unselected_sheet():
    integration = _indexer(roots=["123"])
    client = SimpleNamespace(sheet_page=AsyncMock(return_value=_sheet([7419])))
    integration.client = AsyncMock(return_value=client)

    document = await integration.get_files_from_path("sheets/123/pages/1")
    assert "Amount: 7419" in document.read().decode("utf-8")
    with pytest.raises(AccessDenied):
        await integration.get_files_from_path("sheets/456/pages/1")


async def test_sheet_browser_reads_every_page():
    integration = _indexer(roots=[])
    client = SimpleNamespace(get=AsyncMock(side_effect=[
        {"data": [{"id": 1, "name": "Zeta"}], "totalPages": 2},
        {"data": [{"id": 2, "name": "Alpha"}], "totalPages": 2},
    ]))
    integration.client = AsyncMock(return_value=client)

    nodes, truncated = await integration.list_tree()

    assert [(node.name, node.path) for node in nodes] == [("Alpha", "2"), ("Zeta", "1")]
    assert not truncated
    assert client.get.await_count == 2
