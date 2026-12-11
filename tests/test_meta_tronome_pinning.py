"""Meta-tronome requests must connect to the address validated before connecting."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from extend import meta_tronome


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"pinned"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _fake_getaddrinfo(server, second_ip, include_loopback=True):
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if port != server.server_port:
            return real(host, port, *args, **kwargs)
        entries = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (second_ip, port)),
        ]
        if include_loopback:
            entries.insert(
                0,
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
            )
        return entries

    return fake


def test_pinned_request_uses_first_valid_address(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("META_TRONOME_ALLOWED_HOSTS", "rebind.test")
        monkeypatch.setattr(
            socket, "getaddrinfo",
            _fake_getaddrinfo(server, "8.8.8.8"),
        )
        response = meta_tronome.pinned_request(
            "GET", f"http://rebind.test:{server.server_port}/health"
        )
        assert response.status_code == 200
        assert response.text == "pinned"
    finally:
        server.shutdown()
        server.server_close()


def test_pinned_request_rejects_any_link_local_address(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(
            socket, "getaddrinfo",
            _fake_getaddrinfo(server, "169.254.169.254", include_loopback=False),
        )
        with pytest.raises(ValueError, match="link-local"):
            meta_tronome.pinned_request(
                "GET", f"http://rebind.test:{server.server_port}/health"
            )
    finally:
        server.shutdown()
        server.server_close()