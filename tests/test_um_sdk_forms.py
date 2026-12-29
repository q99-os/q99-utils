"""A form's latest state reaches the answer that made it, with the person's own token."""

import json

import httpx
import pytest
from fastapi import HTTPException, status

from q99_utils.um_sdk import UserManagerSDK

UM = "http://um.test/um"


async def test_saving_a_form_posts_it_to_its_answer(monkeypatch):
    monkeypatch.setattr("q99_utils.um_sdk.USER_MANAGER_URL", UM)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status.HTTP_200_OK, json={"id": "a1"})

    sdk = UserManagerSDK("Bearer alice")
    sdk._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    await sdk.save_form("a1", "form_1", "sending", {"status": "submitted"})

    assert (requests[0].method, str(requests[0].url)) == ("POST", f"{UM}/v1/messages/a1/form/")
    assert requests[0].headers["Authorization"] == "Bearer alice"
    assert json.loads(requests[0].content) == {"artifact_id": "form_1", "was": "sending", "form": {"status": "submitted"}}


async def test_an_error_page_that_is_not_json_keeps_its_status(monkeypatch):
    monkeypatch.setattr("q99_utils.um_sdk.USER_MANAGER_URL", UM)
    sdk = UserManagerSDK("Bearer alice")
    sdk._client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: httpx.Response(status.HTTP_502_BAD_GATEWAY, text="<html>Bad Gateway</html>")))

    with pytest.raises(HTTPException) as error:
        await sdk.save_form("a1", "form_1", "sending", {"status": "submitted"})

    assert error.value.status_code == status.HTTP_502_BAD_GATEWAY
