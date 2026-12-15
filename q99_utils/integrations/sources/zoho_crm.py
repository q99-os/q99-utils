"""Zoho CRM OAuth and bounded REST operations for a single organization."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from urllib.parse import urlencode, urlparse

import httpx

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import (
    AccessDenied, AppCredentialExpired, CredentialExpired, CredentialValidationError,
    IntegrationError, ResourceNotFound,
)
from q99_utils.integrations.core.registry import register
from q99_utils.integrations.core.source import SourceIntegrationInterface
from q99_utils.integrations.core.change_detection import classify_change, removals
from q99_utils.integrations.discovery import ChangeKind, DiscoveredFile, ResourceNode
from q99_utils.models import OnboardingData, PermissionTokens


ACCOUNTS_HOSTS = frozenset({
    "https://accounts.zoho.com", "https://accounts.zoho.eu", "https://accounts.zoho.in",
    "https://accounts.zoho.com.au", "https://accounts.zoho.com.cn",
    "https://accounts.zoho.jp", "https://accounts.zohocloud.ca",
    "https://accounts.zoho.sa", "https://accounts.zoho.uk",
})
LIST_FIELDS = {
    "Accounts": "Account_Name,Phone,Website,Description,Owner,Modified_Time",
    "Contacts": "First_Name,Last_Name,Email,Phone,Account_Name,Owner,Modified_Time,Description",
    "Deals": "Deal_Name,Amount,Stage,Closing_Date,Account_Name,Owner,Modified_Time,Description",
    "Leads": "First_Name,Last_Name,Email,Phone,Company,Lead_Status,Owner,Modified_Time,Description",
    "Notes": "Note_Title,Note_Content,Parent_Id,Owner,Modified_Time",
}
READ_SCOPES = ",".join([
    "ZohoCRM.org.READ",
    *(f"ZohoCRM.modules.{module}.READ" for module in ("accounts", "contacts", "deals", "leads", "notes")),
])


def _error_field(response: httpx.Response, field: str) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    value = body.get(field) if isinstance(body, dict) else None
    return value if isinstance(value, str) else None


def _json_object(response: httpx.Response, message: str) -> dict:
    try:
        body = response.json()
    except ValueError:
        raise IntegrationError(message) from None
    if not isinstance(body, dict):
        raise IntegrationError(message)
    return body


def _crm_body(response: httpx.Response) -> dict:
    match response.status_code:
        case 403:
            raise AccessDenied("Zoho CRM denied access to this record.")
        case 404:
            raise ResourceNotFound("Zoho CRM record not found.", source=SourceEnum.zoho_crm_archive)
        case status if status >= 400:
            raise IntegrationError(f"Zoho CRM request failed ({status}).")
        case 204:
            return {}
    return _json_object(response, "Zoho CRM returned an invalid response.")


def accounts_host(value: str) -> str:
    host = value.rstrip("/")
    if host not in ACCOUNTS_HOSTS:
        raise ValueError("Choose a supported Zoho data center.")
    return host


def api_host(value: str) -> str:
    parsed = urlparse(value)
    if (parsed.scheme != "https" or parsed.port is not None or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or parsed.username or parsed.password
            or not re.fullmatch(r"(?:www|sandbox|developer)\.zohoapis\.(?:com|eu|in|com\.au|au|com\.cn|jp|ca|sa|uk)",
                                parsed.hostname or "")):
        raise ValueError("Zoho returned an unsupported API domain.")
    return f"https://{parsed.hostname}"


def authorization_url(*, accounts_url: str, client_id: str, redirect_uri: str,
                      state: str) -> str:
    host = accounts_host(accounts_url)
    if not all((client_id, redirect_uri, state)):
        raise ValueError("Zoho OAuth requires an app, callback and state.")
    return f"{host}/oauth/v2/auth?{urlencode({
        'client_id': client_id, 'response_type': 'code', 'redirect_uri': redirect_uri,
        'scope': READ_SCOPES,
        'access_type': 'offline', 'state': state, 'prompt': 'consent',
    })}"


async def exchange_code(http: httpx.AsyncClient, *, accounts_url: str, client_id: str,
                        client_secret: str, code: str, redirect_uri: str) -> dict:
    response = await http.post(f"{accounts_host(accounts_url)}/oauth/v2/token", data={
        "grant_type": "authorization_code", "client_id": client_id,
        "client_secret": client_secret, "code": code, "redirect_uri": redirect_uri,
    })
    if response.status_code >= 400:
        raise CredentialValidationError("Zoho did not accept this authorization.", source=SourceEnum.zoho_crm_archive)
    tokens = _json_object(response, "Zoho returned an invalid token response.")
    if not tokens.get("access_token") or not tokens.get("refresh_token"):
        raise IntegrationError("Zoho did not return a complete token pair.")
    tokens["api_domain"] = api_host(tokens.get("api_domain") or "")
    return tokens


class ZohoCrmClient:
    def __init__(self, http: httpx.AsyncClient, credentials: OnboardingData,
                 persist_access: Callable[[str], Awaitable[None]]) -> None:
        if not all((credentials.api_key, credentials.refresh_token, credentials.client_id,
                    credentials.client_secret, credentials.api_base, credentials.zoho_accounts_url)):
            raise CredentialValidationError("Zoho CRM connection is incomplete.", source=SourceEnum.zoho_crm_archive)
        self.http = http
        self.credentials = credentials
        self.api_base = api_host(credentials.api_base)
        self.accounts_url = accounts_host(credentials.zoho_accounts_url)
        self.persist_access = persist_access
        self._refresh_lock = asyncio.Lock()

    async def _refresh(self, rejected_token: str) -> None:
        async with self._refresh_lock:
            if self.credentials.api_key != rejected_token:
                return
            response = await self.http.post(f"{self.accounts_url}/oauth/v2/token", data={
                "grant_type": "refresh_token", "refresh_token": self.credentials.refresh_token,
                "client_id": self.credentials.client_id, "client_secret": self.credentials.client_secret,
            })
            if response.is_error:
                match _error_field(response, "error"):
                    case "invalid_client":
                        raise AppCredentialExpired("Zoho rejected this OAuth app.", source=SourceEnum.zoho_crm_archive)
                    case "invalid_code":
                        raise CredentialExpired("Reconnect Zoho CRM to continue.", source=SourceEnum.zoho_crm_archive)
                    case _:
                        raise IntegrationError(f"Zoho token refresh failed ({response.status_code}).")
            tokens = _json_object(response, "Zoho returned an invalid access token.")
            access = tokens.get("access_token")
            if not isinstance(access, str) or not access:
                raise IntegrationError("Zoho returned an invalid access token.")
            if tokens.get("api_domain") and api_host(tokens["api_domain"]) != self.api_base:
                raise IntegrationError("Zoho changed the API domain during refresh.")
            await self.persist_access(access)
            self.credentials.api_key = access

    async def request(self, path: str, *, params: dict | None = None) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_/$-]+", path):
            raise ValueError("Invalid Zoho CRM request.")
        for attempt in range(2):
            token = self.credentials.api_key
            response = await self.http.get(
                f"{self.api_base}/crm/v8/{path}", params=params,
                headers={"Authorization": f"Zoho-oauthtoken {token}", "Accept": "application/json"},
            )
            if response.status_code == 401:
                if _error_field(response, "code") == "OAUTH_SCOPE_MISMATCH":
                    raise AccessDenied("Zoho CRM did not grant this operation's scope.")
                if attempt:
                    raise CredentialExpired("Reconnect Zoho CRM to continue.", source=SourceEnum.zoho_crm_archive)
                await self._refresh(token)
                continue
            return _crm_body(response)
        raise AssertionError("unreachable")

    async def organization(self) -> dict:
        result = await self.request("org")
        organizations = result.get("org") or []
        if len(organizations) != 1 or not organizations[0].get("id"):
            raise IntegrationError("Zoho CRM did not identify one organization.")
        return organizations[0]

    async def records(self, module: str, *, page: int = 1, per_page: int = 200,
                      page_token: str | None = None) -> dict:
        if (module not in LIST_FIELDS or type(page) is not int or page < 1
                or type(per_page) is not int or not 1 <= per_page <= 200):
            raise ValueError("Invalid Zoho CRM module or page.")
        params = {"fields": LIST_FIELDS[module], "per_page": per_page}
        if page_token:
            params["page_token"] = page_token
        else:
            params["page"] = page
        return await self.request(module, params=params)

    async def iter_records(self, module: str) -> AsyncIterator[list[dict]]:
        token = None
        for page in range(1, 501):
            result = await self.records(module, page=min(page, 10), page_token=token)
            rows = result.get("data") or []
            info = result.get("info") or {}
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise IntegrationError("Zoho CRM returned an invalid records page.")
            if rows:
                yield rows
            if not info.get("more_records"):
                return
            if page >= 10:
                token = info.get("next_page_token")
                if not isinstance(token, str) or not token:
                    raise IntegrationError("Zoho CRM did not return a continuation token.")
        raise IntegrationError("Zoho CRM exceeded the 100,000 record pagination limit.")

    async def record(self, module: str, record_id: str) -> dict:
        if module not in LIST_FIELDS or not re.fullmatch(r"[0-9]+", record_id):
            raise ValueError("Invalid Zoho CRM record reference.")
        result = await self.request(f"{module}/{record_id}")
        records = result.get("data") or []
        if len(records) != 1 or str(records[0].get("id")) != record_id:
            raise IntegrationError("Zoho CRM returned the wrong record.")
        return records[0]


@register(SourceEnum.zoho_crm, SourceEnum.zoho_crm_archive)
class ZohoCrmIntegration(SourceIntegrationInterface):
    @asynccontextmanager
    async def session(self, data: OnboardingData | None = None) -> AsyncIterator[ZohoCrmClient]:
        if self.source != SourceEnum.zoho_crm_archive:
            raise AccessDenied("Personal Zoho CRM actions use the official MCP server.")
        credentials = data or await self.get_credentials()

        async def persist(access: str) -> None:
            credentials.api_key = access
            if self.credential_id:
                await self.persist_tokens(credentials)

        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as http:
            yield ZohoCrmClient(http, credentials, persist)

    async def test_connection(self, data: OnboardingData | None = None) -> dict:
        async with self.session(data) as client:
            return await client.organization()

    async def list_tree(self, path: str = "") -> tuple[list[ResourceNode], bool]:
        if self.source != SourceEnum.zoho_crm_archive or path:
            return [], False
        return [ResourceNode(name=name, path=name, node_type="folder", has_children=False)
                for name in sorted(LIST_FIELDS)], False

    @staticmethod
    def _document(module: str, record: dict) -> str:
        # The list and detail endpoints return different system metadata. Index the
        # same useful fields from both so discovery's digest matches fetched text.
        lines = [f"# Zoho CRM {module}"]
        for field in ("id", *LIST_FIELDS[module].split(",")):
            value = record.get(field)
            if value is None or value == "":
                continue
            rendered = (value if isinstance(value, str)
                        else json.dumps(value, ensure_ascii=False, sort_keys=True))
            lines.append(f"{field.replace('_', ' ')}: {rendered}")
        return "\n".join(lines) + "\n"

    async def files_discovery(self) -> tuple[list[DiscoveredFile], dict]:
        if self.source != SourceEnum.zoho_crm_archive:
            raise AccessDenied("Only a Zoho CRM Company connection can index records.")
        credentials = await self.get_credentials()
        if not (self.credentials or {}).get("is_active", True):
            raise AccessDenied("Activate Zoho CRM before syncing.")
        selected = set(credentials.root_folders or [])
        if not selected <= LIST_FIELDS.keys():
            raise ValueError("Unknown Zoho CRM data category.")
        known = (await self.context.file_store.indexed_files(
            credential_id=self.credential_id, source=str(self.source),
        ) if self.context.file_store and self.credential_id else {})
        changes: list[DiscoveredFile] = []
        seen: set[str] = set()
        async with self.session(credentials) as client:
            org = await client.organization()
            if credentials.zoho_org_id and str(org["id"]) != str(credentials.zoho_org_id):
                raise AccessDenied("Zoho CRM is connected to a different organization.")
            for module in sorted(selected):
                async for page in client.iter_records(module):
                    for record in page:
                        record_id = str(record.get("id") or "")
                        if not re.fullmatch(r"[0-9]+", record_id):
                            raise IntegrationError("Zoho CRM returned a record without an ID.")
                        reference = f"{module}/{record_id}"
                        seen.add(reference)
                        digest = hashlib.sha256(self._document(module, record).encode("utf-8")).hexdigest()
                        permissions = [PermissionTokens.ADMIN_ONLY]
                        previous = known.get(reference)
                        kind = (classify_change(
                            stored_modified_at=previous.source_modified_at,
                            stored_hash=previous.content_hash, stored_perms=previous.permissions,
                            content_hash=digest, source_modified_at=None, source_perms=permissions,
                        ) if previous else ChangeKind.ADDED)
                        if kind:
                            changes.append(DiscoveredFile(
                                name=f"{module} {record_id}.txt", reference=reference,
                                permissions=permissions, content_hash=digest,
                                mime_type="text/plain", change_kind=kind,
                            ))
        changes.extend(removals(set(known) - seen))
        return changes, {}

    async def get_files_from_path(self, file_path: str, metadata=None, config=None, *args, **kwargs):
        if self.source != SourceEnum.zoho_crm_archive:
            raise AccessDenied("Only a Zoho CRM Company connection can index records.")
        try:
            module, record_id = file_path.split("/", 1)
        except ValueError:
            raise ValueError("Invalid Zoho CRM record reference.") from None
        credentials = await self.get_credentials()
        if not (self.credentials or {}).get("is_active", True):
            raise AccessDenied("Zoho CRM is inactive.")
        if module not in (credentials.root_folders or []):
            raise AccessDenied("This Zoho CRM data category is not selected for sync.")
        async with self.session(credentials) as client:
            org = await client.organization()
            if credentials.zoho_org_id and str(org["id"]) != str(credentials.zoho_org_id):
                raise AccessDenied("Zoho CRM is connected to a different organization.")
            record = await client.record(module, record_id)
        return io.BytesIO(self._document(module, record).encode("utf-8"))
