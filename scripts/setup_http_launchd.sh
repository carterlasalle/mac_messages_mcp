#!/usr/bin/env bash
# Install mac-messages-mcp as a per-user launchd agent serving streamable HTTP on loopback.
# Experimental. See docs/http-server.md. Never prints the token.
set -euo pipefail

LABEL="${MAC_MESSAGES_MCP_LABEL:-local.mac-messages-mcp}"
PORT="${MAC_MESSAGES_MCP_PORT:-8765}"
PY_VERSION="${MAC_MESSAGES_MCP_PYTHON:-3.14}"
VENV="${MAC_MESSAGES_MCP_VENV:-$HOME/.mac-messages-mcp}"
SOURCE="${MAC_MESSAGES_MCP_SOURCE:-mac-messages-mcp}"
KEYCHAIN_SERVICE="mac-messages-mcp"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="${MAC_MESSAGES_MCP_LOG:-$HOME/Library/Logs/mac-messages-mcp.log}"
ROTATE=0

usage() {
  echo "usage: $0 [--rotate-token]" >&2
  echo "env: MAC_MESSAGES_MCP_{PORT,PYTHON,VENV,SOURCE,LABEL,LOG}" >&2
}

for arg in "$@"; do
  case "$arg" in
    --rotate-token) ROTATE=1 ;;
    -h | --help) usage; exit 0 ;;
    *) usage; exit 2 ;;
  esac
done

command -v uv >/dev/null || { echo "uv not found; install uv first" >&2; exit 1; }

# 1. Standalone interpreter. Homebrew/framework builds re-exec a shared Python.app,
#    which would receive the macOS privacy grant instead of this server.
uv python install "$PY_VERSION"
BASE_PY="$(uv python find --python-preference only-managed "$PY_VERSION")"

# 2. Copied (not symlinked) venv: its bin/python is the file macOS grants access to.
if [[ ! -x "$VENV/bin/python" ]]; then
  "$BASE_PY" -m venv --copies "$VENV"
fi
uv pip install --python "$VENV/bin/python" --upgrade "$SOURCE"

# 3. Token in the login Keychain. Reused unless --rotate-token.
if [[ "$ROTATE" == 1 ]] || ! security find-generic-password -a "$USER" -s "$KEYCHAIN_SERVICE" >/dev/null 2>&1; then
  security add-generic-password -U -a "$USER" -s "$KEYCHAIN_SERVICE" \
    -w "$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
  echo "token: stored in Keychain service '$KEYCHAIN_SERVICE'"
else
  echo "token: reusing Keychain service '$KEYCHAIN_SERVICE'"
fi

# 4. launchd plist, owner-only. The token is injected without echoing it.
mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
umask 077
cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$VENV/bin/python</string>
    <string>-m</string>
    <string>mac_messages_mcp.server</string>
    <string>--transport</string>
    <string>streamable-http</string>
    <string>--port</string>
    <string>$PORT</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>MAC_MESSAGES_MCP_TOKEN</key>
    <string>PLACEHOLDER</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardErrorPath</key>
  <string>$LOG</string>
</dict>
</plist>
EOF
plutil -replace EnvironmentVariables.MAC_MESSAGES_MCP_TOKEN -string \
  "$(security find-generic-password -a "$USER" -s "$KEYCHAIN_SERVICE" -w)" "$PLIST"
chmod 600 "$PLIST"
plutil -lint "$PLIST" >/dev/null

# 5. (Re)load the agent.
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"

cat <<EOF

Loaded $LABEL on http://127.0.0.1:$PORT/mcp (log: $LOG).

Next (manual):
  1. System Settings > Privacy & Security > Full Disk Access > + > select
     $VENV/bin/python
     On macOS versions that offer "Choose Folders", pick:
       ~/Library/Messages
       ~/Library/Application Support/AddressBook
  2. Restart the agent: launchctl kickstart -k gui/$(id -u)/$LABEL
  3. Client token: export MAC_MESSAGES_MCP_TOKEN="\$(security find-generic-password -a "\$USER" -s $KEYCHAIN_SERVICE -w)"
EOF
