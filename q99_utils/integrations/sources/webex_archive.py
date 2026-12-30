"""Company Webex archive: attachments and transcripts through the customer's OAuth grant."""

from __future__ import annotations

import hashlib
import io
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


def _attachment_ref(room_id: str, message_id: str, url: str) -> str:
    return f"room/{quote(room_id, safe='')}/message/{quote(message_id, safe='')}/attachment/{quote(url, safe='')}"


def _transcript_window(end: datetime, index: int) -> tuple[str, str] | None:
    """Webex permits at most 30 days per compliance transcript request."""
    oldest = end - timedelta(days=INITIAL_EVENT_LOOKBACK_DAYS)
    to = end - timedelta(days=29 * index)
    if to <= oldest:
        return None
    start = max(oldest, to - timedelta(days=29))
    # The compliance endpoint rejects ISO strings with an offset or fractions.
    return start.strftime("%Y-%m-%dT%H:%M:%SZ"), to.strftime("%Y-%m-%dT%H:%M:%SZ")


@register(SourceEnum.webex_archive)
class WebexArchiveIntegration(SourceIntegrationInterface):
    async def _transcript_sites(self, client: WebexClient) -> list[str]:
        """Find meeting sites without requiring an additional OAuth scope."""
        sites: set[str] = set()
        for endpoint in ("/meetingTranscripts", "/admin/recordings"):
            try:
                response = await client._request(endpoint, params={"max": 100})
            except (AccessDenied, ResourceNotFound):
                continue
            for _ in range(MAX_EVENT_PAGES):
                items = response.json().get("items")
                if not isinstance(items, list):
                    raise IntegrationError("Webex returned an invalid meeting site page.")
                sites.update(
                    item["siteUrl"] for item in items
                    if isinstance(item, dict) and isinstance(item.get("siteUrl"), str)
                    and item["siteUrl"]
                )
                next_page = (response.links.get("next") or {}).get("url")
                if not next_page:
                    break
                response = await client._request("", absolute_url=next_page)
        return sorted(sites)

    async def _listed_transcripts(
        self, client: WebexClient, known: dict, roots: list[str], skipped: Counter[str],
        current: dict, seen: set[tuple[str, str]], end: datetime, page_budget: int,
    ) -> tuple[list[DiscoveredFile], bool]:
        """Scan compliance transcript pages with a checkpoint shared with event discovery."""
        if page_budget < 1:
            return [], True
        sites = current.get("webex_transcript_sites")
        if sites is None:
            sites = await self._transcript_sites(client)
            current["webex_transcript_sites"] = sites
        if not sites:
            skipped["meeting_site_unavailable"] += 1
            return [], False

        site_index = int(current.get("webex_transcript_site_index") or 0)
        window_index = int(current.get("webex_transcript_window_index") or 0)
        next_url = current.get("webex_transcript_next")
        changes: list[DiscoveredFile] = []
        deleted: set[str] = set()
        pages = 0
        while site_index < len(sites) and pages < page_budget:
            window = _transcript_window(end, window_index)
            if window is None:
                site_index, window_index, next_url = site_index + 1, 0, None
                continue
            response = await client._request(
                "" if next_url else "/admin/meetingTranscripts",
                absolute_url=next_url,
                params=None if next_url else {
                    "siteUrl": sites[site_index], "from": window[0], "to": window[1], "max": 100,
                },
            )
            pages += 1
            items = response.json().get("items")
            if not isinstance(items, list):
                raise IntegrationError("Webex returned an invalid transcript page.")
            for data in items:
                if not isinstance(data, dict):
                    continue
                meeting_id, transcript_id = data.get("meetingId"), data.get("id")
                if not (isinstance(meeting_id, str) and isinstance(transcript_id, str)):
                    continue
                key = (meeting_id, transcript_id)
                if not self._selected(f"meeting/{quote(meeting_id, safe='')}", roots):
                    continue
                ref = f"meeting/{quote(meeting_id, safe='')}/transcript/{quote(transcript_id, safe='')}"
                if data.get("status") == "deleted":
                    if ref not in deleted and (ref in known or key in seen):
                        changes.append(DiscoveredFile(
                            name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED,
                        ))
                        deleted.add(ref)
                    continue
                if key in seen:
                    continue
                seen.add(key)
                transcript = await self._created_transcript(
                    {"data": data, "created": data.get("startTime")}, client, known, skipped,
                )
                if transcript:
                    changes.append(transcript)
            next_url = (response.links.get("next") or {}).get("url")
            if not next_url:
                window_index += 1
        current.update(
            webex_transcript_site_index=site_index,
            webex_transcript_window_index=window_index,
        )
        if next_url:
            current["webex_transcript_next"] = next_url
        else:
            current.pop("webex_transcript_next", None)
        return changes, site_index < len(sites)

    async def _meeting_tree(self, client: WebexClient, end: datetime) -> tuple[list[ResourceNode], bool]:
        meetings: dict[str, dict] = {}
        pages = 0
        for site in await self._transcript_sites(client):
            window_index = 0
            while window := _transcript_window(end, window_index):
                next_url = None
                while True:
                    response = await client._request(
                        "" if next_url else "/admin/meetingTranscripts",
                        absolute_url=next_url,
                        params=None if next_url else {
                            "siteUrl": site, "from": window[0], "to": window[1], "max": 100,
                        },
                    )
                    pages += 1
                    items = response.json().get("items")
                    if not isinstance(items, list):
                        raise IntegrationError("Webex returned an invalid transcript page.")
                    meetings.update({
                        data["meetingId"]: data for data in items
                        if isinstance(data, dict) and isinstance(data.get("meetingId"), str)
                        and data.get("status") != "deleted"
                    })
                    next_url = (response.links.get("next") or {}).get("url")
                    if pages >= MAX_EVENT_PAGES:
                        return self._meeting_nodes(meetings), True
                    if not next_url:
                        break
                window_index += 1
        return self._meeting_nodes(meetings), False

    @staticmethod
    def _meeting_nodes(meetings: dict[str, dict]) -> list[ResourceNode]:
        nodes = []
        for meeting_id, data in meetings.items():
            date = _date(data.get("startTime"))
            day = datetime.fromtimestamp(date, timezone.utc).strftime("%Y-%m-%d") if date else None
            title = " · ".join(str(part) for part in (data.get("meetingTopic") or meeting_id, day) if part)
            nodes.append(ResourceNode(
                name=title, path=f"meeting/{quote(meeting_id, safe='')}", node_type="folder",
            ))
        return sorted(nodes, key=lambda node: node.name.casefold())

    async def list_tree(self, path: str = "") -> tuple[list[ResourceNode], bool]:
        """Browse spaces and meetings found in the last 90 days."""
        if not path:
            return [
                ResourceNode(name="Spaces", path="room", node_type="folder", has_children=True),
                ResourceNode(name="Meetings with transcripts", path="meeting", node_type="folder", has_children=True),
            ], False
        if path not in {"room", "meeting"}:
            return [], False

        client = await self.client()
        now = datetime.now(timezone.utc)
        if path == "meeting":
            return await self._meeting_tree(client, now)
        resource = "messages"
        seen: dict[str, dict] = {}
        next_url = None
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
                identifier = data.get("roomId")
                if isinstance(identifier, str) and identifier and data.get("files"):
                    seen[identifier] = data
            next_url = (response.links.get("next") or {}).get("url")
            if not next_url:
                break

        nodes = []
        for identifier, data in seen.items():
            if path == "room" and data.get("roomType") == "direct":
                continue
            title = data.get("title") or data.get("meetingTitle") or identifier
            details = {}
            if title == identifier or data.get("roomType") != "group":
                try:
                    details = await client._json(f"/rooms/{quote(identifier, safe='')}")
                    title = details.get("title") or title
                except (ResourceNotFound, AccessDenied):
                    if data.get("roomType") != "group":
                        continue
            if data.get("roomType") != "group" and details.get("type") != "group":
                continue
            nodes.append(ResourceNode(
                name=str(title), path=f"{path}/{quote(identifier, safe='')}", node_type="folder",
            ))
        return sorted(nodes, key=lambda node: node.name.casefold()), bool(next_url)

    @staticmethod
    def _selected(reference: str, roots: list[str] | None) -> bool:
        if roots is None:  # Connections created before the selector indexed both sources.
            return True
        return any(reference == root or reference.startswith(root + "/") for root in roots)

    def has_more_discovery_pages(self, cursors: dict | None) -> bool:
        return "webex_events_stream" in (cursors or {}) or bool((cursors or {}).get("webex_transcript_pending"))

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
        except ResourceNotFound:
            return [UNMAPPED]

    @staticmethod
    async def _is_group_room(client: WebexClient, room_id: str, room_type: str | None = None) -> bool:
        """Only group spaces are eligible; missing event type must be checked with Webex."""
        if room_type in {"group", "direct"}:
            return room_type == "group"
        try:
            details = await client._json(f"/rooms/{quote(room_id, safe='')}")
        except (ResourceNotFound, AccessDenied):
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
    ) -> list[DiscoveredFile]:
        data = event.get("data") or {}
        message_id, room_id = data.get("id"), data.get("roomId")
        if not (message_id and room_id):
            return []

        files = data.get("files") or []
        if files:
            try:
                files = (await client._json(f"/messages/{quote(message_id, safe='')}")).get("files")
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
        host = data.get("hostEmail")
        if not isinstance(host, str) or "@" not in host:
            try:
                meeting = await client._json(f"/admin/meetings/{quote(meeting_id, safe='')}")
            except (ResourceNotFound, AccessDenied):
                skipped["missing_host"] += 1
                return None
            host = meeting.get("hostEmail")
        if not isinstance(host, str) or "@" not in host:
            skipped["missing_host"] += 1
            return None
        ref = f"meeting/{quote(meeting_id, safe='')}/transcript/{quote(transcript_id, safe='')}"
        permissions = [PermissionTokens.email(host)]
        previous = known.get(ref)
        if previous:
            if _source_permissions(previous.permissions) != permissions:
                return DiscoveredFile(
                    name=ref.rsplit("/", 1)[-1], reference=ref,
                    permissions=permissions, change_kind=ChangeKind.PERMISSIONS_CHANGED,
                )
            return None
        try:
            clean = await self._transcript_text(client, meeting_id, transcript_id)
        except (ResourceNotFound, AccessDenied):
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
            name=f"Webex transcript {meeting_id}.txt", reference=ref,
            mime_type="text/plain", file_size=len(encoded), content_hash=digest,
            source_modified_at=_date(event.get("created")), permissions=permissions,
            change_kind=ChangeKind.ADDED,
        )

    async def files_discovery(self, max_event_pages: int = MAX_EVENT_PAGES) -> tuple[list[DiscoveredFile], dict]:
        if max_event_pages < 1:
            raise ValueError("max_event_pages must be positive.")
        roots = (await self.get_credentials()).root_folders
        current = await self.load_sync_cursors()
        known = await self.context.file_store.indexed_files(
            credential_id=self.credential_id, source=str(self.source),
        ) if self.credential_id and self.context.file_store else {}
        if not roots:
            return [
                DiscoveredFile(name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED)
                for ref in known
            ], current
        client = await self.client()
        now = datetime.now(timezone.utc)
        next_url = current.get("webex_events_next")
        try:
            stream_index = int(current.get("webex_events_stream") or 0)
        except (TypeError, ValueError):
            stream_index = 0
        if not 0 <= stream_index < len(EVENT_STREAMS) + int(bool(current.get("webex_transcript_pending"))):
            stream_index = 0
            next_url = None
        if stream_index == len(EVENT_STREAMS):
            next_url = None
        resuming_window = bool(next_url or "webex_events_stream" in current)
        if next_url and "webex_events_stream" not in current:
            next_url = None
        window_end = current.get("webex_events_to") or now.isoformat()
        try:
            window_end_at = datetime.fromisoformat(window_end.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            window_end_at = now
        if window_end_at.tzinfo is None:
            window_end_at = window_end_at.replace(tzinfo=timezone.utc)
        retention_cutoff = now - timedelta(days=INITIAL_EVENT_LOOKBACK_DAYS)
        oldest = retention_cutoff + timedelta(minutes=5)
        saved_since = current.get("webex_events_from")
        try:
            parsed_since = datetime.fromisoformat(saved_since.replace("Z", "+00:00")) if saved_since else oldest
            if parsed_since.tzinfo is None:
                parsed_since = parsed_since.replace(tzinfo=timezone.utc)
        except (AttributeError, ValueError):
            parsed_since = oldest
        since = (parsed_since if resuming_window else max(parsed_since, oldest)).isoformat()
        if parsed_since < oldest and (not resuming_window or window_end_at < now - timedelta(days=INITIAL_EVENT_LOOKBACK_DAYS)):
            since = oldest.isoformat()
            next_url = None
            stream_index = 0
            resuming_window = False
            window_end = now.isoformat()
        changes: list[DiscoveredFile] = []
        for ref, previous in known.items():
            if not self._selected(ref, roots):
                changes.append(DiscoveredFile(
                    name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED,
                ))
        known = {
            ref: previous for ref, previous in known.items()
            if self._selected(ref, roots)
        }
        skipped: Counter[str] = Counter(current.get("webex_skipped") or {}) if resuming_window else Counter()
        room_acl: dict[str, list[str]] = {}
        group_rooms: dict[str, bool] = {}
        seen_transcripts: set[tuple[str, str]] = set()
        deleted_message_prefixes: set[str] = set(current.get("webex_deleted_messages") or [])

        async def acl(room_id: str) -> list[str]:
            if room_id not in room_acl:
                room_acl[room_id] = await self._room_permissions(client, room_id)
            return room_acl[room_id]

        async def group_room(room_id: str, room_type: str | None = None) -> bool:
            if room_id not in group_rooms:
                group_rooms[room_id] = await self._is_group_room(client, room_id, room_type)
            return group_rooms[room_id]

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
                    room_id = data.get("roomId")
                    if (room_id and self._selected(f"room/{quote(room_id, safe='')}", roots)
                            and await group_room(room_id, data.get("roomType"))):
                        changes.extend(await self._created_message(event, client, known, acl, skipped))
                elif kind == ("messages", "deleted"):
                    message_id, room_id = data.get("id"), data.get("roomId")
                    if not (message_id and room_id):
                        continue
                    prefix = _attachment_ref(room_id, message_id, "")
                    deleted_message_prefixes.add(prefix)
                    changes.extend(
                        DiscoveredFile(name=ref.rsplit("/", 1)[-1], reference=ref, change_kind=ChangeKind.REMOVED)
                        for ref in known if ref.startswith(prefix)
                    )
                elif kind == ("meetingTranscripts", "created"):
                    meeting_id, transcript_id = data.get("meetingId"), data.get("id")
                    key = (meeting_id, transcript_id)
                    if (meeting_id and transcript_id and key not in seen_transcripts
                            and self._selected(f"meeting/{quote(meeting_id, safe='')}", roots)):
                        seen_transcripts.add(key)
                        transcript = await self._created_transcript(event, client, known, skipped)
                        if transcript:
                            changes.append(transcript)
            next_url = (response.links.get("next") or {}).get("url")
            if not next_url:
                stream_index += 1

        transcript_pending = False
        if stream_index == len(EVENT_STREAMS) and any(
            root == "meeting" or root.startswith("meeting/") for root in roots
        ):
            listed, transcript_pending = await self._listed_transcripts(
                client, known, roots, skipped, current, seen_transcripts, window_end_at,
                max_event_pages - pages,
            )
            changes.extend(listed)

        if stream_index == len(EVENT_STREAMS) and not transcript_pending:
            removed_refs = {change.reference for change in changes if change.change_kind == ChangeKind.REMOVED}
            refreshed_permissions = {
                change.reference for change in changes
                if change.change_kind == ChangeKind.PERMISSIONS_CHANGED
            }
            meeting_hosts: dict[str, list[str]] = {}
            for ref, previous in known.items():
                if ref in removed_refs or ref in refreshed_permissions:
                    continue
                if ref.startswith("meeting/") and "/transcript/" in ref and len(ref.split("/")) == 4:
                    parts = ref.split("/")
                    meeting_id = unquote(parts[1])
                    if meeting_id not in meeting_hosts:
                        try:
                            meeting = await client._json(f"/admin/meetings/{quote(meeting_id, safe='')}")
                        except (ResourceNotFound, AccessDenied):
                            meeting = {}
                        host = meeting.get("hostEmail")
                        meeting_hosts[meeting_id] = (
                            [PermissionTokens.email(host)] if isinstance(host, str) and "@" in host else [UNMAPPED]
                        )
                    permissions = meeting_hosts[meeting_id]
                    if _source_permissions(previous.permissions) != permissions:
                        changes.append(DiscoveredFile(
                            name=ref.rsplit("/", 1)[-1], reference=ref,
                            permissions=permissions, change_kind=ChangeKind.PERMISSIONS_CHANGED,
                        ))
                    continue
                if not ref.startswith("room/"):
                    continue
                room_id = unquote(ref.split("/", 2)[1])
                if not await group_room(room_id):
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
            current.pop("webex_transcript_recheck_after", None)

        if deleted_message_prefixes:
            changes = [
                change for change in changes
                if change.change_kind == ChangeKind.REMOVED
                or not any(change.reference.startswith(prefix) for prefix in deleted_message_prefixes)
            ]
        removed_transcripts = {
            change.reference for change in changes
            if change.change_kind == ChangeKind.REMOVED and change.reference.startswith("meeting/")
        }
        if removed_transcripts:
            changes = [
                change for change in changes
                if change.change_kind == ChangeKind.REMOVED or change.reference not in removed_transcripts
            ]

        if stream_index < len(EVENT_STREAMS) or transcript_pending:
            current.update(webex_events_stream=stream_index, webex_events_from=since, webex_events_to=window_end)
            if next_url and stream_index < len(EVENT_STREAMS):
                current["webex_events_next"] = next_url
            else:
                current.pop("webex_events_next", None)
            current["webex_deleted_messages"] = sorted(deleted_message_prefixes)
            if transcript_pending:
                current["webex_transcript_pending"] = True
        else:
            current.pop("webex_events_next", None)
            current.pop("webex_events_stream", None)
            current.pop("webex_events_to", None)
            current.pop("webex_deleted_messages", None)
            for key in (
                "webex_transcript_pending", "webex_transcript_sites",
                "webex_transcript_site_index", "webex_transcript_window_index",
                "webex_transcript_next",
            ):
                current.pop(key, None)
            current["webex_events_from"] = window_end
        current["webex_skipped"] = dict(skipped)
        return changes, current


__all__ = ["WebexArchiveIntegration"]
