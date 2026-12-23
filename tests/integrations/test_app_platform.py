"""The Activepieces client: service-account session, connection payloads, OAuth consent, action runs."""

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from q99_utils.integrations.app_platform import ActionKind, activepieces, connection_id
from q99_utils.integrations.app_platform.activepieces import ActivepiecesPlatform
from q99_utils.integrations.core.exceptions import CredentialValidationError, IntegrationError

SESSION = {"token": "jwt-1", "projectId": "project-1"}
SECRET_TEXT = {"type": "SECRET_TEXT", "displayName": "API Key"}
OAUTH = {"type": "OAUTH2", "authUrl": "https://app.example.com/authorize", "tokenUrl": "https://api.example.com/token",
         "scope": []}
SALESFORCE = {
    "type": "OAUTH2",
    "authUrl": "https://{environment}/services/oauth2/authorize",
    "tokenUrl": "https://{environment}/services/oauth2/token",
    "scope": ["api"],
    "props": {
        "environment": {"type": "SHORT_TEXT", "required": True, "defaultValue": "login.salesforce.com"},
        "sandbox": {"type": "SHORT_TEXT", "required": False},
    },
}


@pytest.fixture
def platform():
    return ActivepiecesPlatform("http://ap/", "service@quantos.local", "pw")


@pytest.fixture
def install(monkeypatch):
    real_client = httpx.AsyncClient

    def use(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            "q99_utils.integrations.app_platform.activepieces.httpx.AsyncClient",
            lambda **kwargs: real_client(transport=transport, **kwargs),
        )

    return use


def piece(auth, actions=None):
    return {"auth": auth, "actions": actions or {}}


def serve(auth, saved=None):
    """A platform that signs in, describes one piece with ``auth``, and records saved connections."""
    def handler(request):
        path = request.url.path
        if path.endswith("/sign-in"):
            return httpx.Response(200, json=SESSION)
        if "/pieces/" in path:
            return httpx.Response(200, json=piece(auth))
        saved.append(json.loads(request.content))
        return httpx.Response(201, json={})

    return handler


def test_personal_credentials_get_a_connection_per_person():
    assert connection_id("jira_cloud", "user-7") == "quantos-jira_cloud-user-7"
    assert connection_id("servicenow", None) == "quantos-servicenow"


async def test_first_run_signs_up_then_saves_the_connection(install, platform):
    requests = []

    def handler(request):
        requests.append(request)
        path = request.url.path
        if path.endswith("/sign-in"):
            return httpx.Response(401, json={"code": "INVALID_CREDENTIALS"})
        if path.endswith("/sign-up"):
            return httpx.Response(200, json=SESSION)
        if path.endswith("/v1/pieces/@activepieces/piece-airtable"):
            return httpx.Response(200, json=piece(SECRET_TEXT))
        return httpx.Response(201, json={})

    install(handler)
    await platform.upsert_connection("airtable", "quantos-airtable-user-7", {"api_key": "pat_1", "source": "airtable"})

    assert [r.url.path for r in requests] == [
        "/api/v1/authentication/sign-in",
        "/api/v1/authentication/sign-up",
        "/api/v1/pieces/@activepieces/piece-airtable",
        "/api/v1/app-connections",
    ]
    assert json.loads(requests[-1].content) == {
        "externalId": "quantos-airtable-user-7",
        "displayName": "quantos-airtable-user-7",
        "pieceName": "@activepieces/piece-airtable",
        "projectId": "project-1",
        "type": "SECRET_TEXT",
        "value": {"type": "SECRET_TEXT", "secret_text": "pat_1"},
    }
    assert requests[-1].headers["Authorization"] == "Bearer jwt-1"


async def test_custom_fields_send_only_the_apps_own_props(install, platform):
    saved = []
    custom = {"type": "CUSTOM_AUTH", "props": {"instanceUrl": {}, "email": {}, "apiToken": {}}}
    install(serve(custom, saved))

    await platform.upsert_connection("jira_cloud", "quantos-jira_cloud-user-7", {
        "instanceUrl": "https://acme.atlassian.net", "email": "ana@acme.com", "apiToken": "t", "api_key": None,
        "source": "jira_cloud",
    })

    assert saved[0]["value"] == {"type": "CUSTOM_AUTH", "props": {
        "instanceUrl": "https://acme.atlassian.net", "email": "ana@acme.com", "apiToken": "t",
    }}


async def test_an_app_with_both_ways_takes_typed_credentials(install, platform):
    saved = []
    custom = {"type": "CUSTOM_AUTH", "props": {"tenant": {}}}
    install(serve([OAUTH, custom], saved))

    await platform.upsert_connection("workday", "quantos-workday", {"tenant": "acme"})

    assert saved[0]["value"] == {"type": "CUSTOM_AUTH", "props": {"tenant": "acme"}}


async def test_an_expired_session_signs_in_again_once(install, platform):
    sign_ins = []

    def handler(request):
        path = request.url.path
        if path.endswith("/sign-in"):
            sign_ins.append(request)
            return httpx.Response(200, json={**SESSION, "token": f"jwt-{len(sign_ins)}"})
        if request.headers["Authorization"] == "Bearer jwt-1":
            return httpx.Response(401)
        return httpx.Response(200, json=piece(None, {"top": {"displayName": "Top", "description": "Top stories"}}))

    install(handler)
    actions = await platform.list_actions("jira_cloud")

    assert len(sign_ins) == 2
    assert [(a.name, a.title) for a in actions] == [("top", "Top")]


async def test_each_action_says_what_it_does_to_the_data(install, platform):
    classified = {"get": "READ", "find": "SEARCH", "create": "WRITE", "delete": "DESTRUCTIVE", "new": "SOMETHING_ELSE"}
    listed = {name: {"displayName": name, "description": "", "classification": kind} for name, kind in classified.items()}
    listed["bare"] = {"displayName": "bare", "description": ""}

    def handler(request):
        return httpx.Response(200, json=SESSION if request.url.path.endswith("/sign-in") else piece(None, listed))

    install(handler)

    assert {action.name: action.kind for action in await platform.list_actions("jira_cloud")} == {
        "get": ActionKind.READ, "find": ActionKind.READ, "create": ActionKind.WRITE,
        "delete": ActionKind.DESTRUCTIVE, "new": ActionKind.UNKNOWN, "bare": ActionKind.UNKNOWN,
    }


async def test_rejected_credentials_do_not_echo_the_secret(install, platform):
    def handler(request):
        path = request.url.path
        if path.endswith("/sign-in"):
            return httpx.Response(200, json=SESSION)
        if "/pieces/" in path:
            return httpx.Response(200, json=piece(SECRET_TEXT))
        return httpx.Response(400, json={"code": "INVALID_APP_CONNECTION", "params": {"error": "pat_bad"}})

    install(handler)
    with pytest.raises(CredentialValidationError) as raised:
        await platform.upsert_connection("airtable", "quantos-airtable", {"api_key": "pat_bad"})

    assert "pat_bad" not in str(raised.value)


async def test_an_oauth_only_app_cannot_take_typed_credentials(install, platform):
    saved = []
    install(serve(OAUTH, saved))

    with pytest.raises(IntegrationError):
        await platform.upsert_connection("box", "quantos-box", {"api_key": "k"})
    assert saved == []


async def test_consent_url_comes_from_the_apps_oauth_settings(install, platform):
    oauth = {**OAUTH, "scope": ["read", "write"], "pkce": True, "pkceMethod": "S256", "prompt": "consent",
             "extra": {"access_type": "offline"}}
    install(serve([SECRET_TEXT, oauth]))

    consent = await platform.consent("github", "client-1", "https://q/callback/app/", "nonce-1", {})

    url = urlsplit(consent.url)
    params = {k: v[0] for k, v in parse_qs(url.query).items()}
    challenge = base64.urlsafe_b64encode(hashlib.sha256(consent.code_verifier.encode()).digest()).decode().rstrip("=")
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://app.example.com/authorize"
    assert params == {
        "response_type": "code", "client_id": "client-1", "redirect_uri": "https://q/callback/app/",
        "state": "nonce-1", "scope": "read write", "prompt": "consent", "access_type": "offline",
        "code_challenge": challenge, "code_challenge_method": "S256",
    }


async def test_consent_without_pkce_keeps_no_verifier(install, platform):
    install(serve(OAUTH))

    consent = await platform.consent("notion", "client-1", "https://q/callback/app/", "nonce-1", {})

    assert consent.code_verifier is None
    assert "scope" not in parse_qs(urlsplit(consent.url).query)


async def test_consent_address_is_filled_from_the_oauth_apps_settings(install, platform):
    install(serve(SALESFORCE))

    consent = await platform.consent("salesforce", "client-1", "https://q/callback/app/", "nonce-1",
                                     {"environment": "acme.my.salesforce.com"})

    url = urlsplit(consent.url)
    assert f"{url.netloc}{url.path}" == "acme.my.salesforce.com/services/oauth2/authorize"


async def test_consent_address_falls_back_to_the_apps_default(install, platform):
    install(serve(SALESFORCE))

    consent = await platform.consent("salesforce", "client-1", "https://q/callback/app/", "nonce-1", {})

    assert urlsplit(consent.url).netloc == "login.salesforce.com"


async def test_a_required_setting_without_default_is_refused(install, platform):
    no_default = {"environment": {"type": "SHORT_TEXT", "required": True}}
    install(serve({**SALESFORCE, "props": no_default}))

    with pytest.raises(IntegrationError, match="environment"):
        await platform.consent("salesforce", "client-1", "https://q/callback/app/", "nonce-1", {})


async def test_an_oauth_code_becomes_a_connection_the_platform_refreshes(install, platform):
    saved = []
    install(serve({**OAUTH, "scope": ["read"], "authorizationMethod": "HEADER"}, saved))

    await platform.connect_oauth("notion", "quantos-notion-user-7", "client-1", "secret-1", "code-1",
                                 "https://q/callback/app/", "verifier-1", {})

    assert saved[0]["externalId"] == "quantos-notion-user-7"
    assert saved[0]["value"] == {
        "type": "OAUTH2", "client_id": "client-1", "client_secret": "secret-1", "code": "code-1",
        "redirect_url": "https://q/callback/app/", "scope": "read", "props": {},
        "code_challenge": "verifier-1", "authorization_method": "HEADER",
    }


async def test_the_connection_carries_the_values_its_token_address_takes(install, platform):
    saved = []
    install(serve(SALESFORCE, saved))

    await platform.connect_oauth("salesforce", "quantos-salesforce-user-7", "client-1", "secret-1", "code-1",
                                 "https://q/callback/app/", None, {"environment": "acme.my.salesforce.com"})

    assert saved[0]["value"]["props"] == {"environment": "acme.my.salesforce.com", "sandbox": ""}


@pytest.mark.parametrize("action, inputs, sent", [
    ("create_issue", {"summary": "PoC"}, {"summary": "PoC"}),
    ("search_issues", {"jql": "assignee = currentUser()", "sanitizeJql": True},
     {"jql": "assignee = currentUser()", "sanitizeJql": False}),
])
async def test_run_action_uses_the_given_connection(install, platform, monkeypatch, action, inputs, sent):
    calls = []

    class Result:
        is_error = False
        content = [type("Block", (), {"text": "done"})()]

    class FakeClient:
        def __init__(self, transport, timeout):
            calls.append(transport)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def call_tool(self, tool, arguments, raise_on_error):
            calls.append((tool, arguments))
            return Result()

    def handler(request):
        if request.url.path.endswith("/sign-in"):
            return httpx.Response(200, json=SESSION)
        if request.url.path.endswith("/mcp-server/token"):
            return httpx.Response(200, json={"mcpToken": "mcp-1", "mcpServerUrl": "http://localhost:8080/mcp"})
        return httpx.Response(200, json=piece(SECRET_TEXT))

    install(handler)
    monkeypatch.setattr(activepieces, "Client", FakeClient)

    result = await platform.run_action("jira_cloud", "quantos-jira_cloud-user-7", action, inputs)

    assert result == "done"
    assert calls[0].url == "http://ap/mcp"
    assert calls[1] == ("ap_run_action", {
        "pieceName": "@activepieces/piece-jira-cloud",
        "actionName": action,
        "input": sent,
        "connectionExternalId": "quantos-jira_cloud-user-7",
    })
