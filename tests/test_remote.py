"""Exercise the HTTP origin without external services or Messages data."""

import asyncio
import json
import time
from threading import get_ident
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.testclient import TestClient

from mac_messages_mcp import remote

ACCESS = remote.Access(
    issuer="https://team.cloudflareaccess.com",
    jwks_url="https://team.cloudflareaccess.com/cdn-cgi/access/certs",
    audience="a" * 64,
    subject="",
    email="owner@example.org",
    host="messages.example.org",
    assertion_header="Cf-Access-Jwt-Assertion",
)
DIRECT = remote.Access(
    issuer="https://login.example.org/tenant/",
    jwks_url="https://keys.example.org/signing.json",
    audience="https://messages.example.org/mcp",
    subject="user-123",
    email="",
    assertion_header="",
    host=ACCESS.host,
)
URL = f"https://{ACCESS.host}"
HEADER = "Cf-Access-Jwt-Assertion"
HEADERS = {"Accept": "application/json, text/event-stream"}
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def tool_call(name, **arguments):
    return {
        **LIST,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def sign(key, monkeypatch):
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test", use="sig")
    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", lambda self: {"keys": [jwk]})

    def token(access=ACCESS, signing_key=key, **overrides):
        claims = dict(
            iss=access.issuer,
            aud=[access.audience],
            email=access.email or None,
            sub=access.subject or None,
            exp=int(time.time()) + 60,
        )
        claims.update(overrides)
        return jwt.encode(
            {k: v for k, v in claims.items() if v is not None},
            signing_key,
            algorithm="RS256",
            headers={"kid": "test"},
        )

    return token


@pytest.fixture
def client(sign):
    with TestClient(remote.build_app(ACCESS), base_url=URL, headers=HEADERS) as http:
        yield http


@pytest.mark.parametrize(
    "claims",
    [
        {"email": "another@example.org"},
        {"email": None},
        {"exp": None},
        {"exp": 1},
        {"iss": "https://other.example.org"},
        {"aud": ["b" * 64]},
        {"email_verified": False},
        {"iss": None},
        {"aud": None},
    ],
)
def test_wrong_claims(client, sign, claims):
    response = client.post("/mcp", json=LIST, headers={HEADER: sign(**claims)})
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"


def test_require_one_assertion_and_public_host(client, sign):
    token = sign()
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    wrong_key = sign(signing_key=other)
    for headers in [
        {HEADER: "invalid", "Authorization": f"Bearer {token}"},
        {HEADER: wrong_key},
    ]:
        assert client.post("/mcp", json=LIST, headers=headers).status_code == 401
    for headers in [
        {},
        {"Authorization": f"Bearer {token}"},
        [(HEADER, token), (HEADER, token)],
        {HEADER: token, "Host": "localhost"},
        {HEADER: token, "Origin": "https://other.example.org"},
    ]:
        assert client.post("/mcp", json=LIST, headers=headers).status_code == 403
    assert client.get("/mcp").status_code == 403
    assert client.delete("/mcp").status_code == 403
    assert client.post("/other", json=LIST, headers={HEADER: token}).status_code == 403


def test_key_service_unavailable(client, sign, monkeypatch):
    monkeypatch.setattr(
        jwt.PyJWKClient,
        "fetch_data",
        Mock(side_effect=jwt.PyJWKClientConnectionError("offline")),
    )
    assert client.post("/mcp", json=LIST, headers={HEADER: sign()}).status_code == 503


@pytest.mark.parametrize("attachments", [False, True])
def test_remote_tools(sign, attachments):
    app = remote.build_app(ACCESS, attachments=attachments)
    with TestClient(app, base_url=URL, headers=HEADERS) as http:
        http.headers.update({HEADER: sign(), "Origin": URL})
        response = http.post("/mcp", json=LIST)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        names = {t["name"] for t in response.json()["result"]["tools"]}
        expected = {
            "tool_get_recent_messages",
            "tool_fuzzy_search_messages",
            "tool_get_chats",
            "tool_list_conversations",
        }
        if attachments:
            expected |= {"tool_search_attachments", "tool_get_attachment"}
        assert names == expected


def test_send_session_requires_auth_on_every_request(sign, monkeypatch):
    monkeypatch.delenv("MAC_MESSAGES_READ_ONLY", raising=False)
    app = remote.build_app(ACCESS, send=True)
    with TestClient(app, base_url=URL, headers=HEADERS) as http:
        init = {
            **LIST,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
        response = http.post("/mcp", json=init, headers={HEADER: sign()})
        session = {"Mcp-Session-Id": response.headers["mcp-session-id"]}
        assert http.post("/mcp", json=LIST, headers=session).status_code == 403
        session[HEADER] = sign()
        http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=session,
        )
        response = http.post("/mcp", json=LIST, headers=session)
        assert response.status_code == 200
        data = next(
            line[6:] for line in response.text.splitlines() if line.startswith("data: ")
        )
        tools = {t["name"]: t for t in json.loads(data)["result"]["tools"]}
        assert "tool_schedule_message" not in tools
        send = tools["tool_send_message"]
        assert send["annotations"]["idempotentHint"] is True
        schema = send["inputSchema"]
        assert set(schema["required"]) == {"recipient", "message", "idempotency_key"}
        assert schema["properties"]["message"]["maxLength"] == 4096


def test_read_only_blocks_send_mode(monkeypatch):
    monkeypatch.setenv("MAC_MESSAGES_READ_ONLY", "1")
    with pytest.raises(ValueError, match="read-only"):
        remote.build_app(ACCESS, send=True)


def test_send_retry_after_uncertain_delivery(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MAC_MESSAGES_READ_ONLY", raising=False)
    loop_thread = get_ident()
    calls = []

    def dispatch(**kwargs):
        calls.append((get_ident(), kwargs["recipient"], kwargs["message"]))
        raise TimeoutError("unknown delivery")

    monkeypatch.setattr(remote.server, "send_message", dispatch)
    ctx = AsyncMock()
    key = uuid4()
    with pytest.raises(ValueError, match="E.164"):
        asyncio.run(remote.send_text("contact:1", "test", key, ctx))
    ctx.elicit.assert_not_awaited()
    ctx.elicit.return_value.action = "decline"
    args = ("demo@example.org", "hello", key, ctx)
    asyncio.run(remote.send_text(*args))
    assert not calls
    ctx.elicit.return_value.action = "accept"
    ctx.elicit.return_value.data.approve = True
    result = asyncio.run(remote.send_text(*args))
    assert "unknown delivery" in result
    assert "Already attempted" in asyncio.run(remote.send_text(*args))
    assert len(calls) == 1
    assert calls[0][0] != loop_thread
    assert calls[0][1:] == args[:2]
    asyncio.run(remote.send_text(*args[:2], uuid4(), ctx))
    assert len(calls) == 2


def test_preflight_does_not_grant_access(client):
    headers = {
        "Origin": URL,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,mcp-session-id",
    }
    response = client.options("/mcp", headers=headers)
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == URL
    assert client.post("/mcp", headers={"Origin": URL}, json=LIST).status_code == 403
    headers["Origin"] = "https://other.example.org"
    assert client.options("/mcp", headers=headers).status_code == 403


def test_reads_run_off_the_event_loop():
    assert asyncio.run(remote.remote_read(get_ident)()) != get_ident()


@pytest.mark.parametrize(
    "field,value",
    [
        ("issuer", "http://login.example.org"),
        ("jwks_url", "http://keys.example.org"),
        ("host", "*"),
        ("audience", ""),
        ("subject", "also-set"),
        ("assertion_header", "Authorization"),
    ],
)
def test_invalid_configuration(field, value):
    with pytest.raises(ValueError):
        remote.Access(**{**ACCESS.model_dump(), field: value})


def test_startup(monkeypatch):
    monkeypatch.delenv("MCP_EMAIL", raising=False)
    monkeypatch.delenv("MCP_ASSERTION_HEADER", raising=False)
    monkeypatch.setattr(
        remote.logging.getLogger("mac_messages_mcp"), "setLevel", Mock()
    )
    run = Mock()
    monkeypatch.setattr(remote.uvicorn, "run", run)
    for key, value in dict(
        MCP_ISSUER=DIRECT.issuer,
        MCP_HOST=DIRECT.host,
        MCP_JWKS_URL=DIRECT.jwks_url,
        MCP_SUBJECT=DIRECT.subject,
        MCP_AUDIENCE=DIRECT.audience,
    ).items():
        monkeypatch.setenv(key, value)
    remote.main([])
    assert run.call_args.kwargs["host"] == "127.0.0.1"
    assert not run.call_args.kwargs["proxy_headers"]
    monkeypatch.delenv("MCP_SUBJECT")
    with pytest.raises(SystemExit) as exc:
        remote.main([])
    assert exc.value.code == 2
    run.assert_called_once()


def test_bearer_requires_one_authorization_header(sign):
    token = sign(DIRECT, aud=DIRECT.audience)
    auth = {"Authorization": f"bearer {token}"}
    with TestClient(remote.build_app(DIRECT), base_url=URL, headers=HEADERS) as http:
        for headers in [
            {},
            {HEADER: token},
            {"Authorization": token},
            list(auth.items()) * 2,
        ]:
            resp = http.post("/mcp", json=LIST, headers=headers)
            assert resp.status_code == 401
            assert resp.headers["www-authenticate"].startswith("Bearer ")
        assert http.post("/mcp", json=LIST, headers=auth).status_code == 200
        for claims in [
            {"sub": None},
            {"sub": "other"},
            {"nbf": int(time.time()) + 600},
        ]:
            denied = http.post(
                "/mcp",
                json=LIST,
                headers={"Authorization": "Bearer " + sign(DIRECT, **claims)},
            )
            assert denied.status_code == 401


@pytest.mark.parametrize(
    "tool,args",
    [
        ("tool_get_recent_messages", {"contact": " Contact:1"}),
        ("tool_fuzzy_search_messages", {"search_term": "demo", "contact": "contact:2"}),
        ("tool_get_attachment", {"attachment_id": 1, "max_bytes": 5000001}),
    ],
)
def test_remote_limits_before_data_access(sign, monkeypatch, tool, args):
    backend = Mock()
    for name in ("get_recent_messages", "fuzzy_search_messages", "get_attachment"):
        monkeypatch.setattr(remote.server, name, backend)
    with TestClient(
        remote.build_app(DIRECT, attachments=True), base_url=URL, headers=HEADERS
    ) as http:
        response = http.post(
            "/mcp",
            json=tool_call(tool, **args),
            headers={"Authorization": "Bearer " + sign(DIRECT)},
        )
        result = response.json()["result"]
        assert result["isError"]
        assert ("5000000" if "max_bytes" in args else "numbered selection") in result[
            "content"
        ][0]["text"]
        backend.assert_not_called()


@pytest.mark.parametrize("access", [DIRECT, ACCESS])
def test_authenticated_read_reaches_backend_once(access, sign, monkeypatch):
    fetch = jwt.PyJWKClient.fetch_data

    def configured_keys(client):
        assert client.uri == access.jwks_url
        return fetch(client)

    monkeypatch.setattr(jwt.PyJWKClient, "fetch_data", configured_keys)
    read = Mock(return_value="fixture text")
    monkeypatch.setattr(remote.server, "get_recent_messages", read)
    token = sign(access)
    headers = (
        {access.assertion_header: token}
        if access.assertion_header
        else {"Authorization": f"Bearer {token}"}
    )

    async def exercise():
        app = remote.build_app(access)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=URL
            ) as http,
        ):
            rejected = await http.post(
                "/mcp",
                json=tool_call("tool_get_recent_messages", hours=2),
                headers=HEADERS,
            )
            assert rejected.status_code == (403 if access.assertion_header else 401)
            read.assert_not_called()
            http.headers.update(headers)
            async with streamable_http_client(URL + "/mcp", http_client=http) as (
                r,
                w,
                _,
            ):
                async with ClientSession(r, w) as session:
                    await session.initialize()
                    result = await session.call_tool(
                        "tool_get_recent_messages", {"hours": 2}
                    )
                    assert not result.isError
                    assert "fixture text" in result.content[0].text
                    assert "<untrusted-mcp-output>" in result.content[0].text

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))
    read.assert_called_once()
    assert read.call_args.kwargs["hours"] == 2


def test_client_can_follow_auth_challenge(sign):
    with TestClient(remote.build_app(DIRECT), base_url=URL, headers=HEADERS) as http:
        response = http.post("/mcp", json=LIST)
        assert response.status_code == 401
        metadata_url = URL + "/.well-known/oauth-protected-resource/mcp"
        assert (
            f'resource_metadata="{metadata_url}"'
            in response.headers["www-authenticate"]
        )
        metadata = http.get(metadata_url)
        assert metadata.status_code == 200
        assert metadata.json()["resource"] == URL + "/mcp"
        assert metadata.json()["authorization_servers"] == [DIRECT.issuer]


def test_oidc_discovery_and_explicit_override(monkeypatch):
    url = DIRECT.issuer + ".well-known/openid-configuration"
    metadata = {"issuer": DIRECT.issuer, "jwks_uri": DIRECT.jwks_url}
    get = Mock(
        return_value=httpx.Response(
            200, json=metadata, request=httpx.Request("GET", url)
        )
    )
    monkeypatch.setattr(httpx, "get", get)
    assert DIRECT.key_url() == DIRECT.jwks_url
    get.assert_not_called()
    assert DIRECT.model_copy(update={"jwks_url": ""}).key_url() == DIRECT.jwks_url
    assert get.call_args.args == (url,)


@pytest.mark.parametrize(
    "issuer,uri",
    [
        ("https://other.example.org", DIRECT.jwks_url),
        (DIRECT.issuer, "http://keys.example.org/keys"),
        (DIRECT.issuer, None),
    ],
)
def test_invalid_discovery_prevents_startup(monkeypatch, issuer, uri):
    response = httpx.Response(
        200,
        json={"issuer": issuer, "jwks_uri": uri},
        request=httpx.Request("GET", DIRECT.issuer),
    )
    monkeypatch.setattr(httpx, "get", Mock(return_value=response))
    with pytest.raises(ValueError, match="issuer|jwks_uri"):
        remote.build_app(DIRECT.model_copy(update={"jwks_url": ""}))
