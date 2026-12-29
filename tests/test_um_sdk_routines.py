"""Routines reach UM with the person's own token: what they create, and the runs the engine reads and reports."""

import json

import httpx
import pytest
from fastapi import status

from q99_utils.um_sdk import UserManagerSDK

UM = "http://um.test/um"


@pytest.fixture
def um(monkeypatch):
    monkeypatch.setattr("q99_utils.um_sdk.USER_MANAGER_URL", UM)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(status.HTTP_200_OK, json={"id": "r1"})

    sdk = UserManagerSDK("Bearer alice")
    sdk._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return sdk, requests


async def test_each_routine_call_reaches_its_route_with_the_persons_token(um):
    sdk, requests = um

    await sdk.list_routines()
    await sdk.create_routine({"name": "Changelog"})
    await sdk.update_routine("r1", {"times": ["10:00"]})
    await sdk.approve_routine("r1", "fingerprint", notify="always")
    await sdk.check_routine("FREQ=HOURLY", "UTC")
    await sdk.switch_routine("r1", False)
    await sdk.delete_routine("r1")
    await sdk.get_routine_run("run1")
    await sdk.start_routine_run("run1", 1, "conv1", "tg1")
    await sdk.beat_routine_run("run1", 1)
    await sdk.report_routine_run("run1", {"status": "done"})

    assert [(request.method, str(request.url)) for request in requests] == [
        ("GET", f"{UM}/v1/routines/"),
        ("POST", f"{UM}/v1/routines/"),
        ("PATCH", f"{UM}/v1/routines/r1/"),
        ("POST", f"{UM}/v1/routines/r1/approve/"),
        ("POST", f"{UM}/v1/routines/check/"),
        ("POST", f"{UM}/v1/routines/r1/switch/"),
        ("DELETE", f"{UM}/v1/routines/r1/"),
        ("GET", f"{UM}/v1/routines/runs/run1/"),
        ("POST", f"{UM}/v1/routines/runs/run1/started/"),
        ("POST", f"{UM}/v1/routines/runs/run1/beat/"),
        ("POST", f"{UM}/v1/routines/runs/run1/report/"),
    ]
    assert {request.headers["Authorization"] for request in requests} == {"Bearer alice"}
    assert json.loads(requests[9].content) == {"attempt": 1}
    assert json.loads(requests[10].content) == {"status": "done"}
    assert json.loads(requests[5].content) == {"on": False}
