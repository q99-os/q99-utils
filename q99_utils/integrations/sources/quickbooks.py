"""QuickBooks Online client and indexed records for one connected company."""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from uuid import uuid4

import httpx
from fastapi import HTTPException

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.change_detection import classify_change, removals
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
from q99_utils.integrations.discovery import ChangeKind, DiscoveredFile, ResourceNode
from q99_utils.models import OnboardingData, PermissionTokens

TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
AUTHORIZE_URL = "https://appcenter.intuit.com/connect/oauth2"
ACCOUNTING_SCOPE = "com.intuit.quickbooks.accounting"
API_BASE_URL = "https://quickbooks.api.intuit.com"
ENTITIES = frozenset({"Customer", "Invoice", "Vendor", "Bill", "Purchase", "Account", "Item"})
REPORTS = frozenset({"ProfitAndLoss", "BalanceSheet", "CashFlow"})
PAGE_SIZE = 1000
THROTTLE_WAIT_SECONDS = 60
DOCUMENT_FIELDS = {
    "Customer": ("DisplayName", "CompanyName", "GivenName", "FamilyName", "PrimaryEmailAddr",
                 "PrimaryPhone", "BillAddr", "Balance", "Active", "Notes"),
    "Vendor": ("DisplayName", "CompanyName", "PrimaryEmailAddr", "PrimaryPhone",
               "BillAddr", "Balance", "Active", "Notes"),
    "Invoice": ("DocNumber", "TxnDate", "DueDate", "CustomerRef", "TotalAmt", "Balance",
                "CurrencyRef", "EmailStatus", "PrivateNote"),
    "Bill": ("DocNumber", "TxnDate", "DueDate", "VendorRef", "TotalAmt", "Balance",
             "CurrencyRef", "PrivateNote"),
    "Purchase": ("DocNumber", "TxnDate", "EntityRef", "PaymentType", "TotalAmt",
                 "CurrencyRef", "PrivateNote"),
}
ADDRESS_FIELDS = ("Line1", "Line2", "City", "CountrySubDivisionCode", "PostalCode", "Country")


def _json_object(response: httpx.Response, message: str) -> dict:
    try:
        body = response.json()
    except ValueError:
        raise IntegrationError(message) from None
    if not isinstance(body, dict):
        raise IntegrationError(message)
    return body


def _token_pair(response: httpx.Response) -> dict:
    tokens = _json_object(response, "QuickBooks returned an invalid token response.")
    if not all(isinstance(tokens.get(key), str) and tokens[key]
               for key in ("access_token", "refresh_token")):
        raise IntegrationError("QuickBooks returned an incomplete token pair.")
    return tokens


def _error_field(response: httpx.Response, field: str) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    value = body.get(field) if isinstance(body, dict) else None
    return value if isinstance(value, str) else None


def _fault_message(body: dict) -> str | None:
    query_response = body.get("QueryResponse")
    fault = body.get("Fault")
    if fault is None and isinstance(query_response, dict):
        fault = query_response.get("Fault")
    if fault is None:
        return None
    errors = fault.get("Error") if isinstance(fault, dict) else None
    first = errors[0] if isinstance(errors, list) and errors else None
    message = first.get("Message") if isinstance(first, dict) else None
    detail = str(message).strip()[:200] if message else ""
    return f"QuickBooks could not complete the request: {detail}" if detail else "QuickBooks could not complete the request."


def _response_body(response: httpx.Response) -> dict:
    match response.status_code:
        case 403:
            raise AccessDenied("QuickBooks denied access to this company.")
        case 404:
            raise ResourceNotFound("QuickBooks resource not found.", source="quickbooks")
        case status if status >= 400:
            try:
                body = response.json()
            except ValueError:
                body = None
            if status == 400 and isinstance(body, dict):
                fault = body.get("Fault")
                errors = fault.get("Error") if isinstance(fault, dict) else None
                if isinstance(errors, list) and any(
                    isinstance(error, dict) and str(error.get("code")) == "610" for error in errors
                ):
                    raise ResourceNotFound("QuickBooks resource not found.", source="quickbooks")
            message = _fault_message(body) if isinstance(body, dict) else None
            if message:
                raise IntegrationError(message)
            raise IntegrationError(f"QuickBooks request failed ({status}).")
    body = _json_object(response, "QuickBooks returned an invalid response.")
    message = _fault_message(body)
    if message:
        raise IntegrationError(message)
    return body


async def _single_page(rows: list[dict]) -> AsyncIterator[list[dict]]:
    yield rows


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
    return _token_pair(response)


class QuickBooksClient:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        realm_id: str,
        client_id: str,
        client_secret: str,
        access_token: str,
        refresh_token: str,
        persist_tokens: Callable[[str, str], Awaitable[None]],
        refresh_tokens: Callable[[str], Awaitable[dict]] | None = None,
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", realm_id):
            raise ValueError("Invalid QuickBooks company ID.")
        self.http = http
        self.realm_id = realm_id
        self.base_url = f"{API_BASE_URL}/v3/company/{realm_id}"
        self.client_id = client_id
        self.client_secret = client_secret
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.persist_tokens = persist_tokens
        self.refresh_tokens = refresh_tokens
        self._refresh_lock = asyncio.Lock()

    async def _refresh(self, rejected_token: str) -> None:
        async with self._refresh_lock:
            if self.access_token != rejected_token:
                return
            if self.refresh_tokens is not None:
                tokens = await self.refresh_tokens(rejected_token)
                self.access_token = tokens["access_token"]
                self.refresh_token = tokens["refresh_token"]
                return
            response = await self.http.post(
                TOKEN_URL,
                auth=httpx.BasicAuth(self.client_id, self.client_secret),
                data={"grant_type": "refresh_token", "refresh_token": self.refresh_token},
            )
            if response.status_code in (400, 401):
                if _error_field(response, "error") == "invalid_client" or response.status_code == 401:
                    raise AppCredentialExpired("QuickBooks rejected the connected app.", source="quickbooks")
                raise CredentialExpired("Reconnect QuickBooks to continue.", source="quickbooks")
            if response.status_code >= 400:
                raise IntegrationError(f"QuickBooks token refresh failed ({response.status_code}).")
            tokens = _token_pair(response)
            access, refresh = tokens["access_token"], tokens["refresh_token"]
            # Intuit rotates refresh tokens. Persist both before another request uses them.
            await self.persist_tokens(access, refresh)
            self.access_token, self.refresh_token = access, refresh

    async def _request(self, method: str, path: str, *, params: dict | None = None,
                       payload: dict | None = None) -> dict:
        refreshed = False
        throttled = False
        while True:
            token = self.access_token
            response = await self.http.request(
                method,
                f"{self.base_url}/{path}",
                params=params,
                json=payload,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            )
            if response.status_code == 401:
                if refreshed:
                    raise CredentialExpired("Reconnect QuickBooks to continue.", source="quickbooks")
                await self._refresh(token)
                refreshed = True
                continue
            if response.status_code == 429 and not throttled:
                # Intuit asks clients to wait 60 seconds after a rate-limit response.
                await asyncio.sleep(THROTTLE_WAIT_SECONDS)
                throttled = True
                continue
            return _response_body(response)

    async def _get(self, path: str, params: dict | None = None) -> dict:
        return await self._request("GET", path, params=params)

    async def _post(self, path: str, payload: dict, request_id: str | None = None) -> dict:
        request_id = request_id or uuid4().hex
        if not re.fullmatch(r"[A-Za-z0-9-]{1,50}", request_id):
            raise ValueError("Invalid QuickBooks request ID.")
        return await self._request("POST", path, params={"requestid": request_id}, payload=payload)

    async def company_info(self) -> dict:
        body = await self._get(f"companyinfo/{self.realm_id}")
        info = body.get("CompanyInfo")
        # CompanyInfo.Id identifies the settings object (often "1"), not the realm.
        if not isinstance(info, dict) or not info.get("Id"):
            raise IntegrationError("QuickBooks returned invalid company information.")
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
        active_filter = " WHERE Active IN (true, false)" if entity in {"Customer", "Vendor", "Account", "Item"} else ""
        body = await self._get("query", {"query": f"SELECT * FROM {entity}{active_filter} STARTPOSITION {start} MAXRESULTS {limit}"})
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
        now = datetime.now(UTC)
        if not selected or any(entity not in ENTITIES for entity in selected):
            raise ValueError("Invalid QuickBooks change entities.")
        if not isinstance(since, datetime) or since.tzinfo is None or not now - timedelta(days=30) <= since <= now:
            raise ValueError("QuickBooks CDC supports only the past 30 days.")
        return await self._get("cdc", {
            "entities": ",".join(selected),
            "changedSince": since.astimezone(UTC).isoformat(),
        })

    @staticmethod
    def _customer_fields(display_name: str | None, email: str | None) -> dict:
        fields: dict = {}
        if display_name is not None:
            if not isinstance(display_name, str) or not 1 <= len(display_name.strip()) <= 500:
                raise ValueError("Customer display name is required (max 500 characters).")
            fields["DisplayName"] = display_name.strip()
        if email is not None:
            if not isinstance(email, str) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
                raise ValueError("Invalid customer email.")
            fields["PrimaryEmailAddr"] = {"Address": email}
        return fields

    async def _sparse_update(self, entity: str, record_id: str, fields: dict,
                             request_id: str | None = None) -> dict:
        current = await self.record(entity, record_id)
        payload = {"Id": record_id, "SyncToken": current["SyncToken"], "sparse": True, **fields}
        return (await self._post(entity.lower(), payload, request_id))[entity]

    async def create_customer(self, display_name: str, email: str | None = None,
                              request_id: str | None = None) -> dict:
        fields = self._customer_fields(display_name, email)
        if "DisplayName" not in fields:
            raise ValueError("Customer display name is required (max 500 characters).")
        return (await self._post("customer", fields, request_id))["Customer"]

    async def update_customer(self, record_id: str, *, display_name: str | None = None,
                              email: str | None = None, request_id: str | None = None) -> dict:
        if display_name is None and email is None:
            raise ValueError("Provide a customer field to update.")
        return await self._sparse_update("Customer", record_id, self._customer_fields(display_name, email), request_id)

    async def create_invoice(self, customer_id: str, lines: list[dict],
                             currency_id: str | None = None, request_id: str | None = None) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", customer_id):
            raise ValueError("Invalid customer ID.")
        if not isinstance(lines, list) or not 1 <= len(lines) <= 100:
            raise ValueError("An invoice needs between 1 and 100 lines.")
        prepared = []
        for line in lines:
            item_id = line.get("item_id") if isinstance(line, dict) else None
            if not isinstance(item_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", item_id):
                raise ValueError("Each invoice line needs a valid QuickBooks item ID.")
            try:
                amount = Decimal(str(line["amount"]))
            except (KeyError, InvalidOperation, TypeError):
                raise ValueError("Each invoice line needs an amount.") from None
            if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
                raise ValueError("Invoice amounts must be positive with at most two decimals.")
            item = {"Amount": float(amount), "DetailType": "SalesItemLineDetail",
                    "SalesItemLineDetail": {"ItemRef": {"value": item_id}}}
            if line.get("description"):
                item["Description"] = str(line["description"])[:4000]
            prepared.append(item)
        payload: dict = {"CustomerRef": {"value": customer_id}, "Line": prepared}
        if currency_id is not None:
            if not re.fullmatch(r"[A-Za-z0-9_-]+", currency_id):
                raise ValueError("Invalid QuickBooks currency ID.")
            payload["CurrencyRef"] = {"value": currency_id}
        return (await self._post("invoice", payload, request_id))["Invoice"]

    async def update_invoice(self, record_id: str, *, due_date: date | None = None,
                             private_note: str | None = None, request_id: str | None = None) -> dict:
        if due_date is None and private_note is None:
            raise ValueError("Provide an invoice field to update.")
        fields: dict = {}
        if due_date is not None:
            if type(due_date) is not date:
                raise ValueError("Invalid invoice due date.")
            fields["DueDate"] = due_date.isoformat()
        if private_note is not None:
            if not isinstance(private_note, str) or len(private_note) > 4000:
                raise ValueError("Invoice note is too long.")
            fields["PrivateNote"] = private_note
        return await self._sparse_update("Invoice", record_id, fields, request_id)


@register(SourceEnum.quickbooks)
class QuickBooksIntegration(SourceIntegrationInterface):
    INDEXED_ENTITIES = frozenset({"Customer", "Invoice", "Vendor", "Bill", "Purchase"})

    @asynccontextmanager
    async def session(self, data: OnboardingData | None = None) -> AsyncIterator[QuickBooksClient]:
        stored = data is None
        credentials = data or await self.get_credentials()
        if stored and self.credentials is not None and not self.credentials.get("is_active", True):
            raise AccessDenied("QuickBooks is inactive.")
        if not all((credentials.realm_id, credentials.client_id, credentials.client_secret,
                    credentials.api_key, credentials.refresh_token)):
            raise CredentialValidationError("QuickBooks connection is incomplete.", source="quickbooks")

        async def persist(access: str, refresh: str) -> None:
            credentials.api_key = access
            credentials.refresh_token = refresh
            if self.credential_id:
                await self.persist_tokens(credentials)

        async def refresh(rejected: str) -> dict:
            try:
                tokens = await self.um_sdk.refresh_quickbooks_tokens(self.credential_id, rejected)
            except HTTPException as exc:
                error = exc.detail.get("error") if isinstance(exc.detail, dict) else None
                if error == "invalid_client":
                    raise AppCredentialExpired("QuickBooks rejected the connected app.", source="quickbooks") from exc
                if error in {"invalid_grant", "connection_inactive", "connection_incomplete"}:
                    raise CredentialExpired("Reconnect QuickBooks to continue.", source="quickbooks") from exc
                raise IntegrationError("QuickBooks token refresh is temporarily unavailable.") from exc
            credentials.api_key = tokens["access_token"]
            credentials.refresh_token = tokens["refresh_token"]
            return tokens

        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0)) as http:
            yield QuickBooksClient(
                http,
                realm_id=credentials.realm_id,
                client_id=credentials.client_id,
                client_secret=credentials.client_secret,
                access_token=credentials.api_key,
                refresh_token=credentials.refresh_token,
                persist_tokens=persist,
                refresh_tokens=refresh if stored and self.credential_id else None,
            )

    async def test_connection(self, data: OnboardingData | None = None) -> None:
        async with self.session(data) as client:
            await client.company_info()

    async def list_tree(self, path: str = "") -> tuple[list[ResourceNode], bool]:
        if path:
            return [], False
        return [ResourceNode(name=entity, path=entity, node_type="folder", has_children=False)
                for entity in sorted(self.INDEXED_ENTITIES)], False

    @staticmethod
    def _reference(entity: str, row: dict) -> str:
        record_id = str(row.get("Id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", record_id):
            raise IntegrationError("QuickBooks returned a record without a valid ID.")
        return f"{entity}/{record_id}"

    @staticmethod
    def _document(entity: str, row: dict) -> str:
        """Index business fields, not Intuit's transport and version metadata."""
        def show(value) -> str:
            if isinstance(value, dict):
                if "name" in value or "value" in value:
                    name, ref = value.get("name"), value.get("value")
                    return f"{name} ({ref})" if name and ref else str(name or ref or "")
                if "Address" in value:
                    return str(value["Address"])
                if "FreeFormNumber" in value:
                    return str(value["FreeFormNumber"])
                return ", ".join(str(value[key]) for key in ADDRESS_FIELDS if value.get(key))
            return str(value)

        lines = [f"# QuickBooks {entity}", f"ID: {row['Id']}"]
        for field in DOCUMENT_FIELDS[entity]:
            value = row.get(field)
            if value is not None and value != "" and value != {}:
                rendered = show(value)
                if rendered:
                    lines.append(f"{field}: {rendered}")
        if entity in {"Invoice", "Bill", "Purchase"}:
            for number, line in enumerate(row.get("Line") or [], 1):
                if not isinstance(line, dict):
                    continue
                details = (line.get("SalesItemLineDetail") or
                           line.get("AccountBasedExpenseLineDetail") or
                           line.get("ItemBasedExpenseLineDetail") or {})
                parts = [f"{key}: {show(value)}" for key, value in (
                    ("Description", line.get("Description")), ("Amount", line.get("Amount")),
                    ("Item", details.get("ItemRef")), ("Account", details.get("AccountRef")),
                    ("Customer", details.get("CustomerRef")), ("Quantity", details.get("Qty")),
                    ("Unit price", details.get("UnitPrice")),
                ) if value is not None and value != ""]
                if parts:
                    lines.append(f"Line {number}: {', '.join(parts)}")
        return "\n".join(lines) + "\n"

    @classmethod
    def _discovered(cls, entity: str, row: dict, known: dict) -> DiscoveredFile | None:
        reference = cls._reference(entity, row)
        digest = hashlib.sha256(cls._document(entity, row).encode("utf-8")).hexdigest()
        permissions = [PermissionTokens.ADMIN_ONLY]
        previous = known.get(reference)
        change = (classify_change(
            stored_modified_at=previous.source_modified_at, stored_hash=previous.content_hash,
            stored_perms=previous.permissions, content_hash=digest, source_modified_at=None,
            source_perms=permissions,
        ) if previous else ChangeKind.ADDED)
        if change is None:
            return None
        return DiscoveredFile(
            name=f"{entity} {row['Id']}.txt", reference=reference, permissions=permissions,
            content_hash=digest, mime_type="text/plain", change_kind=change,
        )

    async def files_discovery(self) -> tuple[list[DiscoveredFile], dict]:
        credentials = await self.get_credentials()
        if not (self.credentials or {}).get("is_active", True):
            raise AccessDenied("Activate QuickBooks before syncing.")
        roots = set(credentials.root_folders or [])
        if not roots <= self.INDEXED_ENTITIES:
            raise ValueError("Unknown QuickBooks data category.")
        known = (await self.context.file_store.indexed_files(
            credential_id=self.credential_id, source=str(self.source),
        ) if self.credential_id and self.context.file_store else {})
        cursors = await self.load_sync_cursors()
        started = datetime.now(UTC)
        try:
            since = datetime.fromisoformat(cursors["quickbooks_last_scan_at"])
        except (KeyError, TypeError, ValueError):
            since = None
        try:
            last_full_scan = datetime.fromisoformat(cursors["quickbooks_last_full_scan_at"])
        except (KeyError, TypeError, ValueError):
            last_full_scan = None
        full_scan = (since is None or since.tzinfo is None or since > started
                     or last_full_scan is None or last_full_scan.tzinfo is None
                     or last_full_scan > started or started - last_full_scan >= timedelta(days=29)
                     or sorted(roots) != cursors.get("quickbooks_roots"))
        changes: list[DiscoveredFile] = []
        async with self.session() as client:
            for entity in sorted(roots):
                known_entity = {ref for ref in known if ref.startswith(f"{entity}/")}
                entity_full_scan = full_scan or not known_entity
                rows: list[dict] = []
                if not entity_full_scan:
                    response = await client.changes([entity], since=max(
                        since - timedelta(minutes=1), started - timedelta(days=29),
                    ))
                    groups = (response.get("CDCResponse") or [{}])[0].get("QueryResponse") or []
                    if not isinstance(groups, list) or any(not isinstance(group, dict) for group in groups):
                        raise IntegrationError("QuickBooks returned an invalid change response.")
                    rows = [row for group in groups for row in group.get(entity, [])]
                    entity_full_scan = len(rows) >= 1000 or any(group.get("totalCount", 0) >= 1000 for group in groups)
                    if entity_full_scan:
                        rows.clear()
                seen: set[str] = set()
                if entity_full_scan:
                    pages = client.query_pages(entity)
                else:
                    pages = _single_page(rows)
                async for page in pages:
                    for row in page:
                        if not isinstance(row, dict):
                            raise IntegrationError("QuickBooks returned an invalid record.")
                        reference = self._reference(entity, row)
                        seen.add(reference)
                        if row.get("status") == "Deleted":
                            if reference in known:
                                changes.extend(removals([reference]))
                            continue
                        discovered = self._discovered(entity, row, known)
                        if discovered:
                            if getattr(credentials, "realm_id", None):
                                discovered.source_owner = f"quickbooks:{credentials.realm_id}"
                            changes.append(discovered)
                if entity_full_scan:
                    # Offset pages can shift while records are edited. Verify every
                    # apparent omission before removing a live indexed snapshot.
                    for reference in sorted(known_entity - seen):
                        _, record_id = reference.split("/", 1)
                        try:
                            row = await client.record(entity, record_id)
                        except ResourceNotFound:
                            changes.extend(removals([reference]))
                            continue
                        if row.get("status") == "Deleted":
                            changes.extend(removals([reference]))
                            continue
                        discovered = self._discovered(entity, row, known)
                        if discovered:
                            if getattr(credentials, "realm_id", None):
                                discovered.source_owner = f"quickbooks:{credentials.realm_id}"
                            changes.append(discovered)
        changes.extend(removals(ref for ref in known if ref.split("/", 1)[0] not in roots))
        next_cursors = {**cursors, "quickbooks_last_scan_at": started.isoformat(),
                        "quickbooks_roots": sorted(roots)}
        if full_scan:
            next_cursors["quickbooks_last_full_scan_at"] = started.isoformat()
        return changes, next_cursors

    async def get_files_from_path(self, file_path: str, metadata=None, config=None, *args, **kwargs):
        try:
            entity, record_id = file_path.split("/", 1)
        except ValueError:
            raise ValueError("Invalid QuickBooks record path.") from None
        if entity not in self.INDEXED_ENTITIES:
            raise ValueError("Invalid QuickBooks record type.")
        credentials = await self.get_credentials()
        if not (self.credentials or {}).get("is_active", True):
            raise AccessDenied("QuickBooks is inactive.")
        if entity not in (credentials.root_folders or []):
            raise AccessDenied("This QuickBooks data category is not selected for sync.")
        async with self.session() as client:
            record = await client.record(entity, record_id)
        return io.BytesIO(self._document(entity, record).encode("utf-8"))
