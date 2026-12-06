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
"""
from __future__ import annotations

import json
import logging
import os
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

_HEALTH_PATH = "/health"
_TIMEOUT = 5.0
_USER_AGENT = "Blissful/1.0"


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
    try:
        req = urllib.request.Request(f"{base}{_HEALTH_PATH}", headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            body = resp.read(4096).decode("utf-8", "ignore")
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


def resolve(enabled, url, notify=None) -> "tuple":
    """Resolve the metadata backend for one client.

    Returns ``(use_proxy, base_url)``. When the stack marker is set (auto
    mode) the proxy is assumed desired and verified with a liveness probe;
    if it is unreachable the backend falls back to direct + shared limiter
    and ``notify`` (default: log) is called once per configuration. This is
    Blissful's realization of D2: surfaced and actionable (the meta-tronome
    toggle remains), never silent.
    """
    enabled = bool(enabled)
    url = (url or "").strip().rstrip("/")
    key = (auto_mode(), enabled, url)
    if key in _RESOLVED:
        return _RESOLVED[key]
    if not auto_mode():
        result = (True, url) if (enabled and url) else (False, "")
        _RESOLVED[key] = result
        return result
    base = url or DEFAULT_STACK_URL
    if reachable(base):
        result = (True, base)
    else:
        message = (
            f"meta-tronome unreachable at {base} in auto mode "
            f"(META_TRONOME_AUTO); using direct metadata + shared limiter "
            f"for this session."
        )
        logger.warning(message)
        (notify or _notify)(message)
        result = (False, "")
    _RESOLVED[key] = result
    return result
