"""Company Webex archive: attachments and transcripts through the customer's OAuth grant."""

from __future__ import annotations

import hashlib
import io
import re
from bisect import bisect_right
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import Message
from typing import Awaitable, Callable
from urllib.parse import quote, unquote

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core import SourceIntegrationInterface, register
from q99_utils.integrations.core.exceptions import (
    AccessDenied, AppCredentialExpired, CredentialExpired, CredentialValidationError,
    IntegrationError, ResourceNotFound,
)
from q99_utils.integrations.discovery import ChangeKind, DiscoveredFile, ResourceNode
from q99_utils.models import OnboardingData, PermissionTokens

from q99_utils.integrations.sources.webex_client import (
    WEBEX_API, WebexClient, WebexContentTooLarge, WebexContentUnscannable,
)
from q99_utils.integrations.sources.webex_content import (
    MAX_ATTACHMENT_BYTES,
    MAX_TRANSCRIPT_BYTES,
    attachment_decision,
    transcript_decision,
)


MAX_EVENT_PAGES = 20
MAX_ATTACHMENT_RECHECKS = 100
MAX_TRANSCRIPT_RECHECKS = 100
MAX_PENDING_EVENTS = 500
MAX_CATALOG_PAGES = 100
EVENT_STREAMS = (("messages", "deleted"), ("messages", "created"), ("meetingTranscripts", "created"))
INITIAL_EVENT_LOOKBACK_DAYS = 90
UNMAPPED = "webex_archive:unmapped"


def _source_permissions(permissions: list[str]) -> list[str]:
    """Local QuantOS readers are managed separately from Webex's host ACL."""
    return [permission for permission in permissions if not permission.startswith((
        "quantos:user:", "quantos:group_id:",
    ))]


def _date(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _webex_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _attachment_ref(room_id: str, message_id: str, url: str) -> str:
    return f"room/{quote(room_id, safe='')}/message/{quote(message_id, safe='')}/attachment/{quote(url, safe='')}"


def _transcript_name(title: str | None, meeting_id: str) -> str:
    if isinstance(title, str):
        safe = re.sub(r'[^\w .()-]+', ' ', title, flags=re.UNICODE)
        safe = re.sub(r'\s+', ' ', safe).strip(' .')[:100].rstrip(' .')
        if safe:
            return f"Webex transcript - {safe}.txt"
    return f"Webex transcript {meeting_id}.txt"


def _unverified_content(ref: str) -> DiscoveredFile:
    return DiscoveredFile(
        name=ref.rsplit("/", 1)[-1], reference=ref,
        permissions=[UNMAPPED], access_unverified=True,
        change_kind=ChangeKind.PERMISSIONS_CHANGED,
    )


@register(SourceEnum.webex_archive)
class WebexArchiveIntegration(SourceIntegrationInterface):
    async def _transcript_catalog(self, client: WebexClient, now: datetime) -> list[dict]:
        """List recent organizational transcripts, including ones with no compliance event."""
        configured = getattr(client.credentials, "site_name", None)
        sites: set[str] = {
            site.strip().lower().removeprefix("https://").rstrip("/")
            for site in configured.split(",") if site.strip()
        } if isinstance(configured, str) else set()
        next_url = None
        for _ in range(MAX_CATALOG_PAGES):
            try:
                response = await client._request(
                    "" if next_url else "/meetingTranscripts", absolute_url=next_url,
                    params=None if next_url else {"max": 100},
                )
            except AccessDenied:
                # Some Compliance Officer grants cannot list the caller's own meetings.
                # An explicitly configured site can still be queried organization-wide.
                if sites:
                    break
                return []
            items = response.json().get("items")
            if not isinstance(items, list):
                raise IntegrationError("Webex returned an invalid transcript catalog page.")
            sites.update(item["siteUrl"] for item in items if isinstance(item, dict)
                         and isinstance(item.get("siteUrl"), str) and item["siteUrl"])
            next_url = (response.links.get("next") or {}).get("url")
            if not next_url:
                break
        else:
            raise IntegrationError("Webex transcript catalog exceeded the page limit.")

        # Webex requires a site URL for a Compliance Officer and a window of at most 30 days.
        # The caller's own transcript catalog supplies site URLs without extra OAuth scopes.
        cutoff = now - timedelta(days=INITIAL_EVENT_LOOKBACK_DAYS)
        found: dict[str, dict] = {}
        for site in sorted(sites):
            start = cutoff
            while start < now:
                end = min(start + timedelta(days=29), now)
                next_url = None
                for _ in range(MAX_CATALOG_PAGES):
                    response = await client._request(
                        "" if next_url else "/admin/meetingTranscripts",
                        absolute_url=next_url,
                        params=None if next_url else {
                            "siteUrl": site, "from": _webex_time(start),
                            "to": _webex_time(end), "max": 100,
                        },
                    )
                    items = response.json().get("items")
                    if not isinstance(items, list):
                        raise IntegrationError("Webex returned an invalid organizational transcript page.")
                    for item in items:
                        if not isinstance(item, dict) or item.get("status") not in {"available", "deleted"}:
                            continue
                        meeting_id, transcript_id = item.get("meetingId"), item.get("id")
                        created = item.get("startTime")
                        if not (isinstance(meeting_id, str) and isinstance(transcript_id, str)
                                and isinstance(created, str) and (_date(created) or 0) >= int(cutoff.timestamp())):
                            continue
                        found[transcript_id] = {
                            "resource": "meetingTranscripts",
                            "type": "deleted" if item["status"] == "deleted" else "created",
                            "created": created,
                            "data": {"id": transcript_id, "meetingId": meeting_id,
                                     "meetingTitle": item.get("meetingTopic")},
                        }
                    next_url = (response.links.get("next") or {}).get("url")
                    if not next_url:
                        break
                else:
                    raise IntegrationError("Webex organizational transcripts exceeded the page limit.")
                start = end
        return list(found.values())

    async def list_tree(self, path: str = "") -> tuple[list[ResourceNode], bool]:
        """Browse spaces and meetings seen in compliance events during the last 90 days."""
        nodes, next_cursor = await self.list_tree_page(path)
        return nodes, bool(next_cursor)

    async def list_tree_page(self, path: str = "", cursor: str | None = None) -> tuple[list[ResourceNode], str | None]:
        """Return one bounded page of browse results and its Webex continuation link."""
        if not path:
            if cursor:
                raise ValueError("A Webex browse cursor requires a category.")
            return [
                ResourceNode(name="Spaces", path="room", node_type="folder", has_children=True),
                ResourceNode(name="Meetings with transcripts", path="meeting", node_type="folder", has_children=True),
            ], None
        if path not in {"room", "meeting"}:
            return [], None

        client = await self.client()
        now = datetime.now(timezone.utc)
        resource = "messages" if path == "room" else "meetingTranscripts"
        if cursor and (not cursor.startswith("https://webexapis.com/v1/events?")):
            raise ValueError("Invalid Webex browse cursor.")
        seen: dict[str, tuple[dict, str | None]] = {}
        next_url = cursor
        for _ in range(MAX_EVENT_PAGES):
            response = await client._request(
                "" if next_url else "/events", absolute_url=next_url,
                params=None if next_url else {
                    "from": (now - timedelta(days=INITIAL_EVENT_LOOKBACK_DAYS) + timedelta(minutes=5)).isoformat(),
                    "to": now.isoformat(), "max": 100, "resource": resource, "type": "created",
                },
            )
            events = response.json().get("items")
            if not isinstance(events, list):
                raise IntegrationError("Webex returned an invalid events page.")
            for event in events:
                if (event.get("resource"), event.get("type")) != (resource, "created"):
                    continue
                data = event.get("data") or {}
                identifier = data.get("roomId" if path == "room" else "meetingId")
                if isinstance(identifier, str) and identifier and (path == "meeting" or data.get("files")):
                    seen[identifier] = (data, event.get("created"))
            next_url = (response.links.get("next") or {}).get("url")
            if not next_url:
                break

        if path == "meeting" and not next_url:
            available_meetings: set[str] = set()
            deleted_meetings: set[str] = set()
            for event in await self._transcript_catalog(client, now):
                meeting_id = event["data"]["meetingId"]
                if event["type"] == "deleted":
                    deleted_meetings.add(meeting_id)
                else:
                    available_meetings.add(meeting_id)
                    seen[meeting_id] = (event["data"], event["created"])
            for meeting_id in deleted_meetings - available_meetings:
                seen.pop(meeting_id, None)

        nodes = []
        for identifier, (data, created) in seen.items():
            if path == "room" and data.get("roomType") == "direct":
                continue
            title = data.get("title") or data.get("meetingTitle") or identifier
            details = {}
            if path == "meeting" or title == identifier or (path == "room" and data.get("roomType") != "group"):
                endpoint = "/rooms" if path == "room" else "/admin/meetings"
                try:
                    details = await client._json(f"{endpoint}/{quote(identifier, safe='')}")
                    title = details.get("title") or title
                except (ResourceNotFound, AccessDenied):
                    if path == "room" and data.get("roomType") != "group":
                        continue
            if path == "room" and data.get("roomType") != "group" and details.get("type") != "group":
                continue
            if path == "meeting":
                date = _date(details.get("start") or data.get("start") or created)
                day = datetime.fromtimestamp(date, timezone.utc).strftime("%Y-%m-%d") if date else None
                host = details.get("hostEmail") or data.get("hostEmail")
                title = " · ".join(str(part) for part in (title, day, host) if part)
            nodes.append(ResourceNode(
                name=str(title), path=f"{path}/{quote(identifier, safe='')}", node_type="folder",
            ))
        return sorted(nodes, key=lambda node: node.name.casefold()), next_url

    @staticmethod
    def _selected(reference: str, roots: list[str] | None) -> bool:
        if roots is None:  # Connections created before the selector indexed both sources.
            return True
        return any(reference == root or reference.startswith(root + "/") for root in roots)

    def has_more_discovery_pages(self, cursors: dict | None) -> bool:
        return "webex_events_stream" in (cursors or {}) or bool((cursors or {}).get("webex_events_next"))

    def discovery_metrics(self, cursors: dict | None) -> dict:
        return {"skipped": (cursors or {}).get("webex_skipped")}

    async def discovery_succeeded(self) -> None:
        await self.persist_tokens(await self.get_credentials())

    async def client(self, data: OnboardingData | None = None) -> WebexClient:
        if data is not None:
            return WebexClient(await self.with_company_app(data))
        credentials = await self.with_company_app(await self.get_credentials())
        return WebexClient(
            credentials, on_refresh=self.persist_tokens,
            reload_credentials=self.reload_with_company_app,
        )

    async def test_connection(self, data: OnboardingData | None = None) -> None:
        client = await self.client(data)
        await client._refresh()
        events = await client._json("/events", params={"max": 1})
        if data is not None:
            data.api_key = client.credentials.api_key
            data.refresh_token = client.credentials.refresh_token
        if not isinstance(events.get("items"), list):
            raise CredentialValidationError("Webex did not return an events list.", source="webex_archive")

    async def _room_permissions(self, client: WebexClient, room_id: str) -> list[str]:
        """Fail closed if the provider cannot prove current membership."""
        try:
            response = await client._request("/memberships", params={"roomId": room_id, "max": 100})
            tokens: set[str] = set()
            while True:
                items = response.json().get("items")
                if not isinstance(items, list):
                    raise IntegrationError("Webex returned an invalid membership page.")
                for member in items:
                    address = member.get("personEmail")
                    if isinstance(address, str) and "@" in address:
                        tokens.add(PermissionTokens.email(address))
                next_url = (response.links.get("next") or {}).get("url")
                if not next_url:
                    break
                response = await client._request("", absolute_url=next_url)
            return sorted(tokens) or [UNMAPPED]
        except (ResourceNotFound, AccessDenied):
            return [UNMAPPED]

    @staticmethod
    async def _is_group_room(client: WebexClient, room_id: str, room_type: str | None = None) -> bool:
        """Only group spaces are eligible; missing event type must be checked with Webex."""
        if room_type in {"group", "direct"}:
            return room_type == "group"
        try:
            details = await client._json(f"/rooms/{quote(room_id, safe='')}")
        except ResourceNotFound:
            return False
        return details.get("type") == "group"

    async def _transcript_text(self, client: WebexClient, meeting_id: str, transcript_id: str) -> str | None:
        url = (
            f"{WEBEX_API}/meetingTranscripts/{quote(transcript_id, safe='')}/download"
            f"?meetingId={quote(meeting_id, safe='')}&format=txt"
        )
        raw = (await client.download(url, MAX_TRANSCRIPT_BYTES)).decode("utf-8-sig")
        decision, clean = transcript_decision(raw)
        return clean if decision.accepted else None

    async def get_files_from_path(self, file_path: str, metadata=None, config=None, *args, **kwargs):
        client = await self.client()
        if file_path.startswith("room/") and "/attachment/" in file_path:
            url = unquote(file_path.split("/attachment/", 1)[1])
            return io.BytesIO(await client.download(url, MAX_ATTACHMENT_BYTES))
        if file_path.startswith("meeting/") and "/transcript/" in file_path:
            parts = file_path.split("/")
            if len(parts) != 4:
                raise ValueError("Invalid Webex transcript reference.")
            clean = await self._transcript_text(client, unquote(parts[1]), unquote(parts[3]))
            if clean is None:
                raise ResourceNotFound("Webex transcript has no indexable text.", source="webex_archive")
            return io.BytesIO(clean.encode("utf-8"))
        raise ValueError("Invalid Webex archive reference.")

    async def _created_message(
        self,
        event: dict,
        client: WebexClient,
        known: dict,
        acl: Callable[[str], Awaitable[list[str]]],
        skipped: Counter[str],
        verified_files: list[str] | None = None,
    ) -> list[DiscoveredFile]:
        data = event.get("data") or {}
        message_id, room_id = data.get("id"), data.get("roomId")
        if not (message_id and room_id):
            return []

        files = verified_files if verified_files is not None else data.get("files") or []
        owner = data.get("personEmail")
        if files and verified_files is None:
            try:
                message = await client._json(f"/messages/{quote(message_id, safe='')}")
                files = message.get("files")
                owner = owner or message.get("personEmail")
            except (ResourceNotFound, AccessDenied):
                skipped["unavailable"] += 1
                return []
        if not isinstance(files, list):
            return []

        changes = []
        for url in files:
            if not isinstance(url, str):
                skipped["invalid_metadata"] += 1
                continue
            ref = _attachment_ref(room_id, message_id, url)
            if ref in known:
                continue
            try:
                details = await client.file_details(url)
            except (ResourceNotFound, AccessDenied, WebexContentUnscannable):
                skipped["unavailable"] += 1
                continue
            except ValueError:
                skipped["invalid_metadata"] += 1
                continue
            header = Message()
            header["Content-Disposition"] = details.get("content_disposition") or ""
            name = (header.get_filename() or "").replace("\\", "/").rsplit("/", 1)[-1]
            try:
                size = int(details["content_length"]) if details.get("content_length") else None
            except (TypeError, ValueError):
                size = None
            decision = attachment_decision(name, size, details.get("content_type"))
            if not decision.accepted:
                skipped[decision.reason] += 1
                continue
            changes.append(DiscoveredFile(
                name=name, reference=ref, file_size=size,
                mime_type=details.get("content_type"),
                source_owner=owner.strip().lower() if isinstance(owner, str) else None,
                source_modified_at=_date(event.get("created")),
                permissions=await acl(room_id),
            ))
        return changes

    async def _created_transcript(
        self, event: dict, client: WebexClient, known: dict, skipped: Counter[str],
    ) -> DiscoveredFile | None:
        data = event.get("data") or {}
        meeting_id, transcript_id = data.get("meetingId"), data.get("id")
        if not (meeting_id and transcript_id):
            return None
        ref = f"meeting/{quote(meeting_id, safe='')}/transcript/{quote(transcript_id, safe='')}"
        previous = known.get(ref)
        host = data.get("hostEmail")
        title = data.get("meetingTitle") or data.get("meetingTopic")
        title = title.strip() if isinstance(title, str) else None
        needs_host = not isinstance(host, str) or "@" not in host
        needs_title = not title and (not previous or previous.name == _transcript_name(None, meeting_id))
        if needs_host or needs_title:
            try:
                meeting = await client._json(f"/admin/meetings/{quote(meeting_id, safe='')}")
            except AccessDenied:
                if needs_host and previous:
                    return _unverified_content(ref)
                if needs_host:
                    skipped["missing_host"] += 1
                    return None
                meeting = {}
            except ResourceNotFound:
                if needs_host:
                    skipped["missing_host"] += 1
                    return None
                meeting = {}
            if not isinstance(meeting, dict):
                meeting = {}
            host = host if not needs_host else meeting.get("hostEmail")
            meeting_title = meeting.get("title")
            title = title or (meeting_title.strip() if isinstance(meeting_title, str) else None)
        if not isinstance(host, str) or "@" not in host:
            skipped["missing_host"] += 1
            return None
        permissions = [PermissionTokens.email(host)]
        name = _transcript_name(title, meeting_id) if title else (
            previous.name if previous and previous.name else _transcript_name(None, meeting_id)
        )
        if previous:
            if _source_permissions(previous.permissions) != permissions:
                return DiscoveredFile(
                    name=name, reference=ref,
                    source_owner=host.strip().lower(), permissions=permissions,
                    change_kind=ChangeKind.PERMISSIONS_CHANGED,
                )
            if title and previous.name != name:
                return DiscoveredFile(name=name, reference=ref, change_kind=ChangeKind.METADATA_CHANGED)
            return None
        try:
            clean = await self._transcript_text(client, meeting_id, transcript_id)
        except AccessDenied:
            if ref in known:
                return _unverified_content(ref)
            skipped["unavailable"] += 1
            return None
        except ResourceNotFound:
            skipped["unavailable"] += 1
            return None
        except WebexContentTooLarge:
            skipped["oversized"] += 1
            return None
        if clean is None:
            skipped["empty_or_too_short"] += 1
            return None

        encoded = clean.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        return DiscoveredFile(
            name=name, reference=ref,
            mime_type="text/plain", file_size=len(encoded), content_hash=digest,
            source_owner=host.strip().lower(),
            source_modified_at=_date(event.get("created")), permissions=permissions,
            change_kind=ChangeKind.ADDED,
        )

    async def _transcript_ids(self, client: WebexClient, meeting_id: str) -> set[str]:
        try:
            response = await client._request(
                "/meetingTranscripts", params={"meetingId": meeting_id, "max": 100},
            )
        except ResourceNotFound:
            return set()
        available: set[str] = set()
        while True:
            items = response.json().get("items")
            if not isinstance(items, list):
                raise IntegrationError("Webex returned an invalid transcript page.")
            available.update(
                item["id"] for item in items
                if isinstance(item, dict) and isinstance(item.get("id"), str)
                and item.get("status") != "deleted"
            )
            next_page = (response.links.get("next") or {}).get("url")
            if not next_page:
                return available
            response = await client._request("", absolute_url=next_page)

    async def _rechecked_transcript(
        self, client: WebexClient, ref: str, meeting_id: str, transcript_id: str,
        previous_hash: str | None, permissions: list[str], name: str | None,
    ) -> DiscoveredFile | None:
        try:
            clean = await self._transcript_text(client, meeting_id, transcript_id)
        except ResourceNotFound:
            clean = None
        except WebexContentTooLarge:
            clean = None
        if clean is None:
            return DiscoveredFile(
                name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED,
            )
        encoded = clean.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        if digest == previous_hash:
            return None
        return DiscoveredFile(
            name=name or _transcript_name(None, meeting_id), reference=ref,
            mime_type="text/plain", file_size=len(encoded), content_hash=digest,
            source_owner=(permissions[0][6:] if permissions and permissions[0].startswith("email:") else None),
            permissions=permissions, change_kind=ChangeKind.UPDATED,
        )

    async def _recheck_attachments(
        self, client: WebexClient, known: dict, current: dict, retention_cutoff: datetime,
        deleted_message_prefixes: set[str], removed_refs: set[str], added_refs: set[str],
        group_room: Callable[[str], Awaitable[bool | None]],
        acl: Callable[[str], Awaitable[list[str]]], skipped: Counter[str],
    ) -> list[DiscoveredFile]:
        """Reconcile a bounded slice of indexed messages in case a deletion event was missed."""
        refs = sorted(ref for ref in known if ref.startswith("room/") and "/attachment/" in ref)
        previous = current.get("webex_attachment_recheck_after")
        start = bisect_right(refs, previous) if isinstance(previous, str) else 0
        if start == len(refs):
            start = 0
        batch = refs[start:start + MAX_ATTACHMENT_RECHECKS]
        messages: dict[tuple[str, str], list[str]] = {}
        for ref in batch:
            parts = ref.split("/", 5)
            if len(parts) == 6 and parts[2] == "message" and parts[4] == "attachment":
                messages.setdefault((unquote(parts[1]), unquote(parts[3])), []).append(ref)

        changes: list[DiscoveredFile] = []
        for (room_id, message_id), message_refs in messages.items():
            prefix = _attachment_ref(room_id, message_id, "")
            if prefix in deleted_message_prefixes:
                removed = message_refs
            else:
                is_group = await group_room(room_id)
                if is_group is None:
                    continue
                if not is_group:
                    removed = message_refs
                else:
                    try:
                        message = await client._json(f"/messages/{quote(message_id, safe='')}")
                    except ResourceNotFound:
                        removed = message_refs
                    except AccessDenied:
                        changes.extend(_unverified_content(ref) for ref in message_refs)
                        continue
                    else:
                        if not isinstance(message, dict) or message.get("id") != message_id:
                            raise IntegrationError("Webex returned an invalid message for attachment reconciliation.")
                        files = message.get("files") or []
                        if not isinstance(files, list) or any(not isinstance(url, str) for url in files):
                            raise IntegrationError("Webex returned invalid message attachments.")
                        live_refs = {_attachment_ref(room_id, message_id, url) for url in files}
                        removed = [ref for ref in message_refs if ref not in live_refs]
                        new_urls = [url for url in files
                                    if _attachment_ref(room_id, message_id, url) not in known
                                    and _attachment_ref(room_id, message_id, url) not in added_refs]
                        if new_urls:
                            created = message.get("created")
                            if not created:
                                timestamp = next((known[ref].source_modified_at for ref in message_refs
                                                  if known[ref].source_modified_at is not None), None)
                                created = datetime.fromtimestamp(timestamp, timezone.utc).isoformat() if timestamp else None
                            if created and (_date(created) or 0) >= int(retention_cutoff.timestamp()):
                                new_files = await self._created_message(
                                    {"data": {"id": message_id, "roomId": room_id,
                                              "personEmail": message.get("personEmail")}, "created": created},
                                    client, known, acl, skipped, verified_files=new_urls,
                                )
                                changes.extend(new_files)
                                added_refs.update(file.reference for file in new_files)
            for ref in removed:
                if ref not in removed_refs:
                    changes.append(DiscoveredFile(
                        name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED,
                    ))
                    removed_refs.add(ref)

        if start + MAX_ATTACHMENT_RECHECKS < len(refs):
            current["webex_attachment_recheck_after"] = batch[-1]
        else:
            current.pop("webex_attachment_recheck_after", None)
        return changes

    async def files_discovery(self, max_event_pages: int = MAX_EVENT_PAGES) -> tuple[list[DiscoveredFile], dict]:
        if max_event_pages < 1:
            raise ValueError("max_event_pages must be positive.")
        roots = (await self.get_credentials()).root_folders
        current = await self.load_sync_cursors()
        if roots == []:
            known = await self.context.file_store.indexed_files(
                credential_id=self.credential_id, source=str(self.source),
            ) if self.credential_id and self.context.file_store else {}
            return [
                DiscoveredFile(name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED)
                for ref in known
            ], {}
        client = await self.client()
        now = datetime.now(timezone.utc)
        next_url = current.get("webex_events_next")
        try:
            stream_index = int(current.get("webex_events_stream") or 0)
        except (TypeError, ValueError):
            stream_index = 0
        if not 0 <= stream_index < len(EVENT_STREAMS):
            stream_index = 0
            next_url = None
        resuming_window = bool(next_url or "webex_events_stream" in current)
        if next_url and "webex_events_stream" not in current:
            next_url = None
        window_end = current.get("webex_events_to") or now.isoformat()
        retention_cutoff = now - timedelta(days=INITIAL_EVENT_LOOKBACK_DAYS)
        oldest = retention_cutoff + timedelta(minutes=5)
        saved_since = current.get("webex_events_from")
        try:
            parsed_since = datetime.fromisoformat(saved_since.replace("Z", "+00:00")) if saved_since else oldest
            if parsed_since.tzinfo is None:
                parsed_since = parsed_since.replace(tzinfo=timezone.utc)
        except (AttributeError, ValueError):
            parsed_since = oldest
        # Keep an in-progress page window even after its 90-day edge moves past
        # the provider cutoff. Restart a cursor abandoned for over a day.
        window_started = _date(window_end)
        abandoned = window_started is None or window_started < int((now - timedelta(days=1)).timestamp())
        if parsed_since < retention_cutoff and (not resuming_window or abandoned):
            next_url = None
            stream_index = 0
            resuming_window = False
            window_end = now.isoformat()
            parsed_since = oldest
        since = (parsed_since if resuming_window else max(parsed_since, oldest)).isoformat()
        known = await self.context.file_store.indexed_files(
            credential_id=self.credential_id, source=str(self.source),
        ) if self.credential_id and self.context.file_store else {}
        changes: list[DiscoveredFile] = []
        for ref in known:
            if not self._selected(ref, roots):
                changes.append(DiscoveredFile(
                    name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED,
                ))
        known = {
            ref: previous for ref, previous in known.items()
            if self._selected(ref, roots)
        }
        skipped: Counter[str] = Counter(current.get("webex_skipped") or {}) if resuming_window else Counter()
        pending_events = dict(current.get("webex_pending_events") or {})
        new_pending: dict[str, dict] = {}
        room_acl: dict[str, list[str]] = {}
        group_rooms: dict[str, bool | None] = {}
        deleted_message_prefixes: set[str] = set(current.get("webex_deleted_messages") or [])

        async def acl(room_id: str) -> list[str]:
            if room_id not in room_acl:
                room_acl[room_id] = await self._room_permissions(client, room_id)
            return room_acl[room_id]

        async def group_room(room_id: str, room_type: str | None = None) -> bool | None:
            if room_id not in group_rooms:
                try:
                    group_rooms[room_id] = await self._is_group_room(client, room_id, room_type)
                except AccessDenied:
                    group_rooms[room_id] = None
            return group_rooms[room_id]

        async def created_event(event: dict) -> None:
            data = event.get("data") or {}
            kind = (event.get("resource"), event.get("type"))
            if kind == ("messages", "created"):
                room_id = data.get("roomId")
                if not (room_id and data.get("files") and self._selected(
                    f"room/{quote(room_id, safe='')}", roots,
                )):
                    return
                if _attachment_ref(room_id, data.get("id"), "") in deleted_message_prefixes:
                    return
                key = f"message:{room_id}:{data.get('id')}"
                new_pending.pop(key, None)
                is_group = await group_room(room_id, data.get("roomType"))
                if is_group is False:
                    return
                before = skipped["unavailable"]
                if is_group is None:
                    skipped["unavailable"] += 1
                else:
                    changes.extend(await self._created_message(event, client, known, acl, skipped))
                if skipped["unavailable"] > before:
                    # Keep only identifiers. The retry fetches the current message and file URLs.
                    new_pending[key] = {
                        "resource": "messages", "type": "created", "created": event.get("created"),
                        "retry_since": event.get("retry_since") or now.isoformat(),
                        "data": {"id": data.get("id"), "roomId": room_id,
                                 "roomType": data.get("roomType"),
                                 "personEmail": data.get("personEmail"), "files": ["retry"]},
                    }
            elif kind == ("meetingTranscripts", "created"):
                meeting_id = data.get("meetingId")
                if not (meeting_id and self._selected(f"meeting/{quote(meeting_id, safe='')}", roots)):
                    return
                key = f"transcript:{meeting_id}:{data.get('id')}"
                new_pending.pop(key, None)
                before = skipped["unavailable"] + skipped["missing_host"]
                transcript = await self._created_transcript(event, client, known, skipped)
                if transcript:
                    changes.append(transcript)
                if skipped["unavailable"] + skipped["missing_host"] > before:
                    new_pending[key] = {
                        "resource": "meetingTranscripts", "type": "created", "created": event.get("created"),
                        "retry_since": event.get("retry_since") or now.isoformat(),
                        "data": {"id": data.get("id"), "meetingId": meeting_id,
                                 "hostEmail": data.get("hostEmail")},
                    }

        # Retry events that could not be indexed in an earlier checkpoint.
        for key, event in pending_events.items():
            created = _date(event.get("created") or event.get("retry_since"))
            if created is not None and created < int(retention_cutoff.timestamp()):
                continue
            await created_event(event)

        pages = 0
        while pages < max_event_pages and stream_index < len(EVENT_STREAMS):
            resource, event_type = EVENT_STREAMS[stream_index]
            response = await client._request(
                "" if next_url else "/events",
                absolute_url=next_url,
                params=None if next_url else {
                    "from": since, "to": window_end, "max": 100,
                    "resource": resource, "type": event_type,
                },
            )
            pages += 1
            events = response.json().get("items")
            if not isinstance(events, list):
                raise IntegrationError("Webex returned an invalid events page.")
            for event in events:
                data = event.get("data") or {}
                kind = (event.get("resource"), event.get("type"))
                if kind != (resource, event_type):
                    continue
                if kind == ("messages", "created"):
                    await created_event(event)
                elif kind == ("messages", "deleted"):
                    message_id, room_id = data.get("id"), data.get("roomId")
                    if not (message_id and room_id):
                        continue
                    prefix = _attachment_ref(room_id, message_id, "")
                    deleted_message_prefixes.add(prefix)
                    new_pending.pop(f"message:{room_id}:{message_id}", None)
                    changes.extend(
                        DiscoveredFile(name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED)
                        for ref in known if ref.startswith(prefix)
                    )
                elif kind == ("meetingTranscripts", "created"):
                    await created_event(event)
            next_url = (response.links.get("next") or {}).get("url")
            if not next_url:
                stream_index += 1

        if stream_index == len(EVENT_STREAMS):
            if self._selected("meeting", roots):
                already_changed = {change.reference for change in changes}
                for event in await self._transcript_catalog(client, now):
                    data = event["data"]
                    meeting_id, transcript_id = data["meetingId"], data["id"]
                    ref = f"meeting/{quote(meeting_id, safe='')}/transcript/{quote(transcript_id, safe='')}"
                    if not self._selected(ref, roots):
                        continue
                    if event["type"] == "deleted":
                        changes[:] = [change for change in changes if change.reference != ref]
                        new_pending.pop(f"transcript:{meeting_id}:{transcript_id}", None)
                        if ref in known:
                            changes.append(DiscoveredFile(
                                name=ref.rsplit("/", 1)[-1], reference=ref,
                                change_kind=ChangeKind.REMOVED,
                            ))
                        continue
                    if ref in already_changed:
                        continue
                    transcript = await self._created_transcript(event, client, known, skipped)
                    if transcript:
                        changes.append(transcript)
                        already_changed.add(ref)
            removed_refs = {change.reference for change in changes if change.change_kind == ChangeKind.REMOVED}
            updated_refs = {change.reference for change in changes if change.change_kind == ChangeKind.UPDATED}
            unverified_refs = {change.reference for change in changes if change.access_unverified}
            added_refs = {change.reference for change in changes if change.change_kind == ChangeKind.ADDED}
            changes.extend(await self._recheck_attachments(
                client, known, current, retention_cutoff, deleted_message_prefixes,
                removed_refs, added_refs, group_room, acl, skipped,
            ))
            unverified_refs.update(change.reference for change in changes if change.access_unverified)
            transcript_refs = sorted(
                ref for ref in known if ref.startswith("meeting/")
                and "/transcript/" in ref and len(ref.split("/")) == 4
            )
            transcript_ref_set = set(transcript_refs)
            transcript_names = {
                change.reference: change.name for change in changes
                if change.reference in transcript_ref_set
                and change.change_kind in {ChangeKind.METADATA_CHANGED, ChangeKind.PERMISSIONS_CHANGED}
            }
            previous_recheck = current.get("webex_transcript_recheck_after")
            due = _date(current.get("webex_transcript_recheck_due"))
            recheck_due = isinstance(previous_recheck, str) or due is None or due <= int(now.timestamp())
            recheck_start = bisect_right(transcript_refs, previous_recheck) if isinstance(previous_recheck, str) else 0
            if recheck_start == len(transcript_refs):
                recheck_start = 0
            recheck_refs = set(transcript_refs[recheck_start:recheck_start + MAX_TRANSCRIPT_RECHECKS]) if recheck_due else set()
            transcript_ids: dict[str, set[str] | None] = {}
            meeting_hosts: dict[str, list[str]] = {}

            for ref, previous in known.items():
                if ref in removed_refs or ref in unverified_refs:
                    continue
                if ref in transcript_ref_set:
                    parts = ref.split("/")
                    meeting_id, transcript_id = unquote(parts[1]), unquote(parts[3])
                    if meeting_id not in transcript_ids:
                        try:
                            transcript_ids[meeting_id] = await self._transcript_ids(client, meeting_id)
                        except AccessDenied:
                            transcript_ids[meeting_id] = None
                    available = transcript_ids[meeting_id]
                    if available is None:
                        changes.append(_unverified_content(ref))
                        continue
                    # The caller's transcript list may omit another host's meeting.
                    # A missing ID is not proof that the organizational copy was deleted.
                    if meeting_id not in meeting_hosts:
                        try:
                            meeting = await client._json(f"/admin/meetings/{quote(meeting_id, safe='')}")
                        except ResourceNotFound:
                            meeting = {}
                        except AccessDenied:
                            meeting = {}
                        host = meeting.get("hostEmail")
                        meeting_hosts[meeting_id] = (
                            [PermissionTokens.email(host)] if isinstance(host, str) and "@" in host else [UNMAPPED]
                        )
                    permissions = meeting_hosts[meeting_id]
                    if permissions == [UNMAPPED]:
                        changes.append(_unverified_content(ref))
                        continue
                    if ref in recheck_refs and ref not in updated_refs:
                        try:
                            changed = await self._rechecked_transcript(
                                client, ref, meeting_id, transcript_id, previous.content_hash, permissions,
                                transcript_names.get(ref) or previous.name,
                            )
                        except AccessDenied:
                            changes.append(_unverified_content(ref))
                            continue
                        if changed:
                            changes.append(changed)
                            continue
                    if ref not in transcript_names and _source_permissions(previous.permissions) != permissions:
                        changes.append(DiscoveredFile(
                            name=previous.name or _transcript_name(None, meeting_id), reference=ref,
                            source_owner=(permissions[0][6:] if permissions and permissions[0].startswith("email:")
                                          else None),
                            permissions=permissions, change_kind=ChangeKind.PERMISSIONS_CHANGED,
                        ))
                    continue
                if not ref.startswith("room/"):
                    continue
                room_id = unquote(ref.split("/", 2)[1])
                is_group = await group_room(room_id)
                if is_group is None:
                    changes.append(_unverified_content(ref))
                    continue
                if not is_group:
                    changes.append(DiscoveredFile(
                        name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED,
                    ))
                    continue
                permissions = await acl(room_id)
                if previous.permissions != permissions:
                    changes.append(DiscoveredFile(
                        name=ref.rsplit("/", 1)[-1], reference=ref,
                        permissions=permissions, change_kind=ChangeKind.PERMISSIONS_CHANGED,
                    ))
            if recheck_due:
                if recheck_start + MAX_TRANSCRIPT_RECHECKS < len(transcript_refs):
                    current["webex_transcript_recheck_after"] = transcript_refs[recheck_start + MAX_TRANSCRIPT_RECHECKS - 1]
                else:
                    current.pop("webex_transcript_recheck_after", None)
                    current["webex_transcript_recheck_due"] = (now + timedelta(days=1)).isoformat()

        if deleted_message_prefixes:
            changes = [
                change for change in changes
                if change.change_kind == ChangeKind.REMOVED
                or not any(change.reference.startswith(prefix) for prefix in deleted_message_prefixes)
            ]

        if stream_index < len(EVENT_STREAMS):
            current.update(webex_events_stream=stream_index, webex_events_from=since, webex_events_to=window_end)
            if next_url:
                current["webex_events_next"] = next_url
            else:
                current.pop("webex_events_next", None)
            current["webex_deleted_messages"] = sorted(deleted_message_prefixes)
        else:
            current.pop("webex_events_next", None)
            current.pop("webex_events_stream", None)
            current.pop("webex_events_to", None)
            current.pop("webex_deleted_messages", None)
            current["webex_events_from"] = window_end
        current["webex_skipped"] = dict(skipped)
        if len(new_pending) > MAX_PENDING_EVENTS:
            raise IntegrationError("Too many Webex events await a content retry.")
        if new_pending:
            current["webex_pending_events"] = new_pending
        else:
            current.pop("webex_pending_events", None)
        return changes, current


__all__ = ["WebexArchiveIntegration"]
