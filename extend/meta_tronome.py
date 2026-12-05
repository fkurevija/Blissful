"""Validation for the optional meta-tronome metadata proxy.

Blissful can route its MusicBrainz / Discogs / AcoustID lookups through a
shared meta-tronome instance. This module makes that setup enforceable:
:func:`validate` is the save-time rule (an enabled proxy must have a reachable
URL that actually answers as meta-tronome) and :func:`probe` is the lightweight
liveness check behind the on-screen "Test" button and the save guard.
"""
from __future__ import annotations

import json
import logging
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