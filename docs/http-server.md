# Experimental HTTP server

One long-lived local server; clients connect by URL and token. Only this
server's Python gets macOS privacy access.

**Experimental. Local use only. Never expose, proxy, or tunnel it.**

Guards: loopback bind only, bearer token required (`401` otherwise),
non-loopback `Host` rejected (`421`), non-loopback `Origin` rejected (`403`).

## Install

```bash
./scripts/setup_http_launchd.sh
```

Installs a standalone uv Python into `~/.mac-messages-mcp`, stores a token in
Keychain (`mac-messages-mcp`), and loads launchd agent
`local.mac-messages-mcp` on `127.0.0.1:8765/mcp`. Env overrides are listed in
the script.

## Grant access

System Settings, Privacy & Security, Full Disk Access, `+`, Cmd+Shift+G,
select `~/.mac-messages-mcp/bin/python`. If offered **Choose Folders**, pick
`~/Library/Messages` and `~/Library/Application Support/AddressBook`. Then:

```bash
launchctl kickstart -k gui/$(id -u)/local.mac-messages-mcp
```

## Claude Code

```bash
# ~/.zshrc
export MAC_MESSAGES_MCP_TOKEN="$(security find-generic-password -a "$USER" -s mac-messages-mcp -w)"
```

```json
"mac-messages-http": {
  "type": "http",
  "url": "http://127.0.0.1:8765/mcp",
  "headers": { "Authorization": "Bearer ${MAC_MESSAGES_MCP_TOKEN}" }
}
```

GUI launches skip `~/.zshrc`. Put the token in `~/.claude/settings.json`
under `"env"` instead.

## Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`, under
`mcpServers`. It takes commands only, not URLs, so bridge with `mcp-remote`
(pin a version; use the full `npx` path from `which npx`):

```json
"mac-messages-http": {
  "command": "/opt/homebrew/bin/npx",
  "args": ["-y", "mcp-remote@<version>", "http://127.0.0.1:8765/mcp", "--header", "Authorization:${AUTH_HEADER}"],
  "env": { "AUTH_HEADER": "Bearer <token>" }
}
```

## Operate

- Copy the token without printing it: `security find-generic-password -a "$USER" -s mac-messages-mcp -w | pbcopy`.
- Rotate token: `./scripts/setup_http_launchd.sh --rotate-token`, then update
  every client that holds a copy and restart it.
- Stuck "starting" / "Waiting for authorization": the client sent a stale
  token (`401`). Re-copy it.
- Log: `~/Library/Logs/mac-messages-mcp.log`.
- Uninstall: `launchctl bootout gui/$(id -u)/local.mac-messages-mcp`, delete the
  plist, `~/.mac-messages-mcp`, and the Keychain item; remove `python` from Full Disk Access.

## Security notes

- `launchctl print` on the agent shows the token. Keep that output out of logs and chats.
- The token stops browsers and other users, not code running as you.
- Re-check access after Python upgrades; bare binaries can lose the grant.
- Incoming texts can attempt prompt injection. Gate sends in your client.
