# Security Policy

## Supported Versions

| Version | Supported |
|---------|-----------|
| Current `main` | ✅ |
| Older releases | ❌ |

## Reporting a Vulnerability

Please do not open public issues for security vulnerabilities. Open a private advisory via GitHub Security Advisories on this repository instead, and include:

- A description of the issue and affected component(s)
- Steps to reproduce
- Suggested fix or mitigation, if you have one

## Configuration Security

- `BLISSFUL_AUTH_TOKEN` / `auth_token` — bearer token for API access. Use at
  least 32 characters; shorter values are rejected at startup and by
  `/api/config`. The web UI exchanges the token for an HttpOnly, SameSite=Lax
  session cookie via `POST /api/login`; the token is no longer rendered into
  pages or kept in JavaScript storage. `/userscript` also requires the token or
  a logged-in session. Set this if you expose Blissful beyond your LAN/VPN.
- Never commit `config.yaml`, `jobs.json`, `config.json`, or any file containing
  credentials. `config.json` is written atomically with owner-only permissions
  where the platform supports them.
- Docker secret files are not loaded automatically; inject credentials through
  environment variables or a protected config file.
- The API token defaults to OFF — anyone who can reach Blissful can change
  settings and trigger downloads. Set `auth_token` before exposing beyond a
  trusted LAN/VPN. See [docs/security-review.md](docs/security-review.md) for
  the 2026-12-10 review, fixed findings, and remaining residual risks.
