"""Validation for the optional meta-tronome metadata proxy.

Blissful can route its MusicBrainz / Discogs / AcoustID lookups through a
shared meta-tronome instance. This module makes that setup enforceable:
:func:`validate` is the save-time rule (an enabled proxy must have a reachable
URL that actually answers as meta-tronome) and :func:`probe` is the lightweight
liveness check behind the on-screen "Test" button and the save guard.

Piece B adds auto mode via the ``META_TRONOME_AUTO`` stack marker:
:func:`resolve` picks the backend (proxy vs direct+shared-limiter), probing in
auto mode and falling back to direct + limiter (surfacing via :func:`set_notifier`)
when the proxy is unreachable -- the D2 "ask, never silent" behavior, adapted
to Blissful's GUI (notification/actionable toggle rather than a blocking prompt).

(B) active-passive failover: ``META_TRONOME_URLS`` (comma-separated, primary
first) makes :func:`resolve` probe endpoints in order and use the first
reachable, falling back to direct only when all are unreachable. The default
stays single-endpoint (A).
"""
from __future__ import annotations

import ipaddress
import http.client
import json
import logging
import os
import socket
import ssl
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

_HEALTH_PATH = "/health"
_TIMEOUT = 5.0
_USER_AGENT = "Blissful/1.0"
_METADATA_HOSTNAMES = {
    "metadata.google.internal",
    "metadata.azure.com",
    "metadata.goog",
    "instance-data.ec2.internal",
}
_ALLOWED_HOSTS_ENV = "META_TRONOME_ALLOWED_HOSTS"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so a probe cannot be redirected to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)

_CONFIGURED_ALLOWED_HOSTS: set = set()
_CONFIGURED_URLS: list[str] = []


def configure_allowed_hosts(allowed_hosts_config, urls):
    """Register the persisted meta-tronome allowlist from saved config.

    Merges the config-supplied allowlist with the env-based one so
    :func:`_destination_error` and :func:`allowed_hosts` see both.
    """
    global _CONFIGURED_ALLOWED_HOSTS, _CONFIGURED_URLS
    hosts = set()
    if allowed_hosts_config:
        raw = str(allowed_hosts_config)
        hosts = {
            part.strip().lower().rstrip(".")
            for part in raw.split(",")
            if part.strip()
        }
    _CONFIGURED_ALLOWED_HOSTS = hosts
    _CONFIGURED_URLS = [u.strip().rstrip("/") for u in urls if u.strip()]


def _allowed_hosts() -> set:
    """Hosts/IPs explicitly allowed by META_TRONOME_ALLOWED_HOSTS or saved config."""
    raw = os.environ.get(_ALLOWED_HOSTS_ENV, "")
    env_hosts = {
        part.strip().lower().rstrip(".")
        for part in raw.split(",")
        if part.strip()
    }
    return env_hosts | _CONFIGURED_ALLOWED_HOSTS


def allowed_hosts() -> set:
    """Return the explicit meta-tronome host/IP allowlist."""
    return _allowed_hosts()


def _is_blocked_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """True for loopback, private, CGNAT, link-local, reserved, multicast."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return _is_blocked_ip(addr.ipv4_mapped)
    return bool(
        addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
        or addr.is_private
        or addr.is_reserved
        or not addr.is_global
    )

def _destination_error(url: str) -> str | None:
    """Return a rejection reason for a meta-tronome destination, if any.

    Cloud-metadata and link-local addresses are blocked even when they are
    reachable from the container. An optional allowlist can restrict the
    operator to known proxy hosts; when it is empty, only the metadata
    block applies.
    """
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return "That URL is not valid."
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "That URL is not valid (needs an http:// or https:// scheme)."
    host = parsed.hostname.lower().rstrip(".")
    if host in _METADATA_HOSTNAMES:
        return "That destination is a cloud metadata endpoint and is not allowed."
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    allowed = _allowed_hosts()
    allowlisted = host in allowed
    if ip is not None:
        if _is_blocked_ip(ip) and not allowlisted:
            return ("That destination is a loopback/private/link-local/reserved "
                    "address and is not allowed (use META_TRONOME_ALLOWED_HOSTS "
                    "for an explicit internal proxy).")
        return None
    if allowlisted:
        return None
    # Not allowlisted: resolve once and reject loopback/private/CGNAT/
    # link-local/reserved/multicast addresses. Public destinations remain
    # allowed; the allowlist is an exception for internal proxies, not an
    # exclusive egress allowlist.
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "That URL is not valid (invalid port)."
    try:
        _pinned_ips(host, port)
    except ValueError as exc:
        return str(exc)
    return None



class _PinnedResponse:
    def __init__(self, status: int, headers, body: bytes):
        self.status_code = status
        self.headers = dict(headers or [])
        self._body = body

    @property
    def text(self) -> str:
        return self._body.decode("utf-8", "replace")

    def json(self):
        return json.loads(self._body)

    def getheader(self, name: str, default=None):
        return self.headers.get(name, default)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials an IP but verifies the original hostname."""

    def __init__(self, host, port=None, *, server_hostname=None, **kwargs):
        self._server_hostname = server_hostname or host
        super().__init__(host, port, **kwargs)

    def connect(self):
        self.sock = self._create_connection(
            (self.host, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._server_hostname)
        if self._tunnel_host:
            self._tunnel()


def _pinned_ips(host: str, port: int) -> list[str]:
    """Resolve all addresses and reject loopback/private/reserved destinations.

    An explicit allowlist entry can permit an internal proxy host/IP; cloud
    metadata hostnames are always rejected. Resolving once and connecting to
    the returned addresses is what closes the DNS-rebinding TOCTOU gap;
    re-resolving at connect time would reopen it.
    """
    allowed = _allowed_hosts()
    allowlisted = host in allowed
    if host.lower().rstrip(".") in _METADATA_HOSTNAMES:
        raise ValueError(f"Refusing to resolve cloud metadata host {host}")
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve {host}: {exc}") from exc
    ips: list[str] = []
    for _family, _type, _proto, _canoin, sockaddr in infos:
        raw = str(sockaddr[0])
        try:
            addr = ipaddress.ip_address(raw.split("%", 1)[0])
        except ValueError:
            continue
        if _is_blocked_ip(addr) and not allowlisted:
            raise ValueError(
                f"Resolved {host} to a loopback/private/link-local/reserved "
                f"address: {raw}"
            )
        if raw not in ips:
            ips.append(raw)
    if not ips:
        raise ValueError(f"Could not resolve {host} to a usable address")
    return ips


def pinned_request(method: str, url: str, *,
                   params=None, data=None, headers=None,
                   timeout: float = _TIMEOUT) -> _PinnedResponse:
    """Perform a GET/POST to a validated URL without a second DNS lookup.

    Use this for meta-tronome traffic: the destination is validated, resolved,
    and the connection is made to the selected address. A normal ``requests``
    call would resolve again after validation, allowing a short-TTL DNS answer
    to change destination between check and connect.
    """
    error = _destination_error(url)
    if error:
        raise ValueError(error)
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    if not host:
        raise ValueError("That URL is not valid.")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    ip = _pinned_ips(host, port)[0]

    path = parsed.path or "/"
    # Parse existing query params from the URL and merge with `params`
    # instead of naively concatenating, which would duplicate query keys
    # on the wire (e.g. ?foo=bar in path and foo=bar in params ->
    # ?foo=bar&foo=baz). `params` takes precedence over URL query params.
    query_params = list(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    if params is not None:
        param_keys = {k for k in params}
        query_params = [(k, v) for k, v in query_params if k not in param_keys]
        query_params.extend(params.items())
    if query_params:
        path = f"{path}?{urllib.parse.urlencode(query_params, doseq=True)}"

    merged_headers = dict(headers or {})
    merged_headers.setdefault("Accept-Encoding", "identity")
    host_header = host
    if port not in (80, 443):
        host_header = f"{host}:{port}"
    merged_headers.setdefault("Host", host_header)

    body = None
    if data is not None:
        if isinstance(data, dict):
            body = urllib.parse.urlencode(data, doseq=True)
            merged_headers.setdefault(
                "Content-Type", "application/x-www-form-urlencoded")
        else:
            body = data
    if isinstance(body, str):
        body = body.encode("utf-8")
    if body is not None:
        merged_headers["Content-Length"] = str(len(body))

    if parsed.scheme == "https":
        conn = _PinnedHTTPSConnection(
            ip, port, timeout=timeout, server_hostname=host)
    else:
        conn = http.client.HTTPConnection(ip, port, timeout=timeout)
    try:
        conn.request(method.upper(), path, body=body, headers=merged_headers)
        response = conn.getresponse()
        return _PinnedResponse(response.status, response.getheaders(),
                               response.read())
    finally:
        conn.close()


def api_key_header() -> dict:
    """Return the ``X-API-Key`` header for a meta-tronome proxy request.

    Only present when the operator configured ``META_TRONOME_API_KEY``. Callers
    send it on proxied requests so the server can authenticate them. It uses a
    dedicated header (not ``Authorization``) so it can coexist with upstream
    credentials such as a Discogs token, which the proxy supplies on its own.
    """
    key = os.environ.get("META_TRONOME_API_KEY", "").strip()
    return {"X-API-Key": key} if key else {}


def probe(url, timeout=_TIMEOUT):
    """Return ``(ok, message)`` after probing ``url`` for a meta-tronome instance.

    A valid proxy answers ``GET /health`` with HTTP 200 and a JSON body whose
    ``status`` is ``"ok"``. Any other answer is rejected with a readable reason
    so callers can surface it to the user.
    """
    base = (url or "").strip().rstrip("/")
    if not base:
        return False, "Please enter a meta-tronome URL."
    try:
        parsed = urllib.parse.urlsplit(base)
    except ValueError:
        return False, "That URL is not valid."
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False, "That URL is not valid (needs an http:// or https:// scheme)."
    error = _destination_error(base)
    if error:
        return False, error
    try:
        response = pinned_request(
            "GET", f"{base}{_HEALTH_PATH}",
            headers={"User-Agent": _USER_AGENT}, timeout=timeout,
        )
        status = response.status_code
        body = response.text
    except ValueError as exc:
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 - report any failure as unreachable
        logger.debug("meta-tronome probe to %s failed: %s", base, exc)
        return False, f"Could not reach the meta-tronome proxy at {base} ({type(exc).__name__})."
    if status != 200:
        return False, f"The proxy returned HTTP {status} from /health."
    try:
        data = json.loads(body)
    except ValueError:
        return False, "The proxy did not return a valid JSON health response."
    if isinstance(data, dict) and str(data.get("status", "")).lower() == "ok":
        return True, "Connected to meta-tronome."
    return False, "That does not look like a meta-tronome proxy (/health did not report ok)."


def validate(enabled, url):
    """Save-time rule; returns ``(ok, message)``.

    A disabled proxy needs nothing. An enabled one must have a URL and that
    URL must actually be a reachable meta-tronome instance.
    """
    if not enabled:
        return True, ""
    if not (url or "").strip():
        return False, ("Meta-tronome proxy is enabled but no URL is set. "
                       "Disable it or provide a proxy URL.")
    return probe(url)


# --- auto mode (stack marker) + D2 fallback (Piece B) -----------------------

AUTO_ENV = "META_TRONOME_AUTO"
# Blissful runs in a container on the meta-proxy network; the service is
# reachable there as meta-tronome:8090. Override via META_TRONOME_URL.
DEFAULT_STACK_URL = "http://meta-tronome:8090"
_TRUTHY = {"1", "true", "yes", "on"}
_RESOLVED: dict = {}  # (auto, enabled, url) -> (use_proxy, base)


def auto_mode() -> bool:
    """True when the stack marker requests automatic proxying."""
    return str(os.environ.get(AUTO_ENV) or "").strip().lower() in _TRUTHY


def reachable(url, timeout=_TIMEOUT) -> bool:
    """True if ``url`` answers meta-tronome's /health (bool convenience)."""
    ok, _ = probe(url, timeout=timeout)
    return ok


def _default_notify(message: str) -> None:
    logger.warning(message)


_notify = _default_notify


def set_notifier(fn) -> None:
    """Install a UI notifier for auto-mode fallback notices (e.g. a toast)."""
    global _notify
    _notify = fn


def reset_resolution() -> None:
    """Clear the backend-resolution cache (tests / config reload)."""
    _RESOLVED.clear()


def _endpoint_list(enabled, url, urls):
    """Ordered proxy endpoints, primary first (B: active-passive failover).

    ``urls`` (when given) is the ``META_TRONOME_URLS`` list; otherwise the
    single ``url`` or the auto default is used. A single explicit endpoint
    keeps the original no-probe behavior; failover engages when auto mode is
    on or more than one endpoint is configured.
    """
    if isinstance(urls, str):
        urls = [u for u in urls.split(",") if u.strip()]
    candidates = []
    if urls:
        candidates.extend(u.strip().rstrip("/") for u in urls if u.strip())
    url = (url or "").strip().rstrip("/")
    if url:
        candidates.append(url)
    if auto_mode() and not candidates:
        candidates.append(DEFAULT_STACK_URL)
    # Drop destinations that fail the SSRF guard (metadata/link-local or
    # an explicit allowlist miss) instead of probing them.
    return [u for u in candidates if _destination_error(u) is None]


def resolve(enabled, url, notify=None, urls=None) -> "tuple":
    """Resolve the metadata backend for one client.

    Returns ``(use_proxy, base_url)``. In auto mode (stack marker) or with a
    multi-endpoint ``urls`` list (B: active-passive failover) the proxy is
    assumed desired and probed in order, using the first reachable endpoint;
    if all are unreachable the backend falls back to direct + shared limiter
    and ``notify`` (default: log) is called once per configuration. A single
    explicit endpoint is not probed (unchanged). This is Blissful's
    realization of D2: surfaced and actionable, never silent.
    """
    enabled = bool(enabled)
    eps = _endpoint_list(enabled, url, urls)
    key = (auto_mode(), enabled, tuple(eps))
    if key in _RESOLVED:
        return _RESOLVED[key]
    if not auto_mode() and not enabled:
        result = (False, "")
    elif not auto_mode() and len(eps) <= 1:
        # Single explicit endpoint, non-auto: no probing (unchanged).
        result = (True, eps[0]) if eps else (False, "")
    else:
        # Auto mode, or a multi-endpoint (HA) set: probe in order, first wins.
        for ep in eps:
            if reachable(ep):
                result = (True, ep)
                break
        else:
            base = (url or "").strip().rstrip("/") or DEFAULT_STACK_URL
            message = (
                f"meta-tronome unreachable at {base} (tried "
                f"{len(eps)} endpoint(s)) in auto/HA mode; using direct "
                f"metadata + shared limiter for this session."
            )
            logger.warning(message)
            (notify or _notify)(message)
            result = (False, "")
    _RESOLVED[key] = result
    return result
