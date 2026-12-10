"""The HiPS tile route (server.hips_tile): stored tiles, renders, empty markers, bad layers.
tiles.* is replaced by fakes, so no data, no manifest and no GPU are needed. The async route is
called directly (no HTTP client dependency)."""

import threading

import anyio
import pytest
from fastapi import HTTPException


@pytest.fixture
def route(tmp_path, monkeypatch):
    from roman_pipeline import server, tiles

    calls = []

    def fake_render(cfg, man, layer, order, npix, sem=None):
        assert man == threading.get_ident(), "manifest from another thread (SQLite refuses that)"
        calls.append(npix)
        if npix == 7:
            return None, {"reason": "outside coverage"}
        return b"RIFF-fake-webp", {}

    monkeypatch.setattr(server, "_man", threading.get_ident)   # like server._man: one per thread
    monkeypatch.setattr(tiles, "layer_cells", lambda man, filters: [])
    monkeypatch.setattr(tiles, "epoch", lambda cells: "ep")
    monkeypatch.setattr(tiles, "tile_file", lambda cfg, layer, ep, o, n: tmp_path / layer / f"{o}_{n}.webp")
    monkeypatch.setattr(tiles, "render_tile", fake_render)
    monkeypatch.setattr(server, "_TILE_LIMITER", None)

    def get(layer, npix):
        return anyio.run(server.hips_tile, layer, 10, 0, npix)

    return get, calls, tmp_path


def test_tile_is_rendered_once_then_served_from_disk(route):
    get, calls, tmp = route
    for _ in range(2):
        r = get("core__F146", 5)
        assert r.media_type == "image/webp" and r.path.read_bytes() == b"RIFF-fake-webp"
    assert calls == [5]
    assert not list((tmp / "core__F146").glob("*.tmp"))


def test_empty_tile_leaves_a_marker(route):
    get, calls, tmp = route
    for _ in range(2):
        with pytest.raises(HTTPException) as e:
            get("core__F146", 7)
        assert e.value.status_code == 404
    assert (tmp / "core__F146" / "10_7.empty").exists()
    assert calls == [7]                                   # the second request reads the marker


def test_bad_layer_is_404(route):
    get, calls, _ = route
    with pytest.raises(HTTPException) as e:
        get("not-a-layer", 1)
    assert e.value.status_code == 404 and calls == []


def test_tile_renders_use_their_own_thread_limit(route, monkeypatch):
    """A burst of renders never takes more than _TILE_THREADS threads at once."""
    import time

    from roman_pipeline import server, tiles

    monkeypatch.setattr(server, "_TILE_THREADS", 3)
    active, peak, lock = [0], [0], threading.Lock()

    def slow_render(cfg, man, layer, order, npix, sem=None):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return b"x", {}

    monkeypatch.setattr(tiles, "render_tile", slow_render)

    async def burst():
        async with anyio.create_task_group() as tg:
            for n in range(100, 112):
                tg.start_soon(server.hips_tile, "core__F146", 10, 0, n)

    anyio.run(burst)
    assert peak[0] == 3


def test_render_opens_its_own_manifest(route, monkeypatch):
    """server._man() gives each thread its own SQLite connection. Lookup and render run in
    pool threads that are usually, but not always, the same, so the render must not reuse the
    lookup's manifest (this failed only under load: 'SQLite objects created in a thread ...')."""
    from roman_pipeline import server

    get, calls, _ = route
    opened = []

    def man():
        opened.append(threading.get_ident())
        return threading.get_ident()

    monkeypatch.setattr(server, "_man", man)
    get("core__F146", 9)
    assert calls == [9] and len(opened) == 2            # the lookup's and the render's own
