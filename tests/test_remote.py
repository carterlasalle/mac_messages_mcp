"""Exercise the HTTP origin without external services or Messages data."""

import asyncio
import json
import time
from threading import get_ident
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import AcceptedElicitation, DeclinedElicitation
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ElicitResult
from starlette.testclient import TestClient

from mac_messages_mcp import remote
from mac_messages_mcp.server import _SendConfirmation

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
    params = {"name": name, "arguments": arguments}
    return {**LIST, "method": "tools/call", "params": params}


def http_client(access=ACCESS, **options):
    app = remote.build_app(access, **options)
    return TestClient(app, base_url=URL, headers=HEADERS)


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
    with http_client() as http:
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
    with http_client(attachments=attachments) as http:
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


def test_send_mode_requires_auth_on_every_stateless_request(sign, monkeypatch):
    monkeypatch.delenv("MAC_MESSAGES_READ_ONLY", raising=False)
    with http_client(send=True) as http:
        denied = http.post("/mcp", json=LIST)
        assert denied.status_code == 403
        response = http.post("/mcp", json=LIST, headers={HEADER: sign()})
        assert response.status_code == 200
        assert "mcp-session-id" not in response.headers
        tools = {t["name"]: t for t in response.json()["result"]["tools"]}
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
    key = uuid4()
    approval = AcceptedElicitation(data=_SendConfirmation(approve=True))
    with pytest.raises(ToolError, match="E.164"):
        asyncio.run(remote.send_text("contact:1", "test", key, approval))
    declined = asyncio.run(
        remote.send_text("demo@example.org", "hello", key, DeclinedElicitation())
    )
    assert "cancelled" in declined.lower()
    assert not calls
    args = ("demo@example.org", "hello", key, approval)
    result = asyncio.run(remote.send_text(*args))
    assert "unknown delivery" in result
    assert "Already attempted" in asyncio.run(remote.send_text(*args))
    assert len(calls) == 1
    assert calls[0][0] != loop_thread
    assert calls[0][1:] == args[:2]
    asyncio.run(remote.send_text(*args[:2], uuid4(), approval))
    assert len(calls) == 2


def test_remote_send_approval_round_trip_over_http(sign, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MAC_MESSAGES_READ_ONLY", raising=False)
    seen = []

    async def answer(_context, params):
        seen.append(params.message)
        return ElicitResult(action="accept", content={"approve": True})

    async def exercise():
        app = remote.build_app(DIRECT, send=True)
        token = sign(DIRECT)
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url=URL,
            headers={
                **HEADERS,
                "Authorization": f"Bearer {token}",
            },
        )
        async with app.router.lifespan_context(app), http:
            transport = streamable_http_client(URL + "/mcp", http_client=http)
            with patch(
                "mac_messages_mcp.server.send_message",
                return_value="SENT",
            ) as send:
                async with Client(transport, elicitation_callback=answer) as client:
                    assert client.protocol_version == "2026-07-28"
                    result = await client.call_tool(
                        "tool_send_message",
                        {
                            "recipient": "+15551234567",
                            "message": "hello",
                            "idempotency_key": str(uuid4()),
                        },
                    )
            assert not result.is_error
            assert "SENT" in result.content[0].text
            assert seen and "+15551234567" in seen[0]
            send.assert_called_once()

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))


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
    for name, value in DIRECT.model_dump().items():
        monkeypatch.setenv("MCP_" + name.upper(), value)
    monkeypatch.setattr(
        remote.logging.getLogger("mac_messages_mcp"), "setLevel", Mock()
    )
    run = Mock()
    monkeypatch.setattr(remote.uvicorn, "run", run)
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
    with http_client(DIRECT) as http:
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
            headers = {"Authorization": "Bearer " + sign(DIRECT, **claims)}
            assert http.post("/mcp", json=LIST, headers=headers).status_code == 401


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
    auth = {"Authorization": "Bearer " + sign(DIRECT)}
    with http_client(DIRECT, attachments=True) as http:
        response = http.post("/mcp", json=tool_call(tool, **args), headers=auth)
    result = response.json()["result"]
    expected = "5000000" if "max_bytes" in args else "numbered selection"
    assert result["isError"] and expected in result["content"][0]["text"]
    backend.assert_not_called()


@pytest.mark.parametrize("access", [DIRECT, ACCESS])
def test_authenticated_read_reaches_backend_once(access, sign, monkeypatch):
    keys = Mock(wraps=jwt.PyJWKClient)
    monkeypatch.setattr(jwt, "PyJWKClient", keys)
    read = Mock(return_value="fixture text")
    monkeypatch.setattr(remote.server, "get_recent_messages", read)
    token = sign(access)
    auth = {HEADER: token} if access == ACCESS else {"Authorization": f"Bearer {token}"}
    tool = "tool_get_recent_messages"

    async def exercise():
        app = remote.build_app(access)
        transport = httpx2.ASGITransport(app=app)
        http = httpx2.AsyncClient(transport=transport, base_url=URL, headers=HEADERS)
        async with app.router.lifespan_context(app), http:
            rejected = await http.post(
                "/mcp", json=tool_call(tool, hours=2), headers=HEADERS
            )
            assert rejected.status_code == (403 if access.assertion_header else 401)
            read.assert_not_called()
            http.headers.update(auth)
            transport = streamable_http_client(URL + "/mcp", http_client=http)
            async with Client(transport) as client:
                result = await client.call_tool(tool, {"hours": 2})
            assert not result.is_error
            assert "fixture text" in result.content[0].text
            assert "<untrusted-mcp-output>" in result.content[0].text

    asyncio.run(asyncio.wait_for(exercise(), timeout=10))
    assert keys.call_args.args == (access.jwks_url,)
    read.assert_called_once()
    assert read.call_args.kwargs["hours"] == 2


def test_client_can_follow_auth_challenge(sign):
    with http_client(DIRECT) as http:
        response = http.post("/mcp", json=LIST)
        assert response.status_code == 401
        metadata_url = URL + "/.well-known/oauth-protected-resource/mcp"
        challenge = response.headers["www-authenticate"]
        assert f'resource_metadata="{metadata_url}"' in challenge
        metadata = http.get(metadata_url)
        assert metadata.status_code == 200
        assert metadata.json()["resource"] == URL + "/mcp"
        assert metadata.json()["authorization_servers"] == [DIRECT.issuer]


def mock_discovery(monkeypatch, issuer, uri):
    metadata = {"issuer": issuer, "jwks_uri": uri}
    request = httpx.Request("GET", DIRECT.issuer)
    get = Mock(return_value=httpx.Response(200, json=metadata, request=request))
    monkeypatch.setattr(httpx, "get", get)
    return get


def test_oidc_discovery_and_explicit_override(monkeypatch):
    get = mock_discovery(monkeypatch, DIRECT.issuer, DIRECT.jwks_url)
    assert DIRECT.key_url() == DIRECT.jwks_url
    get.assert_not_called()
    assert DIRECT.model_copy(update={"jwks_url": ""}).key_url() == DIRECT.jwks_url
    assert get.call_args.args == (DIRECT.issuer + ".well-known/openid-configuration",)


@pytest.mark.parametrize(
    "issuer,uri",
    [
        ("https://other.example.org", DIRECT.jwks_url),
        (DIRECT.issuer, "http://keys.example.org/keys"),
        (DIRECT.issuer, None),
    ],
)
def test_invalid_discovery_prevents_startup(monkeypatch, issuer, uri):
    mock_discovery(monkeypatch, issuer, uri)
    with pytest.raises(ValueError, match="issuer|jwks_uri"):
        remote.build_app(DIRECT.model_copy(update={"jwks_url": ""}))
