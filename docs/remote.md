# Remote MCP (experimental)

For local use, see [stdio](../README.md). For remote access, keep the Mac
awake and signed in. Grant the server Full Disk Access. Your proxy and
client can see private messages.

Run `uv sync --frozen --extra remote` and choose a setup below. Both bind
to `127.0.0.1:8765` by default. Preserve the public Host header.

## Bearer JWT

Route only `https://messages.example.org/mcp` to `http://127.0.0.1:8765/mcp`.
Forward `Authorization: Bearer <token>` on every request. Use short-lived
RS256 tokens with a key ID, expiration, dedicated audience and stable subject.
Copy the exact issuer and JWKS URL from your provider.

```sh
export MCP_HOST=messages.example.org
export MCP_ISSUER=https://login.example.org/tenant/
export MCP_JWKS_URL=https://keys.example.org/signing.json
export MCP_AUDIENCE=https://messages.example.org/mcp
export MCP_SUBJECT=user-123
unset MCP_EMAIL MCP_ASSERTION_HEADER
.venv/bin/python -m mac_messages_mcp.remote
```

## OAuth gateway example with Cloudflare Access

For interactive login, use a gateway that handles OAuth discovery and issues
signed assertions. Setting `MCP_ASSERTION_HEADER` disables bearer auth.
The gateway must overwrite this header. Use `MCP_EMAIL` instead of
`MCP_SUBJECT` only when the gateway verifies ownership.

Create an MCP server application for `https://messages.example.org/mcp` in
Zero Trust. Enable [Managed OAuth](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/managed-oauth/),
allow only your email and copy the application AUD tag.

```sh
export MCP_HOST=messages.example.org
export MCP_ISSUER=https://example-team.cloudflareaccess.com
export MCP_JWKS_URL="$MCP_ISSUER/cdn-cgi/access/certs"
export MCP_AUDIENCE='replace-with-the-Access-application-AUD-tag'
export MCP_EMAIL=owner@example.org
export MCP_ASSERTION_HEADER=Cf-Access-Jwt-Assertion
unset MCP_SUBJECT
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
  Automation, stateful Streamable HTTP, SSE and client approval via MCP elicitation.
  SMS/RCS fallback may apply. Check Messages before retrying a timeout.
  `MAC_MESSAGES_READ_ONLY=1` blocks sending.
