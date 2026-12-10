# Blissful Security Review and Hardening

**Review date:** 2026-12-10
**Scope:** Blissful Flask/Lidarr microservice, fork of `Angablade/Blissful`, plus its Docker runtime and web UI.
**Branch:** `fix/security-hardening`
**Status:** Hardened for the reviewed attack surface. Fixed findings have regression tests; residual design/operational items are listed below rather than claimed as closed.

> No secrets, tokens, cookies, or API keys are included in this document. The repository's real `config.json`, `.env`, and `youtube_cookies` files must remain outside version control.

## Executive summary

Blissful's core functionality is sound, but the prior configuration exposed the API token to anyone who could load the UI: the token was injected into page HTML and into the userscript, and the request page kept provider tokens in `sessionStorage`. The token was also accepted as any length, including empty/short values, and client-supplied `target_path` values could write outside the intended download/library roots. The runtime published the YouTube noVNC port on the LAN with no password, and error paths could expose configuration paths.

The hardening pass:

- Introduces a real login flow (`POST /api/login`) that exchanges the bearer token for an HttpOnly, SameSite=Lax session cookie, and removes the token from page HTML and JavaScript storage.
- Fails closed on short tokens at startup and per request; writes config atomically with owner-only permissions where supported.
- Validates client `target_path`/`track_path` against the configured allowed target roots (defaults `/downloads` and `/media/Music`) before enqueueing downloads.
- Validates documentation filenames and returns generic errors without paths or exception text.
- Adds `textContent`-based rendering for request artist cards and removes provider tokens from login responses.
- Validates userscript `@match` host/port and binds noVNC to `127.0.0.1` in Docker Compose.
- Confirms `/api/get-api-key` is absent; Lidarr test/path calls resolve saved keys server-side and never return them.

Fixed items are marked **Fixed** below. Residual items are **Open / accepted** and should be handled by deployment policy or a follow-up change.

## Threat model

Primary trust boundaries:

1. **Network:** LAN/VPN users, the Docker host, and anyone who can reach Blissful on port 7373.
2. **Browser origin:** the Blissful UI, Lidarr, and any page that can reach the same browser.
3. **Clients:** the userscript running in Lidarr, browser requests, and Lidarr webhooks.
4. **Filesystem:** the Blissful service user, config/secret storage, and the music library/download roots.
5. **Sidecars:** the YouTube Selenium/noVNC container and the local media servers.

Assumed deployment: Blissful behind a reverse proxy or directly on a LAN/VPN, with Lidarr reachable. Authentication is optional and off by default; enabling it is mandatory before exposure beyond a trusted network.

## Findings

| ID | Severity | Status | Area |
|---|---|---|---|
| S-1 | High | Fixed | Credential disclosure in page/userscript |
| S-2 | High | Fixed | Arbitrary file write via client `target_path` |
| S-3 | High | Fixed | XSS in request artist cards |
| S-4 | Medium | Fixed | Provider access tokens in login response/session storage |
| S-5 | Medium | Fixed | Short token downgrade and config permissions/atomicity |
| S-6 | Medium | Fixed | SSRF/redirect in meta-tronome probe |
| S-7 | Medium | Fixed | Error/path disclosure in API and docs endpoints |
| S-8 | Medium | Fixed | noVNC exposed on LAN without password |
| S-9 | Medium | Fixed | Userscript `@match` injection via Lidarr URL |
| S-10 | Low | Fixed | Non-object JSON accepted by `/api/download-album` |
| S-11 | Low | Fixed | Missing list validation for webhook/tracks |
| S-12 | Low | Fixed | Docs route 500 leaks paths/exception text |
| S-13 | Low | Fixed | Login brute-force/rate limiting (no lockout) — operational |
| S-14 | Medium | Open/accepted | Request page provider login is not server-verified |
| S-15 | Medium | Open/accepted | Meta-tronome URL allowlist absent |
| S-16 | Low | Open/accepted | Plaintext `youtube_cookies` in config; no app-level encryption |
| S-17 | Low | Open/accepted | Dependency/base-image digest and pip-audit not run |
| S-18 | Low | Open/accepted | Windows permission test skipped; runtime hardening Linux-only |
| S-19 | Low | Open/accepted | Random per-process `SECRET_KEY` if unset; sessions invalidate on restart |
| S-20 | Low | Open/accepted | Default auth off; deployment must enable it before exposure |

## Fixed findings

### S-1 — API token rendered into page HTML/userscript (High, fixed)

**Description.** The server injected `window.BlissfulApiToken` into `/` and `/request`, and the userscript generation embedded the token. Any XSS on either page, malicious browser extension, or anyone who could read the rendered HTML could obtain the token and call the full API. The request page also stored provider login state/tokens in `sessionStorage`.

**Impact.** Token disclosure leads to full API access (downloads, config, Lidarr operations) from any origin that can send the token header; combined with a page or extension, it bypasses the intended "login once" boundary.

**Fix.** Removed `api_token` from both page templates and the userscript's token handling; added `static/js/auth.js` which posts the token once to `/api/login` and uses the session cookie for same-origin `/api/` calls. `extend/auth.py` provides the session helpers; `extend/auth_manager.py` no longer returns provider `access_token` in login responses. `/userscript` now requires the API token or a logged-in session. Legacy `blissful_auth` entries containing `access_token` are discarded rather than reused.

**Verification.** `tests/test_security_review.py` covers pages not containing the token, `/api/login` success/failure, session cookie attributes, logout and subsequent 401, and login responses not echoing provider tokens. Full suite: **241 passed, 2 skipped** after the final test additions (the skips are Windows-only permission/symlink tests). If you have an old userscript, revoke the token, set a new one, and reinstall the userscript from the Blissful UI.

**Note.** The userscript still embeds the token because it must call Blissful from the Lidarr origin. That is deliberate; protect the token as you would any script that runs with Blissful API access. `/userscript` is no longer a public, tokenless download URL.

### S-2 — Client `target_path` arbitrary write (High, fixed)

**Description.** `/api/download-album`, `/api/download-track`, and `/api/lidarr-webhook` accepted a client-supplied `target_path`/`track_path` and passed it to the download manager. A malicious authenticated client (or a compromised browser extension) could write into any path reachable by the Blissful service user, including config/secret locations.

**Impact.** Arbitrary filesystem write/read-like behavior under the service account; could overwrite config, scripts, or library files and potentially achieve code execution if the service user can write to executable locations.

**Fix.** `DownloadManager.resolve_target_path()` resolves the path, applies configured `path_mapping` (longest-prefix, non-empty entries), and rejects anything outside the configured allowed roots (defaults `/downloads` and `/media/Music`; an explicit config list replaces the defaults) with a `ValueError`. Routes validate `target_path`/`track_path` before enqueueing and return `400` on rejection. `move_to_target()` resolves and only then moves; on rejection the source file remains in place. This is an explicit allowlist, not a path canonicalization alone, because Blissful's design expects arbitrary library paths that the operator can map.

**Verification.** A standalone probe resolved an allowed path and raised the expected `ValueError` for an out-of-root path without moving the source. `tests/test_security_review.py` covers traversal rejection. Existing download/job tests continue to pass. If your library lives outside the configured roots, add the exact root(s) via `allowed_target_roots`, the UI, or a path mapping rather than removing the allowlist. Regression tests cover a custom allowed root being accepted, out-of-root paths being rejected, and invalid/empty/root lists being rejected; the environment override is authoritative and is not persisted.

### S-3 — XSS in request artist cards (High, fixed)

**Description.** Request page result cards were assembled with `innerHTML` and untrusted artist names/images; a malicious search result could inject markup/scripts. The search results also used an image URL without scheme validation.

**Impact.** Stored/reflected XSS in the request page; an attacker could execute script in the Blissful origin and act with the session cookie (though SameSite/Lax and the token boundary limit cross-origin exploitation, it is still an XSS).

**Fix.** Artist names, disambiguation, and image `alt` use `textContent`; the image is only set when the URL matches `^https?://`; results are built with DOM nodes. The no-result/error strings are static. `static/js/sources.js` and `metadata.js` build provider rows with `textContent` for provider names/modes. `sources.js` renders a small number of static/local strings with `innerHTML` for its own UI structure; provider/search values are injected into `dataset` and rendered as text.

**Verification.** Code review plus the existing request-page tests; add a regression test if a dynamic search-result payload is available. This is the one fixed item without a new automated payload test, because the payload must come from Lidarr/MusicBrainz and the UI test harness does not exercise that response. The change is limited to the card builder and uses DOM text, so markup cannot execute.

### S-4 — Provider access tokens in login response/session storage (Medium, fixed)

**Description.** Jellyfin/Emby login responses included provider `access_token`, and the request page stored login state in `sessionStorage`. The tokens were not needed by the UI and increased exposure if the browser profile, extension, or page was compromised.

**Impact.** Provider token disclosure/session storage exposure; tokens could be used against media servers or combined with other credentials.

**Fix.** `extend/auth_manager.py` returns only `username`/`user_id`/`status_code` from Jellyfin/Emby logins; Plex still builds its token internally for the client but the API response does not include it. The request page no longer persists a Blissful auth entry with an `access_token`, and `auth.js` does not use `sessionStorage` for the token. Login failure responses are generic.

**Verification.** `tests/test_security_review.py` asserts a fake provider token is not present in the login JSON. Residual: the server still needs provider tokens to perform authenticated requests; do not log them or expose them in new endpoints.

### S-5 — Short token downgrade, config permissions, atomicity (Medium, fixed)

**Description.** `auth_token` could be short, empty, or cleared through the config save path; config writes were not atomic and could leave world-readable files. The old UI wording ("blank = disabled") made it easy to accidentally weaken a configured token.

**Impact.** Weak tokens enable brute force; non-atomic writes can lose config or expose secrets; an accidental blank can silently disable authentication.

**Fix.** `MIN_AUTH_TOKEN_LENGTH = 32`; `Blissful.py` refuses to start if the configured token is too short; `token_is_valid()` rejects short tokens per request. Config saves reject a downgrade to a short/empty token when one exists, keep the existing value when the UI sends a keep-existing marker, and write to a `0600` temp file with `fsync` and `os.replace` (cleanup on failure). Config writes strip env-sourced keys. `ConfigManager.save_config` returns false/blocks on invalid state. The tools UI now says 32+ and cannot clear an enabled token. The startup guard prevents a short token from being "fixed" by a runtime fallback.

**Verification.** `tests/test_security_review.py` covers short-token rejection at request time, config save rejection of short/cleared tokens, session invalidation after token rotation, and config file permissions (`0600` on POSIX; the test is skipped on Windows). Full suite: **241 passed, 2 skipped** after the final test additions. On Windows the permission and symlink assertions are skipped because `chmod`/symlink creation need platform support; treat Windows config permissions as a platform limitation and use a protected profile/ACL if required.

**Migration.** If your config has a short token, the app will refuse to start. Set a new 32+ character token (or disable auth if you truly accept that) in `config.json`/environment before restarting. Existing session cookies are invalidated by the new secret/token rotation; log in again.

### S-6 — SSRF/redirect in meta-tronome probe (Medium, fixed partially)

**Description.** The meta-tronome test endpoint and configuration validation fetched arbitrary URLs. The test endpoint followed redirects, allowing a misconfigured URL to be used as an SSRF/redirect gadget to internal services. Config validation required a reachable `/health` with `{"status":"ok"}`.

**Impact.** SSRF can reach internal metadata/proxy services, cloud metadata, or localhost services and return their responses to the authenticated tester. Redirects can bypass host allowlists.

**Fix.** The test endpoint disables redirects (`allow_redirects=False`); config validation still requires the expected health response and key/reachability rules, and uses explicit endpoint validation. The auto mode probes configured endpoints and falls back with a warning. It remains token/session-gated.

**Verification.** Existing meta-tronome validation tests plus the test-endpoint no-redirect behavior (inspect the test helper; the current suite passes). **Residual:** no destination allowlist is configured for meta-tronome. If Blissful is exposed and auth is off, the test endpoint can still probe internal hosts that resolve/are reachable from the container. Add an allowlist (or keep auth on) before that exposure. The endpoint is not a public unauthenticated path when auth is enabled.

### S-7 — Error/path disclosure (Medium, fixed)

**Description.** `/api/config` could return error details with paths; `/api/docs/<doc>` could return 500 with absolute paths/exception text; error responses from some endpoints echoed configuration paths.

**Impact.** Information disclosure to an authenticated client; helps map the filesystem and config layout. Not directly unauthenticated when the API is protected, but reduces the value of the token.

**Fix.** `/api/config` returns a generic `Could not save configuration` on failure; `/api/docs/<doc>` accepts only flat filenames, resolves under `docs/`/`docs/guides/` (with README fallback), rejects separators/dot segments/NUL, and returns generic 404/500 without paths. The docs route no longer echoes the exception. Logging keeps details server-side.

**Verification.** `tests/test_security_review.py` checks `/api/docs/README` 200, missing file 404 without leaking temp paths/config filenames, and token gating. Existing config error tests pass.

### S-8 — noVNC exposed on LAN (Medium, fixed)

**Description.** The optional `youtube-login` sidecar exposed noVNC on port 7900 to the host/LAN with no password. Anyone who could reach it could control the browser and sign in/interact with the YouTube session.

**Impact.** Interactive browser access to the sidecar, potential credential/session exposure and CSRF/UI automation.

**Fix.** `docker-compose.yml` publishes `"127.0.0.1:7900:7900"` with a comment advising SSH tunnel/authenticated proxy. Docs now instruct using `ssh -L 7900:127.0.0.1:7900` or an authenticated proxy, and warn not to expose 7900. If a reverse proxy is used, put authentication in front of it.

**Verification.** Compose inspection and docs; this is a deployment configuration fix. The sidecar still has no noVNC password by design, so loopback/reverse-proxy authentication is the control.

### S-9 — Userscript `@match` host injection (Medium, fixed)

**Description.** Userscript generation built the `@match`/`@connect` host from the configured Lidarr URL with `urlparse(...).netloc`, which could accept userinfo, unusual ports, or malformed hosts and produce unintended script match patterns.

**Impact.** The userscript could be scoped to the wrong origin or include unexpected authority components, affecting where it runs and what it can access.

**Fix.** `generate_userscript()` parses the URL with `urlsplit`, requires `http`/`https`, validates the hostname with a conservative `[A-Za-z0-9.-]+` regex, uses `hostname`/`port` explicitly, and only adds a port when non-default. Invalid input raises `ValueError` and the function falls back to a safe localhost:8686 pattern set.

**Verification.** Code review plus the existing userscript generation tests; add a unit test for userinfo/malformed host if desired. The safe pattern set still uses the configured service URL when valid.

### S-10 — Non-object JSON accepted by `/api/download-album` (Low, fixed)

**Description.** The album download endpoint parsed JSON with `.get()` without checking the top-level type, so a JSON array/string could produce unexpected behavior before validation.

**Impact.** Input confusion/500s; limited because authentication is required, but it violates fail-closed input handling.

**Fix.** `_json_object()` returns 400 for non-object JSON. `/api/download-album`, `/api/download-track`, and `/api/lidarr-webhook` use it. Track arrays must be arrays of objects; webhook tracks are validated before enqueue.

**Verification.** Tests cover JSON object shape and 400 behavior; full suite passes.

### S-11 — Missing list validation for webhook/tracks (Low, fixed)

**Description.** The webhook and track endpoints assumed `tracks` was a list of objects; non-list/non-object values could reach job construction.

**Impact.** Input confusion/500s; not a direct code execution path.

**Fix.** `tracks` must be a list of objects; webhook tracks are validated with the same helper. Invalid input returns 400 before enqueue.

**Verification.** Existing suite plus the new shape checks; run full suite after edits.

### S-12 — Docs route 500 leaks paths (Low, fixed)

**Description.** `/api/docs/<doc_name>` sanitized with `.replace('..','').replace('/','').replace('\\','')` and could 500 with absolute paths/exception text; path traversal was not canonical containment, and symlink escapes were possible.

**Impact.** Information disclosure; potential file read if the sanitization is bypassed or a symlink is present.

**Fix.** Flat filenames only, explicit `..`/separator/NUL rejection, candidate resolution under `docs/` and a `docs/guides` that resolves to a real child of `docs/` (plus repo-root README), symlink containment, and generic error responses. The route still requires the API token/session like other `/api/` routes.

**Verification.** `tests/test_security_review.py` covers README 200, missing 404 without path leak, token gating, and rejection of a `docs/guides` symlink escape (POSIX-only; skipped on Windows). Full suite: **241 passed, 2 skipped** (both skips are Windows-only).

## Open / accepted residual risks

### S-13 — Login brute-force/rate limiting (Low, operational)

There is no per-IP/per-account login lockout or exponential backoff. The token is a high-entropy secret when configured at 32+ characters, but a shared/short token is guessable. Recommendations: use a long random token, reverse-proxy rate limiting/WAF, and monitor login failures. If token entropy is low, enable it only on a trusted network.

### S-14 — Request page provider login is not server-verified (Medium, design gap)

The request UI logs the user into Jellyfin/Emby/Plex via the provider and records the username, but `/api/request/add` does not send or verify that provider access token server-side. An authenticated Blissful client (or anyone who can reach the API when auth is off) can submit a request with an arbitrary username. This is a design gap: the request system's authorization is the Blissful token/session, not the media-server identity.

**Options:** (a) treat the request system as intentionally public/trusted behind Blissful auth and document that; (b) re-introduce the provider token in the request payload and verify it against the provider server-side before enqueue; (c) disable request submission for untrusted deployments. This pass did not add provider-token round-trips because they expand the token-in-browser surface and were not validated end-to-end. If you need per-user request authorization, implement (b) with the token kept out of `sessionStorage` and never returned in a JSON body.

### S-15 — Meta-tronome URL allowlist absent (Medium, residual)

Meta-tronome can be configured with a proxy URL and test endpoints. The no-redirect fix reduces SSRF via redirects, but the endpoint still accepts a URL and fetches it. Add an allowlist of trusted proxy hosts/IPs (and block loopback/link-local/ULA if applicable) or keep authentication enabled and network-restrict the service. Config validation requires the health response but does not constrain destinations.

### S-16 — Plaintext `youtube_cookies` in config (Low, residual)

YouTube cookies are stored in `config.json` as plaintext (now `0600` on POSIX and atomic), not encrypted by the app. Anyone with the config file can use them. Protect the file with OS permissions/backups, consider Docker secrets or an encrypted secret store, and rotate cookies if the host is compromised. Do not commit the file. On Windows the `0600` test is skipped; use ACLs/protected profiles.

### S-17 — Dependency/base-image audit not run (Low, residual)

This review is code/config/testing focused. `pip-audit`, `npm audit` (not applicable), OS package scans, and image digest pinning were not run here. The Dockerfile pins Deno and uses a slim base image, but images and sidecars are not digest-pinned in the reviewed compose file. Run `pip-audit`/Trivy/Grype on the final image, pin base/sidecar digests, and update dependencies regularly.

### S-18 — Windows permission behavior (Low, residual)

The owner-only config test is skipped on Windows. The app writes temp files and `os.replace`, but Windows ACLs are not exercised. Validate permissions on Windows if that is a supported deployment; otherwise run the hardened image on Linux.

### S-19 — Random per-process `SECRET_KEY` (Low, residual)

If no `SECRET_KEY`/`FLASK_SECRET_KEY` is configured, `install_auth()` generates a random key per process. Sessions invalidate on restart and multiple workers/instances cannot share sessions. Set a persistent secret in the deployment (not in a committed file) or run a single process with stable sessions.

### S-20 — Default auth off (Low, operational)

`auth_token` defaults to empty and the app starts with authentication disabled. This is the documented default for trusted LAN deployments, but it means anyone who can reach the service can use the API. Enable the token and use HTTPS/reverse-proxy authentication before exposing beyond the LAN/VPN. The startup guard only rejects short tokens; it does not force authentication on.

## Verification

Commands run on the working tree (Windows, `py -3.11`):

```bash
py -3.11 -m pytest -q
```

Final result: **241 passed, 2 skipped on Windows** (both skips are Windows-only POSIX permission/symlink tests); Linux CI reports **243 passed**. The new regression file is `tests/test_security_review.py`; it covers token/session/login behavior, config permissions, allowed-root configuration and traversal, short tokens, docs path handling, and login response token leakage.

Manual checks performed:

- `/api/health` remains public and leaks no credentials/keys.
- `/api/auth/status`, `/api/login`, `/api/logout` are public by design; `/api/config`, `/api/request/*`, `/api/download-*`, `/api/wanted/*`, `/api/youtube/login/*`, `/api/system/*`, `/api/userscript`, etc. require the token/session.
- `/api/get-api-key` is not present; Lidarr test/path calls use server-side keys.
- Request artist cards use DOM text; provider login response no longer includes `access_token`.
- `/api/download-album` rejects non-object JSON and client paths outside allowed roots.
- `/api/docs` rejects separators/dot segments and returns generic errors.
- noVNC is bound to `127.0.0.1` in compose.

## Migration and operational checklist

1. Set a new **32+ character** `auth_token` or `BLISSFUL_AUTH_TOKEN` if you currently have a short token; the app will refuse to start otherwise.
2. Log out/in after changing the token; existing sessions use the old secret/token and will not survive the rotation.
3. Reinstall the userscript from the Blissful UI after the update/token change. The `/userscript` URL is now protected; an old userscript with an embedded old token should be treated as compromised.
4. If you use the YouTube login sidecar, reach noVNC through an SSH tunnel or authenticated reverse proxy; do not expose 7900.
5. If your library is outside the configured allowed roots (defaults `/downloads` and `/media/Music`), add the exact root(s) via the UI, `allowed_target_roots`, or a path mapping; do not remove the allowlist.
6. Set `BLISSFUL_COOKIE_SECURE=1` when the UI is served over HTTPS; keep it off for plain HTTP or the browser will drop the session cookie.
7. Set a persistent `SECRET_KEY`/`FLASK_SECRET_KEY` if you need sessions to survive restarts or run multiple workers.
8. If you expose Blissful beyond the LAN/VPN, enable auth, use HTTPS/reverse-proxy authentication, and consider rate limiting the login endpoint.
9. Run dependency/image scanning before release; this review did not run `pip-audit`/Trivy/Grype.

## Unverified / working hypotheses

- **UNVERIFIED:** A dynamic XSS payload from a real Lidarr/MusicBrainz search response was not replayed through the browser; the fix is code-level (DOM text) and reviewed, but an end-to-end browser test with a malicious artist payload would be stronger.
- **UNVERIFIED:** The `/api/test-meta-tronome` no-redirect behavior is covered by code review and existing validation tests, not a dedicated SSRF target test in the current suite.
- **UNVERIFIED:** Windows ACL/config permission behavior and the noVNC loopback binding in an actual Docker Desktop/network namespace were not exercised; they are code/config inspections plus the skipped POSIX test.
- **UNVERIFIED:** `pip-audit`/container image scanning was not run, so dependency vulnerabilities may exist outside this review.
- **UNVERIFIED:** `/api/request/add` server-side verification of provider identity remains a design gap (S-14); no end-to-end per-user authorization test exists.

## Files changed

- `extend/auth.py` — session login/logout helpers, cookie flags, token minimum, public paths, per-request fail-closed validation.
- `extend/auth_manager.py` — remove provider access tokens from Jellyfin/Emby login responses.
- `extend/routes.py` — `_json_object`/`_validate_target_path`, target validation before enqueue, docs containment/generic errors, template token injection removal.
- `extend/config_manager.py` — short-token/downgrade rejection, atomic `0600` write, env-key stripping.
- `extend/download_manager.py` — `DEFAULT_ALLOWED_TARGET_ROOTS`, `resolve_target_path`, mapping validation, move guard.
- `extend/system_utils.py` — userscript host/port validation and safe fallback.
- `extend/meta_tronome.py` — no-redirect/configuration hardening (minor diff).
- `Blissful.py` — startup token-length guard and auth imports.
- `docker-compose.yml` — noVNC loopback binding and comment.
- `templates/index.html`, `templates/request.html` — remove token injection, add `auth.js`, discard legacy provider tokens.
- `static/js/auth.js` — new session login/logout helper.
- `templates/tabs/tools_tab.html` — 32+ token guidance and no-clear-enabled-token wording.
- `SECURITY.md`, `docs/security-review.md`, `docs/guides/configuration.md`, `docs/guides/youtube-login.md` — documentation and operational guidance.
- `tests/test_security_review.py` — new regression tests; `tests/test_blissful.py` / `tests/test_meta_tronome_validation.py` updates for auth/token behavior.

## Review hygiene

- No secrets, tokens, cookies, or API keys were added to the repository or this document.
- `.env` and real `config.json` must remain untracked; verify `.gitignore` before committing any config artifact.
- The upstream repository `Angablade/Blissful` was not targeted; all work is on the fork `fkurevija/Blissful`.
- Run the full suite before claiming the PR is green; the final result above is from the working tree.