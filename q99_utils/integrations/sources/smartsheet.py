"""Delegated Smartsheet OAuth grant shared by onboarding and chat tools."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import math
import re
import time
from typing import Awaitable, Callable

import httpx

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core import (
    AccessDenied,
    AppCredentialExpired,
    CredentialExpired,
    IntegrationError,
    SourceIntegrationInterface,
    register,
)
from q99_utils.models import OnboardingData
from q99_utils.models import PermissionTokens
from q99_utils.integrations.core import classify_change
from q99_utils.integrations.discovery import ChangeKind, DiscoveredFile, ResourceNode
from q99_utils.logger import get_logger


logger = get_logger(__name__)


# Fixed provider hosts: a configured region can never turn OAuth or MCP into an
# arbitrary outbound request.
REGIONS = {
    "https://api.smartsheet.com/2.0": (
        "https://app.smartsheet.com/b/authorize", "https://mcp.smartsheet.com"
    ),
    "https://api.smartsheet.eu/2.0": (
        "https://app.smartsheet.eu/b/authorize", "https://mcp.smartsheet.eu"
    ),
    "https://api.smartsheet.au/2.0": (
        "https://app.smartsheet.au/b/authorize", "https://mcp.smartsheet.au"
    ),
}
DEFAULT_API_BASE = "https://api.smartsheet.com/2.0"
SHEET_PAGE_SIZE = 100
_REFERENCE = re.compile(r"^sheets/([0-9]+)/pages/([1-9][0-9]*)$")


class SheetUnavailable(Exception):
    """A selected sheet was removed or the connected user lost access."""


class SmartsheetRateLimited(IntegrationError):
    """The provider could not verify the sheet before its request window reset."""


def _row_document(sheet: dict) -> str:
    """Keep names and row IDs alongside values so retrieved chunks retain context."""
    columns = {str(column["id"]): column["title"] for column in sheet.get("columns", [])}
    lines = [f"# {sheet.get('name') or 'Smartsheet sheet'}", ""]
    if sheet.get("permalink"):
        lines.extend([f"Source: {sheet['permalink']}", ""])
    for row in sheet.get("rows", []):
        lines.append(f"## Row {row.get('rowNumber', '?')} (ID {row['id']})")
        if row.get("parentId"):
            lines.append(f"Parent row ID: {row['parentId']}")
        for cell in row.get("cells", []):
            value = cell.get("displayValue")
            if value is None:
                value = cell.get("value")
            if value is None or value == "":
                continue
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            lines.append(f"{columns.get(str(cell.get('columnId')), 'Column')}: {value}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def region_urls(api_base: str | None) -> tuple[str, str, str]:
    base = (api_base or DEFAULT_API_BASE).rstrip("/")
    if base not in REGIONS:
        raise ValueError("Choose a supported Smartsheet region (US, EU or AU).")
    authorization_url, mcp_url = REGIONS[base]
    return base, authorization_url, mcp_url


async def exchange_token(
    *, api_base: str | None, client_id: str, client_secret: str,
    grant_type: str, value: str,
) -> dict:
    """Exchange a code or rotate the refresh grant at the region's token URL."""
    base, _, _ = region_urls(api_base)
    if grant_type not in {"authorization_code", "refresh_token"}:
        raise ValueError("Unsupported Smartsheet OAuth grant")
    field = "code" if grant_type == "authorization_code" else "refresh_token"
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(
            f"{base}/token",
            data={
                "grant_type": grant_type,
                field: value,
                "client_id": client_id,
                "client_secret": client_secret,
            },
        )
    if response.status_code >= 400:
        try:
            error = response.json().get("error")
        except (ValueError, AttributeError):
            error = None
        if error == "invalid_client":
            raise AppCredentialExpired("Smartsheet rejected the OAuth application.", source="smartsheet")
        if error == "invalid_grant":
            raise CredentialExpired("Reconnect Smartsheet to continue.", source="smartsheet")
        raise IntegrationError(f"Smartsheet token exchange failed ({response.status_code}).")
    payload = response.json()
    if not payload.get("access_token") or not payload.get("refresh_token"):
        raise IntegrationError("Smartsheet did not return a complete token pair.")
    return payload


class SmartsheetClient:
    def __init__(
        self,
        credentials: OnboardingData,
        on_refresh: Callable[[OnboardingData], Awaitable[None]] | None = None,
        reload_credentials: Callable[[], Awaitable[OnboardingData]] | None = None,
        acquire_refresh_lease: Callable[[], Awaitable[str | None]] | None = None,
        release_refresh_lease: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        if not credentials.api_key:
            raise CredentialExpired("Reconnect Smartsheet to continue.", source="smartsheet")
        self.credentials = credentials
        self.base, _, self.mcp_url = region_urls(credentials.api_base)
        self.on_refresh = on_refresh
        self.reload_credentials = reload_credentials
        self.acquire_refresh_lease = acquire_refresh_lease
        self.release_refresh_lease = release_refresh_lease
        self._refresh_lock = asyncio.Lock()

    async def _use_persisted_token(self, rejected_access_token: str) -> bool:
        if self.reload_credentials is None:
            return False
        latest = await self.reload_credentials()
        if latest.api_key == rejected_access_token:
            return False
        self.credentials = latest
        return True

    async def _refresh(self, rejected_access_token: str) -> None:
        async with self._refresh_lock:
            if self.credentials.api_key != rejected_access_token:
                return  # another request already persisted the replacement pair
            if await self._use_persisted_token(rejected_access_token):
                return

            lease = None
            if self.acquire_refresh_lease:
                # User Manager owns this Redis lease, so Engine and MCP share it.
                # Readers wait for the winner's persisted pair before trying again.
                for delay in (0, 0.5, 1, 2, 4, 8, 16, 16, 16, 16):
                    if delay:
                        await asyncio.sleep(delay)
                    if await self._use_persisted_token(rejected_access_token):
                        return
                    try:
                        lease = await self.acquire_refresh_lease()
                    except Exception as exc:
                        raise IntegrationError("Smartsheet token refresh is temporarily unavailable.") from exc
                    if lease:
                        break
                if not lease:
                    raise IntegrationError("Smartsheet token refresh is busy. Try again shortly.")
            try:
                if await self._use_persisted_token(rejected_access_token):
                    return
                credentials = self.credentials
                if not all((credentials.refresh_token, credentials.client_id, credentials.client_secret)):
                    raise CredentialExpired("Reconnect Smartsheet to continue.", source="smartsheet")
                try:
                    tokens = await exchange_token(
                        api_base=self.base,
                        client_id=credentials.client_id,
                        client_secret=credentials.client_secret,
                        grant_type="refresh_token",
                        value=credentials.refresh_token,
                    )
                except CredentialExpired:
                    if self.reload_credentials is None:
                        raise
                    # A worker from an older deployment may still be rotating the
                    # same pair without a lease during rollout.
                    for delay in (0.5, 1, 2, 4, 8, 16):
                        if await self._use_persisted_token(rejected_access_token):
                            return
                        await asyncio.sleep(delay)
                    if await self._use_persisted_token(rejected_access_token):
                        return
                    raise
                updated = credentials.model_copy(update={
                    "api_key": tokens["access_token"],
                    "refresh_token": tokens["refresh_token"],
                })
                if self.on_refresh:
                    await self.on_refresh(updated)
                self.credentials = updated
            finally:
                if lease and self.release_refresh_lease:
                    try:
                        await self.release_refresh_lease(lease)
                    except Exception:
                        logger.warning("Could not release Smartsheet refresh lease", exc_info=True)

    async def me(self) -> dict:
        """Validate the grant and refresh once before handing its token to MCP."""
        for attempt in range(2):
            access_token = self.credentials.api_key
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.get(
                    f"{self.base}/users/me",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            if response.status_code == 401 and attempt == 0:
                await self._refresh(access_token)
                continue
            if response.status_code == 401:
                raise CredentialExpired("Reconnect Smartsheet to continue.", source="smartsheet")
            if response.status_code == 403:
                raise AccessDenied("Smartsheet denied access to this account.")
            if response.status_code >= 400:
                raise IntegrationError(f"Smartsheet account check failed ({response.status_code}).")
            return response.json()
        raise AssertionError("Smartsheet account check exhausted its retry")

    async def get(self, path: str, *, params: dict | None = None) -> dict:
        """Read REST data with one token refresh and bounded provider throttling."""
        refreshed = False
        for attempt in range(6):
            access_token = self.credentials.api_key
            async with httpx.AsyncClient(timeout=40) as client:
                response = await client.get(
                    f"{self.base}/{path.lstrip('/')}",
                    params=params,
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            if response.status_code == 401 and not refreshed:
                await self._refresh(access_token)
                refreshed = True
                continue
            if response.status_code == 401:
                raise CredentialExpired("Reconnect Smartsheet to continue.", source="smartsheet")
            if response.status_code in (403, 404):
                raise SheetUnavailable("Smartsheet sheet is unavailable to this account.")
            if response.status_code == 429 and attempt < 5:
                raw = response.headers.get("Retry-After", "")
                reset = response.headers.get("X-RateLimit-Reset", "")
                if raw.isdecimal():
                    delay = min(int(raw), 30)
                elif reset.isdecimal():
                    delay = min(max(int(reset) - int(time.time()), 0), 30)
                else:
                    delay = min(2 ** attempt, 16)
                await asyncio.sleep(delay)
                continue
            if response.status_code == 429:
                raise SmartsheetRateLimited("Smartsheet is rate limiting this connection. Try the sync again shortly.")
            if response.status_code >= 400:
                raise IntegrationError(f"Smartsheet request failed ({response.status_code}).")
            return response.json()
        raise IntegrationError("Smartsheet request limit exceeded.")

    async def sheet_page(self, sheet_id: str, page: int) -> dict:
        return await self.get(
            f"sheets/{sheet_id}",
            params={"page": page, "pageSize": SHEET_PAGE_SIZE, "level": 2, "include": "ownerInfo"},
        )

    async def sheet_permissions(self, sheet_id: str, sheet: dict) -> list[str]:
        """Resolve direct, workspace and group shares to QuantOS email ACLs."""
        owner = sheet.get("owner")
        emails = {owner.strip().lower()} if isinstance(owner, str) and owner.strip() else set()
        group_ids: set[str] = set()
        # WORKSPACE includes both direct and inherited shares. One paginated
        # walk avoids doubling the rate-limit cost for every selected sheet.
        key = None
        seen_keys: set[str] = set()
        while True:
            params = {"assetType": "sheet", "assetId": sheet_id, "sharingInclude": "WORKSPACE"}
            if key:
                params["lastKey"] = key
            try:
                result = await self.get("shares", params=params)
            except SheetUnavailable as exc:
                raise IntegrationError("Smartsheet could not verify this sheet's shares.") from exc
            for share in result.get("items", []):
                if share.get("type") == "USER" and share.get("email"):
                    emails.add(share["email"].strip().lower())
                elif share.get("type") == "GROUP" and share.get("groupId"):
                    group_ids.add(str(share["groupId"]))
            key = result.get("lastKey")
            if not key:
                break
            if key in seen_keys:
                raise IntegrationError("Smartsheet repeated a share page.")
            seen_keys.add(key)
        for group_id in group_ids:
            try:
                group = await self.get(f"groups/{group_id}")
            except SheetUnavailable as exc:
                raise IntegrationError("Smartsheet could not verify a shared group.") from exc
            emails.update(member["email"].strip().lower() for member in group.get("members", []) if member.get("email"))
        return sorted(PermissionTokens.email(email) for email in emails if email)


@register(SourceEnum.smartsheet, SourceEnum.smartsheet_archive)
class SmartsheetIntegration(SourceIntegrationInterface):
    async def client(self, data: OnboardingData | None = None) -> SmartsheetClient:
        if data is not None:
            credentials = data if self.source == SourceEnum.smartsheet_archive else await self.with_company_app(data)
            if self.source == SourceEnum.smartsheet and not all((credentials.client_id, credentials.client_secret)):
                raise IntegrationError("Smartsheet's company OAuth app is unavailable. Try again shortly.")
            return SmartsheetClient(credentials)
        credentials = await self.get_credentials()
        if self.source != SourceEnum.smartsheet_archive:
            credentials = await self.with_company_app(credentials)
            if not all((credentials.client_id, credentials.client_secret)):
                raise IntegrationError("Smartsheet's company OAuth app is unavailable. Try again shortly.")
        async def reload_credentials() -> OnboardingData:
            latest = await self.get_credentials()
            return latest if self.source == SourceEnum.smartsheet_archive else await self.with_company_app(latest)

        async def acquire_refresh_lease() -> str | None:
            return await self.um_sdk.acquire_credential_refresh_lease(self.credential_id)

        async def release_refresh_lease(lease: str) -> None:
            await self.um_sdk.release_credential_refresh_lease(self.credential_id, lease)

        return SmartsheetClient(
            credentials, on_refresh=self.persist_tokens, reload_credentials=reload_credentials,
            acquire_refresh_lease=acquire_refresh_lease, release_refresh_lease=release_refresh_lease,
        )

    async def test_connection(self, data: OnboardingData) -> None:
        await (await self.client(data)).me()

    async def list_tree(self, path: str = "") -> tuple[list[ResourceNode], bool]:
        if path:
            return [], False
        client = await self.client()
        sheets = []
        page = 1
        while True:
            try:
                result = await client.get("sheets", params={"page": page, "pageSize": 100})
            except SheetUnavailable as exc:
                raise AccessDenied("Smartsheet could not list this account's sheets.") from exc
            sheets.extend(result.get("data", []))
            if page >= result.get("totalPages", 1):
                break
            page += 1
        return [
            ResourceNode(name=sheet["name"], path=str(sheet["id"]), node_type="folder")
            for sheet in sorted(sheets, key=lambda item: item["name"].casefold())
        ], False

    async def files_discovery(self) -> tuple[list[DiscoveredFile], dict]:
        if self.source != SourceEnum.smartsheet_archive:
            raise IntegrationError("Smartsheet indexing is configured by an administrator.")
        credentials = await self.get_credentials()
        if not (self.credentials or {}).get("is_active", True):
            raise AccessDenied("Activate Smartsheet before syncing.")
        selected = set(credentials.root_folders or [])
        if any(not str(sheet_id).isdecimal() for sheet_id in selected):
            raise IntegrationError("Select Smartsheet sheets from the browser.")

        store = self.context.file_store
        stored = await store.indexed_files(credential_id=self.credential_id, source=str(self.source)) if store and self.credential_id else {}
        cursors = await self.load_sync_cursors()
        versions = dict(cursors.get("sheet_versions") or {})
        found: set[str] = set()
        changed: list[DiscoveredFile] = []
        client = await self.client()

        for sheet_id in sorted(selected):
            prefix = f"sheets/{sheet_id}/pages/"
            old_refs = {ref for ref in stored if ref.startswith(prefix)}
            sheet_found: set[str] = set()
            sheet_changed: list[DiscoveredFile] = []
            permissions: list[str] | None = None
            first: dict = {}

            def retain_old_pages() -> None:
                found.update(old_refs)
                for ref in old_refs:
                    if sorted(stored[ref].permissions) != permissions:
                        changed.append(DiscoveredFile(
                            name=f"Smartsheet {sheet_id}.md", reference=ref,
                            source_owner=first.get("owner") if isinstance(first.get("owner"), str) else None,
                            permissions=permissions, change_kind=ChangeKind.PERMISSIONS_CHANGED,
                        ))

            def quarantine_old_pages() -> None:
                # A transient failure cannot prove the old readers still have
                # access. Hide without re-embedding on the next healthy sync.
                nonlocal permissions
                permissions = [PermissionTokens.UNVERIFIED_SOURCE_ACL]
                retain_old_pages()

            try:
                before = (await client.get(f"sheets/{sheet_id}/version"))["version"]
                first = await client.sheet_page(sheet_id, 1)
                try:
                    permissions = await client.sheet_permissions(sheet_id, first)
                except (CredentialExpired, AppCredentialExpired):
                    raise
                except (IntegrationError, httpx.HTTPError, KeyError, TypeError, ValueError):
                    quarantine_old_pages()
                    continue
                if not permissions:
                    quarantine_old_pages()
                    continue
                if versions.get(sheet_id) == before and old_refs:
                    retain_old_pages()
                    continue
                total_pages = max(1, math.ceil(first.get("totalRowCount", len(first.get("rows", []))) / SHEET_PAGE_SIZE))
                for page_number in range(1, total_pages + 1):
                    sheet = first if page_number == 1 else await client.sheet_page(sheet_id, page_number)
                    if not sheet.get("rows"):
                        continue
                    ref = f"{prefix}{page_number}"
                    sheet_found.add(ref)
                    body = _row_document(sheet).encode("utf-8")
                    digest = hashlib.sha256(body).hexdigest()
                    previous = stored.get(ref)
                    kind = (classify_change(
                        stored_modified_at=None, stored_hash=previous.content_hash,
                        stored_perms=previous.permissions, content_hash=digest,
                        source_modified_at=None, source_perms=permissions,
                    ) if previous else ChangeKind.ADDED)
                    if kind:
                        sheet_changed.append(DiscoveredFile(
                            name=f"{sheet.get('name') or sheet_id} - page {page_number}.md",
                            reference=ref, permissions=permissions, content_hash=digest,
                            source_owner=first.get("owner") if isinstance(first.get("owner"), str) else None,
                            file_size=len(body), mime_type="text/markdown", change_kind=kind,
                        ))
                after = (await client.get(f"sheets/{sheet_id}/version"))["version"]
                if before != after:
                    # The snapshot is inconsistent. Keep old content while applying
                    # the freshly checked ACL; the next run will read the new version.
                    retain_old_pages()
                    continue
            except SheetUnavailable:
                # The sheet is gone or no longer shared with the service account.
                versions.pop(sheet_id, None)
                continue
            except (CredentialExpired, AppCredentialExpired):
                raise
            except (IntegrationError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                # A failed ACL check cannot keep old readers. After a successful
                # check, a transient content/version error can keep the old pages.
                if permissions:
                    retain_old_pages()
                else:
                    quarantine_old_pages()
                logger.warning("Smartsheet sheet %s could not be fully checked", sheet_id, exc_info=True)
                continue
            found.update(sheet_found)
            changed.extend(sheet_changed)
            versions[sheet_id] = after

        for ref in stored.keys() - found:
            changed.append(DiscoveredFile(name="", reference=ref, change_kind=ChangeKind.REMOVED))
        for sheet_id in set(versions) - selected:
            versions.pop(sheet_id, None)
        return changed, {"sheet_versions": versions}

    async def get_files_from_path(self, file_path: str, metadata=None, config=None, *args, **kwargs):
        if self.source != SourceEnum.smartsheet_archive:
            raise AccessDenied("Smartsheet indexing is configured by an administrator.")
        match = _REFERENCE.fullmatch(file_path)
        if not match:
            raise ValueError("Invalid Smartsheet page reference")
        sheet_id, page = match.groups()
        credentials = await self.get_credentials()
        if not (self.credentials or {}).get("is_active", True):
            raise AccessDenied("Smartsheet is inactive.")
        if sheet_id not in (credentials.root_folders or []):
            raise AccessDenied("This Smartsheet sheet is not selected for sync.")
        sheet = await (await self.client()).sheet_page(sheet_id, int(page))
        if not sheet.get("rows"):
            return None
        return io.BytesIO(_row_document(sheet).encode("utf-8"))


__all__ = [
    "DEFAULT_API_BASE", "REGIONS", "SmartsheetClient", "SmartsheetIntegration",
    "exchange_token", "region_urls",
]
