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
LOCK_DIR="$HOME/.mac-messages-mcp-setup.lock"
tmp_plist=""
backup_plist=""
locked=0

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

cleanup() {
  if [[ -n "$tmp_plist" ]]; then rm -f "$tmp_plist"; fi
  if [[ -n "$backup_plist" ]]; then rm -f "$backup_plist"; fi
  if [[ "$locked" == 1 ]]; then rmdir "$LOCK_DIR" 2>/dev/null || true; fi
}
trap cleanup EXIT

# Serialize concurrent setup/rotation runs so the Keychain, plist, and running
# agent cannot be updated from two invocations at once.
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  echo "another setup_http_launchd.sh run holds $LOCK_DIR; retry when it finishes" >&2
  exit 1
fi
locked=1

# 1. Standalone interpreter. Homebrew/framework builds re-exec a shared Python.app,
#    which would receive the macOS privacy grant instead of this server.
uv python install "$PY_VERSION"
BASE_PY="$(uv python find --python-preference only-managed "$PY_VERSION")"

# 2. Copied (not symlinked) venv: its bin/python is the file macOS grants access to.
if [[ ! -x "$VENV/bin/python" ]]; then
  "$BASE_PY" -m venv --copies "$VENV"
else
  base_ver="$("$BASE_PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  venv_ver="$("$VENV/bin/python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  if [[ "$venv_ver" != "$base_ver" ]]; then
    echo "existing venv $VENV uses Python $venv_ver but MAC_MESSAGES_MCP_PYTHON=$PY_VERSION resolves to $base_ver; remove $VENV or set MAC_MESSAGES_MCP_PYTHON to match" >&2
    exit 1
  fi
fi
uv pip install --python "$VENV/bin/python" --upgrade "$SOURCE"

store_keychain_token() {
  local secret="$1"
  printf '%s' "$secret" | \
    KEYCHAIN_SERVICE="$KEYCHAIN_SERVICE" KEYCHAIN_ACCOUNT="$USER" \
    "$VENV/bin/python" -c '
import ctypes, os, sys

sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
OSStatus = ctypes.c_int32
UInt32 = ctypes.c_uint32
Ptr = ctypes.c_void_p
sec.SecKeychainAddGenericPassword.argtypes = [
    Ptr, UInt32, ctypes.c_char_p, UInt32, ctypes.c_char_p,
    UInt32, ctypes.c_char_p, ctypes.POINTER(Ptr),
]
sec.SecKeychainAddGenericPassword.restype = OSStatus
sec.SecKeychainFindGenericPassword.argtypes = [
    Ptr, UInt32, ctypes.c_char_p, UInt32, ctypes.c_char_p,
    ctypes.POINTER(UInt32), ctypes.POINTER(Ptr), ctypes.POINTER(Ptr),
]
sec.SecKeychainFindGenericPassword.restype = OSStatus
sec.SecKeychainItemModifyAttributesAndData.argtypes = [
    Ptr, Ptr, UInt32, ctypes.c_char_p,
]
sec.SecKeychainItemModifyAttributesAndData.restype = OSStatus
cf.CFRelease.argtypes = [Ptr]
cf.CFRelease.restype = None

service = os.environ["KEYCHAIN_SERVICE"].encode()
account = os.environ["KEYCHAIN_ACCOUNT"].encode()
secret = sys.stdin.read().encode()
if not secret:
    raise SystemExit("refusing to store an empty token")
item = Ptr()
status = sec.SecKeychainAddGenericPassword(
    None, len(service), service, len(account), account,
    len(secret), secret, ctypes.byref(item),
)
if status == -25299:  # errSecDuplicateItem: update the existing secret
    status = sec.SecKeychainFindGenericPassword(
        None, len(service), service, len(account), account,
        None, None, ctypes.byref(item),
    )
    if status == 0:
        status = sec.SecKeychainItemModifyAttributesAndData(
            item, None, len(secret), secret,
        )
if item.value:
    cf.CFRelease(item)
if status != 0:
    raise SystemExit(f"Keychain write failed with OSStatus {status}")
'
}

# 3. Pick the token: reuse the Keychain item unless --rotate-token or none exists.
had_keychain_item=0
existing_token=""
if security find-generic-password -a "$USER" -s "$KEYCHAIN_SERVICE" >/dev/null 2>&1; then
  had_keychain_item=1
  existing_token="$(security find-generic-password -a "$USER" -s "$KEYCHAIN_SERVICE" -w)"
  if [[ -z "$existing_token" ]]; then
    echo "failed to read token from Keychain service '$KEYCHAIN_SERVICE'; run with --rotate-token to replace it" >&2
    exit 1
  fi
fi
need_new_token=0
if [[ "$ROTATE" == 1 ]] || [[ "$had_keychain_item" == 0 ]]; then
  need_new_token=1
fi
token="$existing_token"
if [[ "$need_new_token" == 1 ]]; then
  token="$("$VENV/bin/python" -c 'import secrets; print(secrets.token_urlsafe(32))')"
  if [[ -z "$token" ]]; then
    echo "failed to generate a token" >&2
    exit 1
  fi
fi

# 4. Stage the launchd plist, owner-only. plistlib XML-escapes every value and
#    reads the token from stdin so it is never echoed or passed in argv.
mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
umask 077
tmp_plist="$(mktemp "$(dirname "$PLIST")/.$LABEL.XXXXXX")"
printf '%s' "$token" | \
  PLIST_LABEL="$LABEL" PLIST_VENV="$VENV" PLIST_PORT="$PORT" PLIST_LOG="$LOG" \
  "$VENV/bin/python" -c '
import os, plistlib, sys
path = sys.argv[1]
token = sys.stdin.read()
if not token:
    raise SystemExit("empty token")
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
' "$tmp_plist"
plutil -lint "$tmp_plist" >/dev/null

# 5. Install the plist and (re)load the agent, rolling back to the previous
#    plist if loading or the Keychain write fails. The Keychain is updated only
#    after the new agent is serving the token baked into the new plist.
if [[ -f "$PLIST" ]]; then
  backup_plist="$(mktemp "$(dirname "$PLIST")/.$LABEL.backup.XXXXXX")"
  cp -p "$PLIST" "$backup_plist"
  chmod 600 "$backup_plist"
fi
mv "$tmp_plist" "$PLIST"
tmp_plist=""

restore_previous_agent() {
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  if [[ -n "$backup_plist" ]]; then
    mv "$backup_plist" "$PLIST"
    backup_plist=""
    chmod 600 "$PLIST" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST" 2>/dev/null || true
  else
    rm -f "$PLIST"
  fi
}

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if ! launchctl bootstrap "gui/$(id -u)" "$PLIST"; then
  echo "failed to load $LABEL; restoring previous configuration" >&2
  restore_previous_agent
  exit 1
fi

if [[ "$need_new_token" == 1 ]]; then
  if ! store_keychain_token "$token"; then
    echo "failed to store token in Keychain service '$KEYCHAIN_SERVICE'; restoring previous configuration" >&2
    restore_previous_agent
    exit 1
  fi
  echo "token: stored in Keychain service '$KEYCHAIN_SERVICE'"
else
  echo "token: reusing Keychain service '$KEYCHAIN_SERVICE'"
fi
unset token existing_token
if [[ -n "$backup_plist" ]]; then
  rm -f "$backup_plist"
  backup_plist=""
fi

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
