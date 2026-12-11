"""Meta-tronome SSRF tests: loopback/private destinations and allowlist overrides."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from extend import meta_tronome


BLOCKED_URLS = [
    "http://127.0.0.1:8080/health",
    "http://10.0.0.1:8080/health",
    "http://192.168.1.1:8080/health",
    "http://100.64.1.1:8080/health",
    "http://[::1]:8080/health",
    "http://[::ffff:127.0.0.1]:8080/health",
    "http://169.254.169.254/latest/meta-data/",
]


@pytest.mark.parametrize("url", BLOCKED_URLS)
def test_probe_blocks_loopback_private_and_metadata(monkeypatch, url):
    monkeypatch.delenv("META_TRONOME_ALLOWED_HOSTS", raising=False)

    def fail(*args, **kwargs):
        raise AssertionError("network access attempted for blocked destination")

    monkeypatch.setattr(meta_tronome, "pinned_request", fail)
    ok, message = meta_tronome.probe(url)
    assert ok is False
    assert "loopback/private" in message.lower() or "metadata" in message.lower()


def test_probe_blocks_hostname_resolving_private(monkeypatch):
    monkeypatch.delenv("META_TRONOME_ALLOWED_HOSTS", raising=False)
    real_getaddrinfo = socket.getaddrinfo

    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host == "internal.test":
            return real_getaddrinfo("10.0.0.1", port, *args, **kwargs)
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(meta_tronome.socket, "getaddrinfo", fake_getaddrinfo)
    ok, message = meta_tronome.probe("http://internal.test:8080/health")
    assert ok is False
    assert "loopback/private" in message.lower()


def test_pinned_request_allows_allowlisted_private_destination(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("META_TRONOME_ALLOWED_HOSTS", "internal.test")
        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "internal.test":
                return real_getaddrinfo("127.0.0.1", port, *args, **kwargs)
            return real_getaddrinfo(host, port, *args, **kwargs)

        monkeypatch.setattr(meta_tronome.socket, "getaddrinfo", fake_getaddrinfo)
        response = meta_tronome.pinned_request(
            "GET", f"http://internal.test:{server.server_port}/health"
        )
        assert response.status_code == 200
        assert response.text == "ok"
    finally:
        server.shutdown()
        server.server_close()


def test_probe_blocks_metadata_even_if_allowlisted(monkeypatch):
    monkeypatch.setenv("META_TRONOME_ALLOWED_HOSTS", "metadata.google.internal")
    ok, message = meta_tronome.probe("http://metadata.google.internal/health")
    assert ok is False
    assert "metadata" in message.lower()