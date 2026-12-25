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

import jwt
import uvicorn
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import server

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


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
        for name, value in (("ISSUER", self.issuer), ("JWKS_URL", self.jwks_url)):
            url = urlsplit(value)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or url.fragment
                or any(c.isspace() for c in value)
                or url.port == 0
            ):
                raise ValueError(f"MCP_{name} must be an HTTPS URL")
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

    def token(self, headers: Headers) -> str | None:
        values = headers.getlist(self.assertion_header or "authorization")
        if len(values) != 1:
            return None
        if self.assertion_header:
            return values[0]
        scheme, _, token = values[0].partition(" ")
        return token if scheme.lower() == "bearer" else None


def protect(app: ASGIApp, access: Access) -> ASGIApp:
    keys = jwt.PyJWKClient(access.jwks_url, timeout=5)

    identity = "sub" if access.subject else "email"

    def authorized(token: str) -> bool:
        try:
            key = keys.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=access.issuer,
                audience=access.audience,
                options={"require": ["exp", identity]},
            )
            if access.email and claims.get("email_verified", True) is not True:
                return False
            return claims[identity] == (access.subject or access.email)
        except jwt.PyJWKClientConnectionError:
            raise
        except (jwt.PyJWTError, ValueError, TypeError):
            return False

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
        if (
            scope["path"] != "/mcp"
            or headers.getlist("host") != [access.host]
            or headers.getlist("origin") not in ([], [f"https://{access.host}"])
        ):
            await Response(status_code=403)(scope, receive, no_store)
            return
        token = access.token(headers)
        try:
            valid = token and await run_in_threadpool(authorized, token)
        except (jwt.PyJWKClientConnectionError, OSError):
            await Response(status_code=503)(scope, receive, no_store)
            return
        if not valid:
            error = (
                Response(status_code=403)
                if access.assertion_header
                else Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
            )
            await error(scope, receive, no_store)
            return
        await app(scope, receive, no_store)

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
