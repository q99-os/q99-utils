"""The official server URL and OAuth metadata are a network trust boundary."""

import httpx
import pytest

import logging

from q99_utils.integrations.sources.zoho_mcp import ALLOWED_TOOLS, OAuthServer, TokenRejected, authorization_url, discover, refresh_token, server_url


def test_chat_tool_allowlist_excludes_destructive_zoho_operations():
    assert "ZohoCRM_createRecords" in ALLOWED_TOOLS
    assert not any("delete" in name.lower() for name in ALLOWED_TOOLS)


def test_http_request_logs_hide_private_mcp_server_path():
    record = logging.LogRecord(
        "httpx", logging.INFO, __file__, 1, "HTTP Request: POST %s", (
            "https://sample.zohomcp.com/mcp/private-key/message",), None,
    )
    for log_filter in logging.getLogger("httpx").filters:
        log_filter.filter(record)
    assert "/mcp/[redacted]/message" in record.getMessage()
    assert "private-key" not in record.getMessage()


URL = "https://sample-123.zohomcp.com/mcp/server-key/message"
ORIGIN = "https://sample-123.zohomcp.com"


@pytest.mark.parametrize("value", [
    "http://sample-123.zohomcp.com/mcp/key/message",
    "https://sample-123.zohomcp.com.evil.test/mcp/key/message",
    "https://user@sample-123.zohomcp.com/mcp/key/message",
    "https://sample-123.zohomcp.com/mcp/key/message?next=evil",
    "https://127.0.0.1/mcp/key/message",
])
def test_rejects_non_zoho_or_ambiguous_urls(value):
    with pytest.raises(ValueError):
        server_url(value)


async def test_discovers_only_matching_zoho_endpoints_and_safe_scopes():
    def response(request):
        if request.url.path.endswith("oauth-protected-resource"):
            return httpx.Response(200, json={
                "resource": URL, "authorization_servers": [ORIGIN],
                "scopes_supported": ["ZohoMCP.tool.execute", "zohocrm.modules.read",
                                     "zohocrm.modules.create", "zohocrm.modules.delete"],
            })
        return httpx.Response(200, json={
            "issuer": ORIGIN,
            "authorization_endpoint": "https://mcp.zoho.com/oauth",
            "token_endpoint": "https://mcp.zoho.com/token",
            "registration_endpoint": "https://mcp.zoho.com/register",
            "scopes_supported": ["ZohoMCP.tool.execute", "zohocrm.modules.read",
                                 "zohocrm.modules.create", "zohocrm.modules.delete"],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as http:
        oauth = await discover(http, URL)
    assert oauth.resource == URL
    assert set(oauth.scopes.split()) == {
        "ZohoMCP.tool.execute", "zohocrm.modules.read", "zohocrm.modules.create",
    }
    url, verifier = authorization_url(oauth, "client", "http://localhost/callback", "state")
    assert "code_challenge_method=S256" in url and "zohocrm.modules.delete" not in url
    assert len(verifier) > 40


async def test_rejects_metadata_that_redirects_oauth_to_another_host():
    def response(request):
        if request.url.path.endswith("oauth-protected-resource"):
            return httpx.Response(200, json={
                "resource": URL, "authorization_servers": [ORIGIN],
                "scopes_supported": ["ZohoMCP.tool.execute", "zohocrm.modules.read"],
            })
        return httpx.Response(200, json={
            "issuer": ORIGIN, "authorization_endpoint": "https://evil.test/auth",
            "token_endpoint": "https://mcp.zoho.com/token",
            "registration_endpoint": "https://mcp.zoho.com/register",
            "scopes_supported": ["ZohoMCP.tool.execute", "zohocrm.modules.read"],
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as http:
        with pytest.raises(ValueError, match="unsupported OAuth endpoint"):
            await discover(http, URL)


@pytest.mark.parametrize("status,exception", [
    (400, TokenRejected), (408, httpx.HTTPStatusError),
    (429, httpx.HTTPStatusError), (503, httpx.HTTPStatusError),
])
async def test_refresh_distinguishes_rejected_grants_from_transient_failures(status, exception):
    oauth = OAuthServer(URL, "https://mcp.zoho.com/oauth", "https://mcp.zoho.com/token",
                        "https://mcp.zoho.com/register", "ZohoMCP.tool.execute")
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, json={"error": "provider_error"}))) as http:
        with pytest.raises(exception):
            await refresh_token(http, oauth, client_id="client", refresh="refresh")
