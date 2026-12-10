"""GET /renders (server.renders_list): stored renders, composites and finished exports, newest
first, paged with an opaque cursor, filtered. The route function is called directly."""

import json
import os
import time

import pytest
from fastapi import HTTPException


def _render(d, key, t, telescope="roman", cells=None, bands=False, comp=False):
    info = {"key": key, "png": f"{key}.png", "telescope": telescope, "programs": [1087],
            "request": {"filters": ["F146"], "telescope": telescope, "profile": "core"},
            "profile": {"name": "core", "mode": "rgb"}, "cells": cells or {"F146": ["289p46x39y39"]},
            "wcs": {"crval": [1, 2], "cdelt": [0.1, 0.1], "naxis": [256, 256], "ctype": ["x", "y"]}}
    if bands:
        info["bands"] = {"file": f"{key}_bands.bin"}
        (d / f"{key}_bands.bin").write_bytes(b"b" * 30)
    if comp:
        info.update(base={"key": "a" * 16}, top={"key": "b" * 16}, mode="overlay")
    (d / f"{key}.png").write_bytes(b"p" * 100)
    (d / f"{key}.json").write_text(json.dumps(info))
    os.utime(d / f"{key}.json", (t, t))


@pytest.fixture
def server(tmp_path, monkeypatch):
    from roman_pipeline import server
    from roman_pipeline.config import Config

    cfg = Config(root=tmp_path)
    sky = cfg.products_dir / "skybox"
    sky.mkdir(parents=True)
    now = time.time()
    _render(sky, "1" * 16, now - 400)
    _render(sky, "2" * 16, now - 300, telescope="jwst", cells={"F444W": ["jw-a"]}, bands=True)
    _render(sky, "c" + "3" * 15, now - 200, comp=True)
    (sky / "broken.json").write_text("{not json")                       # half-written: skipped
    ex = cfg.products_dir / "exports" / "e1"
    ex.mkdir(parents=True)
    (ex / "image.tif").write_bytes(b"t" * 500)
    (ex / "meta.json").write_text(json.dumps({"request": {"telescope": "roman", "filters": ["F146"]},
                                              "size": [100, 80], "wcs": {"crval": [1, 2]}}))
    os.utime(ex / "meta.json", (now - 100, now - 100))
    (cfg.products_dir / "exports" / "e2").mkdir()                       # running export: no meta.json yet
    monkeypatch.setattr(server, "CFG", cfg)
    monkeypatch.setattr(server, "_RENDERS", {"sig": None, "items": []})
    return server, sky


def call(server, **kw):
    args = {"limit": 200, "cursor": None, "kind": None, "telescope": None, "skycell": None, "since": None}
    return server.renders_list(**{**args, **kw})


def test_list_newest_first_with_all_kinds(server):
    srv, _ = server
    r = call(srv)
    assert r["total"] == 4 and r["next"] is None
    assert [x["kind"] for x in r["renders"]] == ["export", "composite", "render", "render"]
    exp, comp, jw, ro = r["renders"]
    assert exp["files"] == {"image.tif": {"url": "/exports/e1/image.tif", "bytes": 500},
                            "meta.json": {"url": "/exports/e1/meta.json", "bytes": exp["files"]["meta.json"]["bytes"]}}
    assert comp["base"] == "a" * 16 and comp["top"] == "b" * 16 and comp["telescope"] == "composite"
    assert jw["bands_url"] == f"/files/{'2' * 16}_bands.bin" and jw["bytes"] > 130
    assert ro["png_url"] == f"/files/{'1' * 16}.png" and ro["profile"] == "core" and ro["skycells"] == ["289p46x39y39"]
    assert ro["wcs"] == {"crval": [1, 2], "cdelt": [0.1, 0.1], "naxis": [256, 256]}
    assert ro["created"].endswith("Z") and "t" not in ro


def test_filters(server):
    srv, _ = server
    assert [x["key"] for x in call(srv, kind="render")["renders"]] == ["2" * 16, "1" * 16]
    assert [x["key"] for x in call(srv, telescope="jwst")["renders"]] == ["2" * 16]
    assert call(srv, skycell="289p46x39y39")["total"] == 2                  # the render and the composite
    assert call(srv, since=str(time.time() - 250))["total"] == 2
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 250))
    assert call(srv, since=iso)["total"] == 2
    for bad in ({"kind": "x"}, {"since": "yesterday"}, {"cursor": "!!"}):
        with pytest.raises(HTTPException) as e:
            call(srv, **bad)
        assert e.value.status_code == 400


def test_paging_with_cursor(server):
    srv, _ = server
    seen, cur = [], None
    while True:
        r = call(srv, limit=1, cursor=cur)
        seen += [x["key"] for x in r["renders"]]
        assert r["total"] == 4
        cur = r["next"]
        if cur is None:
            break
    assert seen == [x["key"] for x in call(srv)["renders"]] and len(set(seen)) == 4


def test_new_render_appears(server):
    srv, sky = server
    assert call(srv)["total"] == 4
    time.sleep(0.01)
    _render(sky, "4" * 16, time.time())
    os.utime(sky, None)                     # some file systems keep a coarse directory mtime
    r = call(srv)
    assert r["total"] == 5 and r["renders"][0]["key"] == "4" * 16
