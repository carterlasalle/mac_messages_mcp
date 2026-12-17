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

if ! [[ "$PORT" =~ ^[0-9]+$ ]] || ((10#$PORT < 1 || 10#$PORT > 65535)); then
  echo "MAC_MESSAGES_MCP_PORT must be an integer between 1 and 65535, got '$PORT'" >&2
  exit 2
fi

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
  new_token="$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
  if [[ -z "$new_token" ]]; then
    echo "failed to generate a token" >&2
    exit 1
  fi
  security add-generic-password -U -a "$USER" -s "$KEYCHAIN_SERVICE" -w "$new_token"
  unset new_token
  echo "token: stored in Keychain service '$KEYCHAIN_SERVICE'"
else
  echo "token: reusing Keychain service '$KEYCHAIN_SERVICE'"
fi

# 4. launchd plist, owner-only. plistlib XML-escapes every value and reads the
#    token from stdin so it is never echoed or passed in argv.
token="$(security find-generic-password -a "$USER" -s "$KEYCHAIN_SERVICE" -w)"
if [[ -z "$token" ]]; then
  echo "failed to read token from Keychain service '$KEYCHAIN_SERVICE'" >&2
  exit 1
fi
mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
umask 077
printf '%s' "$token" | \
  PLIST_LABEL="$LABEL" PLIST_VENV="$VENV" PLIST_PORT="$PORT" PLIST_LOG="$LOG" \
  "$VENV/bin/python" -c '
import os, plistlib, sys
path = sys.argv[1]
token = sys.stdin.read()
if not token:
    raise SystemExit("empty token")
if os.path.exists(path):
    os.chmod(path, 0o600)
plist = {
    "Label": os.environ["PLIST_LABEL"],
    "ProgramArguments": [
        os.path.join(os.environ["PLIST_VENV"], "bin", "python"),
        "-m",
        "mac_messages_mcp.server",
        "--transport",
        "streamable-http",
        "--port",
        os.environ["PLIST_PORT"],
    ],
    "EnvironmentVariables": {"MAC_MESSAGES_MCP_TOKEN": token},
    "RunAtLoad": True,
    "KeepAlive": True,
    "StandardErrorPath": os.environ["PLIST_LOG"],
}
with open(path, "wb") as f:
    plistlib.dump(plist, f)
os.chmod(path, 0o600)
' "$PLIST"
unset token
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
