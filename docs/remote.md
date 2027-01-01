# Remote MCP

For local use, see [stdio](../README.md). For remote access, keep the Mac
awake and signed in. Grant the server Full Disk Access. Your proxy and
client can see private messages.

Run `uv sync --frozen --extra remote` and choose a setup below. Both bind
to `127.0.0.1:8765` by default. Preserve the public Host header.

The server discovers signing keys from the issuer’s OpenID Connect metadata.
Set `MCP_JWKS_URL` to an HTTPS key set URL to skip discovery.

## OAuth bearer tokens

Forward `/mcp` and `/.well-known/oauth-protected-resource/mcp` to the Mac.
Preserve the Authorization header. The SDK advertises your authorization
server to clients. Configure it to issue short-lived RS256 access tokens
with a key ID, expiration, dedicated audience and stable subject. Use the
exact issuer URL, including any trailing slash.

```sh
export MCP_HOST=messages.example.org
export MCP_ISSUER=https://login.example.org/tenant/
export MCP_AUDIENCE=https://messages.example.org/mcp
export MCP_SUBJECT=user-123
unset MCP_EMAIL MCP_ASSERTION_HEADER MCP_JWKS_URL
.venv/bin/python -m mac_messages_mcp.remote
```

## OAuth gateway example with Cloudflare Access

A gateway can handle OAuth and forward signed assertions. Setting `MCP_ASSERTION_HEADER` disables bearer auth.
The gateway must overwrite this header. Use `MCP_EMAIL` instead of
`MCP_SUBJECT` only when the gateway verifies ownership.

Create an MCP server application for `https://messages.example.org/mcp` in
Zero Trust. Enable [Managed OAuth](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/),
allow only your email and copy the application AUD tag.

```sh
export MCP_HOST=messages.example.org
export MCP_ISSUER=https://example-team.cloudflareaccess.com
export MCP_AUDIENCE='replace-with-the-Access-application-AUD-tag'
export MCP_EMAIL=owner@example.org
export MCP_ASSERTION_HEADER=Cf-Access-Jwt-Assertion
unset MCP_SUBJECT MCP_JWKS_URL
.venv/bin/python -m mac_messages_mcp.remote
```

Route `^/mcp$` through a [named tunnel](https://developers.cloudflare.com/tunnel/)
to `http://127.0.0.1:8765`. Check for public 401 and local 403 responses
before adding `https://messages.example.org/mcp` as a Claude custom connector.

```sh
curl -i -X POST "https://$MCP_HOST/mcp"
curl -i -H "Host: $MCP_HOST" -X POST http://127.0.0.1:8765/mcp
```

## Permissions

All clients share one identity. By default they can read and search messages,
including attachment metadata, and list conversations. Use explicit contacts.
Numbered selections and requests over 64 KiB are rejected.

- `--attachments` enables attachment search, paths and inline images up to 5 MB.
- `--send` enables texts to an E.164 number or email. It requires Messages
  Automation, MCP protocol `2026-07-28` for multi-round-trip approval via MCP
  elicitation, and `MAC_MESSAGES_READ_ONLY` unset. The HTTP app runs stateless
  with JSON responses; older-protocol clients cannot approve sends. SMS/RCS
  fallback may apply, and the default send rate limit is 10 per rolling minute
  and 100 per rolling 24 hours (`MAC_MESSAGES_RATE_LIMIT_PER_MINUTE` and
  `MAC_MESSAGES_RATE_LIMIT_PER_DAY`; `0` disables a window).
  Texts are limited to 4,096 characters.
  Supply a fresh UUID as `idempotency_key` per send and reuse it on retries.
  The Mac records approved keys before dispatch in `~/Library/Application Support/mac-messages-mcp/sends.db`.
  A recorded key prevents a second attempt even if delivery failed. Check Messages
  before using a new key.
  `MAC_MESSAGES_READ_ONLY=1` blocks sending.
