import httpx
import pytest

from q99_utils.um_sdk import UserManagerSDK


@pytest.mark.asyncio
async def test_service_lookup_forwards_the_delegated_user_token(monkeypatch):
    monkeypatch.setattr("q99_utils.um_sdk.USER_MANAGER_URL", "https://um.example")
    def respond(request):
        assert request.headers["Authorization"] == "Api-Key mcp-service"
        assert request.headers["X-Delegated-User-Token"] == "user-jwt"
        assert request.url.path.endswith("/v1/credentials/credential-id/")
        return httpx.Response(200, json={"id": "credential-id", "source": "webex"})

    sdk = UserManagerSDK(api_key="mcp-service", delegated_user_token="user-jwt")
    await sdk._client.aclose()
    sdk._client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        assert (await sdk.get_credential(credential_id="credential-id"))["id"] == "credential-id"
    finally:
        await sdk._client.aclose()
