"""Fetching a SharePoint file by its human-readable path.

`get_files_from_path` addresses a drive *item id*; this covers the path-addressed sibling
(`/drive/root:/{path}:/content`), which is what a report definition can name readably — and which
survives the delete-and-re-upload that a hand-maintained workbook actually gets.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from q99_utils.integrations.sources.sharepoint import SharepointIntegration

SITE_ID = "contoso.sharepoint.com,site-guid,web-guid"


def _patch_transport(monkeypatch, *, response: httpx.Response) -> list:
    """Answer the token POST automatically and serve `response` for the Graph GET.

    Returns the list of requested URLs so a test can assert how the file was addressed.
    """
    requested: list = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, *args, **kwargs):
            requested.append(url)
            return httpx.Response(
                200,
                json={"access_token": "tok", "expires_in": 3600},
                request=httpx.Request("POST", url),
            )

        async def get(self, url, *args, **kwargs):
            requested.append(url)
            return httpx.Response(
                response.status_code,
                content=response.content,
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    return requested


def _integration(monkeypatch) -> SharepointIntegration:
    integration = SharepointIntegration.__new__(SharepointIntegration)

    async def credentials(*args, **kwargs):
        return {"site_id": SITE_ID}

    async def token(*args, **kwargs):
        return "tok"

    monkeypatch.setattr(integration, "get_credentials", credentials, raising=False)
    monkeypatch.setattr(integration, "get_access_token", token, raising=False)
    integration.credentials = {"site_id": SITE_ID}
    return integration


async def test_addresses_the_file_by_path_not_by_item_id(monkeypatch):
    requested = _patch_transport(
        monkeypatch, response=httpx.Response(200, content=b"PK\x03\x04xlsx-bytes")
    )
    integration = _integration(monkeypatch)

    result = await integration.get_file_by_path("Test_folder/Base de datos.xlsx")

    assert result is not None
    assert result.read() == b"PK\x03\x04xlsx-bytes"
    graph_get = next(u for u in requested if "graph.microsoft.com" in u)
    # path-addressed, under the site's default drive — NOT /drive/items/{id}/content
    assert f"/sites/{SITE_ID}/drive/root:/Test_folder/Base de datos.xlsx:/content" in graph_get
    assert "/drive/items/" not in graph_get


async def test_a_leading_slash_is_tolerated(monkeypatch):
    """A path copied out of a browser often keeps its leading slash; that must not 404."""
    requested = _patch_transport(monkeypatch, response=httpx.Response(200, content=b"x"))
    integration = _integration(monkeypatch)

    await integration.get_file_by_path("/Test_folder/Base de datos.xlsx")

    graph_get = next(u for u in requested if "graph.microsoft.com" in u)
    assert "root:/Test_folder/Base de datos.xlsx:/content" in graph_get
    assert "root://" not in graph_get


async def test_a_missing_file_returns_none_rather_than_raising(monkeypatch):
    """The caller degrades one report section; it must not take the whole generation down."""
    _patch_transport(monkeypatch, response=httpx.Response(404, content=b'{"error":{}}'))
    integration = _integration(monkeypatch)

    assert await integration.get_file_by_path("Nope/missing.xlsx") is None


# A full URL addresses a file in ANY library, which is the only way to reach one that is not the
# site's default — `/drive` means the default library and nothing can redirect it.

VISTA_URL = (
    "https://vistaoilandgas.sharepoint.com/sites/BI_VacaMuerta"
    "/Reservorenado/Gas Lift/Base de datos.xlsx"
)
VISTA_TOKEN = (
    "u!aHR0cHM6Ly92aXN0YW9pbGFuZGdhcy5zaGFyZXBvaW50LmNvbS9zaXRlcy9CSV9WYWNhTXVlcnRhL1Jlc2Vydm9y"
    "ZW5hZG8vR2FzJTIwTGlmdC9CYXNlJTIwZGUlMjBkYXRvcy54bHN4"
)


async def test_a_full_url_is_resolved_through_shares(monkeypatch):
    requested = _patch_transport(
        monkeypatch, response=httpx.Response(200, content=b"PK\x03\x04xlsx-bytes")
    )
    integration = _integration(monkeypatch)

    result = await integration.get_file_by_path(VISTA_URL)

    assert result is not None
    assert result.read() == b"PK\x03\x04xlsx-bytes"
    graph_get = next(u for u in requested if "graph.microsoft.com" in u)
    assert f"/shares/{VISTA_TOKEN}/driveItem/content" in graph_get
    # the site in the URL decides, so the credential's site_id must not appear
    assert f"/sites/{SITE_ID}" not in graph_get
    assert "/drive/root:/" not in graph_get


async def test_spaces_and_percent_encoding_address_the_same_file(monkeypatch):
    """The token is the base64 of the URL, so the two spellings of a space would otherwise be two
    different files — and which one a caller has depends on how they copied the link."""
    requested_raw = _patch_transport(monkeypatch, response=httpx.Response(200, content=b"x"))
    await _integration(monkeypatch).get_file_by_path(VISTA_URL)

    requested_encoded = _patch_transport(monkeypatch, response=httpx.Response(200, content=b"x"))
    await _integration(monkeypatch).get_file_by_path(VISTA_URL.replace(" ", "%20"))

    raw = next(u for u in requested_raw if "graph.microsoft.com" in u)
    encoded = next(u for u in requested_encoded if "graph.microsoft.com" in u)
    assert raw == encoded
    assert VISTA_TOKEN in raw


async def test_an_unreachable_url_returns_none_rather_than_raising(monkeypatch):
    """A URL for a site the app has no grant for answers 403; it degrades like a missing file."""
    _patch_transport(monkeypatch, response=httpx.Response(403, content=b'{"error":{}}'))
    integration = _integration(monkeypatch)

    assert await integration.get_file_by_path(VISTA_URL) is None


async def test_a_server_relative_path_gets_the_tenant_host_from_the_credential(monkeypatch):
    """A definition should not have to repeat the tenant hostname the credential already knows."""
    requested = _patch_transport(monkeypatch, response=httpx.Response(200, content=b"x"))
    integration = _integration(monkeypatch)
    # deliberately not the host inside SITE_ID, so preferring tenant_name is what makes this pass
    integration.credentials = {"site_id": SITE_ID, "tenant_name": "vistaoilandgas"}

    await integration.get_file_by_path("/sites/BI/Lib/Gas Lift/Base de datos.xlsx")

    graph_get = next(u for u in requested if "graph.microsoft.com" in u)
    expected = SharepointIntegration._share_token(
        "https://vistaoilandgas.sharepoint.com/sites/BI/Lib/Gas Lift/Base de datos.xlsx"
    )
    assert f"/shares/{expected}/driveItem/content" in graph_get


async def test_metadata_addresses_the_item_not_its_content(monkeypatch):
    requested = _patch_transport(
        monkeypatch, response=httpx.Response(200, json={"cTag": "c1", "eTag": "e1", "size": 3}),
    )
    integration = _integration(monkeypatch)

    meta = await integration.get_file_metadata("/sites/BI/Lib/x.xlsx")
    await integration.get_file_metadata("Test_folder/x.xlsx")

    assert meta == {"cTag": "c1", "eTag": "e1", "size": 3}
    by_share, by_path = [u for u in requested if "graph.microsoft.com" in u]
    token = SharepointIntegration._share_token("https://contoso.sharepoint.com/sites/BI/Lib/x.xlsx")
    assert by_share.endswith(f"/shares/{token}/driveItem?$select=cTag,eTag,lastModifiedDateTime,size")
    assert by_path.endswith(f"/sites/{SITE_ID}/drive/root:/Test_folder/x.xlsx:?$select=cTag,eTag,lastModifiedDateTime,size")


async def test_metadata_of_a_missing_file_is_none(monkeypatch):
    _patch_transport(monkeypatch, response=httpx.Response(404, content=b'{"error":{}}'))
    assert await _integration(monkeypatch).get_file_metadata("Nope/x.xlsx") is None


def _counting_session(monkeypatch, integration) -> dict:
    """Count credential reads and hand out a new token on each one."""
    calls = {"credentials": 0}

    async def credentials(*args, **kwargs):
        calls["credentials"] += 1
        return {"site_id": SITE_ID}

    async def token(*args, **kwargs):
        return f"tok{calls['credentials']}"

    monkeypatch.setattr(integration, "get_credentials", credentials, raising=False)
    monkeypatch.setattr(integration, "get_access_token", token, raising=False)
    return calls


async def test_repeated_reads_reuse_the_credentials_and_token(monkeypatch):
    """A caller polling a file must not spend UM calls and a token POST on every read."""
    _patch_transport(monkeypatch, response=httpx.Response(200, json={"cTag": "c1"}))
    integration = _integration(monkeypatch)
    calls = _counting_session(monkeypatch, integration)

    for _ in range(3):
        await integration.get_file_metadata("x.xlsx")
    await integration.get_file_by_path("x.xlsx")

    assert calls["credentials"] == 1


async def test_an_expired_session_is_read_again(monkeypatch):
    _patch_transport(monkeypatch, response=httpx.Response(200, json={"cTag": "c1"}))
    integration = _integration(monkeypatch)
    calls = _counting_session(monkeypatch, integration)
    monkeypatch.setattr(SharepointIntegration, "PATH_SESSION_TTL_S", -1)

    await integration.get_file_metadata("x.xlsx")
    await integration.get_file_metadata("x.xlsx")

    assert calls["credentials"] == 2


async def test_a_401_retries_once_with_a_new_token(monkeypatch):
    seen_tokens: list = []
    answers = [httpx.Response(401), httpx.Response(200, json={"cTag": "c2"})]

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, *args, headers=None, **kwargs):
            seen_tokens.append(headers["Authorization"])
            answer = answers.pop(0)
            return httpx.Response(
                answer.status_code, content=answer.content, request=httpx.Request("GET", url),
            )

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)
    integration = _integration(monkeypatch)
    _counting_session(monkeypatch, integration)

    assert await integration.get_file_metadata("x.xlsx") == {"cTag": "c2"}
    assert seen_tokens == ["Bearer tok1", "Bearer tok2"]


async def test_the_host_falls_back_to_the_site_id(monkeypatch):
    """site_id is 'hostname,site-guid,web-guid', so it carries the host when tenant_name is unset."""
    requested = _patch_transport(monkeypatch, response=httpx.Response(200, content=b"x"))
    integration = _integration(monkeypatch)
    integration.credentials = {"site_id": SITE_ID}

    await integration.get_file_by_path("/sites/BI/Lib/x.xlsx")

    graph_get = next(u for u in requested if "graph.microsoft.com" in u)
    expected = SharepointIntegration._share_token(
        "https://contoso.sharepoint.com/sites/BI/Lib/x.xlsx"
    )
    assert f"/shares/{expected}/driveItem/content" in graph_get


async def test_a_file_gone_from_the_library_is_missing(monkeypatch):
    _patch_transport(monkeypatch, response=httpx.Response(404))

    assert await _integration(monkeypatch).get_files_from_path("Docs/item-9") is None


@pytest.mark.parametrize("status", [401, 429, 503])
async def test_a_failed_download_is_an_error_not_a_missing_file(monkeypatch, status):
    _patch_transport(monkeypatch, response=httpx.Response(status))

    with pytest.raises(httpx.HTTPStatusError):
        await _integration(monkeypatch).get_files_from_path("Docs/item-9")


@pytest.mark.parametrize("answers", [
    [httpx.Response(429)],
    [httpx.Response(200, json={"value": [{"name": "A", "folder": {}}], "@odata.nextLink": "https://g/2"}), httpx.Response(503)],
])
async def test_a_folder_list_that_fails_is_an_error_not_a_short_list(monkeypatch, answers):
    left = list(answers)
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: left.pop(0)))
    integration = _integration(monkeypatch)
    monkeypatch.setattr(integration, "get_credentials", AsyncMock(return_value=SimpleNamespace(site_id=SITE_ID)))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)

    with pytest.raises(httpx.HTTPStatusError):
        await integration.list_tree()


@pytest.mark.parametrize("answer, kept", [(429, True), (503, True), (404, False), (403, False)])
@pytest.mark.parametrize("failing", ["/permissions", "/groups/"])
async def test_files_whose_readers_could_not_be_read_now_are_listed_again(monkeypatch, failing, answer, kept):
    def graph(request):
        url = str(request.url)
        if failing in url:
            return httpx.Response(answer, headers={"Retry-After": "0"})
        if "/permissions" in url:
            return httpx.Response(200, json={"value": [{"grantedToV2": {"group": {"id": "g1", "email": "ops@x.com"}}}]})
        if url.endswith("/drive"):
            return httpx.Response(200, json={"id": "drive-1"})
        return httpx.Response(200, json={"@odata.deltaLink": "https://g/new", "value": [
            {"id": "item-1", "name": "a.pdf", "file": {"mimeType": "application/pdf"}, "size": 1, "parentReference": {"path": "/drive/root:"}}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(graph))
    integration = _integration(monkeypatch)
    integration.context, integration.credential_id = SimpleNamespace(file_store=None, config=SimpleNamespace(upload_max_size_mb=10)), "c1"
    integration.credentials = {"sync_cursors": {"sharepoint_delta:drive-1": "https://g/old"}}
    monkeypatch.setattr(integration, "get_credentials", AsyncMock(return_value=SimpleNamespace(site_id=SITE_ID, root_folders=[])))
    monkeypatch.setattr(integration, "_roots_needing_full_scan", AsyncMock(return_value=[]))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)

    files, cursors = await integration.files_discovery()

    assert cursors == {"sharepoint_delta:drive-1": "https://g/old" if kept else "https://g/new"}
    assert [f.name for f in files] == (["a.pdf"] if failing == "/groups/" else [])
