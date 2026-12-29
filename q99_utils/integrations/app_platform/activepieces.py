"""Client for a self-hosted Activepieces Community Edition, driven headless through the REST and MCP endpoints its
own UI uses. Pin the image version: these endpoints are not a published contract."""

import base64
import hashlib
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import status
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from q99_utils.integrations.app_platform.base import ActionKind, AppAction, AppPlatform, Consent
from q99_utils.integrations.app_platform.catalog import APPS, FIXED_INPUTS
from q99_utils.integrations.core.exceptions import CredentialValidationError, IntegrationError

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
RUN_TIMEOUT = 120.0
KINDS = {
    "READ": ActionKind.READ,
    "SEARCH": ActionKind.READ,
    "WRITE": ActionKind.WRITE,
    "DESTRUCTIVE": ActionKind.DESTRUCTIVE,
}


class ActivepiecesPlatform(AppPlatform):
    def __init__(self, url: str, email: str, password: str):
        self.url = url.rstrip("/")
        self.email = email
        self.password = password
        self._token: str | None = None
        self._project_id: str | None = None
        self._pieces: dict[str, dict] = {}

    async def upsert_connection(self, source: str, connection: str, config: dict) -> None:
        methods = await self._methods(source)
        typed_in = [method for method in methods if method["type"] != "OAUTH2"]
        if methods and not typed_in:
            raise IntegrationError(f"{source} can only be connected by OAuth consent.")
        method = typed_in[0] if typed_in else None

        if method is None:
            value = {"type": "NO_AUTH"}
        elif method["type"] == "SECRET_TEXT":
            value = {"type": "SECRET_TEXT", "secret_text": config.get("api_key")}
        elif method["type"] == "BASIC_AUTH":
            value = {"type": "BASIC_AUTH", "username": config.get("username"), "password": config.get("password")}
        else:
            props = {name: config[name] for name in method["props"] if config.get(name) is not None}
            value = {"type": "CUSTOM_AUTH", "props": props}
        await self._save(source, connection, value)

    async def consent(self, source: str, client_id: str, redirect_url: str, state: str, settings: dict) -> Consent:
        method, props = await self._oauth(source, settings)
        params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_url, "state": state}
        if method["scope"]:
            params["scope"] = " ".join(method["scope"]).format(**props)
        if method.get("prompt") and method["prompt"] != "omit":
            params["prompt"] = method["prompt"]
        params.update(method.get("extra") or {})

        code_verifier = None
        if method.get("pkce"):
            code_verifier = secrets.token_urlsafe(64)
            if method.get("pkceMethod") == "S256":
                digest = hashlib.sha256(code_verifier.encode()).digest()
                params["code_challenge"] = base64.urlsafe_b64encode(digest).decode().rstrip("=")
                params["code_challenge_method"] = "S256"
            else:
                params["code_challenge"] = code_verifier
                params["code_challenge_method"] = "plain"
        return Consent(url=f"{method['authUrl'].format(**props)}?{urlencode(params)}", code_verifier=code_verifier)

    async def connect_oauth(self, source: str, connection: str, client_id: str, client_secret: str, code: str,
                            redirect_url: str, code_verifier: str | None, settings: dict) -> None:
        method, props = await self._oauth(source, settings)
        value = {
            "type": "OAUTH2",
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_url": redirect_url,
            "scope": " ".join(method["scope"]),
            "props": props,
        }
        # The platform sends this field to the token endpoint as the PKCE code_verifier.
        if code_verifier:
            value["code_challenge"] = code_verifier
        if method.get("authorizationMethod"):
            value["authorization_method"] = method["authorizationMethod"]
        await self._save(source, connection, value)

    async def list_actions(self, source: str) -> list[AppAction]:
        piece = await self._piece(source)
        actions = []
        for name, action in piece["actions"].items():
            kind = KINDS.get(action.get("classification"), ActionKind.UNKNOWN)
            actions.append(AppAction(name, action["displayName"], action["description"], kind))
        return actions

    async def describe_action(self, source: str, connection: str, action: str) -> str:
        arguments = {"pieceName": _piece_name(source), "actionOrTriggerName": action, "type": "action"}
        if (await self._piece(source)).get("auth") is not None:
            arguments["auth"] = connection
        return await self._call("ap_get_piece_props", arguments)

    async def run_action(self, source: str, connection: str, action: str, inputs: dict) -> str:
        arguments = {
            "pieceName": _piece_name(source),
            "actionName": action,
            "input": {**inputs, **FIXED_INPUTS.get((source, action), {})},
        }
        if (await self._piece(source)).get("auth") is not None:
            arguments["connectionExternalId"] = connection
        return await self._call("ap_run_action", arguments)

    async def _save(self, source: str, connection: str, value: dict) -> None:
        body = {
            "externalId": connection,
            "displayName": connection,
            "pieceName": _piece_name(source),
            "projectId": await self._project(),
            "type": value["type"],
            "value": value,
        }
        response = await self._request("POST", "/v1/app-connections", json=body)
        if response.status_code in (status.HTTP_400_BAD_REQUEST, status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN,
                                    status.HTTP_422_UNPROCESSABLE_CONTENT):
            raise CredentialValidationError("The app rejected these credentials.", source=source)
        if response.is_error:
            raise IntegrationError(f"Couldn't save the {source} connection ({response.status_code}).")

    async def _piece(self, source: str) -> dict:
        if source not in self._pieces:
            response = await self._request("GET", f"/v1/pieces/{_piece_name(source)}")
            if response.is_error:
                raise IntegrationError(f"Couldn't read the {source} actions ({response.status_code}).")
            self._pieces[source] = response.json()
        return self._pieces[source]

    async def _methods(self, source: str) -> list[dict]:
        auth = (await self._piece(source)).get("auth")
        if auth is None:
            return []
        return auth if isinstance(auth, list) else [auth]

    async def _oauth(self, source: str, settings: dict) -> tuple[dict, dict]:
        """The app's OAuth consent and the values its `{name}` URL and scope templates take: the company OAuth app's
        setting, else the app's default; an optional one left out is empty, as the platform fills it."""
        for method in await self._methods(source):
            if method["type"] != "OAUTH2":
                continue
            props = {}
            for name, prop in (method.get("props") or {}).items():
                value = settings.get(name) or prop.get("defaultValue")
                if value is None and prop.get("required"):
                    raise IntegrationError(f"{source}'s OAuth app is missing '{name}'.")
                props[name] = value if value is not None else ""
            return method, props
        raise IntegrationError(f"{source} has no OAuth consent.")

    async def _call(self, tool: str, arguments: dict) -> str:
        response = await self._request("POST", f"/v1/projects/{await self._project()}/mcp-server/token")
        if response.is_error:
            raise IntegrationError(f"Couldn't reach the app platform ({response.status_code}).")
        transport = StreamableHttpTransport(
            f"{self.url}/mcp", headers={"Authorization": f"Bearer {response.json()['mcpToken']}"}
        )
        async with Client(transport, timeout=RUN_TIMEOUT) as client:
            result = await client.call_tool(tool, arguments, raise_on_error=False)
        text = "\n".join(block.text for block in result.content if hasattr(block, "text"))
        if result.is_error:
            raise IntegrationError(text)
        return text

    async def _project(self) -> str:
        if self._project_id is None:
            await self._sign_in()
        return self._project_id

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        """Calls the REST API as the deployment's service account, signing in again once if the session expired."""
        if self._token is None:
            await self._sign_in()
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.request(method, f"{self.url}/api{path}", headers=self._headers(), **kwargs)
            if response.status_code == status.HTTP_401_UNAUTHORIZED:
                await self._sign_in()
                response = await client.request(method, f"{self.url}/api{path}", headers=self._headers(), **kwargs)
        return response

    async def _sign_in(self) -> None:
        """Signs in, creating the account on the deployment's first run."""
        body = {"email": self.email, "password": self.password}
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            response = await client.post(f"{self.url}/api/v1/authentication/sign-in", json=body)
            if response.status_code == status.HTTP_401_UNAUTHORIZED:
                sign_up = {**body, "firstName": "Quantos", "lastName": "Service", "trackEvents": False,
                           "newsLetter": False}
                response = await client.post(f"{self.url}/api/v1/authentication/sign-up", json=sign_up)
        if response.is_error:
            raise IntegrationError(f"Couldn't sign in to the app platform ({response.status_code}).")
        session = response.json()
        self._token = session["token"]
        self._project_id = session["projectId"]

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._token}"}


def _piece_name(source: str) -> str:
    if source not in APPS:
        raise IntegrationError(f"{source} isn't reached through the app platform.")
    return APPS[source]
