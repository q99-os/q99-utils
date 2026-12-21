"""Datawell connection for a customer installation: views read from ``/rest``, daily mud records sent to ``/esb``."""

from __future__ import annotations

from urllib.parse import quote

import httpx
from fastapi import status

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import CredentialValidationError, IntegrationError
from q99_utils.integrations.core.registry import register
from q99_utils.integrations.sources.dccsoft_connection import DccsoftConnectionIntegration, api_base_url
from q99_utils.models import OnboardingData

SYNC_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
DAILY_MUDS_PATH = "/esb/api/sync/daily-muds"


class DailyMudRejected(IntegrationError):
    """Datawell answered and refused: ``error_code`` is its own code, e.g. VALIDATION_ERROR or NOVEDAD_NOT_FOUND."""

    def __init__(self, error_code: str, description: str) -> None:
        super().__init__(f"{error_code}: {description}")
        self.error_code = error_code
        self.description = description


@register(SourceEnum.datawell)
class DatawellIntegration(DccsoftConnectionIntegration):
    async def _daily_muds(self, method: str, path: str, data: OnboardingData | None, **kwargs) -> dict:
        """One call to the daily mud sync, which takes its own user (``sync_username``/``sync_password``) by HTTP Basic."""
        credentials = data if data is not None else await self.get_credentials()
        username, password = credentials.sync_username, credentials.sync_password
        if not username or not password:
            raise CredentialValidationError(
                "Datawell needs a sync username and password to send daily mud records.", source=str(self.source),
            )
        company_url = api_base_url(credentials.api_base, str(self.source)).removesuffix("/rest")
        try:
            async with httpx.AsyncClient(timeout=SYNC_TIMEOUT, auth=(username, password)) as client:
                response = await client.request(method, f"{company_url}{DAILY_MUDS_PATH}{path}", **kwargs)
        except httpx.HTTPError:
            raise IntegrationError("Datawell could not be reached to sync daily mud records.") from None
        if response.status_code == status.HTTP_401_UNAUTHORIZED:
            raise CredentialValidationError(
                "Datawell rejected the sync username or password.", source=str(self.source),
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        refused = response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND)
        if refused and isinstance(body, dict) and body.get("errorCode"):
            raise DailyMudRejected(str(body["errorCode"]), str(body.get("description") or ""))
        if response.status_code != status.HTTP_200_OK or not isinstance(body, dict):
            raise IntegrationError(f"Datawell answered HTTP {response.status_code} to a daily mud sync.")
        return body

    async def post_daily_mud(self, payload: dict, data: OnboardingData | None = None) -> dict:
        """Registers one daily mud record; DataWell's own result comes later, through ``daily_mud_status``."""
        return await self._daily_muds("POST", "", data, json=payload)

    async def daily_mud_status(self, id_novedad_origen: str, data: OnboardingData | None = None) -> dict:
        """The record's ``estado`` (REGISTRADO, ENVIANDO, ENVIADO or ERROR), its error and DataWell's result."""
        return await self._daily_muds("GET", f"/{quote(id_novedad_origen, safe='')}", data)
