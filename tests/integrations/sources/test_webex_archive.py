import hashlib
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from q99_utils.enums import IntegrationTypeEnum, SourceEnum
from q99_utils.integrations.core import IntegrationContext
from q99_utils.integrations.discovery import ChangeKind
from q99_utils.integrations.core.exceptions import AccessDenied, IntegrationError, ResourceNotFound
from q99_utils.integrations.ports.files import IndexedFile
from q99_utils.integrations.sources.webex_archive import WebexArchiveIntegration, UNMAPPED, _date
from q99_utils.integrations.sources.webex_client import WebexClient, WebexContentTooLarge, WebexContentUnscannable
from q99_utils.models import OnboardingData, PermissionTokens


def integration(known=None):
    store = AsyncMock()
    store.indexed_files.return_value = known or {}
    item = WebexArchiveIntegration(
        source=SourceEnum.webex_archive, um_sdk=AsyncMock(),
        context=IntegrationContext(file_store=store),
    )
    item.credential_id = "company-credential"
    item.get_credentials = AsyncMock(return_value=OnboardingData(
        source=SourceEnum.webex_archive,
        integration_type=IntegrationTypeEnum.file_system,
        root_folders=["room", "meeting"],
    ))
    item.load_sync_cursors = AsyncMock(return_value={})
    return item


def page(items, next_url=None):
    # Existing fixtures describe group spaces unless a test names a direct room.
    items = [
        {**item, "data": {"roomType": "group", **item["data"]}}
        if item.get("resource") == "messages" and item.get("type") == "created" and isinstance(item.get("data"), dict)
        else item for item in items
    ]
    headers = {"Link": f'<{next_url}>; rel="next"'} if next_url else {}
    return httpx.Response(200, json={"items": items}, headers=headers)


def attach_client(item, client, *, preserve_pages=False):
    if not preserve_pages:
        responses = (list(client._request.side_effect) if client._request.side_effect is not None
                     else [client._request.return_value])
        event_response = responses[0]
        membership_response = responses[1] if len(responses) > 1 else page([])

        async def request(path, *, params=None, absolute_url=None, **kwargs):
            if path == "/memberships":
                if isinstance(membership_response, Exception):
                    raise membership_response
                return membership_response
            if path == "/events":
                events = event_response.json()["items"]
                return page([event for event in events if
                             event.get("resource") == params["resource"] and
                             event.get("type") == params["type"]])
            return event_response

        client._request = AsyncMock(side_effect=request)
    item.client = AsyncMock(return_value=client)


@pytest.mark.asyncio
async def test_archive_tree_groups_recent_spaces_and_meetings():
    item = integration()
    client = AsyncMock()

    async def request(path, *, params=None, absolute_url=None):
        if path == "/meetingTranscripts":
            return page([])
        if params["resource"] == "messages":
            return page([{
                "resource": "messages", "type": "created",
                "data": {"roomId": "space-1", "files": ["https://webexapis.com/v1/contents/one"]},
            }])
        return page([{
            "resource": "meetingTranscripts", "type": "created",
            "created": "2026-12-20T15:00:00Z",
            "data": {"meetingId": "meeting-1", "hostEmail": "host@example.com"},
        }])

    client._request.side_effect = request
    client._json.side_effect = lambda path: (
        {"title": "Operations", "type": "group"} if path.startswith("/rooms/") else
        {"title": "Weekly review", "start": "2026-12-20T14:00:00Z", "hostEmail": "host@example.com"}
    )
    item.client = AsyncMock(return_value=client)

    groups, _ = await item.list_tree()
    spaces, _ = await item.list_tree("room")
    meetings, _ = await item.list_tree("meeting")

    assert [group.path for group in groups] == ["room", "meeting"]
    assert [(space.path, space.name) for space in spaces] == [("room/space-1", "Operations")]
    assert [(meeting.path, meeting.name) for meeting in meetings] == [
        ("meeting/meeting-1", "Weekly review · 2026-12-20 · host@example.com"),
    ]


@pytest.mark.asyncio
async def test_archive_tree_can_continue_past_twenty_event_pages():
    item = integration()
    client = AsyncMock()
    pages = 0

    async def request(path, *, params=None, absolute_url=None):
        nonlocal pages
        pages += 1
        if pages <= 20:
            return page([{
                "resource": "messages", "type": "created",
                "data": {"roomId": f"text-only-{pages}", "text": "No attachment"},
            }], f"https://webexapis.com/v1/events?after={pages}")
        return page([{
            "resource": "messages", "type": "created",
            "data": {"roomId": "space-with-files", "files": ["https://webexapis.com/v1/contents/file"]},
        }])

    client._request.side_effect = request
    client._json.return_value = {"title": "Files", "type": "group"}
    item.client = AsyncMock(return_value=client)

    first, cursor = await item.list_tree_page("room")
    second, end = await item.list_tree_page("room", cursor)

    assert first == []
    assert cursor == "https://webexapis.com/v1/events?after=20"
    assert [(node.path, node.name) for node in second] == [("room/space-with-files", "Files")]
    assert end is None
    assert pages == 21


@pytest.mark.asyncio
async def test_transcript_catalog_discovers_meeting_without_compliance_event():
    item = integration()
    client = AsyncMock()
    started = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    transcript = {
        "id": "transcript-1", "meetingId": "meeting-1", "siteUrl": "example.webex.com",
        "startTime": started, "status": "available", "meetingTopic": "Weekly review",
    }
    requested_windows = []

    async def request(path, *, params=None, absolute_url=None):
        if path == "/events":
            return page([])
        if path == "/meetingTranscripts":
            return page([transcript])
        if path == "/admin/meetingTranscripts":
            requested_windows.append(params)
            return page([transcript])
        raise AssertionError(f"Unexpected Webex request: {path or absolute_url}")

    client._request.side_effect = request
    client._json.return_value = {
        "hostEmail": "host@example.com", "title": "Weekly review", "start": started,
    }
    client.download.return_value = b"The team agreed to review the customer migration plan next week."
    item.client = AsyncMock(return_value=client)

    meetings, _ = await item.list_tree("meeting")
    changes, _ = await item.files_discovery()

    assert [node.path for node in meetings] == ["meeting/meeting-1"]
    assert [(change.reference, change.permissions) for change in changes] == [
        ("meeting/meeting-1/transcript/transcript-1", [PermissionTokens.email("host@example.com")]),
    ]
    assert changes[0].name == "Webex transcript - Weekly review.txt"
    assert requested_windows
    assert all(window["siteUrl"] == "example.webex.com" for window in requested_windows)
    assert all((_date(window["to"]) - _date(window["from"])) <= 30 * 86400
               for window in requested_windows)


@pytest.mark.asyncio
async def test_deleted_organizational_transcript_is_removed_without_downloading():
    ref = "meeting/meeting-1/transcript/transcript-1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    client = AsyncMock()
    client.credentials.site_name = "example.webex.com"
    started = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def request(path, *, params=None, absolute_url=None):
        if path == "/events" and params["resource"] == "meetingTranscripts":
            return page([{
                "resource": "meetingTranscripts", "type": "created",
                "data": {"id": "transcript-1", "meetingId": "meeting-1", "hostEmail": "other@example.com"},
            }])
        if path in {"/events", "/meetingTranscripts"}:
            return page([])
        if path == "/admin/meetingTranscripts":
            return page([{
                "id": "transcript-1", "meetingId": "meeting-1", "startTime": started,
                "status": "deleted",
            }])
        raise AssertionError(path or absolute_url)

    client._request.side_effect = request
    item.client = AsyncMock(return_value=client)

    meetings, _ = await item.list_tree("meeting")
    changes, _ = await item.files_discovery()

    assert meetings == []
    assert [(change.reference, change.change_kind) for change in changes] == [(ref, ChangeKind.REMOVED)]
    client.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_selection_removes_known_files_without_provider_calls():
    ref = "room/r1/message/m1/attachment/file"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    item.get_credentials.return_value.root_folders = []
    item.client = AsyncMock(side_effect=AssertionError("Webex must not be called"))

    changes, cursor = await item.files_discovery()

    assert [(change.reference, change.change_kind) for change in changes] == [(ref, ChangeKind.REMOVED)]
    assert cursor == {}
    item.client.assert_not_awaited()


@pytest.mark.asyncio
async def test_configured_site_discovers_other_hosts_transcripts():
    item = integration()
    client = AsyncMock()
    client.credentials.site_name = "example.webex.com"
    started = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    async def request(path, *, params=None, absolute_url=None):
        if path == "/meetingTranscripts":
            return page([])  # The Compliance Officer did not host this meeting.
        if path == "/admin/meetingTranscripts":
            assert params["siteUrl"] == "example.webex.com"
            return page([{
                "id": "transcript-2", "meetingId": "meeting-2", "startTime": started,
                "status": "available",
            }])
        raise AssertionError(path or absolute_url)

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "other-host@example.com"}
    client.download.return_value = b"The team agreed to review the customer migration plan next week."
    item.client = AsyncMock(return_value=client)

    catalog = await item._transcript_catalog(client, datetime.now(timezone.utc))
    assert [(event["data"]["meetingId"], event["data"]["id"]) for event in catalog] == [
        ("meeting-2", "transcript-2"),
    ]


@pytest.mark.asyncio
async def test_direct_messages_are_not_offered_or_indexed_with_all_spaces_selected():
    item = integration()
    client = AsyncMock()
    direct = {
        "resource": "messages", "type": "created",
        "data": {"id": "dm-1", "roomId": "direct-1", "roomType": "direct",
                 "files": ["https://webexapis.com/v1/contents/private"]},
    }
    client._request.return_value = page([direct])
    attach_client(item, client)

    spaces, _ = await item.list_tree("room")
    found, _ = await item.files_discovery()

    assert spaces == []
    assert found == []
    client.file_details.assert_not_awaited()
    client._json.assert_not_awaited()


@pytest.mark.asyncio
async def test_previously_indexed_direct_message_is_removed_on_next_sync():
    ref = "room/direct-1/message/dm-1/attachment/private"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("alice@example.com")])})
    client = AsyncMock()
    client._request.return_value = page([])
    client._json.return_value = {"type": "direct"}
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [(entry.reference, entry.change_kind) for entry in found] == [(ref, "removed")]
    client._json.assert_awaited_once_with("/rooms/direct-1")
    client.file_details.assert_not_awaited()


@pytest.mark.asyncio
async def test_deselected_content_is_removed_but_older_selected_content_remains():
    now = datetime.now(timezone.utc)
    known = {
        "room/old/message/one/attachment/file": IndexedFile(int((now - timedelta(days=120)).timestamp()), None, []),
        "room/other/message/two/attachment/file": IndexedFile(int(now.timestamp()), None, []),
    }
    item = integration(known)
    item.get_credentials.return_value.root_folders = ["room/old"]
    client = AsyncMock()
    client._request.return_value = page([])
    client._json.side_effect = lambda path: (
        {"type": "group"} if path.startswith("/rooms/") else {"id": "one", "files": ["file"]}
    )
    attach_client(item, client)

    changes, _ = await item.files_discovery()

    assert {change.reference for change in changes if change.change_kind == "removed"} == {
        "room/other/message/two/attachment/file",
    }
    assert not any(
        change.reference == "room/old/message/one/attachment/file" and change.change_kind == ChangeKind.REMOVED
        for change in changes
    )


@pytest.mark.asyncio
async def test_unselected_event_never_downloads_content():
    item = integration()
    item.get_credentials.return_value.root_folders = ["room/allowed"]
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created",
        "data": {"id": "message-1", "roomId": "blocked", "files": ["https://webexapis.com/v1/contents/one"]},
    }])
    attach_client(item, client)

    changes, _ = await item.files_discovery()

    assert changes == []
    client._json.assert_not_awaited()


@pytest.mark.asyncio
async def test_archive_uses_webex_service_credentials():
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
    attach_client(item, client)

    await item.test_connection()

    client._refresh.assert_awaited_once()
    client._json.assert_awaited_once_with("/events", params={"max": 1})


@pytest.mark.asyncio
async def test_connection_test_refreshes_with_webex_service_secret(monkeypatch):
    provider = AsyncMock()
    provider.app_credentials.return_value = {"client_id": "current-app", "client_secret": "current-secret"}
    item = WebexArchiveIntegration(
        source=SourceEnum.webex_archive, um_sdk=AsyncMock(),
        context=IntegrationContext(company_app=provider),
    )
    data = OnboardingData(
        source=SourceEnum.webex_archive, integration_type=IntegrationTypeEnum.file_system,
        api_key="old-access", refresh_token="old-refresh",
        client_id="old-app", client_secret="old-secret",
    )
    real_client = httpx.AsyncClient

    def respond(request):
        if request.url.path == "/v1/access_token":
            assert b"current-secret" in request.content
            return httpx.Response(200, json={"access_token": "new-access", "refresh_token": "new-refresh"})
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(
        "q99_utils.integrations.sources.webex_client.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    await item.test_connection(data)

    assert (data.api_key, data.refresh_token) == ("new-access", "new-refresh")
    provider.app_credentials.assert_awaited_once_with("webex_oauth_app")


@pytest.mark.asyncio
async def test_connection_test_saves_the_final_pair_after_a_second_refresh(monkeypatch):
    provider = AsyncMock()
    provider.app_credentials.return_value = {"client_id": "app", "client_secret": "secret"}
    item = WebexArchiveIntegration(
        source=SourceEnum.webex_archive, um_sdk=AsyncMock(),
        context=IntegrationContext(company_app=provider),
    )
    data = OnboardingData(
        source=SourceEnum.webex_archive, integration_type=IntegrationTypeEnum.file_system,
        api_key="old", refresh_token="old-refresh",
        client_id="app", client_secret="secret",
    )
    real_client = httpx.AsyncClient
    refreshes = 0

    def respond(request):
        nonlocal refreshes
        if request.url.path == "/v1/access_token":
            refreshes += 1
            return httpx.Response(200, json={
                "access_token": f"access-{refreshes}", "refresh_token": f"refresh-{refreshes}",
            })
        if request.headers["Authorization"] == "Bearer access-1":
            return httpx.Response(401)
        return httpx.Response(200, json={"items": []})

    monkeypatch.setattr(
        "q99_utils.integrations.sources.webex_client.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    await item.test_connection(data)

    assert refreshes == 2
    assert (data.api_key, data.refresh_token) == ("access-2", "refresh-2")


@pytest.mark.asyncio
async def test_discovery_reads_events_message_file_and_membership_over_http(monkeypatch):
    item = integration()
    file_url = "https://webexapis.com/v1/contents/f1"
    calls = []

    def respond(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/v1/events":
            params = request.url.params
            if params.get("resource") == "messages" and params.get("type") == "created":
                return page([{
                    "resource": "messages", "type": "created", "created": "2026-11-20T10:00:00Z",
                    "data": {"id": "m1", "roomId": "r1", "files": [file_url]},
                }])
            return page([])
        if request.url.path == "/v1/meetingTranscripts":
            return page([])
        if request.url.path == "/v1/messages/m1":
            return httpx.Response(200, json={"files": [file_url]})
        if request.url.path == "/v1/contents/f1" and request.method == "HEAD":
            return httpx.Response(200, headers={
                "Content-Disposition": 'attachment; filename="inspection.pdf"',
                "Content-Length": "1024", "Content-Type": "application/pdf",
            })
        if request.url.path == "/v1/memberships":
            return page([{"personEmail": "alice@example.com"}])
        raise AssertionError(f"Unexpected Webex request: {request.method} {request.url}")

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        "q99_utils.integrations.sources.webex_client.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    item.client = AsyncMock(return_value=WebexClient(OnboardingData(
        source=SourceEnum.webex_archive, integration_type=IntegrationTypeEnum.file_system,
        api_key="company-token", refresh_token="refresh", client_id="app", client_secret="secret",
    )))

    files, cursor = await item.files_discovery()

    assert [(file.name, file.permissions) for file in files] == [
        ("inspection.pdf", [PermissionTokens.email("alice@example.com")]),
    ]
    assert cursor["webex_events_from"]
    assert calls.count(("GET", "/v1/events")) == 3
    assert ("GET", "/v1/messages/m1") in calls
    assert ("HEAD", "/v1/contents/f1") in calls
    assert ("GET", "/v1/memberships") in calls


@pytest.mark.asyncio
async def test_attachment_discovery_uses_room_membership_not_message_text():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([{
            "resource": "messages", "type": "created", "created": "2026-11-20T10:00:00Z",
            "data": {"id": "m1", "roomId": "r1", "text": "Do not index this text", "files": ["https://webexapis.com/v1/contents/f1"]},
        }]),
        page([{"personEmail": "alice@example.com"}, {"personEmail": "bob@example.com"}]),
    ]
    client._json.return_value = {
        "files": ["https://webexapis.com/v1/contents/f1"], "personEmail": "Sender@Example.com",
    }
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="inspection.pdf"',
        "content_length": "1024", "content_type": "application/pdf",
    }
    attach_client(item, client)
    found, cursor = await item.files_discovery()
    assert len(found) == 1
    assert found[0].name == "inspection.pdf"
    assert found[0].source_owner == "sender@example.com"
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
    attach_client(item, client)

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
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert found == []
    client.file_details.assert_not_awaited()


@pytest.mark.asyncio
async def test_text_only_message_edit_keeps_attachment_when_message_still_lists_it():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    client = AsyncMock()
    client._request.side_effect = [page([
        {"resource": "messages", "type": "updated", "data": {"id": "m1", "roomId": "r1"}},
    ]), page([])]
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": "m1", "files": ["https://webexapis.com/v1/contents/old"],
    })
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert found == []
    assert [call.args[0] for call in client._json.await_args_list] == ["/rooms/r1", "/messages/m1"]


@pytest.mark.asyncio
async def test_missing_deletion_event_does_not_leave_an_attachment_indexed():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    client = AsyncMock()
    client._request.return_value = page([])
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": "m1", "files": [],
    })
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [(file.reference, file.change_kind) for file in found] == [(ref, "removed")]


@pytest.mark.asyncio
async def test_missing_message_retires_its_indexed_attachment():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    client = AsyncMock()
    client._request.return_value = page([])

    async def message_or_room(path):
        if path.startswith("/rooms/"):
            return {"type": "group"}
        raise ResourceNotFound("Gone")

    client._json.side_effect = message_or_room
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [(file.reference, file.change_kind) for file in found] == [(ref, "removed")]


@pytest.mark.asyncio
@pytest.mark.parametrize("denied_path", ["/rooms/", "/messages/"])
async def test_denied_reconciliation_suspends_indexed_attachment(denied_path):
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("former@example.com")])})
    client = AsyncMock()
    client._request.return_value = page([])

    async def message_or_room(path):
        if path.startswith(denied_path):
            raise AccessDenied("No access")
        return {"type": "group"} if path.startswith("/rooms/") else {"id": "m1", "files": []}

    client._json.side_effect = message_or_room
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [(file.reference, file.change_kind, file.permissions, file.access_unverified) for file in found] == [
        (ref, ChangeKind.PERMISSIONS_CHANGED, [UNMAPPED], True),
    ]


@pytest.mark.asyncio
async def test_denied_new_room_keeps_creation_event_pending():
    item = integration()
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created",
        "data": {"id": "m1", "roomId": "r1", "roomType": "unknown", "files": ["file"]},
    }])
    client._json.side_effect = AccessDenied("Room denied")
    attach_client(item, client)

    found, checkpoint = await item.files_discovery()

    assert found == []
    assert "message:r1:m1" in checkpoint["webex_pending_events"]


@pytest.mark.asyncio
async def test_denied_creation_event_also_suspends_known_attachments_in_that_room():
    ref = "room/r1/message/older/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("former@example.com")])})
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created",
        "data": {"id": "newer", "roomId": "r1", "roomType": "unknown", "files": ["file"]},
    }])
    client._json.side_effect = AccessDenied("Room denied")
    attach_client(item, client)

    found, checkpoint = await item.files_discovery()

    assert [(file.reference, file.permissions, file.access_unverified) for file in found] == [
        (ref, [UNMAPPED], True),
    ]
    assert "message:r1:newer" in checkpoint["webex_pending_events"]


@pytest.mark.asyncio
async def test_new_attachment_on_an_existing_message_is_discovered():
    old_url = "https://webexapis.com/v1/contents/old"
    new_url = "https://webexapis.com/v1/contents/new"
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    now = datetime.now(timezone.utc)
    item = integration({ref: IndexedFile(int(now.timestamp()), None, [UNMAPPED])})
    client = AsyncMock()
    client._request.return_value = page([])
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": "m1", "created": now.isoformat(), "files": [old_url, new_url],
    })
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="new.txt"',
        "content_length": "8", "content_type": "text/plain",
    }
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [(file.name, file.change_kind) for file in found] == [("new.txt", "added")]
    client.file_details.assert_awaited_once_with(new_url)


@pytest.mark.asyncio
async def test_event_and_recheck_do_not_add_the_same_attachment_twice():
    old_url = "https://webexapis.com/v1/contents/old"
    new_url = "https://webexapis.com/v1/contents/new"
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    now = datetime.now(timezone.utc)
    item = integration({ref: IndexedFile(int(now.timestamp()), None, [UNMAPPED])})
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created", "created": now.isoformat(),
        "data": {"id": "m1", "roomId": "r1", "files": [old_url, new_url]},
    }])
    client._json.return_value = {"id": "m1", "created": now.isoformat(), "files": [old_url, new_url]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="new.txt"',
        "content_length": "8", "content_type": "text/plain",
    }
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [(file.name, file.change_kind) for file in found] == [("new.txt", "added")]
    client.file_details.assert_awaited_once_with(new_url)


@pytest.mark.asyncio
async def test_temporary_message_failure_does_not_confirm_a_deletion():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    client = AsyncMock()
    client._request.return_value = page([])

    async def message_or_room(path):
        if path.startswith("/rooms/"):
            return {"type": "group"}
        raise IntegrationError("Temporary Webex failure")

    client._json.side_effect = message_or_room
    attach_client(item, client)

    with pytest.raises(IntegrationError, match="Temporary Webex failure"):
        await item.files_discovery()


@pytest.mark.asyncio
async def test_invalid_message_response_cannot_delete_indexed_attachments():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    client = AsyncMock()
    client._request.return_value = page([])
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": "wrong-message", "files": [],
    })
    attach_client(item, client)

    with pytest.raises(IntegrationError, match="invalid message"):
        await item.files_discovery()


@pytest.mark.asyncio
async def test_attachment_rechecks_rotate_in_bounded_batches(monkeypatch):
    monkeypatch.setattr("q99_utils.integrations.sources.webex_archive.MAX_ATTACHMENT_RECHECKS", 1)
    urls = [f"https://webexapis.com/v1/contents/{number}" for number in (1, 2)]
    refs = [f"room/r1/message/m{number}/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2F{number}"
            for number in (1, 2)]
    item = integration({ref: IndexedFile(None, None, [UNMAPPED]) for ref in refs})
    client = AsyncMock()
    client._request.return_value = page([])
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": path.rsplit("/", 1)[-1], "files": [urls[int(path[-1]) - 1]],
    })
    attach_client(item, client)

    first, cursor = await item.files_discovery()
    assert first == []
    assert cursor["webex_attachment_recheck_after"] == refs[0]
    assert sum(call.args[0].startswith("/messages/") for call in client._json.await_args_list) == 1

    item.load_sync_cursors.return_value = cursor
    second, cursor = await item.files_discovery()
    assert second == []
    assert "webex_attachment_recheck_after" not in cursor
    assert sum(call.args[0].startswith("/messages/") for call in client._json.await_args_list) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [ResourceNotFound("Gone"), AccessDenied("Forbidden")])
async def test_unavailable_attachment_and_transcript_do_not_block_event_checkpoint(error):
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
    client.file_details.side_effect = error
    client.download.side_effect = error
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/gone"]}
    attach_client(item, client)

    found, cursor = await item.files_discovery()

    assert found == []
    assert "webex_events_from" in cursor
    assert "webex_events_next" not in cursor
    assert cursor["webex_skipped"] == {"unavailable": 2}
    assert set(cursor["webex_pending_events"]) == {
        "message:r1:m1", "transcript:meeting1:t1",
    }


@pytest.mark.asyncio
async def test_unavailable_attachment_is_retried_after_the_event_checkpoint():
    item = integration()
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "messages", "type": "created",
        "created": datetime.now(timezone.utc).isoformat(),
        "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/f1"]},
    }])
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.side_effect = ResourceNotFound("temporarily unavailable")
    attach_client(item, client)

    first, cursor = await item.files_discovery()
    assert first == []
    assert "message:r1:m1" in cursor["webex_pending_events"]

    item.load_sync_cursors.return_value = cursor
    client._request = AsyncMock(return_value=page([]))
    client.file_details.side_effect = None
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="report.pdf"',
        "content_length": "50", "content_type": "application/pdf",
    }
    attach_client(item, client)
    second, cursor = await item.files_discovery()
    assert [file.name for file in second] == ["report.pdf"]
    assert "webex_pending_events" not in cursor


@pytest.mark.asyncio
async def test_oversized_transcript_does_not_block_later_events():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([
            {"resource": "meetingTranscripts", "type": "created",
             "data": {"id": "large", "meetingId": "meeting1", "hostEmail": "host@example.com"}},
            {"resource": "messages", "type": "created",
             "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/f1"]}},
        ]),
        page([{"personEmail": "reader@example.com"}]),
    ]
    client.download.side_effect = WebexContentTooLarge("Webex content exceeds the indexing limit.")
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="report.pdf"',
        "content_length": "50", "content_type": "application/pdf",
    }
    attach_client(item, client)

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
               "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/report"]}}]),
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
    attach_client(item, client)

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
        "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/image"]},
    }])
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/image"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="photo.png"',
        "content_length": "50", "content_type": "image/png",
    }
    attach_client(item, client)

    found, cursor = await item.files_discovery()

    assert found == []
    assert cursor["webex_skipped"] == {"unsupported_format": 1}


@pytest.mark.asyncio
async def test_missing_membership_fails_closed():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([{"resource": "messages", "type": "created", "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/f1"]}}]),
        page([]),
    ]
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="a.pdf"', "content_length": "50",
    }
    attach_client(item, client)
    found, _ = await item.files_discovery()
    assert found[0].permissions == [UNMAPPED]


@pytest.mark.asyncio
async def test_transient_membership_failure_does_not_change_permissions():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Ff1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("alice@example.com")])})
    client = AsyncMock()
    client._request.side_effect = [page([]), IntegrationError("Webex request failed (429).")]
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": "m1", "files": ["https://webexapis.com/v1/contents/f1"],
    })
    attach_client(item, client)

    with pytest.raises(IntegrationError, match="429"):
        await item.files_discovery()


@pytest.mark.asyncio
async def test_denied_membership_lookup_revokes_previous_room_readers():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Ff1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("former@example.com")])})
    client = AsyncMock()
    client._request.side_effect = [page([]), AccessDenied("Memberships denied")]
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": "m1", "files": ["https://webexapis.com/v1/contents/f1"],
    })
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [(file.change_kind, file.permissions) for file in found] == [("permissions_changed", [UNMAPPED])]


@pytest.mark.asyncio
async def test_saved_cursor_is_clamped_to_provider_retention_window():
    item = integration()
    item.load_sync_cursors = AsyncMock(return_value={
        "webex_events_from": "2020-01-01T00:00:00Z",
        "webex_events_next": "https://webexapis.com/v1/events?after=expired",
        "webex_events_to": "2020-01-02T00:00:00Z",
    })
    client = AsyncMock()
    client._request.return_value = page([])
    attach_client(item, client)

    _, cursor = await item.files_discovery()

    assert "webex_events_next" not in cursor
    assert datetime.fromisoformat(cursor["webex_events_from"]) >= datetime.now(timezone.utc) - timedelta(days=91)
    first = client._request.await_args_list[0]
    assert first.kwargs["params"]["resource"] == "messages"
    assert first.kwargs["params"]["type"] == "deleted"


@pytest.mark.asyncio
async def test_membership_removal_updates_permissions_without_waiting_for_its_event():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Ff1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("alice@example.com")])})
    client = AsyncMock()
    client._request.side_effect = [
        page([]),
        page([]),
    ]
    client._json.side_effect = lambda path: ({"type": "group"} if path.startswith("/rooms/") else {
        "id": "m1", "files": ["https://webexapis.com/v1/contents/f1"],
    })
    attach_client(item, client)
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
    client.download.return_value = b"Alice: We approved the inspection plan.\nAlice: We approved the inspection plan.\nBob: I will send the report tomorrow."
    attach_client(item, client)
    found, _ = await item.files_discovery()
    assert len(found) == 1
    assert found[0].permissions == ["email:host@example.com"]
    assert found[0].source_owner == "host@example.com"
    assert found[0].mime_type == "text/plain"
    client.download.assert_awaited_once_with(
        "https://webexapis.com/v1/meetingTranscripts/t1/download?meetingId=meeting1&format=txt",
        5 * 1024 * 1024,
    )


@pytest.mark.asyncio
async def test_transcript_event_does_not_reset_quantos_readers():
    text = b"Alice: We approved the inspection plan. Bob: I will send the report tomorrow."
    ref = "meeting/meeting1/transcript/t1"
    previous = IndexedFile(None, hashlib.sha256(text).hexdigest(), [
        "email:host@example.com", "quantos:user:7", "quantos:group_id:246",
    ])
    item = integration({ref: previous})
    client = AsyncMock()
    client.download.return_value = text

    found = await item._created_transcript({"data": {
        "id": "t1", "meetingId": "meeting1", "hostEmail": "host@example.com",
    }}, client, {ref: previous}, Counter())

    assert found is None


@pytest.mark.asyncio
async def test_existing_transcript_gets_a_safe_title_without_redownloading():
    ref = "meeting/meeting1/transcript/t1"
    previous = IndexedFile(None, None, [PermissionTokens.email("host@example.com")],
                           "Webex transcript meeting1.txt")
    item = integration({ref: previous})
    client = AsyncMock()
    client._json.return_value = {"title": "Weekly / operations\nreview", "hostEmail": "host@example.com"}

    found = await item._created_transcript({"data": {
        "id": "t1", "meetingId": "meeting1", "hostEmail": "host@example.com",
    }}, client, {ref: previous}, Counter())

    assert found.change_kind == ChangeKind.METADATA_CHANGED
    assert found.name == "Webex transcript - Weekly operations review.txt"
    client.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_transcript_keeps_its_name_when_title_is_unavailable():
    ref = "meeting/meeting1/transcript/t1"
    previous = IndexedFile(None, None, [PermissionTokens.email("host@example.com")],
                           "Webex transcript - Weekly review.txt")
    item = integration({ref: previous})
    client = AsyncMock()

    found = await item._created_transcript({"data": {
        "id": "t1", "meetingId": "meeting1", "hostEmail": "host@example.com",
    }}, client, {ref: previous}, Counter())

    assert found is None
    client._json.assert_not_awaited()
    client.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_transcript_without_event_host_reads_meeting_host_or_skips():
    item = integration()
    client = AsyncMock()
    client._request.return_value = page([{
        "resource": "meetingTranscripts", "type": "created",
        "data": {"id": "t1", "meetingId": "meeting1"},
    }])
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.return_value = b"Alice: We approved the inspection plan. Bob: I will send the report tomorrow."
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert [file.permissions for file in found] == [["email:host@example.com"]]
    client._json.assert_awaited_once_with("/admin/meetings/meeting1")

    client._json.return_value = {}
    found, cursor = await item.files_discovery()
    assert found == []
    assert cursor["webex_skipped"]["missing_host"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("available,missing_meeting,expected_kind", [
    (False, False, "permissions_changed"), (True, False, "permissions_changed"),
    (True, True, "permissions_changed"),
])
async def test_known_transcript_rechecks_availability_and_host(
    monkeypatch, available, missing_meeting, expected_kind,
):
    ref = "meeting/meeting1/transcript/t1"
    transcript = b"The team agreed to review the customer migration plan next week."
    digest = hashlib.sha256(transcript).hexdigest()
    item = integration({ref: IndexedFile(None, digest, [PermissionTokens.email("old@example.com")])})
    real_client = httpx.AsyncClient
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if request.url.path == "/v1/events":
            return page([])
        if request.url.path == "/v1/meetingTranscripts":
            if "meetingId" not in request.url.params:
                return page([])
            assert request.url.params["meetingId"] == "meeting1"
            return page([{"id": "t1"}] if available else [])
        if request.url.path == "/v1/admin/meetings/meeting1":
            if missing_meeting:
                return httpx.Response(404)
            return httpx.Response(200, json={"hostEmail": "new@example.com"})
        if request.url.path == "/v1/meetingTranscripts/t1/download":
            return httpx.Response(200, content=transcript)
        raise AssertionError(f"Unexpected Webex request: {request.url}")

    monkeypatch.setattr(
        "q99_utils.integrations.sources.webex_client.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    item.client = AsyncMock(return_value=WebexClient(OnboardingData(
        source=SourceEnum.webex_archive, integration_type=IntegrationTypeEnum.file_system,
        api_key="company-token", refresh_token="refresh", client_id="app", client_secret="secret",
    )))

    found, _ = await item.files_discovery()

    assert [file.change_kind for file in found] == [expected_kind]
    expected = [UNMAPPED] if missing_meeting else [PermissionTokens.email("new@example.com")]
    assert found[0].permissions == expected
    assert calls.count("/v1/meetingTranscripts") == 2
    assert "/v1/admin/meetings/meeting1" in calls
    assert calls.count("/v1/meetingTranscripts/t1/download") == (0 if missing_meeting else 1)


@pytest.mark.asyncio
async def test_known_transcript_is_removed_only_after_download_confirms_it_is_gone():
    ref = "meeting/meeting1/transcript/t1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    client = AsyncMock()

    async def request(path, *, params=None, **kwargs):
        return page([])

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.side_effect = ResourceNotFound("Transcript deleted", source="webex_archive")
    item.client = AsyncMock(return_value=client)

    found, _ = await item.files_discovery()

    assert len(found) == 1
    assert found[0].reference == ref
    assert found[0].change_kind == ChangeKind.REMOVED
    client.download.assert_awaited_once()


@pytest.mark.asyncio
async def test_other_hosts_transcript_missing_from_personal_list_stays_indexed_without_hourly_download():
    ref = "meeting/meeting1/transcript/t1"
    transcript = b"The team agreed to review the customer migration plan next week."
    digest = hashlib.sha256(transcript).hexdigest()
    item = integration({ref: IndexedFile(None, digest, [PermissionTokens.email("host@example.com")])})
    client = AsyncMock()

    async def request(path, *, params=None, **kwargs):
        return page([])

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.return_value = transcript
    item.client = AsyncMock(return_value=client)

    first, cursor = await item.files_discovery()
    item.load_sync_cursors.return_value = cursor
    second, _ = await item.files_discovery()

    assert first == second == []
    client.download.assert_awaited_once()


@pytest.mark.asyncio
async def test_transcript_page_failure_cannot_remove_a_known_transcript(monkeypatch):
    ref = "meeting/meeting1/transcript/t2"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    real_client = httpx.AsyncClient

    def respond(request):
        if request.url.path == "/v1/events":
            return page([])
        if request.url.path == "/v1/meetingTranscripts" and "after" not in request.url.params:
            return page([{"id": "t1"}], "https://webexapis.com/v1/meetingTranscripts?after=page2")
        if request.url.path == "/v1/meetingTranscripts" and request.url.params.get("after") == "page2":
            return httpx.Response(404)
        raise AssertionError(f"Unexpected Webex request: {request.url}")

    monkeypatch.setattr(
        "q99_utils.integrations.sources.webex_client.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    item.client = AsyncMock(return_value=WebexClient(OnboardingData(
        source=SourceEnum.webex_archive, integration_type=IntegrationTypeEnum.file_system,
        api_key="company-token", refresh_token="refresh", client_id="app", client_secret="secret",
    )))

    with pytest.raises(ResourceNotFound):
        await item.files_discovery()


@pytest.mark.asyncio
async def test_known_transcript_text_edit_is_rediscovered():
    old_text = b"We agreed to release the report on Monday after the final review."
    new_text = b"We agreed to release the report on Tuesday after the final review."
    ref = "meeting/meeting1/transcript/t1"
    host = PermissionTokens.email("host@example.com")
    item = integration({ref: IndexedFile(None, hashlib.sha256(old_text).hexdigest(), [host])})
    client = AsyncMock()

    async def request(path, *, params=None, **kwargs):
        return page([{"id": "t1"}]) if path == "/meetingTranscripts" else page([])

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.return_value = new_text
    item.client = AsyncMock(return_value=client)

    found, _ = await item.files_discovery()

    assert len(found) == 1
    assert found[0].change_kind == "updated"
    assert found[0].content_hash == hashlib.sha256(new_text).hexdigest()
    assert found[0].permissions == [host]
    assert found[0].source_owner == "host@example.com"


@pytest.mark.asyncio
async def test_known_reconciliation_waits_until_event_pages_finish():
    ref = "meeting/meeting1/transcript/t1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    client = AsyncMock()
    client._request.return_value = page([], "https://webexapis.com/v1/events?after=page2")
    item.client = AsyncMock(return_value=client)

    found, cursor = await item.files_discovery(max_event_pages=1)

    assert found == []
    assert cursor["webex_events_next"]
    client._request.assert_awaited_once()
    client._json.assert_not_awaited()
    client.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_transcript_text_rechecks_rotate_in_bounded_batches(monkeypatch):
    monkeypatch.setattr("q99_utils.integrations.sources.webex_archive.MAX_TRANSCRIPT_RECHECKS", 1)
    transcript = b"The team agreed to review the customer migration plan next week."
    digest = hashlib.sha256(transcript).hexdigest()
    refs = [f"meeting/meeting1/transcript/t{number}" for number in (1, 2)]
    known = {ref: IndexedFile(None, digest, [PermissionTokens.email("host@example.com")]) for ref in refs}
    item = integration(known)
    client = AsyncMock()

    async def request(path, *, params=None, **kwargs):
        return page([{"id": "t1"}, {"id": "t2"}]) if path == "/meetingTranscripts" else page([])

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.return_value = transcript
    item.client = AsyncMock(return_value=client)

    first, cursor = await item.files_discovery()
    assert first == []
    assert cursor["webex_transcript_recheck_after"] == refs[0]
    assert client.download.await_count == 1

    item.load_sync_cursors.return_value = cursor
    second, cursor = await item.files_discovery()
    assert second == []
    assert "webex_transcript_recheck_after" not in cursor
    assert client.download.await_count == 2

    item.load_sync_cursors.return_value = cursor
    third, _ = await item.files_discovery()
    assert third == []
    assert client.download.await_count == 2


@pytest.mark.asyncio
async def test_transcript_recheck_denied_suspends_access_without_removing_content(monkeypatch):
    ref = "meeting/meeting1/transcript/t1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    real_client = httpx.AsyncClient

    def respond(request):
        if request.url.path == "/v1/events":
            return page([])
        if request.url.path == "/v1/meetingTranscripts":
            return httpx.Response(403)
        raise AssertionError(f"Unexpected Webex request: {request.url}")

    monkeypatch.setattr(
        "q99_utils.integrations.sources.webex_client.httpx.AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )
    item.client = AsyncMock(return_value=WebexClient(OnboardingData(
        source=SourceEnum.webex_archive, integration_type=IntegrationTypeEnum.file_system,
        api_key="company-token", refresh_token="refresh", client_id="app", client_secret="secret",
    )))

    found, _ = await item.files_discovery()

    assert len(found) == 1
    assert found[0].reference == ref
    assert found[0].change_kind == ChangeKind.PERMISSIONS_CHANGED
    assert found[0].permissions == [UNMAPPED]
    assert found[0].access_unverified is True


@pytest.mark.asyncio
@pytest.mark.parametrize("denied_at", ["meeting", "download"])
async def test_transcript_access_denied_after_listing_is_suspended(denied_at):
    ref = "meeting/meeting1/transcript/t1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    client = AsyncMock()

    async def request(path, *, params=None, **kwargs):
        return page([{"id": "t1"}]) if path == "/meetingTranscripts" else page([])

    client._request.side_effect = request
    if denied_at == "meeting":
        client._json.side_effect = AccessDenied("Meeting denied")
    else:
        client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.side_effect = AccessDenied("Transcript denied")
    attach_client(item, client, preserve_pages=True)

    found, _ = await item.files_discovery()

    assert len(found) == 1
    assert found[0].reference == ref
    assert found[0].change_kind == ChangeKind.PERMISSIONS_CHANGED
    assert found[0].access_unverified is True


@pytest.mark.asyncio
async def test_existing_transcript_denied_during_event_replay_is_suspended():
    ref = "meeting/meeting1/transcript/t1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    client = AsyncMock()
    event = {
        "resource": "meetingTranscripts", "type": "created",
        "data": {"id": "t1", "meetingId": "meeting1", "hostEmail": "host@example.com"},
    }

    async def request(path, *, params=None, **kwargs):
        if path == "/meetingTranscripts":
            return page([{"id": "t1"}])
        if path == "/events" and params["resource"] == "meetingTranscripts":
            return page([event])
        return page([])

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.side_effect = AccessDenied("Transcript denied")
    attach_client(item, client, preserve_pages=True)

    found, _ = await item.files_discovery()

    assert len(found) == 1
    assert found[0].reference == ref
    assert found[0].access_unverified is True
    assert found[0].change_kind == ChangeKind.PERMISSIONS_CHANGED


@pytest.mark.asyncio
async def test_large_initial_event_window_resumes_all_pages_without_restarting(monkeypatch):
    item = integration()
    class AdvancingClock(datetime):
        current = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)

    monkeypatch.setattr("q99_utils.integrations.sources.webex_archive.datetime", AdvancingClock)
    client = AsyncMock()
    state = {}
    seen = []
    windows = []

    async def request(path, *, params=None, absolute_url=None, **kwargs):
        if absolute_url:
            number = int(absolute_url.rsplit("=", 1)[-1])
        elif path == "/events" and (params["resource"], params["type"]) == ("messages", "deleted"):
            number = 0
            windows.append((params["from"], params["to"]))
        elif path == "/events":
            windows.append((params["from"], params["to"]))
            return page([])
        else:
            return page([])
        seen.append(number)
        return page([], f"https://webexapis.com/v1/events?after={number + 1}" if number < 59 else None)

    client._request.side_effect = request
    item.client = AsyncMock(return_value=client)
    item.load_sync_cursors = AsyncMock(side_effect=lambda: dict(state))
    for _ in range(4):
        _, state = await item.files_discovery(max_event_pages=20)
        AdvancingClock.current += timedelta(minutes=4)

    assert seen == list(range(60))
    assert len(set(windows)) == 1
    assert not item.has_more_discovery_pages(state)


@pytest.mark.asyncio
async def test_paginated_window_keeps_next_link_for_later_run():
    item = integration()
    client = AsyncMock()
    client._request.side_effect = [
        page([], "https://webexapis.com/v1/events?after=page2"),
        page([], "https://webexapis.com/v1/events?after=page3"),
    ]
    attach_client(item, client, preserve_pages=True)
    _, cursor = await item.files_discovery(max_event_pages=2)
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
    attach_client(item, client)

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
        "data": {"id": "m1", "roomId": "r1", "files": ["https://webexapis.com/v1/contents/f1"]},
    }])
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="a.pdf"', "content_length": "50",
    }
    attach_client(item, client)
    found, cursor = await item.files_discovery()
    assert found == []
    assert "webex_deleted_messages" not in cursor
