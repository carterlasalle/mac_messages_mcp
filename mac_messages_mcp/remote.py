"""Single-user Streamable HTTP origin with signed JWT authentication."""

import argparse
import logging
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import wraps
from typing import Annotated, Any
from urllib.parse import urlsplit

import httpx
import jwt
import uvicorn
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl, Field
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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


@dataclass(frozen=True)
class Access:
    issuer: str
    jwks_url: str
    audience: str
    host: str
    subject: str = ""
    email: str = ""
    assertion_header: str = ""

    def __post_init__(self) -> None:
        check_https(self.issuer, "MCP_ISSUER")
        if "?" in self.issuer:
            raise ValueError("MCP_ISSUER cannot contain a query")
        if self.jwks_url:
            check_https(self.jwks_url, "MCP_JWKS_URL")
        if not self.audience.strip():
            raise ValueError("MCP_AUDIENCE is required")
        if (
            bool(self.subject.strip()) == bool(self.email)
            or self.subject != self.subject.strip()
        ):
            raise ValueError("Set exactly one of MCP_SUBJECT or MCP_EMAIL")
        if self.email and not re.fullmatch(r"[^@\s,]+@[^@\s,]+", self.email):
            raise ValueError("MCP_EMAIL must be one email address")
        if len(self.host) > 253 or not re.fullmatch(
            rf"{_LABEL}(?:\.{_LABEL})+", self.host
        ):
            raise ValueError(
                "MCP_HOST must be a public hostname without scheme or path"
            )
        if self.assertion_header and (
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]*", self.assertion_header)
            or self.assertion_header.lower() == "authorization"
        ):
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


def protect(app: ASGIApp, access: Access) -> ASGIApp:
    async def origin(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close"})
            return

        async def no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        headers = Headers(scope=scope)
        if headers.getlist("host") != [access.host]:
            await Response(status_code=403)(scope, receive, no_store)
            return
        if (
            not access.assertion_header
            and scope["path"] == "/.well-known/oauth-protected-resource/mcp"
        ):
            await app(scope, receive, send)
            return
        if scope["path"] != "/mcp" or headers.getlist("origin") not in (
            [],
            [f"https://{access.host}"],
        ):
            await Response(status_code=403)(scope, receive, no_store)
            return

        # Never fall back to a caller's bearer token behind an assertion proxy.
        values = headers.getlist(access.assertion_header or "authorization")
        if access.assertion_header:
            if len(values) != 1 or not values[0]:
                await Response(status_code=403)(scope, receive, no_store)
                return
            MutableHeaders(scope=scope)["Authorization"] = "Bearer " + values[0]
        elif len(values) > 1:
            del MutableHeaders(scope=scope)["Authorization"]
        try:
            await app(scope, receive, no_store)
        except jwt.PyJWKClientConnectionError:
            await Response(status_code=503)(scope, receive, no_store)

    return origin


def explicit_contact(tool: Callable[..., Any]) -> Callable[..., Any]:
    # Numbered selections share state across clients.
    @wraps(tool)
    def checked(**kwargs: Any) -> Any:
        if str(kwargs.get("contact")).strip().lower().startswith("contact:"):
            raise ValueError(
                "Specify a contact directly instead of a numbered selection"
            )
        return tool(**kwargs)

    return checked


def fetch_attachment(
    attachment_id: Annotated[int, Field(ge=1)],
    max_bytes: Annotated[int, Field(ge=1, le=5_000_000)] = 5_000_000,
) -> object:
    """Fetch attachment metadata and supported inline images up to 5 MB by ID."""
    return server.tool_get_attachment(attachment_id, max_bytes)


async def send_text(recipient: str, message: str, ctx: Context) -> str:
    """Send a text to an E.164 number or email after client-mediated approval."""
    if not re.fullmatch(r"\+[1-9][0-9]{1,14}|[^@:\s]+@[^@:\s]+", recipient):
        raise ValueError("Specify an E.164 number or email address")
    return await server.tool_send_message(recipient, message, ctx=ctx)


def build_app(
    access: Access, *, attachments: bool = False, send: bool = False
) -> Starlette:
    if send and server.is_read_only():
        raise ValueError("Cannot enable sending in read-only mode")
    # Elicitation needs a session and an SSE response stream.
    mcp = FastMCP(
        "MessageBridge",
        instructions=server.mcp.instructions,
        log_level="WARNING",
        stateless_http=not send,
        json_response=not send,
        max_request_body_size=65536,
        token_verifier=JWTVerifier(access),
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(access.issuer),
            resource_server_url=(
                None
                if access.assertion_header
                else AnyHttpUrl(f"https://{access.host}/mcp")
            ),
            validate_token_resource=False,  # JWTVerifier checks the configured audience.
        ),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[access.host], allowed_origins=[f"https://{access.host}"]
        ),
    )
    mcp.add_tool(explicit_contact(server.tool_get_recent_messages))
    mcp.add_tool(explicit_contact(server.tool_fuzzy_search_messages))
    mcp.add_tool(server.tool_get_chats)
    mcp.add_tool(server.tool_list_conversations)
    if attachments:
        mcp.add_tool(explicit_contact(server.tool_search_attachments))
        mcp.add_tool(fetch_attachment, name="tool_get_attachment")
    if send:
        mcp.add_tool(
            send_text,
            name="tool_send_message",
            annotations=ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=True,
            ),
        )
    app = mcp.streamable_http_app()
    app.add_middleware(protect, access=access)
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
        access = Access(
            issuer=os.environ.get("MCP_ISSUER", ""),
            jwks_url=os.environ.get("MCP_JWKS_URL", ""),
            audience=os.environ.get("MCP_AUDIENCE", ""),
            host=os.environ.get("MCP_HOST", ""),
            subject=os.environ.get("MCP_SUBJECT", ""),
            email=os.environ.get("MCP_EMAIL", ""),
            assertion_header=os.environ.get("MCP_ASSERTION_HEADER", ""),
        )
        app = build_app(access, attachments=args.attachments, send=args.send)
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
