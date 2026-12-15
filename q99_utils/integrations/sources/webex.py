"""Personal Webex connection for reading rooms and sending messages as the user."""

from __future__ import annotations

from typing import Any

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core import IntegrationError, SourceIntegrationInterface, register
from q99_utils.integrations.sources.webex_client import WebexClient
from q99_utils.models import OnboardingData


class WebexMessagingClient(WebexClient):
    async def rooms(self, limit: int | None = None) -> list[dict[str, Any]]:
        if limit is not None and limit < 1:
            raise ValueError("limit must be positive.")
        spaces: list[dict[str, Any]] = []
        next_url = None
        while True:
            response = await self._request(
                "" if next_url else "/rooms", absolute_url=next_url,
                params=None if next_url else {"max": min(limit or 100, 100)},
            )
            payload = response.json()
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise IntegrationError("Webex returned an invalid spaces list.")
            spaces.extend(
                {"id": room["id"], "name": room.get("title") or "Untitled space"}
                for room in items if isinstance(room, dict) and room.get("id")
            )
            if limit is not None and len(spaces) >= limit:
                return spaces[:limit]
            next_url = (response.links.get("next") or {}).get("url")
            if not next_url:
                return spaces

    async def messages(self, room_id: str, limit: int = 20) -> list[dict[str, Any]]:
        if not room_id:
            raise ValueError("A Webex space ID is required.")
        payload = await self._json(
            "/messages", params={"roomId": room_id, "max": max(1, min(limit, 100))}
        )
        return [
            {
                "id": message["id"],
                "from": message.get("personEmail") or "unknown",
                "at": message.get("created") or "",
                "text": message.get("text") or "",
            }
            for message in payload.get("items", [])
            if message.get("id") and message.get("text")
        ]

@register(SourceEnum.webex)
class WebexIntegration(SourceIntegrationInterface):
    async def client(self, data: OnboardingData | None = None) -> WebexMessagingClient:
        credentials = await self.with_company_app(data or await self.get_credentials())
        if data is not None:
            return WebexMessagingClient(credentials, source="webex")
        return WebexMessagingClient(
            credentials,
            on_refresh=self.persist_tokens,
            reload_credentials=self.reload_with_company_app,
            source="webex",
        )


__all__ = ["WebexIntegration", "WebexMessagingClient"]
