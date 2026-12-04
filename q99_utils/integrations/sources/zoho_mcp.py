"""OAuth discovery for a customer's official Zoho MCP server.

The server URL contains a secret. Keep it in encrypted credentials and never put it
in logs, exceptions, analytics, or a URL shown to the user after onboarding.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode, urlparse

import httpx


_MCP_HOST = re.compile(r"[a-z0-9-]+\.zohomcp\.(?:com|in|eu|com\.au|com\.cn|jp|ca|sa|uk)")
_AUTH_HOST = re.compile(r"mcp\.zoho\.(?:com|in|eu|com\.au|com\.cn|jp|ca|sa|uk)")
_MCP_PATH = re.compile(r"/mcp/[A-Za-z0-9_-]+/message")
_MCP_LOG_URL = re.compile(
    r"(https://[a-z0-9-]+\.zohomcp\.(?:com|in|eu|com\.au|com\.cn|jp|ca|sa|uk)/mcp/)"
    r"[A-Za-z0-9_-]+(/message)"
)
_ALLOWED_SCOPES = frozenset({
    "ZohoMCP.tool.execute", "zohocrm.modules.read", "zohocrm.modules.create",
    "zohocrm.modules.update", "zohocrm.settings.modules.read",
    "zohocrm.settings.fields.read", "zohocrm.coql.read",
})

ALLOWED_TOOLS = frozenset({
    "ZohoCRM_getModules", "ZohoCRM_getFields", "ZohoCRM_getRecords",
    "ZohoCRM_getRecord", "ZohoCRM_searchRecords", "ZohoCRM_executeCOQLQuery",
    "ZohoCRM_getRecordCount", "ZohoCRM_createRecords", "ZohoCRM_updateRecord",
    "ZohoCRM_getNotes", "ZohoCRM_createNotes",
    "ZohoCRM_updateNoteById",
})


class _RedactMcpUrl(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _MCP_LOG_URL.sub(r"\1[redacted]\2", message)
        if redacted != message:
            record.msg, record.args = redacted, ()
        return True


# httpx logs request URLs at INFO, including the private MCP server path.
logging.getLogger("httpx").addFilter(_RedactMcpUrl())


class TokenRejected(ValueError):
    """Zoho rejected this user's refresh grant; the user must reconnect."""


def server_url(value: str | None) -> str:
    """Accept only Zoho-hosted Streamable HTTP endpoints; never an arbitrary URL."""
    parsed = urlparse(value or "")
    try:
        port = parsed.port
    except ValueError:
        port = -1
    if (parsed.scheme != "https" or port is not None or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not _MCP_HOST.fullmatch(parsed.hostname or "")
            or not _MCP_PATH.fullmatch(parsed.path)):
        raise ValueError("Paste the official Zoho MCP server URL from its Connect page.")
    return parsed.geturl()


def _zoho_endpoint(value: str) -> str:
    parsed = urlparse(value)
    try:
        port = parsed.port
    except ValueError:
        port = -1
    if (parsed.scheme != "https" or port is not None or parsed.username or parsed.password
            or parsed.query or parsed.fragment or not _AUTH_HOST.fullmatch(parsed.hostname or "")):
        raise ValueError("Zoho MCP returned an unsupported OAuth endpoint.")
    return value


@dataclass(frozen=True)
class OAuthServer:
    resource: str
    authorize: str
    token: str
    register: str
    scopes: str


async def discover(http: httpx.AsyncClient, value: str) -> OAuthServer:
    resource = server_url(value)
    parsed = urlparse(resource)
    origin = f"https://{parsed.hostname}"
    try:
        protected = (await http.get(f"{origin}/.well-known/oauth-protected-resource")).json()
        auth = (await http.get(f"{origin}/.well-known/oauth-authorization-server")).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError("Could not read the Zoho MCP OAuth configuration.") from exc
    if not isinstance(protected, dict) or not isinstance(auth, dict):
        raise ValueError("Zoho MCP returned invalid OAuth configuration.")
    if (protected.get("resource") != resource
            or protected.get("authorization_servers") != [origin]
            or auth.get("issuer") != origin):
        raise ValueError("Zoho MCP OAuth configuration does not match the server URL.")
    supported = set(auth.get("scopes_supported") or []) & set(protected.get("scopes_supported") or [])
    scopes = _ALLOWED_SCOPES & supported
    if "ZohoMCP.tool.execute" not in scopes or "zohocrm.modules.read" not in scopes:
        raise ValueError("This Zoho MCP server does not expose the required CRM access.")
    return OAuthServer(resource, _zoho_endpoint(auth["authorization_endpoint"]),
                       _zoho_endpoint(auth["token_endpoint"]),
                       _zoho_endpoint(auth["registration_endpoint"]), " ".join(sorted(scopes)))


async def register_client(http: httpx.AsyncClient, oauth: OAuthServer, redirect_uri: str) -> str:
    response = await http.post(oauth.register, json={
        "client_name": "QuantOS Zoho CRM",
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    })
    if response.status_code >= 400:
        raise ValueError("Zoho MCP did not register the QuantOS OAuth client.")
    client_id = response.json().get("client_id")
    if not isinstance(client_id, str) or not client_id:
        raise ValueError("Zoho MCP did not return an OAuth client ID.")
    return client_id


def authorization_url(oauth: OAuthServer, client_id: str, redirect_uri: str, state: str) -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    query = urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
        "scope": oauth.scopes, "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256", "resource": oauth.resource,
    })
    return f"{oauth.authorize}?{query}", verifier


async def exchange_code(http: httpx.AsyncClient, oauth: OAuthServer, *, client_id: str,
                        code: str, verifier: str, redirect_uri: str) -> dict:
    response = await http.post(oauth.token, data={
        "grant_type": "authorization_code", "client_id": client_id, "code": code,
        "redirect_uri": redirect_uri, "code_verifier": verifier, "resource": oauth.resource,
    })
    if response.status_code >= 400:
        raise ValueError("Zoho MCP did not accept the authorization.")
    tokens = response.json()
    if not tokens.get("access_token") or not tokens.get("refresh_token"):
        raise ValueError("Zoho MCP did not return a complete token pair.")
    return tokens


async def refresh_token(http: httpx.AsyncClient, oauth: OAuthServer, *, client_id: str,
                        refresh: str) -> dict:
    response = await http.post(oauth.token, data={
        "grant_type": "refresh_token", "client_id": client_id,
        "refresh_token": refresh, "resource": oauth.resource,
    })
    if response.status_code >= 400 and response.status_code not in (400, 401, 403):
        response.raise_for_status()
    if response.status_code >= 400:
        raise TokenRejected("Reconnect Zoho CRM to renew the MCP access.")
    tokens = response.json()
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        raise ValueError("Zoho MCP did not return an access token.")
    return tokens
