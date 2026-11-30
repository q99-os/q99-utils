from unittest.mock import AsyncMock

import httpx
import pytest

from q99_utils.enums import IntegrationTypeEnum, SourceEnum
from q99_utils.integrations.core import IntegrationContext
from q99_utils.integrations.core.exceptions import ResourceNotFound
from q99_utils.integrations.ports.files import IndexedFile
from q99_utils.integrations.sources.webex_archive import WebexArchiveIntegration, UNMAPPED
from q99_utils.integrations.sources.webex_client import WebexContentTooLarge, WebexContentUnscannable
from q99_utils.models import OnboardingData, PermissionTokens


def integration(known=None):
    store = AsyncMock()
    store.indexed_files.return_value = known or {}
    item = WebexArchiveIntegration(
        source=SourceEnum.webex_archive, um_sdk=AsyncMock(),
        context=IntegrationContext(file_store=store),
    )
    item.credential_id = "company-credential"
    item.load_sync_cursors = AsyncMock(return_value={})
    return item


def page(items, next_url=None):
    headers = {"Link": f'<{next_url}>; rel="next"'} if next_url else {}
    return httpx.Response(200, json={"items": items}, headers=headers)


@pytest.mark.asyncio
async def test_archive_uses_the_company_oauth_app_when_refreshing():
    provider = AsyncMock()
    provider.app_credentials.return_value = {
        "client_id": "current-app", "client_secret": "current-secret",
    }
    item = WebexArchiveIntegration(
        source=SourceEnum.webex_archive, um_sdk=AsyncMock(),
        context=IntegrationContext(company_app=provider),
    )
    saved = OnboardingData(
        source=SourceEnum.webex_archive,
        integration_type=IntegrationTypeEnum.file_system,
        api_key="org-token", refresh_token="org-refresh",
        client_id="old-app", client_secret="old-secret",
    )

    client = await item.client(saved)

    provider.app_credentials.assert_awaited_once_with("webex_oauth_app")
    assert (client.credentials.client_id, client.credentials.client_secret) == (
        "current-app", "current-secret",
    )


@pytest.mark.asyncio
async def test_connection_validates_refresh_pair_before_accepting_access_token():
    item = integration()
    client = AsyncMock()
    client._json.return_value = {"items": []}
    item.client = AsyncMock(return_value=client)

    await item.test_connection()

    client._refresh.assert_awaited_once()
    client._json.assert_awaited_once_with("/events", params={"max": 1})


@pytest.mark.asyncio
async def test_attachment_discovery_uses_room_membership_not_message_text():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([{
            "resource": "messages", "type": "created", "created": "2026-11-20T10:00:00Z",
            "data": {"id": "m1", "roomId": "r1", "text": "Do not index this text"},
        }]),
        page([{"personEmail": "alice@example.com"}, {"personEmail": "bob@example.com"}]),
    ]
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="inspection.pdf"',
        "content_length": "1024", "content_type": "application/pdf",
    }
    item.client = AsyncMock(return_value=client)
    found, cursor = await item.files_discovery()
    assert len(found) == 1
    assert found[0].name == "inspection.pdf"
    assert found[0].permissions == [
        PermissionTokens.email("alice@example.com"),
        PermissionTokens.email("bob@example.com"),
    ]
    assert "Do not index this text" not in found[0].model_dump_json()
    assert "webex_events_from" in cursor


@pytest.mark.asyncio
async def test_event_file_links_are_checked_against_current_message():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([{
            "resource": "messages", "type": "created",
            "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/f1"]},
        }]),
        page([{"personEmail": "alice@example.com"}]),
    ]
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="report.pdf"',
        "content_length": "50", "content_type": "application/pdf",
    }
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    item.client = AsyncMock(return_value=client)

    found, _ = await item.files_discovery()

    assert [file.name for file in found] == ["report.pdf"]
    client._json.assert_awaited_once_with("/messages/m1")


@pytest.mark.asyncio
async def test_older_creation_event_cannot_restore_a_removed_attachment():
    item = integration()
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created",
        "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/old"]},
    }])
    client._json.return_value = {"files": []}
    item.client = AsyncMock(return_value=client)

    found, _ = await item.files_discovery()

    assert found == []
    client.file_details.assert_not_awaited()


@pytest.mark.asyncio
async def test_message_edit_removes_detached_file_and_discovers_new_attachment():
    new_url = "https://webexapis.com/v1/contents/new"
    old_ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({old_ref: IndexedFile(None, None, [PermissionTokens.email("alice@example.com")])})
    client = AsyncMock()
    client._request.side_effect = [
        page([{"resource": "messages", "type": "updated", "data": {"id": "m1", "roomId": "r1"}}]),
        page([{"personEmail": "alice@example.com"}]),
    ]
    client._json.return_value = {"files": [new_url]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="new.pdf"',
        "content_length": "50", "content_type": "application/pdf",
    }
    item.client = AsyncMock(return_value=client)

    found, _ = await item.files_discovery()

    assert {(change.reference, change.change_kind) for change in found} == {
        (old_ref, "removed"),
        ("room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fnew", "added"),
    }
    client._json.assert_awaited_once_with("/messages/m1")


@pytest.mark.asyncio
async def test_message_edit_with_missing_files_does_not_delete_known_attachment():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    client = AsyncMock()
    client._request.side_effect = [
        page([{"resource": "messages", "type": "updated", "data": {"id": "m1", "roomId": "r1"}}]),
        page([]),
    ]
    client._json.return_value = {}
    item.client = AsyncMock(return_value=client)

    found, _ = await item.files_discovery()

    assert found == []


@pytest.mark.asyncio
async def test_gone_attachment_and_transcript_do_not_block_event_checkpoint():
    item = integration()
    client = AsyncMock()
    client._request.return_value = page([
        {
            "resource": "messages", "type": "created",
            "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/gone"]},
        },
        {
            "resource": "meetingTranscripts", "type": "created",
            "data": {"id": "t1", "meetingId": "meeting1", "hostEmail": "host@example.com"},
        },
    ])
    client.file_details.side_effect = ResourceNotFound("Gone")
    client.download.side_effect = ResourceNotFound("Gone")
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/gone"]}
    item.client = AsyncMock(return_value=client)

    found, cursor = await item.files_discovery()

    assert found == []
    assert "webex_events_from" in cursor
    assert "webex_events_next" not in cursor
    assert cursor["webex_skipped"] == {"unavailable": 2}


@pytest.mark.asyncio
async def test_oversized_transcript_does_not_block_later_events():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([
            {"resource": "meetingTranscripts", "type": "created",
             "data": {"id": "large", "meetingId": "meeting1", "hostEmail": "host@example.com"}},
            {"resource": "messages", "type": "created",
             "data": {"id": "m1", "roomId": "r1"}},
        ]),
        page([{"personEmail": "reader@example.com"}]),
    ]
    client.download.side_effect = WebexContentTooLarge("Webex content exceeds the indexing limit.")
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="report.pdf"',
        "content_length": "50", "content_type": "application/pdf",
    }
    item.client = AsyncMock(return_value=client)

    found, cursor = await item.files_discovery()

    assert [file.name for file in found] == ["report.pdf"]
    assert "webex_events_from" in cursor
    assert cursor["webex_skipped"] == {"oversized": 1}


@pytest.mark.asyncio
async def test_unscannable_attachment_does_not_block_other_files():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([{"resource": "messages", "type": "created",
               "data": {"id": "m1", "roomId": "r1"}}]),
        page([{"personEmail": "reader@example.com"}]),
    ]
    client._json.return_value = {"files": [
        "https://webexapis.com/v1/contents/unscannable",
        "https://webexapis.com/v1/contents/report",
    ]}
    client.file_details.side_effect = [
        WebexContentUnscannable("Webex cannot scan this content."),
        {"content_disposition": 'attachment; filename="report.pdf"',
         "content_length": "50", "content_type": "application/pdf"},
    ]
    item.client = AsyncMock(return_value=client)

    found, cursor = await item.files_discovery()

    assert [file.name for file in found] == ["report.pdf"]
    assert "webex_events_from" in cursor
    assert cursor["webex_skipped"] == {"unavailable": 1}


@pytest.mark.asyncio
async def test_unsupported_attachment_is_counted_without_indexing():
    item = integration()
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created",
        "data": {"id": "m1", "roomId": "r1"},
    }])
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/image"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="photo.png"',
        "content_length": "50", "content_type": "image/png",
    }
    item.client = AsyncMock(return_value=client)

    found, cursor = await item.files_discovery()

    assert found == []
    assert cursor["webex_skipped"] == {"unsupported_format": 1}


@pytest.mark.asyncio
async def test_missing_membership_fails_closed():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([{"resource": "messages", "type": "created", "data": {"id": "m1", "roomId": "r1"}}]),
        page([]),
    ]
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="a.pdf"', "content_length": "50",
    }
    item.client = AsyncMock(return_value=client)
    found, _ = await item.files_discovery()
    assert found[0].permissions == [UNMAPPED]


@pytest.mark.asyncio
async def test_membership_removal_updates_permissions_without_waiting_for_its_event():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Ff1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("alice@example.com")])})
    client = AsyncMock()
    client._request.side_effect = [
        page([]),
        page([]),
    ]
    item.client = AsyncMock(return_value=client)
    found, _ = await item.files_discovery()
    assert len(found) == 1
    assert found[0].change_kind == "permissions_changed"
    assert found[0].permissions == [UNMAPPED]


@pytest.mark.asyncio
async def test_transcript_is_host_only_and_noise_is_cleaned():
    item = integration()
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "meetingTranscripts", "type": "created", "created": "2026-11-20T10:00:00Z",
        "data": {"id": "t1", "meetingId": "meeting1", "hostEmail": "Host@Example.com"},
    }])
    client.download.return_value = b"WEBVTT\n\nAlice: We approved the inspection plan.\nAlice: We approved the inspection plan.\nBob: I will send the report tomorrow."
    item.client = AsyncMock(return_value=client)
    found, _ = await item.files_discovery()
    assert len(found) == 1
    assert found[0].permissions == ["email:host@example.com"]
    assert found[0].mime_type == "text/plain"
    client.download.assert_awaited_once_with(
        "https://webexapis.com/v1/meetingTranscripts/t1/download?meetingId=meeting1&format=txt",
        5 * 1024 * 1024,
    )


@pytest.mark.asyncio
async def test_paginated_window_keeps_next_link_for_later_run():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([], "https://webexapis.com/v1/events?after=page2"),
        page([], "https://webexapis.com/v1/events?after=page3"),
    ]
    item.client = AsyncMock(return_value=client)
    _, cursor = await item.files_discovery()
    assert cursor["webex_events_next"] == "https://webexapis.com/v1/events?after=page3"
    assert cursor["webex_events_to"]


@pytest.mark.asyncio
async def test_skipped_counts_continue_across_partial_window():
    item = integration()
    item.load_sync_cursors = AsyncMock(return_value={
        "webex_events_next": "https://webexapis.com/v1/events?after=page3",
        "webex_events_from": "2026-11-01T00:00:00Z",
        "webex_events_to": "2026-11-20T00:00:00Z",
        "webex_skipped": {"unavailable": 2},
    })
    client = AsyncMock()
    client._request.return_value = page([])
    item.client = AsyncMock(return_value=client)

    _, cursor = await item.files_discovery()

    assert "webex_events_next" not in cursor
    assert cursor["webex_skipped"] == {"unavailable": 2}


@pytest.mark.asyncio
async def test_deleted_message_stays_suppressed_across_partial_windows():
    item = integration()
    item.load_sync_cursors = AsyncMock(return_value={
        "webex_events_next": "https://webexapis.com/v1/events?after=page3",
        "webex_events_from": "2026-11-01T00:00:00Z",
        "webex_events_to": "2026-11-20T00:00:00Z",
        "webex_deleted_messages": ["room/r1/message/m1/attachment/"],
    })
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created",
        "data": {"id": "m1", "roomId": "r1"},
    }])
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="a.pdf"', "content_length": "50",
    }
    item.client = AsyncMock(return_value=client)
    found, cursor = await item.files_discovery()
    assert found == []
    assert "webex_deleted_messages" not in cursor
