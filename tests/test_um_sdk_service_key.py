
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from q99_utils.um_sdk import UserManagerSDK


@pytest.fixture(autouse=True)
def no_service_key_source(monkeypatch):
    monkeypatch.setattr(UserManagerSDK, "_service_key_from", None)
    monkeypatch.setattr(UserManagerSDK, "_service_key_ready", None)


def capture(sdk):
    seen = {}

    def handler(request):
        seen["headers"] = request.headers
        return httpx.Response(200, json={})

    sdk._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return seen


async def test_a_persons_client_sends_the_service_key_beside_their_token():
    sdk = UserManagerSDK("user-jwt", service_key="engine-key")
    seen = capture(sdk)

    await sdk.get_credential(source="slack")

    assert seen["headers"]["authorization"] == "user-jwt"
    assert seen["headers"]["x-service-key"] == "engine-key"


async def test_a_service_key_client_sends_its_key_only_in_authorization():
    sdk = UserManagerSDK(api_key="engine-key", service_key="engine-key")
    seen = capture(sdk)

    await sdk.get_credential()

    assert seen["headers"]["authorization"] == "Api-Key engine-key"
    assert "x-service-key" not in seen["headers"]


async def test_a_persons_agent_client_keeps_the_service_key():
    sdk = UserManagerSDK("user-jwt", service_key="engine-key").as_agent("report.chat", engine_key="engine-key")
    seen = capture(sdk)

    await sdk.get_credential(credential_id="c1")

    assert seen["headers"]["x-service-key"] == "engine-key"


async def test_without_a_service_key_nothing_extra_is_sent():
    sdk = UserManagerSDK("user-jwt")
    seen = capture(sdk)

    await sdk.get_credential()

    assert "x-service-key" not in seen["headers"]


async def test_a_headers_dict_reused_by_the_caller_does_not_carry_the_key_to_another_client():
    shared = {}
    keyed, plain = UserManagerSDK("user-jwt", service_key="engine-key"), UserManagerSDK("other-jwt")
    capture(keyed)
    seen = capture(plain)

    await keyed._request("GET", "http://um.test/x", headers=shared)
    await plain._request("GET", "http://um.test/x", headers=shared)

    assert "x-service-key" not in seen["headers"]


async def test_a_service_set_up_once_sends_its_key_from_every_persons_client():
    UserManagerSDK.use_service_key(lambda: "mcp-key")
    sdk = UserManagerSDK("user-jwt")
    seen = capture(sdk)

    await sdk.get_credential(source="slack")

    assert seen["headers"]["x-service-key"] == "mcp-key"


async def test_a_key_given_to_the_client_wins_over_the_services():
    UserManagerSDK.use_service_key(lambda: "mcp-key")
    sdk = UserManagerSDK("user-jwt", service_key="engine-key")
    seen = capture(sdk)

    await sdk.get_credential()

    assert seen["headers"]["x-service-key"] == "engine-key"


async def test_before_the_service_has_its_key_a_persons_call_waits_for_a_retry():
    UserManagerSDK.use_service_key(lambda: None)
    sdk = UserManagerSDK("user-jwt")
    capture(sdk)

    with pytest.raises(HTTPException) as refused:
        await sdk.get_credential()

    assert refused.value.status_code == 503


async def test_the_services_own_client_is_unchanged():
    UserManagerSDK.use_service_key(lambda: None)
    sdk = UserManagerSDK(api_key="mcp-key")
    seen = capture(sdk)

    await sdk.get_credential()

    assert seen["headers"]["authorization"] == "Api-Key mcp-key"
    assert "x-service-key" not in seen["headers"]


async def test_a_call_made_before_the_key_comes_waits_for_it():
    keys, ready = {}, asyncio.Event()
    UserManagerSDK.use_service_key(lambda: keys.get("um"), ready)
    sdk = UserManagerSDK("user-jwt")
    seen = capture(sdk)

    call = asyncio.create_task(sdk.get_credential())
    await asyncio.sleep(0.05)
    assert not call.done()
    keys["um"] = "mcp-key"
    ready.set()
    await call

    assert seen["headers"]["x-service-key"] == "mcp-key"


async def test_a_key_that_never_comes_ends_the_wait_with_not_ready(monkeypatch):
    monkeypatch.setattr("q99_utils.um_sdk.SERVICE_KEY_WAIT", 0.05)
    UserManagerSDK.use_service_key(lambda: None, asyncio.Event())
    sdk = UserManagerSDK("user-jwt")
    capture(sdk)

    with pytest.raises(HTTPException) as refused:
        await sdk.get_credential()

    assert refused.value.status_code == 503
