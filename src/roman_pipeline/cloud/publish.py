"""Publish the public site's static catalog from the C240 (outbound only, with the worker key).

The public site cannot reach the local API (no inbound path to the home network). The C240
therefore writes what the sky map needs as static JSON to S3 data/catalog/, which CloudFront serves:

    data/catalog/renderable.json   the body of local GET /renderable (no filters, no cone, MAST state)
    data/catalog/datasets.json     the body of local GET /datasets
    data/catalog/profiles.json     the body of local GET /profiles (filters F213,F158,F062)
    data/catalog/objects.json      every catalogued object with its skycell links (client-side search)
    data/catalog/local_cells.json  local Roman cells (filter, centre, radius): public renders are local only
    data/catalog/manifest.json     index: generated time, data_version, rows, inventory_refreshed,
                                   which files exist, and per file its bytes, sha256 and encoding

A member who wants a render submits a cloud job (/api/jobs); the home worker runs it. Only files
whose content changed are uploaded; volatile fields (the generation time, the build seconds) do
not count as a change. A file above GZIP_ABOVE (CloudFront compresses only up to 10,000,000 bytes)
is stored gzipped with Content-Encoding: gzip.

    rp cloud-publish-manifest [--force]       (environment as rp cloud-worker)
"""

from __future__ import annotations

import gzip
from pathlib import Path
import hashlib
import json
import time
from datetime import datetime, timezone

PREFIX = "data/catalog/"
GZIP_ABOVE = 10_000_000
VOLATILE = ("generated", "seconds")


def _stable_hash(obj: dict) -> str:
    """sha256 of the JSON without the volatile fields, so a rebuild with equal content is no change."""
    core = {k: v for k, v in obj.items() if k not in VOLATILE}
    return hashlib.sha256(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


PROFILE_FILTERS = ["F213", "F158", "F062"]


def build(man) -> dict[str, dict]:
    """{file name: object} for the catalog (without the manifest)."""
    from ..inventory import datasets_view
    from ..objects import all_objects
    from ..profile_core import profiles_view
    from ..renderable import renderable

    return {"renderable.json": renderable(man, None, None, include_mast=True), "datasets.json": datasets_view(man),
            "profiles.json": profiles_view(PROFILE_FILTERS), "objects.json": all_objects(man),
            "local_cells.json": local_cells(man)}


def local_cells(man) -> dict:
    """Where local Roman L3 data exist: per cell its filter, centre and radius (arcmin). The API
    refuses a public render of a box that no local cell overlaps (cloud/api.py)."""
    from ..tiles import _all_local_cells

    cells = [{"f": c["f"], "ra": round(c["ra"], 5), "dec": round(c["dec"], 5), "r": round(c["radius_arcmin"], 3)}
             for c in _all_local_cells(man)]
    return {"count": len(cells), "cells": cells}


def _data_version(man) -> str | None:
    from ..renderable import data_version

    try:
        return data_version(man)
    except Exception:  # noqa: BLE001 - a fake manifest in tests
        return None


def _put(cloud, name: str, body: bytes) -> str | None:
    extra = {"ContentType": "application/json", "CacheControl": "no-cache"}
    enc = None
    if len(body) > GZIP_ABOVE:
        body = gzip.compress(body, compresslevel=9, mtime=0)
        extra["ContentEncoding"] = enc = "gzip"
    cloud.s3.put_object(Bucket=cloud.bucket, Key=PREFIX + name, Body=body, **extra)
    return enc


def _previous(cloud) -> dict:
    try:
        o = cloud.s3.get_object(Bucket=cloud.bucket, Key=PREFIX + "manifest.json")
        return json.loads(o["Body"].read())
    except Exception:  # noqa: BLE001 - no manifest yet, or unreadable: publish everything
        return {}


def publish(cloud, man, force: bool = False, now: float | None = None) -> dict:
    """Upload the changed catalog files and a new manifest. Returns what was done."""
    now = now or time.time()
    objs = build(man)
    prev = _previous(cloud)
    prev_files = prev.get("files") or {}
    files, changed = {}, []
    for name, obj in objs.items():
        h = _stable_hash(obj)
        if not force and prev_files.get(name, {}).get("sha256") == h:
            files[name] = prev_files[name]
            continue
        body = json.dumps(obj, separators=(",", ":")).encode()
        enc = _put(cloud, name, body)
        files[name] = {"bytes": len(body), "sha256": h, "encoding": enc,
                       "updated": datetime.fromtimestamp(now, timezone.utc).isoformat()}
        changed.append(name)
    if changed or not prev:
        rend = objs.get("renderable.json") or {}
        manifest = {"version": 1, "generated": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                    "source": "home worker", "data_version": _data_version(man),
                    "rows": rend.get("count"), "inventory_refreshed": rend.get("inventory_refreshed"),
                    "published": {"renderable": "renderable.json" in files, "datasets": "datasets.json" in files,
                                  "profiles": "profiles.json" in files, "objects": "objects.json" in files,
                                  "local_cells": "local_cells.json" in files,
                                  "hips": False},
                    "files": files, "renderable": "renderable.json", "datasets": "datasets.json"}
        _put(cloud, "manifest.json", json.dumps(manifest, separators=(",", ":")).encode())
    return {"changed": changed, "files": {n: {k: f[k] for k in ("bytes", "encoding")} for n, f in files.items()}}


# --- pipeline HiPS mosaics (products/hips) -> S3 data/hips/ ---------------------------------------

HIPS_PREFIX = "data/hips/"
HIPS_TYPES = {".webp": "image/webp", ".png": "image/png", ".jpg": "image/jpeg", ".json": "application/json",
              ".fits": "application/fits", ".properties": "text/plain; charset=utf-8"}


def _hips_type(name: str) -> str:
    if name == "properties":
        return HIPS_TYPES[".properties"]
    return HIPS_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")


def publish_hips(cloud, cfg, workers: int = 16) -> dict:
    """Upload new or changed files of products/hips to S3 data/hips/ (served at /data/hips/). The
    state (size, mtime per file) lives in <root>/state/hips_sync.json, so an unchanged run reads no
    S3 object. Tiles: cached one day (a product can be rebuilt); index and metadata: no-cache.
    Files removed locally stay in S3 (the worker key cannot delete); they are reported."""
    from concurrent.futures import ThreadPoolExecutor

    src = Path(cfg.products_dir) / "hips"
    if not src.is_dir():
        return {"hips": "no products/hips"}
    state_p = Path(cfg.root) / "state" / "hips_sync.json"
    try:
        state = json.loads(state_p.read_text())
    except (OSError, ValueError):
        state = {}
    now_files, todo = {}, []
    for p in sorted(src.rglob("*")):
        if not p.is_file() or p.name.startswith("."):
            continue
        rel = p.relative_to(src).as_posix()
        st = p.stat()
        sig = [st.st_size, int(st.st_mtime)]
        now_files[rel] = sig
        if state.get(rel) != sig:
            todo.append((p, rel))
    # Tiles first, the index files last: a client never sees an index that points at missing tiles.
    todo.sort(key=lambda t: (t[0].suffix != ".webp", t[1]))

    def up(item):
        p, rel = item
        tiles = p.suffix.lower() in (".webp", ".png", ".jpg")
        cloud.s3.upload_file(str(p), cloud.bucket, HIPS_PREFIX + rel,
                             ExtraArgs={"ContentType": _hips_type(p.name),
                                        "CacheControl": "public, max-age=86400" if tiles else "no-cache"})
        return rel

    done = 0
    tiles = [t for t in todo if t[0].suffix.lower() == ".webp"]
    rest = [t for t in todo if t[0].suffix.lower() != ".webp"]
    try:
        with ThreadPoolExecutor(max(1, workers)) as ex:
            for rel in ex.map(up, tiles):
                state[rel] = now_files[rel]
                done += 1
        for t in rest:
            state[up(t)] = now_files[t[1]]
            done += 1
    finally:                   # keep what was uploaded, also after an error
        state_p.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(state_p)
    gone = sorted(set(state) - set(now_files))
    return {"hips_uploaded": done, "hips_files": len(now_files), "hips_removed_locally": len(gone)}


# --- local copies of public renders (security review A2) ----------------------------------------

def cleanup_public_renders(cfg, days: int = 30, now: float | None = None) -> dict:
    """Delete the C240's local copy of renders that only public jobs made (marker <key>.public in
    products/skybox, written by the worker), after `days`, as the S3 lifecycle does for their
    uploaded files. A member job that uses the same render removes the marker, so it stays."""
    import time as _t

    now = now or _t.time()
    d = Path(cfg.products_dir) / "skybox"
    removed, freed = 0, 0
    for m in sorted(d.glob("*.public")) if d.is_dir() else []:
        if now - m.stat().st_mtime < days * 86400:
            continue
        key = m.name[: -len(".public")]
        for f in d.glob(f"{key}*"):
            if f.is_file() and f.name.split(".")[0].split("_")[0] == key:
                freed += f.stat().st_size
                f.unlink(missing_ok=True)
        removed += 1
    return {"public_renders_removed": removed, "public_bytes_freed": freed}
