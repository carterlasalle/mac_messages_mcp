"""Tests for the server's transport selection and streamable HTTP guards."""

import logging
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient
from starlette.types import Receive, Scope, Send

from mac_messages_mcp import server
from mac_messages_mcp.messages import send_message as server_send_message

TOKEN = "s3cret-token-value"


async def _sentinel_app(scope: Scope, receive: Receive, send: Send) -> None:
    """Stand-in for the MCP app: 200 with a marker body."""
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"reached-mcp-app"})


@pytest.fixture
def no_network():
    """Patch both run paths so no test starts a real server."""
    with (
        patch.object(server.mcp, "run") as mcp_run,
        patch("uvicorn.run") as uvicorn_run,
    ):
        yield mcp_run, uvicorn_run


def test_default_transport_is_stdio(no_network, monkeypatch):
    mcp_run, uvicorn_run = no_network
    monkeypatch.delenv(server.AUTH_ENV, raising=False)

    server.run_server([])

    mcp_run.assert_called_once_with(transport="stdio")
    uvicorn_run.assert_not_called()


def test_parser_defaults():
    args = server.build_parser().parse_args([])
    assert args.transport == "stdio"
    assert args.host == "127.0.0.1"
    assert args.port == server.DEFAULT_HTTP_PORT
    assert args.path == server.DEFAULT_HTTP_PATH


def test_http_path_option_sets_endpoint(no_network, monkeypatch):
    _, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, TOKEN)
    original = server.mcp.settings.streamable_http_path
    try:
        server.run_server(["--transport", "streamable-http", "--path", "/messages"])
        assert server.mcp.settings.streamable_http_path == "/messages"
        uvicorn_run.assert_called_once()
    finally:
        server.mcp.settings.streamable_http_path = original


def test_http_refuses_relative_path(no_network, monkeypatch, capsys):
    _, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, TOKEN)

    with pytest.raises(SystemExit) as exc:
        server.run_server(["--transport", "streamable-http", "--path", "mcp"])

    assert exc.value.code != 0
    assert "--path" in capsys.readouterr().err
    uvicorn_run.assert_not_called()


@pytest.mark.parametrize("path", ["/mcp?x", "/mcp#frag"])
def test_http_refuses_path_query_or_fragment(no_network, monkeypatch, capsys, path):
    _, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, TOKEN)

    with pytest.raises(SystemExit) as exc:
        server.run_server(["--transport", "streamable-http", "--path", path])

    assert exc.value.code != 0
    assert "--path" in capsys.readouterr().err
    uvicorn_run.assert_not_called()


@pytest.mark.parametrize("env_value", [None, ""])
def test_http_refuses_without_token(no_network, monkeypatch, capsys, env_value):
    _, uvicorn_run = no_network
    if env_value is None:
        monkeypatch.delenv(server.AUTH_ENV, raising=False)
    else:
        monkeypatch.setenv(server.AUTH_ENV, env_value)

    with pytest.raises(SystemExit) as exc:
        server.run_server(["--transport", "streamable-http"])

    assert exc.value.code != 0
    assert server.AUTH_ENV in capsys.readouterr().err
    uvicorn_run.assert_not_called()


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "::", "example.com"])
def test_http_refuses_non_loopback_host(no_network, monkeypatch, capsys, host):
    _, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, TOKEN)

    with pytest.raises(SystemExit) as exc:
        server.run_server(["--transport", "streamable-http", "--host", host])

    assert exc.value.code != 0
    assert "loopback" in capsys.readouterr().err
    uvicorn_run.assert_not_called()


@pytest.mark.parametrize("host", sorted(server.LOOPBACK_HOSTS))
def test_http_starts_on_loopback_with_token(no_network, monkeypatch, host):
    mcp_run, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, TOKEN)

    server.run_server(
        ["--transport", "streamable-http", "--host", host, "--port", "9123"]
    )

    mcp_run.assert_not_called()
    uvicorn_run.assert_called_once()
    app = uvicorn_run.call_args.args[0]
    assert isinstance(app, server.BearerAuthMiddleware)
    assert app.token == TOKEN
    expected_bind = "127.0.0.1" if host == "localhost" else host
    assert uvicorn_run.call_args.kwargs["host"] == expected_bind
    assert uvicorn_run.call_args.kwargs["port"] == 9123
    assert uvicorn_run.call_args.kwargs["log_level"] == "warning"


def test_http_ipv6_startup_url_is_bracketed(no_network, monkeypatch, caplog):
    monkeypatch.setenv(server.AUTH_ENV, TOKEN)

    with caplog.at_level(logging.INFO, logger="mac_messages_mcp"):
        server.run_server(["--transport", "streamable-http", "--host", "::1"])

    assert "http://[::1]:8765/mcp" in caplog.text


@pytest.mark.parametrize("port", ["0", "65536", "-1"])
def test_http_refuses_out_of_range_port(no_network, monkeypatch, capsys, port):
    _, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, TOKEN)

    with pytest.raises(SystemExit) as exc:
        server.run_server(["--transport", "streamable-http", "--port", port])

    assert exc.value.code != 0
    assert "--port" in capsys.readouterr().err
    uvicorn_run.assert_not_called()


def test_http_refuses_whitespace_only_token(no_network, monkeypatch):
    _, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, "   ")

    with pytest.raises(SystemExit):
        server.run_server(["--transport", "streamable-http"])

    uvicorn_run.assert_not_called()


def test_http_strips_env_token_whitespace(no_network, monkeypatch):
    _, uvicorn_run = no_network
    monkeypatch.setenv(server.AUTH_ENV, f"  {TOKEN}\n")

    server.run_server(["--transport", "streamable-http"])

    assert uvicorn_run.call_args.args[0].token == TOKEN


def test_build_http_app_refuses_empty_token():
    with pytest.raises(ValueError):
        server.build_http_app("")


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer " + "x" * len(TOKEN)},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer "},
    ],
)
def test_middleware_rejects_missing_or_wrong_token(headers):
    client = TestClient(server.BearerAuthMiddleware(_sentinel_app, TOKEN))

    response = client.post("/mcp", headers=headers)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert b"reached-mcp-app" not in response.content


def test_middleware_passes_correct_token_to_app():
    client = TestClient(server.BearerAuthMiddleware(_sentinel_app, TOKEN))

    response = client.post("/mcp", headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.status_code == 200
    assert response.content == b"reached-mcp-app"


def test_real_http_app_enables_dns_rebinding_protection():
    server.build_http_app(TOKEN)

    security = server.mcp.settings.transport_security
    assert security is not None
    assert security.enable_dns_rebinding_protection is True


# In-process integration: the real FastMCP streamable HTTP app behind auth, no
# socket, send paths mocked. The session manager runs once per process, so one
# module-scoped lifespan serves every test below.
_MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
_INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}


@pytest.fixture(scope="module")
def http_client():
    with (
        patch("mac_messages_mcp.server.send_message") as send,
        patch("mac_messages_mcp.messages.run_applescript") as applescript,
        TestClient(server.build_http_app(TOKEN), base_url="http://127.0.0.1:8765") as c,
    ):
        yield c
    send.assert_not_called()
    applescript.assert_not_called()


@pytest.mark.parametrize("auth", [None, "Bearer wrong", f"Basic {TOKEN}"])
def test_http_integration_rejects_bad_auth(http_client, auth):
    headers = dict(_MCP_HEADERS)
    if auth is not None:
        headers["Authorization"] = auth

    response = http_client.post("/mcp", json=_INITIALIZE, headers=headers)

    assert response.status_code == 401
    assert "mcp-session-id" not in response.headers


def test_http_integration_rejects_foreign_host_with_valid_token(http_client):
    headers = {
        **_MCP_HEADERS,
        "Authorization": f"Bearer {TOKEN}",
        "Host": "evil.example:8765",
    }

    response = http_client.post("/mcp", json=_INITIALIZE, headers=headers)

    assert response.status_code == 421


def test_http_integration_rejects_foreign_origin_with_valid_token(http_client):
    headers = {
        **_MCP_HEADERS,
        "Authorization": f"Bearer {TOKEN}",
        "Origin": "http://evil.example",
    }

    response = http_client.post("/mcp", json=_INITIALIZE, headers=headers)

    assert response.status_code == 403


def test_http_integration_valid_token_initializes(http_client):
    headers = {**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}

    response = http_client.post("/mcp", json=_INITIALIZE, headers=headers)

    assert response.status_code == 200
    assert response.headers.get("mcp-session-id")
    assert "MessageBridge" in response.text


def _new_session(http_client) -> str:
    headers = {**_MCP_HEADERS, "Authorization": f"Bearer {TOKEN}"}
    response = http_client.post("/mcp", json=_INITIALIZE, headers=headers)
    assert response.status_code == 200, response.text
    session_id = response.headers["mcp-session-id"]
    http_client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={**headers, "mcp-session-id": session_id},
    )
    return session_id


def _call_tool(
    http_client,
    session_id: str,
    name: str,
    arguments: dict,
    *,
    request_id: int = 2,
) -> None:
    headers = {
        **_MCP_HEADERS,
        "Authorization": f"Bearer {TOKEN}",
        "mcp-session-id": session_id,
    }
    payload = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }
    response = http_client.post("/mcp", json=payload, headers=headers)
    assert response.status_code == 200, response.text


def test_retried_send_with_same_request_id_runs_once(http_client):
    arguments = {"recipient": "+10000000001", "message": "hello"}
    with patch("mac_messages_mcp.server.send_message", return_value="Sent") as send:
        session_id = _new_session(http_client)

        _call_tool(
            http_client,
            session_id,
            "tool_send_message",
            arguments,
            request_id=77,
        )
        _call_tool(
            http_client,
            session_id,
            "tool_send_message",
            arguments,
            request_id=77,
        )
        assert send.call_count == 1

        _call_tool(
            http_client,
            session_id,
            "tool_send_message",
            arguments,
            request_id=78,
        )
        assert send.call_count == 2


def test_contact_selections_are_isolated_per_http_session(http_client):
    contacts = {
        "alice": [
            {"name": "Alice Example", "phone": "+10000000001", "score": 0.9},
            {"name": "Alicia Example", "phone": "+10000000002", "score": 0.8},
        ],
        "bob": [
            {"name": "Bob Example", "phone": "+10000000003", "score": 0.9},
            {"name": "Bobby Example", "phone": "+10000000004", "score": 0.8},
        ],
    }
    with (
        patch(
            "mac_messages_mcp.server.find_contact_by_name",
            side_effect=lambda name: contacts[name],
        ),
        patch(
            "mac_messages_mcp.server.send_message",
            side_effect=server_send_message,
        ),
        patch(
            "mac_messages_mcp.messages._send_message_to_recipient",
            return_value="Sent",
        ) as deliver,
    ):
        session_a = _new_session(http_client)
        session_b = _new_session(http_client)

        _call_tool(http_client, session_a, "tool_find_contact", {"name": "alice"})
        _call_tool(http_client, session_b, "tool_find_contact", {"name": "bob"})

        _call_tool(
            http_client,
            session_a,
            "tool_send_message",
            {"recipient": "contact:1", "message": "to alice"},
        )
        assert deliver.call_args.args[0] == "+10000000001"

        _call_tool(
            http_client,
            session_b,
            "tool_send_message",
            {"recipient": "contact:1", "message": "to bob"},
        )
        assert deliver.call_args.args[0] == "+10000000003"


def test_token_compare_uses_hmac_compare_digest():
    with patch.object(
        server.hmac, "compare_digest", wraps=server.hmac.compare_digest
    ) as spy:
        assert server.token_matches(f"Bearer {TOKEN}", TOKEN) is True
        assert server.token_matches("Bearer " + "x" * len(TOKEN), TOKEN) is False

    assert spy.call_count == 2
    for call in spy.call_args_list:
        presented, expected = call.args
        assert isinstance(presented, bytes)
        assert expected == TOKEN.encode()


@pytest.mark.parametrize(
    "header",
    [None, "", "Bearer", "Bearer ", "Token abc", f"Basic {TOKEN}", f"Bearer {TOKEN} "],
)
def test_token_matches_rejects_malformed_headers(header):
    assert server.token_matches(header, TOKEN) is False


def test_token_matches_never_accepts_empty_token():
    assert server.token_matches("Bearer ", "") is False
