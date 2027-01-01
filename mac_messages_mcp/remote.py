"""Single-user Streamable HTTP origin with signed JWT authentication."""

import argparse
import logging
import re
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from functools import partial, wraps
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import jwt
import uvicorn
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import (
    Elicit,
    ElicitationResult,
    MCPServer,
    Resolve,
)
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import Response

from . import server

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def check_https(value: str, name: str) -> None:
    url = urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or "#" in value
        or any(c.isspace() for c in value)
        or url.port == 0
    ):
        raise ValueError(f"{name} must be an HTTPS URL")


class Access(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MCP_", frozen=True, hide_input_in_errors=True
    )

    issuer: str
    audience: str = Field(pattern=r"\S")
    host: str = Field(max_length=253, pattern=rf"^{_LABEL}(?:\.{_LABEL})+$")
    jwks_url: str = ""
    subject: str = ""
    email: str = Field("", pattern=r"^(?:[^@\s,]+@[^@\s,]+)?$")
    assertion_header: str = Field("", pattern=r"^(?:[A-Za-z][A-Za-z0-9-]*)?$")

    def model_post_init(self, context: Any) -> None:
        check_https(self.issuer, "MCP_ISSUER")
        if "?" in self.issuer:
            raise ValueError("MCP_ISSUER cannot contain a query")
        if self.jwks_url:
            check_https(self.jwks_url, "MCP_JWKS_URL")
        if (
            bool(self.subject) == bool(self.email)
            or self.subject != self.subject.strip()
        ):
            raise ValueError("Set exactly one of MCP_SUBJECT or MCP_EMAIL")
        if self.assertion_header.lower() == "authorization":
            raise ValueError("MCP_ASSERTION_HEADER must be a separate HTTP header name")

    def key_url(self) -> str:
        if self.jwks_url:
            return self.jwks_url
        url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
        response = httpx.get(url, timeout=5)
        response.raise_for_status()
        metadata = response.json()
        if not isinstance(metadata, dict) or metadata.get("issuer") != self.issuer:
            raise ValueError("OIDC issuer does not match MCP_ISSUER")
        uri = metadata.get("jwks_uri")
        if not isinstance(uri, str) or not uri:
            raise ValueError("Missing OIDC jwks_uri")
        check_https(uri, "jwks_uri")
        return uri


class JWTVerifier:
    def __init__(self, access: Access) -> None:
        self.access = access
        self.keys = jwt.PyJWKClient(access.key_url(), timeout=5)

    async def verify_token(self, token: str) -> AccessToken | None:
        access = self.access
        identity = "sub" if access.subject else "email"
        try:
            key = await run_in_threadpool(self.keys.get_signing_key_from_jwt, token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=access.issuer,
                audience=access.audience,
                options={"require": ["exp", identity]},
            )
            if claims[identity] != (access.subject or access.email):
                return None
            if access.email and claims.get("email_verified", True) is not True:
                return None
            return AccessToken(
                token=token,
                client_id=claims.get("client_id") or claims.get("azp") or "",
                subject=claims[identity],
                expires_at=claims["exp"],
                scopes=[],
                claims={"iss": access.issuer},
            )
        except jwt.PyJWKClientConnectionError:
            raise
        except (jwt.PyJWTError, ValueError, TypeError):
            return None


async def protect(
    request: Request, call_next: RequestResponseEndpoint, *, access: Access
) -> Response:
    headers = request.headers
    denied = Response(status_code=403, headers={"Cache-Control": "no-store"})
    if headers.getlist("host") != [access.host]:
        return denied
    path = request.scope["path"]
    metadata = "/.well-known/oauth-protected-resource/mcp"
    if not access.assertion_header and path == metadata:
        return await call_next(request)
    origins = headers.getlist("origin")
    if path != "/mcp" or origins not in ([], [f"https://{access.host}"]):
        return denied

    if request.method == "OPTIONS" and "access-control-request-method" in headers:
        return await call_next(request)

    # The SDK must only see the proxy assertion in gateway mode.
    values = headers.getlist(access.assertion_header or "authorization")
    forwarded = MutableHeaders(scope=request.scope)
    if access.assertion_header:
        if len(values) != 1 or not values[0]:
            return denied
        forwarded["Authorization"] = "Bearer " + values[0]
    elif len(values) > 1:
        del forwarded["Authorization"]
    try:
        response = await call_next(request)
    except jwt.PyJWKClientConnectionError:
        response = Response(status_code=503)
    response.headers["Cache-Control"] = "no-store"
    return response


def remote_read(tool: Callable[..., Any]) -> Callable[..., Any]:
    # Numbered selections share state across clients.
    @wraps(tool)
    async def checked(**kwargs: Any) -> Any:
        if str(kwargs.get("contact")).strip().lower().startswith("contact:"):
            raise ToolError("Use a direct contact instead of a numbered selection")
        return await run_in_threadpool(tool, **kwargs)

    return checked


def fetch_attachment(
    attachment_id: Annotated[int, Field(ge=1)],
    max_bytes: Annotated[int, Field(ge=1, le=5_000_000)] = 5_000_000,
) -> object:
    """Fetch attachment metadata and supported inline images up to 5 MB by ID."""
    return server.tool_get_attachment(attachment_id, max_bytes)


def send_once(key: UUID, **kwargs: Any) -> str:
    folder = Path.home() / "Library/Application Support/mac-messages-mcp"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Commit before dispatch. A crash must not permit a second send.
    with closing(sqlite3.connect(folder / "sends.db")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS sends (id TEXT PRIMARY KEY)")
        insert = db.execute("INSERT OR IGNORE INTO sends VALUES (?)", (key.hex,))
        if not insert.rowcount:
            return "Already attempted. Check Messages for delivery."
    return server.send_message(**kwargs)


def _is_remote_send_recipient(recipient: str) -> bool:
    return re.fullmatch(r"\+[1-9][0-9]{1,14}|[^@:\s]+@[^@:\s]+", recipient) is not None


async def _resolve_remote_send_approval(
    recipient: str,
    message: str,
) -> server._SendConfirmation | Elicit[server._SendConfirmation]:
    """Ask the user to approve one remote send on any MCP protocol era."""
    if not _is_remote_send_recipient(recipient):
        return server._SendConfirmation(approve=False)
    return Elicit(
        server._send_approval_prompt(recipient, message, False, []),
        server._SendConfirmation,
    )


async def send_text(
    recipient: str,
    message: Annotated[str, Field(max_length=4096)],
    idempotency_key: UUID,
    approval: Annotated[
        ElicitationResult[server._SendConfirmation],
        Resolve(_resolve_remote_send_approval),
    ],
) -> str:
    """Send an approved text. Use a fresh UUID per message and reuse it for retries."""
    if not _is_remote_send_recipient(recipient):
        raise ToolError("Specify an E.164 number or email address")
    return await server._send_with_approval(
        recipient, message, approval, partial(send_once, idempotency_key)
    )


def build_app(
    access: Access, *, attachments: bool = False, send: bool = False
) -> Starlette:
    if send and server.is_read_only():
        raise ValueError("Cannot enable sending in read-only mode")
    origin = f"https://{access.host}"
    mcp = MCPServer(
        "MessageBridge",
        version=server.__version__,
        instructions=server.mcp.instructions,
        log_level="WARNING",
        token_verifier=JWTVerifier(access),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(access.issuer),
            resource_server_url=(
                None if access.assertion_header else AnyHttpUrl(origin + "/mcp")
            ),
            validate_token_resource=False,  # JWTVerifier checks the configured audience.
        ),
    )
    for tool in (
        server.tool_get_recent_messages,
        server.tool_fuzzy_search_messages,
        server.tool_get_chats,
        server.tool_list_conversations,
    ):
        mcp.add_tool(remote_read(tool))
    if attachments:
        mcp.add_tool(remote_read(server.tool_search_attachments))
        mcp.add_tool(remote_read(fetch_attachment), name="tool_get_attachment")
    if send:
        mcp.add_tool(
            send_text,
            name="tool_send_message",
            annotations=ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=True,
                openWorldHint=True,
            ),
        )
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=65536,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[access.host], allowed_origins=[origin]
        ),
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[origin],
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Mcp-Session-Id",
            "MCP-Protocol-Version",
            "Last-Event-ID",
        ],
        expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
    )
    app.add_middleware(BaseHTTPMiddleware, dispatch=partial(protect, access=access))
    return app


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--attachments",
        action="store_true",
        help="Allow attachment search and retrieval",
    )
    parser.add_argument(
        "--send", action="store_true", help="Allow text sends with MCP elicitation"
    )
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Port must be between 1 and 65535")
    try:
        app = build_app(Access(), attachments=args.attachments, send=args.send)
    except httpx.HTTPError:
        parser.error("OIDC discovery failed. Check MCP_ISSUER or set MCP_JWKS_URL.")
    except ValueError as exc:
        parser.error(str(exc))
    logging.getLogger("mac_messages_mcp").setLevel(logging.WARNING)
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        proxy_headers=False,
        ws="none",
    )


if __name__ == "__main__":
    main()
