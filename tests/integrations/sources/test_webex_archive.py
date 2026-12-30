import hashlib
from collections import Counter
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from q99_utils.enums import IntegrationTypeEnum, SourceEnum
from q99_utils.integrations.core import IntegrationContext
from q99_utils.integrations.core.exceptions import AccessDenied, IntegrationError, ResourceNotFound
from q99_utils.integrations.ports.files import IndexedFile
from q99_utils.integrations.sources.webex_archive import WebexArchiveIntegration, UNMAPPED, _transcript_window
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
    item._transcript_sites = AsyncMock(return_value=[])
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


def test_compliance_window_uses_webex_utc_format():
    start, end = _transcript_window(datetime(2026, 12, 30, 12, 34, 56, 123456, timezone.utc), 0)
    assert (start, end) == ("2026-12-01T12:34:56Z", "2026-12-30T12:34:56Z")


@pytest.mark.asyncio
async def test_archive_tree_groups_recent_spaces_and_meetings():
    item = integration()
    item._transcript_sites.return_value = ["example.webex.com"]
    client = AsyncMock()

    async def request(path, *, params=None, absolute_url=None):
        if path == "/events":
            return page([{
                "resource": "messages", "type": "created",
                "data": {"roomId": "space-1", "files": ["https://webexapis.com/v1/contents/one"]},
            }])
        assert path == "/admin/meetingTranscripts"
        return page([{
            "id": "transcript-1", "meetingId": "meeting-1",
            "meetingTopic": "Weekly review", "startTime": "2026-12-20T15:00:00Z",
            "status": "available",
        }])

    client._request.side_effect = request
    client._json.return_value = {"title": "Operations", "type": "group"}
    item.client = AsyncMock(return_value=client)

    groups, _ = await item.list_tree()
    spaces, _ = await item.list_tree("room")
    meetings, _ = await item.list_tree("meeting")

    assert [group.path for group in groups] == ["room", "meeting"]
    assert [(space.path, space.name) for space in spaces] == [("room/space-1", "Operations")]
    assert [(meeting.path, meeting.name) for meeting in meetings] == [
        ("meeting/meeting-1", "Weekly review · 2026-12-20"),
    ]


@pytest.mark.asyncio
async def test_meeting_sites_are_discovered_from_compliance_recordings_and_host_transcripts():
    item = integration()
    client = AsyncMock()

    async def request(path, **kwargs):
        if path == "/meetingTranscripts":
            return page([{"siteUrl": "host.webex.com"}])
        if path == "/admin/recordings":
            return page([{"siteUrl": "org.webex.com"}, {"siteUrl": "host.webex.com"}])
        raise AssertionError(path)

    client._request.side_effect = request
    assert await WebexArchiveIntegration._transcript_sites(item, client) == [
        "host.webex.com", "org.webex.com",
    ]


@pytest.mark.asyncio
async def test_compliance_list_indexes_transcripts_when_events_are_empty_and_skips_known_content():
    item = integration()
    item._transcript_sites.return_value = ["org.webex.com"]
    client = AsyncMock()
    transcript = {
        "id": "transcript-1", "meetingId": "meeting-1",
        "startTime": "2026-12-20T15:00:00Z", "status": "available",
    }

    async def request(path, *, params=None, absolute_url=None):
        if path == "/events":
            return page([])
        assert path == "/admin/meetingTranscripts"
        assert params["siteUrl"] == "org.webex.com"
        assert datetime.fromisoformat(params["to"]) - datetime.fromisoformat(params["from"]) <= timedelta(days=30)
        return page([transcript])

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "Host@example.com"}
    client.download.return_value = b"The team agreed to review the customer migration plan next week."
    item.client = AsyncMock(return_value=client)

    first, cursor = await item.files_discovery()
    assert len(first) == 1
    assert first[0].reference == "meeting/meeting-1/transcript/transcript-1"
    assert first[0].permissions == ["email:host@example.com"]
    assert not item.has_more_discovery_pages(cursor)
    assert client.download.await_count == 1

    item.context.file_store.indexed_files.return_value = {
        first[0].reference: IndexedFile(
            first[0].source_modified_at, first[0].content_hash, first[0].permissions,
        ),
    }
    item.load_sync_cursors.return_value = cursor
    second, _ = await item.files_discovery()
    assert second == []
    assert client.download.await_count == 1


@pytest.mark.asyncio
async def test_compliance_list_resumes_at_next_page_without_restarting_events():
    item = integration()
    item._transcript_sites.return_value = ["org.webex.com"]
    client = AsyncMock()
    event_calls = []
    page_url = "https://webexapis.com/v1/admin/meetingTranscripts?cursor=page2"

    async def request(path, *, params=None, absolute_url=None):
        if path == "/events":
            event_calls.append(params["resource"])
            return page([])
        if absolute_url == page_url:
            return page([{"id": "t2", "meetingId": "m2", "startTime": "2026-12-20T00:00:00Z"}])
        assert path == "/admin/meetingTranscripts"
        return page([{"id": "t1", "meetingId": "m1", "startTime": "2026-12-20T00:00:00Z"}], page_url)

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.return_value = b"The team agreed to review the customer migration plan next week."
    item.client = AsyncMock(return_value=client)

    first, cursor = await item.files_discovery(max_event_pages=4)
    assert [file.reference for file in first] == ["meeting/m1/transcript/t1"]
    assert cursor["webex_transcript_next"] == page_url
    assert cursor["webex_events_stream"] == 3
    assert event_calls == ["messages", "messages", "meetingTranscripts"]

    item.load_sync_cursors.return_value = cursor
    second, _ = await item.files_discovery(max_event_pages=1)
    assert [file.reference for file in second] == ["meeting/m2/transcript/t2"]
    assert event_calls == ["messages", "messages", "meetingTranscripts"]


@pytest.mark.asyncio
async def test_deleted_compliance_transcript_overrides_created_event():
    item = integration()
    item._transcript_sites.return_value = ["org.webex.com"]
    client = AsyncMock()
    transcript = {"id": "t1", "meetingId": "m1", "startTime": "2026-12-20T00:00:00Z"}

    async def request(path, *, params=None, absolute_url=None):
        if path == "/events":
            return page([{"resource": "meetingTranscripts", "type": "created", "data": transcript}])
        return page([{**transcript, "status": "deleted"}])

    client._request.side_effect = request
    client._json.return_value = {"hostEmail": "host@example.com"}
    client.download.return_value = b"The team agreed to review the customer migration plan next week."
    item.client = AsyncMock(return_value=client)

    changes, _ = await item.files_discovery(max_event_pages=20)
    assert [(change.reference, change.change_kind) for change in changes] == [
        ("meeting/m1/transcript/t1", "removed"),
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
async def test_deselected_content_is_removed_but_old_selected_content_is_retained():
    now = datetime.now(timezone.utc)
    known = {
        "room/old/message/one/attachment/file": IndexedFile(int((now - timedelta(days=120)).timestamp()), None, []),
        "room/other/message/two/attachment/file": IndexedFile(int(now.timestamp()), None, []),
    }
    item = integration(known)
    item.get_credentials.return_value.root_folders = ["room/old"]
    client = AsyncMock()
    client._request.return_value = page([])
    client._json.return_value = {"type": "group"}
    item.client = AsyncMock(return_value=client)

    changes, _ = await item.files_discovery()

    assert {change.reference for change in changes if change.change_kind == "removed"} == {
        "room/other/message/two/attachment/file",
    }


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
    client._json.return_value = {"files": ["https://webexapis.com/v1/contents/f1"]}
    client.file_details.return_value = {
        "content_disposition": 'attachment; filename="inspection.pdf"',
        "content_length": "1024", "content_type": "application/pdf",
    }
    attach_client(item, client)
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
async def test_text_only_message_edit_keeps_attachment_without_extra_get():
    ref = "room/r1/message/m1/attachment/https%3A%2F%2Fwebexapis.com%2Fv1%2Fcontents%2Fold"
    item = integration({ref: IndexedFile(None, None, [UNMAPPED])})
    client = AsyncMock()
    client._request.side_effect = [page([
        {"resource": "messages", "type": "updated", "data": {"id": "m1", "roomId": "r1"}},
    ]), page([])]
    client._json.return_value = {"type": "group"}
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert found == []
    client._json.assert_awaited_once_with("/rooms/r1")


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
    assert cursor["webex_skipped"] == {"unavailable": 2, "meeting_site_unavailable": 1}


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
    assert cursor["webex_skipped"] == {"oversized": 1, "meeting_site_unavailable": 1}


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
    assert cursor["webex_skipped"] == {"unavailable": 1, "meeting_site_unavailable": 1}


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
    assert cursor["webex_skipped"] == {"unsupported_format": 1, "meeting_site_unavailable": 1}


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
    client._json.return_value = {"type": "group"}
    attach_client(item, client)

    with pytest.raises(IntegrationError, match="429"):
        await item.files_discovery()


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
    client._json.return_value = {"type": "group"}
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
async def test_duplicate_created_events_download_one_transcript_once():
    item = integration()
    event = {
        "resource": "meetingTranscripts", "type": "created",
        "data": {"id": "t1", "meetingId": "meeting1", "hostEmail": "host@example.com"},
    }
    client = AsyncMock()
    client._request.return_value = page([event, event])
    client.download.return_value = b"Alice: We approved the inspection plan. Bob: I will send the report tomorrow."
    attach_client(item, client)

    found, _ = await item.files_discovery()

    assert len(found) == 1
    client.download.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_meeting", [False, True])
async def test_known_transcript_refreshes_host_without_relying_on_personal_list(
    monkeypatch, missing_meeting,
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
        if request.url.path == "/v1/admin/meetings/meeting1":
            if missing_meeting:
                return httpx.Response(404)
            return httpx.Response(200, json={"hostEmail": "new@example.com"})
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

    assert [file.change_kind for file in found] == ["permissions_changed"]
    expected = [UNMAPPED] if missing_meeting else [PermissionTokens.email("new@example.com")]
    assert found[0].permissions == expected
    assert calls.count("/v1/meetingTranscripts") == 0
    assert "/v1/admin/meetings/meeting1" in calls
    assert "/v1/meetingTranscripts/t1/download" not in calls


@pytest.mark.asyncio
async def test_missing_transcript_in_personal_list_cannot_remove_a_known_transcript(monkeypatch):
    ref = "meeting/meeting1/transcript/t2"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    real_client = httpx.AsyncClient

    def respond(request):
        if request.url.path == "/v1/events":
            return page([])
        if request.url.path == "/v1/admin/meetings/meeting1":
            return httpx.Response(200, json={"hostEmail": "host@example.com"})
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
    assert found == []


@pytest.mark.asyncio
async def test_known_transcript_is_not_downloaded_again_without_an_update_signal():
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

    assert found == []
    client.download.assert_not_awaited()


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
async def test_unchanged_transcripts_are_not_redownloaded_on_later_syncs():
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
    assert "webex_transcript_recheck_after" not in cursor
    client.download.assert_not_awaited()

    item.load_sync_cursors.return_value = cursor
    second, cursor = await item.files_discovery()
    assert second == []
    assert "webex_transcript_recheck_after" not in cursor
    client.download.assert_not_awaited()


@pytest.mark.asyncio
async def test_transcript_host_lookup_denied_hides_indexed_content(monkeypatch):
    ref = "meeting/meeting1/transcript/t1"
    item = integration({ref: IndexedFile(None, None, [PermissionTokens.email("host@example.com")])})
    real_client = httpx.AsyncClient

    def respond(request):
        if request.url.path == "/v1/events":
            return page([])
        if request.url.path == "/v1/admin/meetings/meeting1":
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
    assert [file.change_kind for file in found] == ["permissions_changed"]
    assert found[0].permissions == [UNMAPPED]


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
async def test_large_first_load_resumes_past_page_twenty():
    item = integration()
    client = AsyncMock()
    first_pages = []

    async def request(path, *, absolute_url=None, params=None):
        if absolute_url:
            number = int(absolute_url.rsplit("page=", 1)[1])
        else:
            number = 1
            first_pages.append((params["resource"], params["type"]))
        next_url = f"https://webexapis.com/v1/events?page={number + 1}" if number < 60 else None
        return page([], next_url)

    client._request.side_effect = request
    item.client = AsyncMock(return_value=client)
    cursor = {}
    for expected_next in (21, 41):
        item.load_sync_cursors.return_value = cursor
        _, cursor = await item.files_discovery(max_event_pages=20)
        assert cursor["webex_events_next"].endswith(f"page={expected_next}")
    item.load_sync_cursors.return_value = cursor
    _, cursor = await item.files_discovery(max_event_pages=20)
    assert "webex_events_next" not in cursor
    assert cursor["webex_events_stream"] == 1
    assert first_pages == [("messages", "deleted")]


@pytest.mark.asyncio
async def test_no_webex_selection_does_not_scan_the_provider():
    item = integration()
    item.get_credentials.return_value.root_folders = []
    item.client = AsyncMock()

    changes, cursor = await item.files_discovery()

    assert changes == []
    assert cursor == {}
    item.client.assert_not_awaited()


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
    assert cursor["webex_skipped"] == {"unavailable": 2, "meeting_site_unavailable": 1}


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
