from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import status
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core import CredentialExpired, IntegrationContext
from q99_utils.integrations.discovery import ChangeKind
from q99_utils.integrations.sources.google_drive import GoogleDriveIntegration
from q99_utils.models import OnboardingData
from tests.integrations.fakes import FakeFileStore

ROOT = "root-folder"


def http_error(code):
    return HttpError(MagicMock(status=code, reason="error"), b"{}")


def change(file_id, parent):
    return {"fileId": file_id, "file": {
        "id": file_id, "name": f"{file_id}.pdf", "mimeType": "application/pdf", "size": "10",
        "modifiedTime": "2026-12-01T10:00:00Z", "md5Checksum": f"new-{file_id}", "parents": [parent],
        "permissions": [{"type": "user", "emailAddress": "ana@x.com"}],
    }}


class FakeDrive:
    def __init__(self, folders, pages):
        self.folders, self.pages, self.asked = folders, list(pages), []

    def files(self):
        return FakeFiles(self)

    def changes(self):
        return self

    def list(self, **_):
        return answer(self.pages.pop(0))

    def getStartPageToken(self, **_):
        return answer({"startPageToken": "fresh"})


class FakeFiles:
    def __init__(self, drive):
        self.drive = drive

    def get(self, fileId, **_):
        self.drive.asked.append(fileId)
        return answer(self.drive.folders[fileId])

    def list(self, **_):
        return answer({"files": []})


def answer(value):
    return MagicMock(execute=MagicMock(**({"side_effect": value} if isinstance(value, Exception) else {"return_value": value})))


async def sync(monkeypatch, folders, pages, indexed=True):
    store = FakeFileStore(files={f"{ROOT}/moved": (1, "old", [])}, indexed=indexed)
    drive = GoogleDriveIntegration(SourceEnum.googledrive, MagicMock(), IntegrationContext(file_store=store))
    drive.credential_id = "cred"
    monkeypatch.setattr(drive, "get_credentials", AsyncMock(return_value=OnboardingData(source=SourceEnum.googledrive, root_folders=[ROOT])))
    service = FakeDrive(folders, pages)
    monkeypatch.setattr(drive, "get_service", AsyncMock(return_value=service))
    monkeypatch.setattr(drive, "resolve_folder_id", AsyncMock(return_value=ROOT))
    monkeypatch.setattr(drive, "load_sync_cursors", AsyncMock(return_value={"gdrive_changes_token": "stored"}))
    found, cursors = await drive.files_discovery()
    return [(f.change_kind, f.reference) for f in found], cursors["gdrive_changes_token"], service.asked


async def test_a_failed_folder_lookup_keeps_the_file_and_retries_it(monkeypatch):
    page = {"changes": [change("one", ROOT), change("moved", "sub"), change("two", ROOT)], "newStartPageToken": "next"}

    found, token, _ = await sync(monkeypatch, {"sub": http_error(status.HTTP_503_SERVICE_UNAVAILABLE)}, [page])

    assert found == [(ChangeKind.ADDED, f"{ROOT}/one"), (ChangeKind.ADDED, f"{ROOT}/two")]
    assert token == "stored"


async def test_a_folder_that_failed_is_asked_once_per_sync(monkeypatch):
    page = {"changes": [change("moved", "sub"), change("other", "sub")], "newStartPageToken": "next"}

    found, token, asked = await sync(monkeypatch, {"sub": http_error(status.HTTP_429_TOO_MANY_REQUESTS)}, [page])

    assert (found, token, asked) == ([], "stored", ["sub"])


async def test_the_retry_survives_a_root_with_no_files(monkeypatch):
    page = {"changes": [change("moved", "sub")], "newStartPageToken": "next"}

    _, token, _ = await sync(monkeypatch, {"sub": http_error(status.HTTP_503_SERVICE_UNAVAILABLE)}, [page], indexed=False)

    assert token == "stored"


@pytest.mark.parametrize("folder", [{"parents": []}, http_error(status.HTTP_404_NOT_FOUND)])
async def test_a_file_outside_the_roots_is_removed(monkeypatch, folder):
    page = {"changes": [change("moved", "sub")], "newStartPageToken": "next"}

    found, token, _ = await sync(monkeypatch, {"sub": folder}, [page])

    assert found == [(ChangeKind.REMOVED, f"{ROOT}/moved")]
    assert token == "next"


async def test_a_file_in_the_bin_is_removed(monkeypatch):
    binned = change("moved", ROOT)
    binned["file"]["trashed"] = True
    found, _, _ = await sync(monkeypatch, {}, [{"changes": [binned], "newStartPageToken": "next"}])
    assert found == [(ChangeKind.REMOVED, f"{ROOT}/moved")]


async def test_a_file_under_a_root_is_updated(monkeypatch):
    page = {"changes": [change("moved", "sub")], "newStartPageToken": "next"}

    found, token, _ = await sync(monkeypatch, {"sub": {"parents": [ROOT]}}, [page])

    assert found == [(ChangeKind.UPDATED, f"{ROOT}/moved")]
    assert token == "next"


async def test_a_failed_change_list_is_not_an_empty_sync(monkeypatch):
    with pytest.raises(HttpError):
        await sync(monkeypatch, {}, [http_error(status.HTTP_503_SERVICE_UNAVAILABLE)])


@pytest.mark.parametrize("folders, pages", [
    ({}, [RefreshError("invalid_grant")]),
    ({"sub": RefreshError("invalid_grant")}, [{"changes": [change("moved", "sub")], "newStartPageToken": "next"}]),
])
async def test_a_revoked_grant_asks_to_reconnect(monkeypatch, folders, pages):
    with pytest.raises(CredentialExpired):
        await sync(monkeypatch, folders, pages)


async def test_an_expired_token_scans_everything_again(monkeypatch):
    _, token, _ = await sync(monkeypatch, {}, [http_error(status.HTTP_410_GONE)])

    assert token == "fresh"


@pytest.mark.parametrize("path, failing", [("", "_list_folder_children"), ("Docs", "resolve_folder_id")])
@pytest.mark.parametrize("failure, raised", [
    (http_error(status.HTTP_503_SERVICE_UNAVAILABLE), HttpError),
    (RefreshError("invalid_grant"), CredentialExpired),
])
async def test_a_folder_list_that_fails_is_an_error_not_an_empty_drive(monkeypatch, path, failing, failure, raised):
    drive = GoogleDriveIntegration(SourceEnum.googledrive, MagicMock(), IntegrationContext())
    monkeypatch.setattr(drive, "get_credentials", AsyncMock())
    monkeypatch.setattr(drive, "get_service", AsyncMock())
    monkeypatch.setattr(drive, failing, MagicMock(side_effect=failure))

    with pytest.raises(raised):
        await drive.list_tree(path)
