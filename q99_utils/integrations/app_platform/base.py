"""A self-hosted platform, deployed with Quantos, that runs third-party app actions for the agents."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import StrEnum


class ActionKind(StrEnum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AppAction:
    name: str
    title: str
    description: str
    kind: ActionKind = ActionKind.UNKNOWN


@dataclass(frozen=True)
class Consent:
    """Where to send the person to approve an OAuth connection, and the PKCE verifier to keep for the callback."""

    url: str
    code_verifier: str | None


class AppPlatform(ABC):
    @abstractmethod
    async def upsert_connection(self, source: str, connection: str, config: dict) -> None:
        """Creates or replaces ``connection`` from the credential's fields. Raises CredentialValidationError if the
        app rejects them."""

    @abstractmethod
    async def consent(self, source: str, client_id: str, redirect_url: str, state: str, settings: dict) -> Consent:
        """``settings`` are the company OAuth app's other values, such as the environment its addresses depend on."""

    @abstractmethod
    async def connect_oauth(self, source: str, connection: str, client_id: str, client_secret: str, code: str,
                            redirect_url: str, code_verifier: str | None, settings: dict) -> None:
        """Creates or replaces ``connection`` from an OAuth consent's code; the platform keeps and refreshes the
        tokens."""

    @abstractmethod
    async def list_actions(self, source: str) -> list[AppAction]:
        ...

    @abstractmethod
    async def describe_action(self, source: str, connection: str, action: str) -> str:
        """The action's inputs, as text for an agent."""

    @abstractmethod
    async def run_action(self, source: str, connection: str, action: str, inputs: dict) -> str:
        """Runs the action on ``connection`` and returns its result as text."""
