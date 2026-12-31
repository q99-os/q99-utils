"""Which company OAuth app each integration runs against.

Every consumer needs this same answer for a different reason — the engine to fill a
consent, the hosts to know whose secret to blame when a provider rejects the app — so
it is declared once here instead of being retyped in each of them.
"""

from __future__ import annotations

from typing import Any, Optional

from q99_utils.enums.source import SourceEnum

APP_SOURCE_BY_SOURCE = {
    SourceEnum.googledrive: SourceEnum.google_oauth_app,
    SourceEnum.gmail: SourceEnum.google_oauth_app,
    SourceEnum.gmail_mailbox: SourceEnum.google_oauth_app,
    SourceEnum.outlook: SourceEnum.microsoft_oauth_app,
    SourceEnum.teams: SourceEnum.microsoft_oauth_app,
    SourceEnum.smartsheet: SourceEnum.smartsheet_archive,
    SourceEnum.sharepoint: SourceEnum.microsoft_oauth_app,
    SourceEnum.outlook_mailbox: SourceEnum.microsoft_oauth_app,
    SourceEnum.slack: SourceEnum.slack_oauth_app,
    SourceEnum.power_bi: SourceEnum.microsoft_oauth_app,
    SourceEnum.notion: SourceEnum.notion_oauth_app,
    SourceEnum.github: SourceEnum.github_oauth_app,
    SourceEnum.box: SourceEnum.box_oauth_app,
    SourceEnum.salesforce: SourceEnum.salesforce_oauth_app,
}


def app_source_for(source: Any) -> Optional[SourceEnum]:
    """The company app a source runs against, or None when it brings its own."""
    try:
        return APP_SOURCE_BY_SOURCE.get(SourceEnum(str(source)))
    except ValueError:
        return None


def choose_company_app(credentials: list[dict], source: str) -> Optional[dict]:
    """Smartsheet's OAuth app survives a paused Company index; other apps require activation."""
    active = [row for row in credentials if row.get("is_active")]
    if active:
        return min(active, key=lambda row: str(row.get("id")))
    if source == str(SourceEnum.smartsheet_archive) and len(credentials) == 1:
        return credentials[0]
    return None


__all__ = ["APP_SOURCE_BY_SOURCE", "app_source_for", "choose_company_app"]
