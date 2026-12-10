"""Local API protection (server.py): the X-RP-Token header on every request, the fetch=false
default of the GET render routes, and no host in HiPS URLs. The ASGI app is called directly
(no HTTP client dependency); the paths used need no data."""

import inspect

import anyio
import pytest

TOKEN = "test-token-0123456789abcdef"


def call(app, method: str, path: str, headers: dict | None = None, query: str = "") -> tuple[int, dict, bytes]:
    """One ASGI request; (status, response headers, body)."""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
             "root_path": "", "server": ("testserver", 80), "client": ("127.0.0.1", 50000),
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
    out = {"status": None, "headers": {}, "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode(): v.decode() for k, v in msg.get("headers", [])}
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    anyio.run(app, scope, receive, send)
    return out["status"], out["headers"], out["body"]


@pytest.fixture
def server(monkeypatch):
    from roman_pipeline import server

    monkeypatch.setattr(server, "_API_TOKEN", TOKEN)
    return server


def test_no_token_or_wrong_token_is_401(server):
    assert call(server.app, "GET", "/no-such-route")[0] == 401
    assert call(server.app, "GET", "/no-such-route", {"X-RP-Token": "wrong"})[0] == 401
    assert call(server.app, "GET", "/no-such-route", {"X-RP-Token": TOKEN[:-1]})[0] == 401
    assert call(server.app, "GET", "/hips/core__F146/Norder10/Dir0/Npix1.webp")[0] == 401   # tiles too


def test_token_in_query_or_cookie_is_refused(server):
    assert call(server.app, "GET", "/no-such-route", query=f"X-RP-Token={TOKEN}")[0] == 401
    assert call(server.app, "GET", "/no-such-route", {"Cookie": f"X-RP-Token={TOKEN}"})[0] == 401


def test_right_token_reaches_the_routes(server):
    assert call(server.app, "GET", "/no-such-route", {"X-RP-Token": TOKEN})[0] == 404


def test_no_configured_token_refuses_everything(server, monkeypatch):
    monkeypatch.setattr(server, "_API_TOKEN", "")
    assert call(server.app, "GET", "/no-such-route", {"X-RP-Token": ""})[0] == 503
    assert call(server.app, "GET", "/no-such-route", {"X-RP-Token": TOKEN})[0] == 503


def test_cors_preflight_needs_no_token(server):
    status, headers, _ = call(server.app, "OPTIONS", "/skybox", {
        "Origin": "http://localhost:5174", "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "x-rp-token"})
    assert status == 200 and headers.get("access-control-allow-origin") == "http://localhost:5174"


def test_get_render_routes_do_not_download_by_default(server):
    for fn in (server.skybox_get, server.skybox_png):
        assert inspect.signature(fn).parameters["fetch"].default is False


def test_hips_layer_urls_have_no_host(server, monkeypatch):
    monkeypatch.setattr(server, "_layers_available", lambda: [{"layer": "core__F146"}])
    layers = server.hips_list(None)["layers"]
    assert layers == [{"layer": "core__F146", "url": "hips/core__F146"}]
