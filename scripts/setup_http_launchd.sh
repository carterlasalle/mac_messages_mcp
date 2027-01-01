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
command -v expect >/dev/null || {
  echo "expect not found; cannot store the token without exposing it in process arguments" >&2
  exit 1
}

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
  TOKEN="$("$BASE_PY" -c 'import secrets; print(secrets.token_hex(32))')"
  # Feed the generated token to security's interactive prompt through expect
  # stdin so it never appears in a process argument list.
  expect <<EOF
set timeout 15
spawn security add-generic-password -U -a {$USER} -s {$KEYCHAIN_SERVICE} -w
expect {
  -re "(?i)password data for new item:" { send -- {$TOKEN}\r; exp_continue }
  -re "(?i)retype password for new item:" { send -- {$TOKEN}\r; exp_continue }
  eof
}
EOF
  unset TOKEN
  if ! security find-generic-password -a "$USER" -s "$KEYCHAIN_SERVICE" >/dev/null 2>&1; then
    echo "failed to store token in Keychain service '$KEYCHAIN_SERVICE'" >&2
    exit 1
  fi
  echo "token: stored in Keychain service '$KEYCHAIN_SERVICE'"
else
  echo "token: reusing Keychain service '$KEYCHAIN_SERVICE'"
fi

# 4. launchd plist, owner-only, written with plistlib so values are escaped.
mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
umask 077
"$VENV/bin/python" - "$PLIST" "$LABEL" "$VENV/bin/python" "$PORT" "$LOG" <<'PY'
import plistlib
import sys

plist_path, label, python_path, port, log_path = sys.argv[1:]
data = {
    "Label": label,
    "ProgramArguments": [
        python_path,
        "-m",
        "mac_messages_mcp.server",
        "--transport",
        "streamable-http",
        "--port",
        port,
    ],
    "EnvironmentVariables": {"MAC_MESSAGES_MCP_TOKEN": "PLACEHOLDER"},
    "RunAtLoad": True,
    "KeepAlive": True,
    "StandardErrorPath": log_path,
}
with open(plist_path, "wb") as fh:
    plistlib.dump(data, fh, fmt=plistlib.FMT_XML)
PY
TOKEN="$(security find-generic-password -a "$USER" -s "$KEYCHAIN_SERVICE" -w)" || {
  echo "failed to read token from Keychain service '$KEYCHAIN_SERVICE'" >&2
  exit 1
}
if [[ -z "$TOKEN" ]]; then
  echo "token in Keychain service '$KEYCHAIN_SERVICE' is empty" >&2
  exit 1
fi
printf '%s\n' "$TOKEN" | "$VENV/bin/python" -c '
import plistlib
import sys

token = sys.stdin.read().strip()
if not token:
    raise SystemExit("token from Keychain is empty")
path = sys.argv[1]
with open(path, "rb") as fh:
    data = plistlib.load(fh)
data["EnvironmentVariables"]["MAC_MESSAGES_MCP_TOKEN"] = token
with open(path, "wb") as fh:
    plistlib.dump(data, fh, fmt=plistlib.FMT_XML)
' "$PLIST"
unset TOKEN
chmod 600 "$PLIST"
"$VENV/bin/python" -c 'import plistlib, sys; plistlib.load(open(sys.argv[1], "rb"))' "$PLIST"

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
