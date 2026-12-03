"""Read-only QuickBooks Online client for a single connected company."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from q99_utils.integrations.core.exceptions import (
    AccessDenied,
    AppCredentialExpired,
    CredentialExpired,
    CredentialValidationError,
    IntegrationError,
    ResourceNotFound,
)
from q99_utils.integrations.core.registry import register
from q99_utils.integrations.core.source import SourceIntegrationInterface
from q99_utils.enums import SourceEnum
from q99_utils.models import OnboardingData


TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
ACCOUNTING_SCOPE = "com.intuit.quickbooks.accounting"
API_HOSTS = {
    "sandbox": "https://sandbox-quickbooks.api.intuit.com",
    "production": "https://quickbooks.api.intuit.com",
}
ENTITIES = frozenset({"Customer", "Invoice", "Vendor", "Bill", "Purchase", "Account"})
REPORTS = frozenset({"ProfitAndLoss", "BalanceSheet", "CashFlow"})
PAGE_SIZE = 1000


def authorization_url(*, client_id: str, redirect_uri: str, state: str) -> str:
    if not client_id or not redirect_uri or not state:
        raise ValueError("QuickBooks OAuth requires an app, callback and state.")
    params = {
        "client_id": client_id,
        "response_type": "code",
        "scope": ACCOUNTING_SCOPE,
        "redirect_uri": redirect_uri,
        "state": state,
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


async def exchange_code(
    http: httpx.AsyncClient, *, client_id: str, client_secret: str, code: str, redirect_uri: str,
) -> dict:
    response = await http.post(
        TOKEN_URL,
        auth=httpx.BasicAuth(client_id, client_secret),
        data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
    )
    if response.status_code in (400, 401):
        raise CredentialValidationError("QuickBooks did not accept this authorization.", source="quickbooks")
    if response.status_code >= 400:
        raise IntegrationError(f"QuickBooks authorization failed ({response.status_code}).")
    try:
        tokens = response.json()
    except ValueError:
        raise IntegrationError("QuickBooks returned an invalid token response.") from None
    if not isinstance(tokens, dict) or not all(
        isinstance(tokens.get(name), str) and tokens[name]
        for name in ("access_token", "refresh_token")
    ):
        raise IntegrationError("QuickBooks returned an incomplete token pair.")
    return tokens


class QuickBooksClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        realm_id: str,
        environment: str,
        client_id: str,
        client_secret: str,
        access_token: str,
        refresh_token: str,
        persist_tokens: Callable[[str, str], Awaitable[None]],
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", realm_id):
            raise ValueError("Invalid QuickBooks company ID.")
        if environment not in API_HOSTS:
            raise ValueError("Invalid QuickBooks environment.")
        self.http = http
        self.realm_id = realm_id
        self.base_url = f"{API_HOSTS[environment]}/v3/company/{realm_id}"
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.persist_tokens = persist_tokens
        self._refresh_lock = asyncio.Lock()

    async def _refresh(self, rejected_token: str) -> None:
        async with self._refresh_lock:
            if self.access_token != rejected_token:
                return
            response = await self.http.post(
                TOKEN_URL,
                auth=httpx.BasicAuth(self.client_id, self.client_secret),
                data={"grant_type": "refresh_token", "refresh_token": self.refresh_token},
            )
            if response.status_code in (400, 401):
                try:
                    error = response.json().get("error")
                except (ValueError, AttributeError):
                    error = None
                if error == "invalid_client" or response.status_code == 401:
                    raise AppCredentialExpired("QuickBooks rejected the connected app.", source="quickbooks")
                raise CredentialExpired("Reconnect QuickBooks to continue.", source="quickbooks")
            if response.status_code >= 400:
                raise IntegrationError(f"QuickBooks token refresh failed ({response.status_code}).")
            try:
                tokens = response.json()
            except ValueError:
                raise IntegrationError("QuickBooks returned an invalid token response.") from None
            access = tokens.get("access_token") if isinstance(tokens, dict) else None
            refresh = tokens.get("refresh_token") if isinstance(tokens, dict) else None
            if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
                raise IntegrationError("QuickBooks returned an incomplete token pair.")
            # Intuit rotates refresh tokens. Persist both before another request uses them.
            await self.persist_tokens(access, refresh)
            self.access_token, self.refresh_token = access, refresh

    async def _get(self, path: str, params: dict | None = None) -> dict:
        for attempt in range(2):
            token = self.access_token
            response = await self.http.get(
                f"{self.base_url}/{path}",
                params=params,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
            if response.status_code == 401 and attempt == 0:
                await self._refresh(token)
                continue
            if response.status_code == 401:
                raise CredentialExpired("Reconnect QuickBooks to continue.", source="quickbooks")
            if response.status_code == 403:
                raise AccessDenied("QuickBooks denied access to this company.")
            if response.status_code == 404:
                raise ResourceNotFound("QuickBooks resource not found.", source="quickbooks")
            if response.status_code >= 400:
                raise IntegrationError(f"QuickBooks request failed ({response.status_code}).")
            try:
                body = response.json()
            except ValueError:
                raise IntegrationError("QuickBooks returned an invalid response.") from None
            query_response = body.get("QueryResponse") if isinstance(body, dict) else None
            if (not isinstance(body, dict) or "Fault" in body
                    or (isinstance(query_response, dict) and "Fault" in query_response)):
                raise IntegrationError("QuickBooks could not complete the request.")
            return body
        raise AssertionError("unreachable")

    async def company_info(self) -> dict:
        body = await self._get(f"companyinfo/{self.realm_id}")
        info = body.get("CompanyInfo")
        if not isinstance(info, dict) or str(info.get("Id")) != self.realm_id:
            raise IntegrationError("QuickBooks returned the wrong company.")
        return info

    async def record(self, entity: str, record_id: str) -> dict:
        if entity not in ENTITIES or not re.fullmatch(r"[A-Za-z0-9_-]+", record_id):
            raise ValueError("Invalid QuickBooks record reference.")
        body = await self._get(f"{entity.lower()}/{record_id}")
        record = body.get(entity)
        if not isinstance(record, dict) or str(record.get("Id")) != record_id:
            raise IntegrationError("QuickBooks returned the wrong record.")
        return record

    async def query_page(self, entity: str, *, start: int = 1, limit: int = PAGE_SIZE) -> list[dict]:
        if entity not in ENTITIES or type(start) is not int or start < 1 or type(limit) is not int or not 1 <= limit <= PAGE_SIZE:
            raise ValueError("Invalid QuickBooks entity or page.")
        body = await self._get("query", {"query": f"SELECT * FROM {entity} STARTPOSITION {start} MAXRESULTS {limit}"})
        rows = (body.get("QueryResponse") or {}).get(entity) or []
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows) or len(rows) > limit:
            raise IntegrationError("QuickBooks returned an invalid query page.")
        return rows

    async def query_pages(self, entity: str, *, limit: int = PAGE_SIZE, max_pages: int = 1000) -> AsyncIterator[list[dict]]:
        if type(max_pages) is not int or max_pages < 1:
            raise ValueError("Invalid QuickBooks page limit.")
        for page in range(max_pages):
            batch = await self.query_page(entity, start=page * limit + 1, limit=limit)
            if batch:
                yield batch
            if len(batch) < limit:
                return
        raise IntegrationError("QuickBooks exceeded the page limit.")

    async def report(self, name: str, *, start_date: date, end_date: date) -> dict:
        if (name not in REPORTS or type(start_date) is not date
                or type(end_date) is not date or start_date > end_date):
            raise ValueError("Invalid QuickBooks report request.")
        return await self._get(f"reports/{name}", {"start_date": start_date.isoformat(), "end_date": end_date.isoformat()})

    async def changes(self, entities: Iterable[str], *, since: datetime) -> dict:
        selected = list(dict.fromkeys(entities))
        now = datetime.now(timezone.utc)
        if not selected or any(entity not in ENTITIES for entity in selected):
            raise ValueError("Invalid QuickBooks change entities.")
        if not isinstance(since, datetime) or since.tzinfo is None or not now - timedelta(days=30) <= since <= now:
            raise ValueError("QuickBooks CDC supports only the past 30 days.")
        return await self._get("cdc", {
            "entities": ",".join(selected),
            "changedSince": since.astimezone(timezone.utc).isoformat(),
        })


@register(SourceEnum.quickbooks)
class QuickBooksIntegration(SourceIntegrationInterface):
    @asynccontextmanager
    async def session(self, data: OnboardingData | None = None) -> AsyncIterator[QuickBooksClient]:
        credentials = data or await self.get_credentials()
        if not all((credentials.realm_id, credentials.quickbooks_environment,
                    credentials.client_id, credentials.client_secret,
                    credentials.api_key, credentials.refresh_token)):
            raise CredentialValidationError("QuickBooks connection is incomplete.", source="quickbooks")

        async def persist(access: str, refresh: str) -> None:
            credentials.api_key = access
            credentials.refresh_token = refresh
            if self.credential_id:
                await self.persist_tokens(credentials)

        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as http:
            yield QuickBooksClient(
                http,
                realm_id=credentials.realm_id,
                environment=credentials.quickbooks_environment,
                client_id=credentials.client_id,
                client_secret=credentials.client_secret,
                access_token=credentials.api_key,
                refresh_token=credentials.refresh_token,
                persist_tokens=persist,
            )

    async def test_connection(self, data: OnboardingData | None = None) -> None:
        async with self.session(data) as client:
            await client.company_info()
