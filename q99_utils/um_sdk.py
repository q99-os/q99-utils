import asyncio
import copy

from fastapi import HTTPException, status
from typing import Callable, ClassVar, List, Literal, Optional
import httpx

from q99_utils.environment import SHARED_SSL_CONTEXT, USER_MANAGER_URL
from q99_utils.models import (
    OnboardingData, UMMessage, UMTrace, UMTraceGroup, UMExport, UMCrontab, UMTaskSchedule,
    UMReport, UMReportSection, Notify,
)

# The longest a service waits for its UM service key: a call holds this long before a 503, and pings for the key never space out further.
SERVICE_KEY_WAIT = 60


class UserManagerSDK:
    _service_key_from: ClassVar[Callable[[], str | None] | None] = None
    _service_key_ready: ClassVar[asyncio.Event | None] = None

    @staticmethod
    def use_service_key(read: Callable[[], str | None], ready: asyncio.Event | None = None) -> None:
        UserManagerSDK._service_key_from = read
        UserManagerSDK._service_key_ready = ready

    def __init__(
        self, access_token: str | None = None, *, api_key: str | None = None,
        service_key: str | None = None, delegated_user_token: str | None = None,
    ) -> None:
        if access_token and api_key:
            raise ValueError("Pass either access_token or api_key, not both")
        if delegated_user_token and not api_key:
            raise ValueError("A delegated user token requires a service API key")
        self.access_token = access_token
        self.api_key = api_key
        self.delegated_user_token = delegated_user_token
        self.service_key = service_key
        self.agent: str | None = None
        self.engine_key: str | None = None
        self._client = httpx.AsyncClient(timeout=30.0, verify=SHARED_SSL_CONTEXT)

    def as_agent(self, agent: str, engine_key: str | None = None) -> "UserManagerSDK":
        """The same caller's client, writing as Quantos for `agent` (a key like `report.writer`). A person's
        client also needs the engine's key; an engine-key client is the engine launching the agent."""
        clone = copy.copy(self)
        clone.agent = agent
        clone.engine_key = engine_key
        return clone

    async def _request(
        self,
        method: str,
        url: str,
        headers: dict = None,
        params: dict = None,
        json: dict = None,
        clean_output: bool = False
    ):
        headers = dict(headers or {})
        if self.access_token:
            headers["Authorization"] = self.access_token
            service_key = self.service_key
            read = UserManagerSDK._service_key_from
            if not service_key and read:
                service_key = read()
                ready = UserManagerSDK._service_key_ready
                if not service_key and ready is not None:
                    try:
                        await asyncio.wait_for(ready.wait(), SERVICE_KEY_WAIT)
                    except TimeoutError:
                        pass
                    service_key = read()
                if not service_key:
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail="The connection isn't ready yet. Try again in a moment.",
                    )
            if service_key:
                headers["X-Service-Key"] = service_key
        elif self.api_key:
            headers["Authorization"] = f"Api-Key {self.api_key}"
        if self.delegated_user_token:
            headers["X-Delegated-User-Token"] = self.delegated_user_token
        if self.agent:
            headers["X-Q99-Agent"] = self.agent
            if self.access_token and self.engine_key:
                headers["X-Engine-Key"] = self.engine_key

        try:
            response = await self._client.request(
                method=method,
                url=url,
                headers=headers,
                params=params,
                json=json
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"User Manager unavailable: {exc}"
            )# UM does not respond

        if response.is_error:
            raise HTTPException(
                status_code=response.status_code,
                detail=response.json(),
            )
        if response.status_code == status.HTTP_204_NO_CONTENT or not response.content:
            return None

        if clean_output:
            raw_string = response.content.decode('utf-8').strip('"')
            cleaned_config_data = raw_string.encode('utf-8').decode('unicode_escape')
            return cleaned_config_data
        
        return response.json()

    async def get_credential(
        self,
        credential_id: str | None = None,
        source: str | None = None,
        integration_type: str | None = None
    ):
        if credential_id:
            url = f"{USER_MANAGER_URL}/v1/credentials/{credential_id}/"
            return await self._request(method="GET", url=url)
        
        url = f"{USER_MANAGER_URL}/v1/credentials/"
        params = {}
        if source:
            params["source"] = source
        if integration_type:
            params["integration-type"] = integration_type
        return await self._request(method="GET", url=url, params=params)

    async def post_credentials(self, data: OnboardingData):
        url = f"{USER_MANAGER_URL}/v1/credentials/"
        
        return await self._request(method="POST", url=url, json=data.model_dump(exclude_none=True))

    async def update_credentials(self, data, credential_id: str):
        update_url = f"{USER_MANAGER_URL}/v1/credentials/{credential_id}/"

        return await self._request(method="PATCH", url=update_url, json=data.model_dump(exclude_none=True))

    async def update_root_folders(self, credential_id: str, root_folders: list):
        patch_url = f"{USER_MANAGER_URL}/v1/credentials/{credential_id}/"
        return await self._request(method="PATCH", url=patch_url, json={"root_folders": root_folders})

    async def update_sync_state(
        self, credential_id: str, sync_cursors: dict, last_sync: str | None = None,
    ):
        patch_url = f"{USER_MANAGER_URL}/v1/credentials/{credential_id}/"
        payload = {"sync_cursors": sync_cursors}
        if last_sync is not None:
            payload["last_sync"] = last_sync
        return await self._request(
            method="PATCH",
            url=patch_url,
            json=payload,
        )

    async def activate_credential(self, credential_id:str):
        patch_url = f"{USER_MANAGER_URL}/v1/credentials/{credential_id}/"

        return await self._request(method="PATCH", url=patch_url, json={"is_active": True})

    async def deactivate_credential(self, credential_id:str):
        patch_url = f"{USER_MANAGER_URL}/v1/credentials/{credential_id}/"

        return await self._request(method="PATCH", url=patch_url, json={"is_active": False})

    async def report_connection_lost(self, credential_id: str):
        """Report a dead grant. Unlike deactivate_credential, this reaches its owner."""
        url = f"{USER_MANAGER_URL}/v1/credentials/{credential_id}/connection-lost/"

        return await self._request(method="POST", url=url)

    async def validate_token(
        self,
        *,
        staff_required: bool = False,
        permissions_required: list[str] | None = None,
    ):
        """Ask UM to validate the caller's token against optional policy gates.

        Both gates are independent and combine with AND semantics on the UM
        side: a request must satisfy every declared gate to receive a 200.

        - ``staff_required=True`` — the user must have ``is_staff=True``.
        - ``permissions_required=[...]`` — the user must hold ALL listed
          codenames (set-subset check). Pass bare codenames like
          ``"files:read"`` — UM adds the service namespace itself.

        Both arguments are optional; omitting both reduces to a plain
        "is this token valid for an active user?" check (the legacy behavior).

        Raises ``HTTPException(403)`` on policy failure, ``HTTPException(401)``
        on an invalid token. Returns the UM response body on success
        (typically empty/200).
        """
        auth_url = f"{USER_MANAGER_URL}/v1/validate/"
        params: dict = {}
        if staff_required:
            params["staff_required"] = "true"
        if permissions_required:
            params["permissions_required"] = ",".join(permissions_required)

        return await self._request(method="GET", url=auth_url, params=params, clean_output=True)

    async def get_current_user_info(self):
        user_info_url = f"{USER_MANAGER_URL}/v1/user/info/"
        
        return await self._request(method="GET", url=user_info_url)
    
    async def get_conversation_history(self, conversation_id: str):
        conversation_url = f"{USER_MANAGER_URL}/v1/history/conversation/{conversation_id}/"
        
        return await self._request(method="GET", url=conversation_url)
        
    async def get_branch_history(self, interaction_id: str):
        interaction_url = f"{USER_MANAGER_URL}/v1/history/conversation/{interaction_id}/context/"

        return await self._request(method="GET", url=interaction_url)
    
    async def add_interaction_message(self, interaction_id: str, message: UMMessage):
        interaction_url = f"{USER_MANAGER_URL}/v1/history/conversation/add-message/"

        payload = {
            "interaction_id": interaction_id,
            "type": message.type,
            "content": message.content,
            "steps": message.steps,
            "metadata": message.metadata
        }

        return await self._request(method="POST", url=interaction_url, json=payload)

    async def add_interaction_attachment(self, interaction_id: str, attachment: dict):
        """Make a chat tool's stored file available to later turns in this conversation."""
        url = f"{USER_MANAGER_URL}/v1/interaction/{interaction_id}/attachment/"
        return await self._request(method="POST", url=url, json={"attachment": attachment})
        
    async def add_interaction(self,
                            message:UMMessage,
                            conversation_id:Optional[str] = None,
                            parent_interaction_id:Optional[str] = None,
                            title:Optional[str] = None,
                            feature:Optional[str] = None,
                            space_id:Optional[str] = None,
                            ):
        chat_url = f"{USER_MANAGER_URL}/v1/history/conversation/"

        payload = {"messages":[message.model_dump()]}

        if conversation_id is not None:
            payload["conversation_id"] = conversation_id
        if parent_interaction_id is not None:
            payload["parent_interaction"] = parent_interaction_id
        if title is not None:
            payload["title"] = title
        if feature is not None:
            payload["feature"] = feature  # the section it is written from: a new one starts there, one of another moves
        if space_id is not None:
            payload["space"] = space_id # a new Spaces chat held on this space rather than starting its own
        
        return await self._request(method="POST", url=chat_url, json=payload)
        
    async def patch_interaction(self, interaction_id:str, json:dict):
        interaction_url = f"{USER_MANAGER_URL}/v1/interaction/{interaction_id}/"
        
        return await self._request(method="PATCH", url=interaction_url, json=json)
        
    async def patch_conversation(self, conversation_id:str, json:dict):
        conversation_url = f"{USER_MANAGER_URL}/v1/history/conversation/{conversation_id}/"

        return await self._request(method="PATCH", url=conversation_url, json=json)
        
    async def name_branch(self, message_id: str, title: str):
        """Name the branch a question opens, keeping the rest of the question's metadata and any name the person
        gave the branch first."""
        url = f"{USER_MANAGER_URL}/v1/messages/{message_id}/branch-title/"
        return await self._request(method="POST", url=url, json={"title": title, "if_unnamed": True})

    async def save_form(self, message_id: str, artifact_id: str, was: str, form: dict):
        """Keep the latest state of a form on the answer that made it, leaving the rest of its metadata; refused (409)
        unless the form is still in the status it `was` when the change was made."""
        url = f"{USER_MANAGER_URL}/v1/messages/{message_id}/form/"
        return await self._request(method="POST", url=url, json={"artifact_id": artifact_id, "was": was, "form": form})

    async def patch_message(self, message_id:str, json:dict):
        message_url = f"{USER_MANAGER_URL}/v1/messages/{message_id}/"
        
        return await self._request(method="PUT", url=message_url, json=json)
        
    async def add_tag(self, tag: str):
        tag_url = f"{USER_MANAGER_URL}/v1/tags/"
        
        return await self._request(method="POST", url=tag_url, params={"tag":tag})
        
    async def get_tags(self):
        tag_url = f"{USER_MANAGER_URL}/v1/tags/"
        
        return await self._request(method="GET", url=tag_url)
        
    async def set_tags(self, conversation_id:str, tags_ids:List[str]):
        url = f"{USER_MANAGER_URL}/v1/history/conversation/{conversation_id}/set-tags/"

        return await self._request(method="POST", url=url, params={"tags":tags_ids})

    async def list_memories(self, kind: Literal["memory", "workflow"] | None = None, in_use: bool = False):
        """The caller's own memories and workflows, or only those of one kind. With `in_use`, the workflows they have
        on instead, their own and shared with them, under the names Quantos reads them by."""
        url = f"{USER_MANAGER_URL}/v1/memories/"
        params = {"in_use": 1} if in_use else ({"kind": kind} if kind else None)
        return await self._request(method="GET", url=url, params=params)

    async def save_memory(self, kind: Literal["memory", "workflow"], name: str, description: str, content: str):
        """Saves one of the caller's memories; one of that kind with the same name is replaced."""
        url = f"{USER_MANAGER_URL}/v1/memories/"
        payload = {"kind": kind, "name": name, "description": description, "content": content}
        return await self._request(method="POST", url=url, json=payload)

    async def switch_workflow(self, workflow_id: str, on: bool):
        """Turns one of the caller's workflows, or one shared with them, on or off for them."""
        url = f"{USER_MANAGER_URL}/v1/memories/{workflow_id}/switch/"
        return await self._request(method="POST", url=url, json={"on": on})

    async def delete_memory(self, memory_id: str):
        url = f"{USER_MANAGER_URL}/v1/memories/{memory_id}/"
        return await self._request(method="DELETE", url=url)

    async def list_routines(self):
        """The caller's routines and the ones shared with them, with what the caller holds of each."""
        return await self._request(method="GET", url=f"{USER_MANAGER_URL}/v1/routines/")

    async def create_routine(self, routine: dict):
        """Writes a routine for the caller and approves it, which turns it on."""
        return await self._request(method="POST", url=f"{USER_MANAGER_URL}/v1/routines/", json=routine)

    async def update_routine(self, routine_id: str, changes: dict):
        """Changes one of the caller's routines; that is their approval of it as it now reads."""
        return await self._request(method="PATCH", url=f"{USER_MANAGER_URL}/v1/routines/{routine_id}/", json=changes)

    async def approve_routine(self, routine_id: str, approval: str, notify: Notify = Notify.FAILED):
        """The caller approves a routine shared with them, or their own again, and it turns on; `approval` is the
        routine's fingerprint as it was shown to them (UM refuses one changed since), `notify` what of its runs reaches
        them as a notification."""
        url = f"{USER_MANAGER_URL}/v1/routines/{routine_id}/approve/"
        return await self._request(method="POST", url=url, json={"approval": approval, "notify": notify})

    async def check_routine(self, rule: str, timezone: str, routine_id: Optional[str] = None):
        """Whether UM would take this schedule: `problem`, or None and the next three runs in `coming`. With the id
        of the caller's routine whose schedule it keeps, counted from where that routine's is."""
        url = f"{USER_MANAGER_URL}/v1/routines/check/"
        payload = {"rule": rule, "timezone": timezone}
        if routine_id:
            payload["routine_id"] = routine_id
        return await self._request(method="POST", url=url, json=payload)

    async def switch_routine(self, routine_id: str, on: bool):
        """Turns one of the caller's routines, or one shared with them, on or off for them."""
        url = f"{USER_MANAGER_URL}/v1/routines/{routine_id}/switch/"
        return await self._request(method="POST", url=url, json={"on": on})

    async def delete_routine(self, routine_id: str):
        """Deletes one of the caller's own routines, for everyone it's shared with too."""
        return await self._request(method="DELETE", url=f"{USER_MANAGER_URL}/v1/routines/{routine_id}/")

    async def get_routine_run(self, run_id: str):
        """A running run of the caller's, with what it has to do."""
        return await self._request(method="GET", url=f"{USER_MANAGER_URL}/v1/routines/runs/{run_id}/")

    async def start_routine_run(self, run_id: str, attempt: int, conversation_id: str, trace_group: str):
        """Keeps where a running run works as soon as it starts: its conversation and its trace group."""
        url = f"{USER_MANAGER_URL}/v1/routines/runs/{run_id}/started/"
        payload = {"attempt": attempt, "conversation_id": conversation_id, "trace_group": trace_group}
        return await self._request(method="POST", url=url, json=payload)

    async def beat_routine_run(self, run_id: str, attempt: int):
        """Tells that a started attempt still works; refused with 409 once it is over or has run its longest."""
        url = f"{USER_MANAGER_URL}/v1/routines/runs/{run_id}/beat/"
        return await self._request(method="POST", url=url, json={"attempt": attempt})

    async def report_routine_run(self, run_id: str, report: dict):
        """How a running run of the caller's ended."""
        url = f"{USER_MANAGER_URL}/v1/routines/runs/{run_id}/report/"
        return await self._request(method="POST", url=url, json=report)

    async def fetch_idp_role(self, email: str):
        url = f"{USER_MANAGER_URL}/v1/invitation/fetch-idp-role/"
        return await self._request(method="POST", url=url, json={"email": email})
    
    async def ping_credentials(self, service: str | None = None):
        ping_url = f"{USER_MANAGER_URL}/v1/credentials/ping/"
        params = {"service": service} if service else None
        return await self._request(method="POST", url=ping_url, params=params)

    async def register_permissions(self, service: str, permissions: list[dict]):
        if not self.api_key:
            raise ValueError("register_permissions requires api_key auth")
        url = f"{USER_MANAGER_URL}/v1/permissions"
        return await self._request(
            method="POST",
            url=url,
            json={"service": service, "permissions": permissions},
        )

    async def get_mailbox_file_permissions(self) -> list[str]:
        """ACL tokens of the groups allowed to see the files ingested from the company mailbox."""
        url = f"{USER_MANAGER_URL}/v1/mailbox/file-permissions/"
        response = await self._request(method="GET", url=url)
        return response["permissions"]

    async def notify_mailbox_unmatched(self, credential_id: str, files: list[str]) -> dict:
        """Tell the mailbox's staff that these files fit no smart structure."""
        url = f"{USER_MANAGER_URL}/v1/mailbox/unmatched-files/"
        return await self._request(
            method="POST", url=url, json={"credential_id": credential_id, "files": files}
        )

    async def create_activity_log(self, action: str, severity: Literal["info", "warning", "error"], description: str):
        url = f"{USER_MANAGER_URL}/v1/log/"
        return await self._request(
            method="POST",
            url=url,
            json={"action": action, "severity": severity, "description": description},
        )

    # === Telemetry: Traces ===

    async def create_trace(self, trace: UMTrace):
        url = f"{USER_MANAGER_URL}/v1/traces/"
        return await self._request(method="POST", url=url, json=trace.model_dump(exclude_none=True))

    async def list_traces(self, **filters):
        """List traces. Supported filters: type, provider, model, user_id, username,
        agent_name, trace_group_id, has_error, created_at_after, created_at_before,
        search, ordering, page, page_size."""
        url = f"{USER_MANAGER_URL}/v1/traces/"
        params = {k: v for k, v in filters.items() if v is not None}
        return await self._request(method="GET", url=url, params=params)

    async def get_trace(self, trace_id: str):
        url = f"{USER_MANAGER_URL}/v1/traces/{trace_id}/"
        return await self._request(method="GET", url=url)

    # === Telemetry: Trace Groups ===

    async def create_trace_group(self, group: UMTraceGroup):
        url = f"{USER_MANAGER_URL}/v1/traces-groups/"
        return await self._request(method="POST", url=url, json=group.model_dump(exclude_none=True))

    async def list_trace_groups(self, **filters):
        """List trace groups. Supported filters: conversation_id, user_id, username,
        status, created_at_after, created_at_before, ordering, page, page_size."""
        url = f"{USER_MANAGER_URL}/v1/traces-groups/"
        params = {k: v for k, v in filters.items() if v is not None}
        return await self._request(method="GET", url=url, params=params)

    async def get_trace_group(self, group_id: str):
        url = f"{USER_MANAGER_URL}/v1/traces-groups/{group_id}/"
        return await self._request(method="GET", url=url)

    async def flush_trace_group(self, group: UMTraceGroup, traces: list[UMTrace] | None = None):
        """Upsert a trace group (by id) and bulk-insert its traces in one atomic call.
        Used by the engine at flow end. Omit/empty `traces` for a group-only upsert."""
        url = f"{USER_MANAGER_URL}/v1/traces-groups/flush/"
        payload = {
            "group": group.model_dump(exclude_none=True),
            "traces": [t.model_dump(exclude_none=True) for t in (traces or [])],
        }
        return await self._request(method="POST", url=url, json=payload)

    # === Exports ===

    async def create_export(self, export: UMExport):
        url = f"{USER_MANAGER_URL}/v1/exports/"
        return await self._request(method="POST", url=url, json=export.model_dump(exclude_none=True))

    async def list_exports(self, **filters):
        """List exports. Supported filters: source_type, source_id, mime_type,
        filename, user_id, username, mine, created_at_after, created_at_before,
        search, ordering, page, page_size."""
        url = f"{USER_MANAGER_URL}/v1/exports/"
        params = {k: v for k, v in filters.items() if v is not None}
        return await self._request(method="GET", url=url, params=params)

    async def get_export(self, export_id: str):
        url = f"{USER_MANAGER_URL}/v1/exports/{export_id}/"
        return await self._request(method="GET", url=url)

    async def list_my_exports(self, **filters):
        """List the authenticated user's exports (admin-status-agnostic).
        Same filters as list_exports except `mine`/`user_id`/`username` are ignored."""
        url = f"{USER_MANAGER_URL}/v1/exports/mine/"
        params = {k: v for k, v in filters.items() if v is not None}
        return await self._request(method="GET", url=url, params=params)

    # === Reports ===

    async def create_report(self, report: UMReport):
        """Create a report WITH its full section skeleton (atomic; ≥1 section required).
        Returns the detail representation including section ids."""
        url = f"{USER_MANAGER_URL}/v1/reports/"
        return await self._request(method="POST", url=url, json=report.model_dump())

    async def list_service_permissions(self, service: str):
        """A service's permissions, each with the groups that hold it, keyed by the service."""
        url = f"{USER_MANAGER_URL}/v1/permissions"
        return await self._request(method="GET", url=url, params={"service": service})

    async def get_report(self, report_id: str):
        """Report detail including its sections."""
        url = f"{USER_MANAGER_URL}/v1/reports/{report_id}/"
        return await self._request(method="GET", url=url)

    async def list_reports(self, **filters):
        """List reports. Supported filters: report_type, status, author, page, page_size."""
        url = f"{USER_MANAGER_URL}/v1/reports/"
        params = {k: v for k, v in filters.items() if v is not None}
        return await self._request(method="GET", url=url, params=params)

    async def update_report(self, report_id: str, json: dict, revision: int | None = None):
        """Patch title/metadata (status transitions are workflow, not CRUD). With `revision`, UM saves only
        if the report is still at it, else raises 412 with the current one."""
        url = f"{USER_MANAGER_URL}/v1/reports/{report_id}/"
        headers = {"If-Match": str(revision)} if revision is not None else None
        return await self._request(method="PATCH", url=url, headers=headers, json=json)

    async def delete_report(self, report_id: str):
        """Soft-delete (is_active=False on the UM side)."""
        url = f"{USER_MANAGER_URL}/v1/reports/{report_id}/"
        return await self._request(method="DELETE", url=url)

    async def add_report_section(self, report_id: str, section: UMReportSection):
        """Add a section to an existing (non-finalized) report; UM records the tracing row."""
        url = f"{USER_MANAGER_URL}/v1/report-sections/"
        return await self._request(
            method="POST", url=url, json={"report": report_id, **section.model_dump()}
        )

    async def update_report_section(self, section_id: str, json: dict):
        """Patch a section (typically `content`); UM records the tracing row with the caller as actor
        (Quantos for an agent client)."""
        url = f"{USER_MANAGER_URL}/v1/report-sections/{section_id}/"
        return await self._request(method="PATCH", url=url, json=json)

    async def list_report_comments(self, report_id: str, **filters):
        """Comments on a report — section-anchored discussion and general notes, each with a
        `resolved` flag (filter to open ones client-side) and an optional `section` (null =
        general comment). Scoped to one report by `report_id`."""
        url = f"{USER_MANAGER_URL}/v1/report-comments/"
        params = {"report": report_id, **{k: v for k, v in filters.items() if v is not None}}
        return await self._request(method="GET", url=url, params=params)

    async def create_report_comment(self, report_id: str, body: str,
                                    section_id: str | None = None, parent_id: str | None = None):
        """Add a comment to a report — general, or anchored to a section (`section_id`), optionally
        as a reply to a top-level comment (`parent_id`). Authored as the SDK caller; UM gates
        eligibility (report author or a permitted reviewer)."""
        url = f"{USER_MANAGER_URL}/v1/report-comments/"
        payload = {"report": report_id, "body": body}
        if section_id is not None:
            payload["section"] = section_id
        if parent_id is not None:
            payload["parent"] = parent_id
        return await self._request(method="POST", url=url, json=payload)

    async def create_report_comments_batch(self, report_id: str, comments: List[dict], supersede: bool = False):
        """An agent's comments on a report in one call, announced once. `comments` = [{"body", "section"?}].
        With `supersede`, this agent's open comments on the report are resolved first. Agent clients only."""
        url = f"{USER_MANAGER_URL}/v1/report-comments/batch/"
        payload = {"report": report_id, "supersede": supersede, "comments": comments}
        return await self._request(method="POST", url=url, json=payload)

    async def resolve_report_comment(self, comment_id: str):
        """Mark a comment resolved. UM allows the report author, the comment author or an admin;
        resolving a top-level comment cascades to its open replies."""
        url = f"{USER_MANAGER_URL}/v1/report-comments/{comment_id}/resolve/"
        return await self._request(method="POST", url=url)

    async def update_report_comment(self, comment_id: str, body: str):
        """Change a comment's text while it is unresolved. UM allows its author, and Quantos asked by the person
        it wrote the comment for."""
        url = f"{USER_MANAGER_URL}/v1/report-comments/{comment_id}/"
        return await self._request(method="PATCH", url=url, json={"body": body})

    async def delete_report_comment(self, comment_id: str):
        """Remove a comment (UM soft-deletes; it drops out of every listing). Only the comment's
        own author can delete it, and only while it is unresolved — resolved history is
        immutable."""
        url = f"{USER_MANAGER_URL}/v1/report-comments/{comment_id}/"
        return await self._request(method="DELETE", url=url)

    async def list_report_versions(self, report_id: str, **filters):
        """Report versions (submitted-for-review snapshots) — each with version_number, created_at,
        submitted_by, and nested reviews (reviewer + verdict + date). Scoped by `report_id`."""
        url = f"{USER_MANAGER_URL}/v1/report-versions/"
        params = {"report": report_id, **{k: v for k, v in filters.items() if v is not None}}
        return await self._request(method="GET", url=url, params=params)

    # === Task Scheduling ===

    async def list_task_schedules(self):
        """List task definitions visible to the caller, with their current schedule
        (if any). Non-staff users see only CATEGORY_USER tasks; staff see all."""
        url = f"{USER_MANAGER_URL}/v1/tasks/"
        return await self._request(method="GET", url=url)

    async def create_task_schedule(self, schedule: UMTaskSchedule):
        """Create a schedule for a registered task. The `task_definition` field
        must be a slug present in UM's TASK_REGISTRY (e.g. 'run_file_discovery').
        Returns 409 if a schedule already exists — use update_task_schedule instead."""
        url = f"{USER_MANAGER_URL}/v1/tasks/"
        return await self._request(method="POST", url=url, json=schedule.model_dump())

    async def update_task_schedule(self, task_name: str, crontab: UMCrontab, enabled: bool = True):
        """Update the schedule for a task already scheduled by the caller.
        task_name is the slug (TaskDefinition.name), not a numeric id."""
        url = f"{USER_MANAGER_URL}/v1/tasks/{task_name}/"
        payload = {"crontab": crontab.model_dump(), "enabled": enabled}
        return await self._request(method="PUT", url=url, json=payload)

    async def delete_task_schedule(self, task_name: str):
        """Delete the caller's schedule for a task. Admin-only for CATEGORY_APP tasks."""
        url = f"{USER_MANAGER_URL}/v1/tasks/{task_name}/"
        return await self._request(method="DELETE", url=url)

    async def get_space(self, space_id: str):
        """A space's name, tiles, layout and versions, for the person it belongs to."""
        url = f"{USER_MANAGER_URL}/v1/spaces/{space_id}/"
        return await self._request(method="GET", url=url)

    async def save_space_tiles(self, space_id: str, tiles: list, version: int):
        """Replace a space's tiles on top of the `version` they were read at: Quantos writing for the person whose chat
        asked (an agent client). Raises 412 when the space changed since, 403 when that person may not make the change."""
        url = f"{USER_MANAGER_URL}/v1/spaces/{space_id}/"
        return await self._request(method="PATCH", url=url, headers={"If-Match": str(version)}, json={"tiles": tiles})

    async def name_space(self, space_id: str, title: str, symbol: dict):
        """Give a new space its name and the symbol that marks it in the list of spaces: an icon name, a tone and a
        pattern (service key only)."""
        url = f"{USER_MANAGER_URL}/v1/spaces/{space_id}/"
        return await self._request(method="PATCH", url=url, json={"title": title, "symbol": symbol})
