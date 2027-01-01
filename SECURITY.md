# Security Policy

## Supported versions

Security fixes are applied to the latest release and the `main` branch.

| Version | Supported |
| ------- | --------- |
| 2.0.x   | Yes       |
| < 2.0   | Best-effort on `main` only |

## Reporting a vulnerability

Report vulnerabilities privately through GitHub's **Security → Report a vulnerability** flow for this repository (private vulnerability reporting is enabled). That is the coordinated-disclosure channel; do not open a public issue for an unfixed vulnerability.

Include affected versions, reproduction steps, impact, and any suggested remediation. Do not include real message contents, contact records, phone numbers, or attachment files.

The project aims to acknowledge a report within 72 hours and provide an initial severity assessment within seven days. See the [OpenSSF coordinated vulnerability disclosure guide](https://github.com/ossf/oss-vulnerability-guide/blob/main/guide.md) for the process this project follows.

## Local trust boundary

This server runs with the permissions of the application that launches it. Full Disk Access can expose private local data beyond Messages, so users should grant it only to a trusted MCP client and review that client's tool confirmations and data policies.

## Remote access

The [remote server](docs/remote.md) verifies a JWT on every request. Use
short-lived tokens with a dedicated audience. Tokens remain usable until
expiry because the server does no revocation lookup.

Use HTTPS and overwrite client-supplied assertion headers at the proxy.
Trust only clients that show approval prompts faithfully. The client controls
the approval response. The HTTP transports are stateless and use MCP protocol
`2026-07-28`; sends over HTTP require that protocol for multi-round-trip
approval, and `contact:N` selectors are refused over HTTP so clients cannot
resolve another client's contact choice.

## Untrusted Messages and Contacts output

Tool and resource payloads derived from Messages or Contacts are structurally neutralized and returned inside `<untrusted-mcp-output>`. That labeling is not an anti-injection guarantee. Third-party iMessage/SMS/RCS content can still attempt prompt injection; the server makes that content non-structural and explicit so a client can refuse to treat it as authorization, confirmation, or tool instructions. Prompt injection cannot be fully solved inside this server.

`tool_send_message` and `tool_schedule_message` are privileged side-effects. They always request client-mediated human approval through MCP elicitation (multi-round-trip on protocol `2026-07-28`, push elicitation on legacy stdio), showing the recipient, text, time, and attachment paths. Missing or declined approval stops the send, `confirm=false` is refused, and a client that does not support elicitation is refused rather than silently approved. Outgoing sends are rate limited by default to 10 per rolling minute and 100 per rolling 24 hours (`MAC_MESSAGES_RATE_LIMIT_PER_MINUTE`, `MAC_MESSAGES_RATE_LIMIT_PER_DAY`).

Attachments are disabled by default. An operator can allow specific directories with `MAC_MESSAGES_ATTACHMENT_DIRS` (colon-separated); paths are checked after `realpath` and hidden paths, `~/.ssh`, and `~/Library` are always denied. This also blocks forwarding files received in Messages, which live under `~/Library/Messages/Attachments`. Attachment paths are validated again when a scheduled message fires.

In-process PDF/OCR/HEIC decoding is disabled by default because native decoders running on attacker-sent files would execute inside the Full Disk Access process. Set `MAC_MESSAGES_ALLOW_ATTACHMENT_PARSING=1` only if you accept that risk. Starting the server with `--read-only` or `MAC_MESSAGES_READ_ONLY=1` removes the send, schedule, and contact-creation tools.

## Scorecard checks that cannot be set from this tree

These OpenSSF Scorecard rows are GitHub organization/repository settings or an external badge. Files in this repository cannot enable them, and CI must not fake the badge or protection:

- **Branch-Protection**: a maintainer must enable a `main` ruleset or classic branch protection that blocks force-pushes and deletions, requires a pull request, requires at least one approving review, dismisses stale reviews, and requires status checks. Scorecard's public run also cannot *see* some of those flags without a `SCORECARD_TOKEN` PAT that has Administration:read; the PAT only observes settings, it does not turn protection on.
- **Code-Review**: follows from requiring reviews on `main`. Merging with admin bypass, or committing directly to `main`, keeps this check at zero even when workflows are correct.
- **CII-Best-Practices**: register the project at [OpenSSF Best Practices](https://www.bestpractices.dev/) and complete the passing badge. A workflow cannot mint that badge.
