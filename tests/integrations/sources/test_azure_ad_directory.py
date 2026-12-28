"""Directory reads and subscriptions on AzureADIntegration.

These moved out of the user manager, where they were tested against a mocked
``requests``. The shaping is what matters: pagination followed to the end, only
groups kept from the heterogeneous ``/memberOf`` collection, emails lowercased,
a missing resource distinguished from a transient failure.
"""

from __future__ import annotations

import pytest

from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.sources.azure_ad import AzureADIntegration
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


# Groups


async def test_fetch_all_groups_returns_the_listing_fields(
    monkeypatch, integration, credentials
):
    replay_http(
        monkeypatch,
        (200, {"value": [
            {
                "id": "g1",
                "displayName": "Engineers",
                "description": "All engineers",
                "groupTypes": ["Unified"],
                "securityEnabled": False,
                "mailEnabled": True,
            },
            {"id": "g2", "displayName": "Admins"},
        ]}),
        token="tok",
    )

    assert await integration.fetch_all_groups(credentials) == [
        {
            "id": "g1",
            "displayName": "Engineers",
            "description": "All engineers",
            "groupTypes": ["Unified"],
            "securityEnabled": False,
            "mailEnabled": True,
        },
        {
            "id": "g2",
            "displayName": "Admins",
            "description": None,
            "groupTypes": [],
            "securityEnabled": False,
            "mailEnabled": False,
        },
    ]


async def test_fetch_all_groups_follows_pagination(monkeypatch, integration, credentials):
    requests = replay_http(
        monkeypatch,
        (200, {
            "value": [{"id": "g1", "displayName": "One"}],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/groups?page=2",
        }),
        (200, {"value": [{"id": "g2", "displayName": "Two"}]}),
        token="tok",
    )

    groups = await integration.fetch_all_groups(credentials)

    assert [g["id"] for g in groups] == ["g1", "g2"]
    assert str(requests[1].url).endswith("page=2")


async def test_fetch_all_groups_skips_entries_missing_a_field(
    monkeypatch, integration, credentials
):
    replay_http(
        monkeypatch,
        (200, {"value": [
            {"id": "g1", "displayName": "Kept"},
            {"id": "g2"},
            {"displayName": "No id"},
        ]}),
        token="tok",
    )

    assert [g["id"] for g in await integration.fetch_all_groups(credentials)] == ["g1"]


async def test_fetch_group_by_id_returns_the_group(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (200, {"id": "g9", "displayName": "QA"}), token="tok")

    assert await integration.fetch_group_by_id("g9", credentials) == {
        "id": "g9",
        "displayName": "QA",
    }


async def test_missing_group_raises_resource_not_found(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (404, {"error": "not found"}), token="tok")

    with pytest.raises(ResourceNotFound):
        await integration.fetch_group_by_id("gone", credentials)


async def test_server_error_raises_integration_error(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (500, {"error": "boom"}), token="tok")

    with pytest.raises(IntegrationError) as exc_info:
        await integration.fetch_group_by_id("g1", credentials)

    assert not isinstance(exc_info.value, ResourceNotFound)


async def test_fetch_group_members_lowercases_and_falls_back_to_upn(
    monkeypatch, integration, credentials
):
    replay_http(
        monkeypatch,
        (200, {"value": [
            {"mail": "Ana@Q99.AI"},
            {"userPrincipalName": "BOB@q99.ai"},
            {"displayName": "nested group, no address"},
        ]}),
        token="tok",
    )

    assert await integration.fetch_group_members("g1", credentials) == [
        "ana@q99.ai",
        "bob@q99.ai",
    ]


# Users


async def test_fetch_all_user_emails_skips_users_without_mail(
    monkeypatch, integration, credentials
):
    replay_http(monkeypatch, (200, {"value": [{"mail": "Ana@Q99.AI"}, {"mail": None}, {}]}), token="tok")

    assert await integration.fetch_all_user_emails(credentials) == ["ana@q99.ai"]


async def test_fetch_user_memberships_drops_directory_roles_and_units(
    monkeypatch, integration, credentials
):
    replay_http(
        monkeypatch,
        (200, {"value": [
            {"@odata.type": "#microsoft.graph.group", "id": "g1", "displayName": "Eng"},
            {"@odata.type": "#microsoft.graph.directoryRole", "id": "r1", "displayName": "Admin"},
            {"@odata.type": "#microsoft.graph.administrativeUnit", "id": "a1", "displayName": "Unit"},
        ]}),
        token="tok",
    )

    assert await integration.fetch_user_memberships("ana@q99.ai", credentials) == [
        {"id": "g1", "displayName": "Eng"},
    ]


async def test_fetch_user_group_names_returns_only_names(
    monkeypatch, integration, credentials
):
    replay_http(
        monkeypatch,
        (200, {"value": [
            {"@odata.type": "#microsoft.graph.group", "id": "g1", "displayName": "Eng"},
        ]}),
        token="tok",
    )

    assert await integration.fetch_user_group_names("ana@q99.ai", credentials) == ["Eng"]


async def test_unknown_user_raises_resource_not_found(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (404, {"error": "not found"}), token="tok")

    with pytest.raises(ResourceNotFound):
        await integration.fetch_user_memberships("nobody@q99.ai", credentials)


# Change notifications


async def test_create_subscription_posts_the_payload(monkeypatch, integration, credentials):
    requests = replay_http(monkeypatch, (201, {"id": "sub1"}), token="tok")

    result = await integration.create_subscription(
        resource="/groups",
        change_type="updated",
        notification_url="https://q99.ai/hook",
        client_state="secret",
        expiration="2026-01-01T00:00:00Z",
        data=credentials,
    )

    assert result == {"id": "sub1"}
    assert requests[0].method == "POST"


async def test_delete_subscription_tolerates_an_empty_body(
    monkeypatch, integration, credentials
):
    requests = replay_http(monkeypatch, (204, None), token="tok")

    assert await integration.delete_subscription("sub1", credentials) is None
    assert requests[0].method == "DELETE"


async def test_list_subscriptions_unwraps_value(monkeypatch, integration, credentials):
    replay_http(monkeypatch, (200, {"value": [{"id": "sub1"}]}), token="tok")

    assert await integration.list_subscriptions(credentials) == [{"id": "sub1"}]
