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
