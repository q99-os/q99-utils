"""Subscriptions on, and reading of, the dedicated Outlook mailbox."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core import (
    AccessDenied,
    CredentialExpired,
    CredentialValidationError,
    IntegrationError,
    get_integration_class,
    graph_request,
)
from q99_utils.integrations.sources.outlook_mailbox import OutlookMailboxIntegration
from q99_utils.models import OnboardingData
from tests.integrations.fakes import replay_http


@pytest.fixture
def integration() -> OutlookMailboxIntegration:
    return OutlookMailboxIntegration(source=SourceEnum.outlook_mailbox, um_sdk=None)


@pytest.fixture
def credentials() -> OnboardingData:
    return OnboardingData(
        source=SourceEnum.outlook_mailbox,
        tenant_id="tenant",
        client_id="client",
        client_secret="secret",
        mailbox_address="quantos@acme.com",
    )


def test_mailbox_sources_are_registered():
    from q99_utils.integrations.sources.gmail_mailbox import GmailMailboxIntegration

    assert get_integration_class(SourceEnum.outlook_mailbox) is OutlookMailboxIntegration
    assert get_integration_class(SourceEnum.gmail_mailbox) is GmailMailboxIntegration


async def test_create_subscription_watches_the_inbox(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (201, {"id": "sub-1"}), token="tok")

    result = await integration.create_subscription(
        notification_url="https://q99.ai/um/v1/mailbox/webhook/outlook/",
        client_state="state",
        expiration="2026-11-04T00:00:00Z",
        data=credentials,
    )

    assert result == {"id": "sub-1"}
    body = json.loads(requests[0].content)
    assert requests[0].method == "POST"
    assert body["resource"] == "/users/quantos@acme.com/mailFolders('Inbox')/messages"
    assert body["changeType"] == "created"
    assert body["clientState"] == "state"
    assert body["lifecycleNotificationUrl"] == body["notificationUrl"]


async def test_renew_subscription_patches_the_expiration(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"id": "sub-1"}), token="tok")

    await integration.renew_subscription("sub-1", "2026-11-10T00:00:00Z", credentials)

    assert requests[0].method == "PATCH"
    assert requests[0].url.path.endswith("/subscriptions/sub-1")
    assert json.loads(requests[0].content) == {"expirationDateTime": "2026-11-10T00:00:00Z"}


async def test_delete_subscription_tolerates_an_empty_body(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (204, None), token="tok")

    assert await integration.delete_subscription("sub-1", credentials) is None
    assert requests[0].method == "DELETE"


async def test_test_connection_reads_the_mailbox_inbox(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"id": "inbox", "displayName": "Inbox"}), token="tok")

    await integration.test_connection(credentials)

    assert requests[0].url.path.endswith("/users/quantos@acme.com/mailFolders/inbox")


async def test_test_connection_explains_a_refused_mailbox(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (403, {"error": {"code": "ErrorAccessDenied"}}), token="tok")

    with pytest.raises(CredentialValidationError) as refused:
        await integration.test_connection(credentials)

    message = str(refused.value)
    assert "Microsoft Service" in message and "Mail.ReadWrite" in message and "Access Policy" in message
    assert "tenant_id" not in message  # the admin no longer types the app's keys


async def test_outlook_lists_inbox_since_and_keeps_file_attachments(monkeypatch, integration, credentials):
    requests = replay_http(
        monkeypatch,
        (200, {"value": [{"id": "m1", "receivedDateTime": "2026-10-30T10:00:00Z"}]}),
        (200, {"value": [
            {"@odata.type": "#microsoft.graph.fileAttachment", "id": "a1", "name": "report.pdf",
             "contentType": "application/pdf", "size": 10, "isInline": False},
            {"@odata.type": "#microsoft.graph.fileAttachment", "id": "a2", "name": "logo.png",
             "contentType": "image/png", "size": 5, "isInline": True},
            {"@odata.type": "#microsoft.graph.itemAttachment", "id": "a3", "name": "fwd",
             "contentType": None, "size": 7, "isInline": False},
        ]}),
        token="tok",
    )

    messages = await integration.list_inbox_messages(credentials, datetime(2026, 10, 29, tzinfo=timezone.utc))

    assert "receivedDateTime ge 2026-10-29T00:00:00Z" in unquote(str(requests[0].url))
    assert "/users/quantos@acme.com/mailFolders/inbox/messages" in requests[0].url.path
    assert [m.id for m in messages] == ["m1"]
    assert messages[0].received_at == datetime(2026, 10, 30, 10, tzinfo=timezone.utc)
    assert [(a.id, a.name, a.is_inline) for a in messages[0].attachments] == [
        ("a1", "report.pdf", False), ("a2", "logo.png", True),
    ]


@pytest.mark.parametrize("status", [401, 403])
async def test_outlook_mailbox_access_revoked_is_an_expired_credential(monkeypatch, integration, credentials, status):
    # The token still comes back; only the mailbox refuses (consent removed, access policy changed).
    replay_http(monkeypatch, (status, {"error": {"code": "ErrorAccessDenied"}}), token="tok")

    with pytest.raises(CredentialExpired) as raised:
        await integration.list_inbox_messages(credentials, datetime(2026, 10, 29, tzinfo=timezone.utc))

    assert raised.value.source == str(SourceEnum.outlook_mailbox)
    assert str(raised.value) == "The app can no longer read quantos@acme.com."


async def test_graph_access_denied_is_still_an_integration_error(monkeypatch):
    replay_http(monkeypatch, (403, {}), token="tok")

    with pytest.raises(AccessDenied) as raised:
        await graph_request(access_token="tok", url="https://graph.microsoft.com/v1.0/sites/s1")

    assert isinstance(raised.value, IntegrationError)
    assert "failed with 403" in str(raised.value)


async def test_outlook_download_decodes_content_bytes(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"contentBytes": base64.b64encode(b"%PDF-1.7").decode()}), token="tok")

    content = await integration.download_attachment("m1", "a1", credentials)

    assert content == b"%PDF-1.7"
    assert requests[0].url.path.endswith("/users/quantos@acme.com/messages/m1/attachments/a1")


async def test_outlook_mark_processed_creates_folder_once_and_moves(monkeypatch, integration, credentials):
    requests = replay_http(
        monkeypatch,
        (200, {"value": []}),
        (201, {"id": "folder-1"}),
        (201, {"id": "m1-moved"}),
        (201, {"id": "m2-moved"}),
        token="tok",
    )

    await integration.mark_processed("m1", credentials)
    await integration.mark_processed("m2", credentials)

    assert [r.method for r in requests] == ["GET", "POST", "POST", "POST"]
    assert "displayName eq 'Quantos Processed'" in unquote(str(requests[0].url))
    assert json.loads(requests[1].content) == {"displayName": "Quantos Processed"}
    assert requests[2].url.path.endswith("/messages/m1/move")
    assert json.loads(requests[2].content) == {"destinationId": "folder-1"}
    assert requests[3].url.path.endswith("/messages/m2/move")
