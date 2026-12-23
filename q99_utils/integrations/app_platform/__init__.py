"""Apps connected through a self-hosted app platform. The client, in ``activepieces``, needs the ``app_platform``
extra; the catalog and the interface don't."""

from q99_utils.integrations.app_platform.base import ActionKind, AppAction, AppPlatform, Consent
from q99_utils.integrations.app_platform.catalog import APPS, OAUTH_APPS, connection_id

__all__ = ["APPS", "OAUTH_APPS", "ActionKind", "AppAction", "AppPlatform", "Consent", "connection_id"]
