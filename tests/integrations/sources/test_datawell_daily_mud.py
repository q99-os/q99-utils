"""Datawell's daily mud sync: posting a record and reading its status with the credential's sync user."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import CredentialValidationError, IntegrationError
from q99_utils.integrations.sources import DatawellIntegration
from q99_utils.integrations.sources.datawell import DailyMudRejected
from q99_utils.models import OnboardingData


@pytest.fixture
def install(monkeypatch):
    real_client = httpx.AsyncClient

    def use(handler):
        monkeypatch.setattr(
            "q99_utils.integrations.sources.datawell.httpx.AsyncClient",
            lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
        )

    return use


def _datawell(api_base="https://vista.example.com", **sync):
    sync = sync or {"sync_username": "DailyMudSync", "sync_password": "s3cret"}
    data = OnboardingData(
        source=SourceEnum.datawell, integration_type="external_api", api_base=api_base,
        username="q99", password="reader", **sync,
    )
    return DatawellIntegration(source=SourceEnum.datawell, um_sdk=AsyncMock()), data


@pytest.mark.parametrize("api_base", [
    "https://vista.example.com",
    "https://vista.example.com/rest",
    "https://vista.example.com/rest/swagger-ui/index.html#",
])
async def test_post_goes_to_the_sync_address_with_the_sync_user(install, api_base):
    requests = []
    install(lambda request: requests.append(request) or httpx.Response(200, json={"status": "SUCCESS"}))
    integration, data = _datawell(api_base)

    assert await integration.post_daily_mud({"idNovedadOrigen": "Q99-1"}, data) == {"status": "SUCCESS"}
    request = requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://vista.example.com/esb/api/sync/daily-muds"
    assert request.headers["Authorization"] == httpx.BasicAuth("DailyMudSync", "s3cret")._auth_header
    assert json.loads(request.content) == {"idNovedadOrigen": "Q99-1"}


async def test_status_quotes_the_id(install):
    requests = []
    install(lambda request: requests.append(request) or httpx.Response(200, json={"estado": "ENVIADO"}))
    integration, data = _datawell()

    assert (await integration.daily_mud_status("Q99 1/2", data))["estado"] == "ENVIADO"
    assert requests[0].url.raw_path == b"/esb/api/sync/daily-muds/Q99%201%2F2"


@pytest.mark.parametrize("status,body,code", [
    (400, {"status": "ERROR", "errorCode": "UNSUPPORTED_FIELD", "description": "El campo no esta soportado."}, "UNSUPPORTED_FIELD"),
    (404, {"errorCode": "NOVEDAD_NOT_FOUND", "description": "No existe novedad"}, "NOVEDAD_NOT_FOUND"),
])
async def test_a_refusal_carries_datawells_code(install, status, body, code):
    install(lambda request: httpx.Response(status, json=body))
    integration, data = _datawell()

    with pytest.raises(DailyMudRejected) as error:
        await integration.post_daily_mud({}, data)
    assert error.value.error_code == code
    assert error.value.description == body["description"]


@pytest.mark.parametrize("response", [
    httpx.Response(500, text="secret leaked upstream"),
    httpx.Response(400, text="not json"),
    httpx.Response(200, json=[1, 2]),
])
async def test_other_failures_are_plain_sanitized_errors(install, response):
    install(lambda request: response)
    integration, data = _datawell()

    with pytest.raises(IntegrationError) as error:
        await integration.post_daily_mud({}, data)
    assert not isinstance(error.value, (DailyMudRejected, CredentialValidationError))
    assert "secret" not in str(error.value)


async def test_unreachable_is_an_integration_error(install):
    def handler(request):
        raise httpx.ConnectError("boom")

    install(handler)
    integration, data = _datawell()

    with pytest.raises(IntegrationError, match="could not be reached"):
        await integration.daily_mud_status("Q99-1", data)


async def test_rejected_sync_user_is_a_credential_error(install):
    install(lambda request: httpx.Response(401))
    integration, data = _datawell()

    with pytest.raises(CredentialValidationError, match="sync username or password"):
        await integration.post_daily_mud({}, data)


async def test_without_a_sync_user_nothing_is_called(install):
    requests = []
    install(lambda request: requests.append(request) or httpx.Response(200, json={}))
    integration, data = _datawell(sync_username="", sync_password="")

    with pytest.raises(CredentialValidationError, match="needs a sync username and password"):
        await integration.post_daily_mud({}, data)
    assert requests == []
