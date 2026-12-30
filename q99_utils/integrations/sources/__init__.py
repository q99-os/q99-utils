"""Concrete source integrations. These imports are what populate the registry."""

from q99_utils.logger import get_logger

from q99_utils.integrations.sources.alamo import AlamoIntegration
from q99_utils.integrations.sources.azure_ad import AzureADIntegration
from q99_utils.integrations.sources.bigquery import BigQueryIntegration
from q99_utils.integrations.sources.bucket import BucketIntegration
from q99_utils.integrations.sources.databricks import DatabricksIntegration
from q99_utils.integrations.sources.datawell import DatawellIntegration
from q99_utils.integrations.sources.gmail import GmailIntegration
from q99_utils.integrations.sources.gmail_mailbox import GmailMailboxIntegration
from q99_utils.integrations.sources.fracttal import FracttalIntegration
from q99_utils.integrations.sources.mirico import MiricoIntegration
from q99_utils.integrations.sources.google_sso import GoogleSsoIntegration
from q99_utils.integrations.sources.greenapi import GreenAPIIntegration
from q99_utils.integrations.sources.local_files import LocalFilesIntegration
from q99_utils.integrations.sources.mssql import MSSQLIntegration
from q99_utils.integrations.sources.openwells import OpenWellsIntegration
from q99_utils.integrations.sources.outlook import OutlookIntegration
from q99_utils.integrations.sources.outlook_mailbox import OutlookMailboxIntegration
from q99_utils.integrations.sources.postgres import PostgresIntegration
from q99_utils.integrations.sources.sharepoint import SharepointIntegration
from q99_utils.integrations.sources.slack import SlackIntegration, SlackOAuthAppIntegration
from q99_utils.integrations.sources.teams import TeamsIntegration
from q99_utils.integrations.sources.wellprod import WellprodIntegration
from q99_utils.integrations.sources.webex_archive import WebexArchiveIntegration
from q99_utils.integrations.sources.webex import WebexIntegration
from q99_utils.integrations.sources.quantum_providers import AmazonBraketIntegration, IBMQuantumIntegration

# Narrow on purpose: only a missing SDK is an absent extra, anything else is a bug.
try:
    from q99_utils.integrations.sources.google_drive import GoogleDriveIntegration
except ImportError as exc:  # pragma: no cover - depends on install extras
    if (exc.name or "").split(".")[0] not in {"google", "googleapiclient"}:
        raise
    GoogleDriveIntegration = None
    get_logger(__name__).warning(
        "Google Drive integration unavailable: install q99-utils[google]."
    )

try:
    from q99_utils.integrations.sources.qdmi import QDMIIntegration
except ImportError as exc:  # pragma: no cover - depends on install extras
    if (exc.name or "").split(".")[0] != "mqt":
        raise
    QDMIIntegration = None
    get_logger(__name__).warning(
        "QDMI integration unavailable: install q99-utils[quantum]."
    )

__all__ = [
    "AlamoIntegration",
    "AzureADIntegration",
    "BigQueryIntegration",
    "BucketIntegration",
    "DatabricksIntegration",
    "DatawellIntegration",
    "GmailIntegration",
    "GmailMailboxIntegration",
    "FracttalIntegration",
    "MiricoIntegration",
    "GoogleDriveIntegration",
    "GoogleSsoIntegration",
    "GreenAPIIntegration",
    "LocalFilesIntegration",
    "MSSQLIntegration",
    "OpenWellsIntegration",
    "OutlookIntegration",
    "OutlookMailboxIntegration",
    "PostgresIntegration",
    "QDMIIntegration",
    "SharepointIntegration",
    "SlackIntegration",
    "SlackOAuthAppIntegration",
    "TeamsIntegration",
    "WellprodIntegration",
    "WebexArchiveIntegration",
    "WebexIntegration",
    "AmazonBraketIntegration",
    "IBMQuantumIntegration",
]

# Bound to None they would fail at call time; absent, the import fails where written.
if GoogleDriveIntegration is None:
    __all__.remove("GoogleDriveIntegration")
if QDMIIntegration is None:
    __all__.remove("QDMIIntegration")
