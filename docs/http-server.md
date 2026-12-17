# Experimental HTTP server

Run one long-lived server on your Mac that MCP clients reach by URL and token.
macOS privacy access goes to that one process, not to every client app, and
clients never touch your Messages data directly.

**Experimental. Not production-grade. Local use only.** Never expose, proxy,
or tunnel it.

## Guards

The server refuses to start without these:

- Loopback bind only: `127.0.0.1` (default), `::1`, `localhost` (binds `127.0.0.1`).
- Bearer token from `MAC_MESSAGES_MCP_TOKEN`; missing or wrong token gets `401`.
- Non-loopback `Host` or `Origin` gets `421` (DNS rebinding protection).

Flags: `--transport streamable-http`, `--port` (default `8765`), `--path`
(default `/mcp`), `--host`.

## Quick run (foreground)

```bash
export MAC_MESSAGES_MCP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
uvx mac-messages-mcp --transport streamable-http
```

This uses your terminal's privacy access. For an isolated setup, use launchd.

## launchd setup

[`scripts/setup_http_launchd.sh`](../scripts/setup_http_launchd.sh) does
steps 1 to 4 below. Re-run it to upgrade; pass `--rotate-token` to rotate.

```bash
./scripts/setup_http_launchd.sh
```

What it does:

1. Installs a standalone uv Python (`uv python install 3.14`). Homebrew and
   framework builds re-exec a shared `Python.app`, which would receive the
   privacy grant instead of this server.
2. Creates a venv with `--copies` at `~/.mac-messages-mcp`, so
   `bin/python` is a file used by nothing else, and installs the server into it.
3. Stores a random token in the login Keychain (service `mac-messages-mcp`).
4. Writes `~/Library/LaunchAgents/local.mac-messages-mcp.plist` (mode `600`,
   token injected from the Keychain) and loads it.

macOS shows an "App Background Activity" notice for `python`. Expected; manage
it in System Settings, General, Login Items & Extensions.

Overrides via env: `MAC_MESSAGES_MCP_PORT`, `MAC_MESSAGES_MCP_PYTHON`,
`MAC_MESSAGES_MCP_VENV`, `MAC_MESSAGES_MCP_SOURCE` (pip spec or git URL),
`MAC_MESSAGES_MCP_LABEL`, `MAC_MESSAGES_MCP_LOG`.

## Grant access (manual)

System Settings, Privacy & Security, Full Disk Access, `+`. Press Cmd+Shift+G,
go to `~/.mac-messages-mcp/bin`, select `python`.

If macOS offers **Choose Folders** instead of full access, take it and add:

- `~/Library/Messages`
- `~/Library/Application Support/AddressBook`

Folder-scoped access also blocks attaching files from anywhere else.

Never grant your terminal or the shared uv or Homebrew Python. Restart after
granting:

```bash
launchctl kickstart -k gui/$(id -u)/local.mac-messages-mcp
```

Sending needs Messages automation permission. It cannot be granted in Settings;
the first send triggers the prompt.

## Connect Claude Code

In the shell that starts Claude Code (for example `~/.zshrc`):

```bash
export MAC_MESSAGES_MCP_TOKEN="$(security find-generic-password -a "$USER" -s mac-messages-mcp -w)"
```

Under `mcpServers` in `~/.claude.json`:

```json
"mac-messages-http": {
  "type": "http",
  "url": "http://127.0.0.1:8765/mcp",
  "headers": {
    "Authorization": "Bearer ${MAC_MESSAGES_MCP_TOKEN}"
  }
}
```

## Verify

```bash
lsof -nP -iTCP:8765 -sTCP:LISTEN          # listening on 127.0.0.1 only
tail ~/Library/Logs/mac-messages-mcp.log
```

In Claude Code, run `/mcp`, then call `tool_check_db_access` and
`tool_check_addressbook`. Both must succeed.

## Rotate the token

```bash
./scripts/setup_http_launchd.sh --rotate-token
```

Restart Claude Code so it picks up the new token.

## Uninstall

```bash
launchctl bootout gui/$(id -u)/local.mac-messages-mcp
rm ~/Library/LaunchAgents/local.mac-messages-mcp.plist
security delete-generic-password -a "$USER" -s mac-messages-mcp
rm -r ~/.mac-messages-mcp
```

Then remove `python` from Full Disk Access.

## Security notes

- The token stops web pages, DNS rebinding, and other user accounts. It does
  not stop code running as you: `launchctl print`, the plist, and the Keychain
  item all expose it to your own user.
- `launchctl print gui/$(id -u)/local.mac-messages-mcp` prints the token. Keep
  its output out of logs, tickets, and AI chats.
- Apple fully supports Full Disk Access only for app bundles. A bare binary may
  lose the grant, especially after the interpreter changes. Re-check after any
  Python upgrade.
- Anyone who can text you can attempt prompt injection through message
  content. Gate sends in your client.
