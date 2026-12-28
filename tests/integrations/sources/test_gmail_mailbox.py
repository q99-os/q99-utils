"""Token refresh, push-notification watch and reading of the dedicated Gmail mailbox."""

from __future__ import annotations

import base64
import json
from datetime import datetime, timezone

import httpx
import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core import AppCredentialExpired, CredentialExpired, IntegrationError
from q99_utils.integrations.sources.gmail_mailbox import GmailMailboxIntegration
from q99_utils.models import OnboardingData
from tests.integrations.fakes import replay_http

@pytest.fixture
def integration() -> GmailMailboxIntegration:
    return GmailMailboxIntegration(source=SourceEnum.gmail_mailbox, um_sdk=None)


@pytest.fixture
def credentials() -> OnboardingData:
    return OnboardingData(
        source=SourceEnum.gmail_mailbox,
        client_id="client",
        client_secret="secret",
        refresh_token="refresh-1",
        mailbox_address="quantos@acme.com",
        pubsub_topic="projects/acme/topics/quantos-mail",
    )


async def test_get_access_token_uses_the_refresh_grant(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"access_token": "fresh"}))

    assert await integration.get_access_token(credentials) == "fresh"
    form = httpx.QueryParams(requests[0].content.decode())
    assert form["grant_type"] == "refresh_token"
    assert form["refresh_token"] == "refresh-1"


async def test_gmail_token_invalid_client_raises_app_expired(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (401, {"error": "invalid_client"}))

    with pytest.raises(AppCredentialExpired):
        await integration.get_access_token(credentials)


async def test_gmail_token_invalid_grant_raises_credential_expired(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (400, {"error": "invalid_grant"}))

    with pytest.raises(CredentialExpired):
        await integration.get_access_token(credentials)


async def test_gmail_token_server_error_raises_integration_error(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (503, {"error": "backendError"}))

    with pytest.raises(IntegrationError):
        await integration.get_access_token(credentials)


async def test_watch_sends_topic_and_inbox_label(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"historyId": "42", "expiration": "1762300800000"}), token="fresh")

    result = await integration.watch(credentials)

    assert result == {"historyId": "42", "expiration": "1762300800000"}
    watch = requests[0]
    assert str(watch.url) == "https://gmail.googleapis.com/gmail/v1/users/me/watch"
    assert json.loads(watch.content) == {
        "topicName": "projects/acme/topics/quantos-mail",
        "labelIds": ["INBOX"],
        "labelFilterBehavior": "include",
    }
    assert watch.headers["Authorization"] == "Bearer fresh"


async def test_stop_watch_calls_stop(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (204, None), token="fresh")

    assert await integration.stop_watch(credentials) is None
    assert str(requests[0].url) == "https://gmail.googleapis.com/gmail/v1/users/me/stop"


async def test_mailbox_address_comes_from_the_profile(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"emailAddress": "Quantos@Acme.com", "messagesTotal": 3}), token="fresh")

    assert await integration.mailbox_address(credentials) == "quantos@acme.com"
    assert str(requests[0].url) == "https://gmail.googleapis.com/gmail/v1/users/me/profile"


# Reading the inbox


def _b64url(content: bytes) -> str:
    return base64.urlsafe_b64encode(content).decode()


async def test_gmail_lists_inbox_since_and_walks_nested_parts(monkeypatch, integration, credentials):
    full_message = {
        "id": "m1",
        "internalDate": "1793354400000",
        "payload": {"parts": [
            {"mimeType": "text/plain", "filename": "", "body": {"size": 4}},
            {"mimeType": "multipart/mixed", "filename": "", "parts": [
                {"mimeType": "application/pdf", "filename": "report.pdf",
                 "headers": [{"name": "Content-Disposition", "value": "attachment; filename=report.pdf"}],
                 "body": {"attachmentId": "a1", "size": 10}},
                {"mimeType": "image/png", "filename": "logo.png",
                 "headers": [{"name": "Content-Disposition", "value": "inline; filename=logo.png"}],
                 "body": {"attachmentId": "a2", "size": 5}},
            ]},
        ]},
    }
    requests = replay_http(
        monkeypatch,
        (200, {"messages": [{"id": "m1"}], "nextPageToken": "p2"}),
        (200, {"messages": []}),
        (200, full_message),
        token="fresh",
    )

    messages = await integration.list_inbox_messages(credentials, datetime(2026, 10, 29, tzinfo=timezone.utc))

    list_calls = [r for r in requests if r.url.path.endswith("/users/me/messages")]
    assert list_calls[0].url.params["q"] == "in:inbox after:1793232000"
    assert list_calls[1].url.params["pageToken"] == "p2"
    assert [m.id for m in messages] == ["m1"]
    assert messages[0].received_at == datetime(2026, 10, 30, 10, tzinfo=timezone.utc)
    assert [(a.id, a.name, a.is_inline) for a in messages[0].attachments] == [
        ("a1", "report.pdf", False), ("a2", "logo.png", True),
    ]


async def test_gmail_download_decodes_base64url(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (200, {"data": _b64url(b"%PDF-1.7 \xff\xfe"), "size": 11}), token="fresh")

    content = await integration.download_attachment("m1", "a1", credentials)

    assert content == b"%PDF-1.7 \xff\xfe"
    assert requests[0].url.path.endswith("/users/me/messages/m1/attachments/a1")


async def test_gmail_mark_processed_adds_label_and_removes_inbox(monkeypatch, integration, credentials):
    requests = replay_http(
        monkeypatch,
        (200, {"labels": [{"id": "INBOX", "name": "INBOX"}]}),
        (200, {"id": "Label_7", "name": "Quantos Processed"}),
        (200, {"id": "m1"}),
        (200, {"id": "m2"}),
        token="fresh",
    )

    await integration.mark_processed("m1", credentials)
    await integration.mark_processed("m2", credentials)

    assert [(r.method, r.url.path.rsplit("/", 2)[-2:]) for r in requests] == [
        ("GET", ["me", "labels"]),
        ("POST", ["me", "labels"]),
        ("POST", ["m1", "modify"]),
        ("POST", ["m2", "modify"]),
    ]
    assert json.loads(requests[1].content)["name"] == "Quantos Processed"
    assert json.loads(requests[2].content) == {"addLabelIds": ["Label_7"], "removeLabelIds": ["INBOX"]}
