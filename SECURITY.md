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

- `BLISSFUL_AUTH_TOKEN` / `auth_token` — bearer token for API access. Set this if you expose Blissful beyond your LAN/VPN.
- Never commit `config.yaml`, `jobs.json`, or any file containing credentials.
- Docker secret files are not loaded automatically; inject credentials through environment variables or a protected config file.
- The API token defaults to OFF — anyone who can reach Blissful can change settings and trigger downloads. Set `auth_token` before exposing beyond a trusted LAN.
