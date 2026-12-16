"""Tests for the in-app docs endpoint.

The docs were reorganized into docs/guides/ and docs/README.md, but the route
used to look only in docs/<name>.md, so every link 404'd and the docs tab
showed "Documentation Not Found". These tests exercise the real route.
"""
import os

from flask import Flask

from extend.routes import register_routes


def _client(tmp_path, monkeypatch):
    (tmp_path / "docs" / "guides").mkdir(parents=True)
    (tmp_path / "docs" / "README.md").write_text("# Overview\n\nOverview body\n", encoding="utf-8")
    (tmp_path / "docs" / "guides" / "getting-started.md").write_text(
        "# Getting Started\n\nGuide body\n", encoding="utf-8")
    # The route resolves docs/ relative to the app package (extend/routes.py),
    # not CWD, so it works inside the container where CWD is /app/config.
    # Point DOCS_ROOT at the temp stub docs tree.
    import extend.routes as routes_module
    monkeypatch.setattr(routes_module, 'DOCS_ROOT', tmp_path / "docs")
    app = Flask(__name__)
    # register_routes takes many deps but makes no registration-time calls, so
    # the docs route (which uses none of them) can be exercised with stubs.
    register_routes(app, *([None] * 13))
    return app.test_client()


def test_docs_route_serves_guide_from_guides_folder(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    r = c.get("/api/docs/getting-started")
    assert r.status_code == 200
    assert b"Guide body" in r.data


def test_docs_route_serves_overview_for_readme(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    r = c.get("/api/docs/README")
    assert r.status_code == 200
    assert b"Overview body" in r.data


def test_docs_route_404_for_unknown_doc(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    r = c.get("/api/docs/does-not-exist")
    assert r.status_code == 404