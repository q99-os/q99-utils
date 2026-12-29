from __future__ import annotations

import httpx
import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.sources import databricks
from q99_utils.integrations.sources.databricks import DatabricksIntegration

DONE = {"status": {"state": "SUCCEEDED"}, "manifest": {"schema": {"columns": [{"name": "ok"}]}},
        "result": {"data_array": [["1"]]}}


def _pending():
    return {"statement_id": "s1", "status": {"state": "PENDING"}}


def _integration(monkeypatch, answers) -> DatabricksIntegration:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answers.pop(0))))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **_: client)
    integration = DatabricksIntegration(source=SourceEnum.databricks, um_sdk=None)
    integration.credentials = {"host": "x.cloud.databricks.com", "api_key": "k", "url": "abc123"}
    return integration


async def test_a_pending_statement_waits_between_polls(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(databricks.asyncio, "sleep", sleep)

    rows = await _integration(monkeypatch, [_pending(), _pending(), DONE])._execute_sql("SELECT 1")

    assert rows == [{"ok": "1"}]
    assert waits == [databricks.POLL_SECONDS] * 2


async def test_a_statement_that_never_ends_is_an_error(monkeypatch):
    monkeypatch.setattr(databricks, "STATEMENT_TIMEOUT_SECONDS", -1)

    with pytest.raises(ValueError, match="did not finish"):
        await _integration(monkeypatch, [_pending()]).test_connection()


async def test_an_answer_without_a_state_is_an_error(monkeypatch):
    with pytest.raises(ValueError, match="failed"):
        await _integration(monkeypatch, [{}]).test_connection()
