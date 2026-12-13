"""Skybox HTTP API on the C240 (port 8770).

Endpoints:
  GET  /health                     API state and GPU daemon state
  GET  /coverage?ra&dec&w&h        local skycells in a box, per filter (no download)
  POST /skybox   (JSON BoxRequest) start a render; answers at once
       -> {"status": "done", ...result} for a stored result, else {"job": id, "status": "queued"}
  GET  /skybox?ra&dec&w&h&scale&filters&program&wait
       same as POST; with wait=<s> it waits up to s seconds for the result
  GET  /skybox.png?...             waits (up to 300 s) and returns the PNG itself
  GET  /jobs/{id}                  job state: queued, select, mast_search, download, bin, gpu, done, error
  GET  /files/{name}               a stored result (.png or .json)

Box parameters: ra, dec (deg, centre); w, h (arcmin, default 10); scale
(arcsec/px, default 0.11; native L3 is 0.055); filters (comma list, 1 or 3,
default F213,F158,F062); program (optional); balance (flux|noise);
black_sigma; fetch (download missing skycells from MAST, default true).

Run: uvicorn roman_pipeline.server:app --host 0.0.0.0 --port 8770
"""

from __future__ import annotations

import base64
import hmac
import json
import re
import logging
import math
import os
from pathlib import Path
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone

import anyio
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response

from . import target_links
from .config import load_config
from .manifest import Manifest
from .skybox import BoxRequest, Progress, daemon_health, local_cells, render_box, snap_request

log = logging.getLogger("roman_pipeline.server")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

CFG = load_config()
app = FastAPI(title="Roman skybox API", version="0.1")
# Automatic target links (T2): only when the registry is configured in the environment (api.env).
target_links.configure(CFG.products_dir, "local",
                       Path(os.environ.get("ROMAN_TARGETS_OUTBOX", "/var/lib/roman-api/outbox.jsonl")))

# Every request needs the shared secret in the X-RP-Token header (constant-time compare). A browser
# cannot add a custom header to an <img> or a form, and a cross-origin fetch with one needs a CORS
# preflight, so a web page in a LAN browser cannot use the API. Never a query parameter or a cookie:
# a browser sends those by itself. No token configured: every request gets 503 (never open).
# The secret: RP_API_TOKEN, from an environment file on the C240 (never in the repo).
TOKEN_HEADER = "X-RP-Token"
_API_TOKEN = os.environ.get("RP_API_TOKEN", "")
if not _API_TOKEN:
    log.error("RP_API_TOKEN is not set: the API refuses every request (503)")


@app.middleware("http")   # added before CORS below, so CORS is outside: preflights and CORS headers work
async def require_token(request: Request, call_next):
    if request.method == "OPTIONS":
        return await call_next(request)
    if not _API_TOKEN:
        return JSONResponse({"error": "the server has no RP_API_TOKEN; it refuses all requests"}, status_code=503)
    given = request.headers.get(TOKEN_HEADER, "")
    if not hmac.compare_digest(given.encode(), _API_TOKEN.encode()):
        return JSONResponse({"error": f"missing or wrong {TOKEN_HEADER} header"}, status_code=401)
    return await call_next(request)

# The sky-map app runs on WORK hosts (Vite dev 5174, preview 4174) or on localhost.
# /renderable can be several MB of JSON. Images and exports (GB) are sent as they are.
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES  # noqa: E402

app.add_middleware(GZipMiddleware, minimum_size=4096,
                   exclude_content_types=(*DEFAULT_EXCLUDED_CONTENT_TYPES, "image/png", "image/tiff", "image/webp",
                                          "application/fits", "application/octet-stream"))
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|10\.30\.0\.\d{1,3})(:\d+)?$",
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["*"],
)

JOBS: dict[str, dict] = {}
POOL = ThreadPoolExecutor(max_workers=2)   # renders in parallel; the GPU daemon serialises the GPU part
_LOCAL = threading.local()


def _man() -> Manifest:
    # sqlite connections must stay in their thread.
    if not hasattr(_LOCAL, "man"):
        _LOCAL.man = Manifest(CFG.manifest_path)
    return _LOCAL.man


def _req(ra: float, dec: float, w: float, h: float, scale: float, filters: str | None, program: int | None,
         balance: str, black_sigma: float, fetch: bool, profile: str | None = None,
         profile_json: str | None = None, bands: bool = False, interp: str = "bilinear",
         telescope: str = "roman") -> BoxRequest:
    try:
        prof = json.loads(profile_json) if profile_json else profile
        fl = tuple(f.strip() for f in filters.split(",") if f.strip()) if filters else None
        return BoxRequest(ra=ra, dec=dec, width_arcmin=w, height_arcmin=h, scale_arcsec=scale, filters=fl,
                          program=program, balance=balance, black_sigma=black_sigma, fetch=fetch,
                          profile=prof, bands=bands, interp=interp, telescope=telescope).normalised()
    except (ValueError, TypeError, json.JSONDecodeError) as e:
        raise HTTPException(400, str(e)) from e


def _snapped(req: BoxRequest, snap: bool) -> tuple[BoxRequest, dict | None]:
    """The grid-aligned request (render-cache hits) and the request as asked, or (req, None)."""
    if not snap:
        return req, None
    s = snap_request(req)
    return s, (asdict(req) if s != req else None)


def _run(job_id: str, req: BoxRequest, work=None, link=None) -> None:
    job = JOBS[job_id]
    job["status"] = "running"
    prog: Progress = job["progress"]
    try:
        job["result"] = work(prog) if work is not None else render_box(CFG, _man(), req, prog)
        job["status"] = job["result"].get("status", "done")
        if prog.stage != job["status"]:  # the stage always ends equal to the final status
            prog.set(job["status"])
        if job["status"] == "done":      # automatic target links (T2): never fails the job
            res = job["result"]
            items = link(res) if link else ([("render", res["key"])] if work is None and res.get("key") else [])
            for kind, key in items:
                target_links.notify(kind, key)
    except Exception as e:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(e)
        if getattr(e, "region", None):                   # a RegionError (regions of an analysis)
            job["error_region"] = e.region
        job["trace"] = traceback.format_exc()[-2000:]
        prog.set("error", str(e)[:200])
    job["finished"] = time.time()


def _start(req: BoxRequest, requested: dict | None = None, work=None, link=None) -> dict:
    job_id = uuid.uuid4().hex[:12]
    JOBS[job_id] = {"id": job_id, "status": "queued", "request": asdict(req), "progress": Progress(job=job_id),
                    "created": time.time()}
    if requested is not None:          # the request before grid snapping
        JOBS[job_id]["requested"] = requested
    POOL.submit(_run, job_id, req, work, link)
    return _job_view(job_id)


def _job_view(job_id: str) -> dict:
    j = JOBS.get(job_id)
    if j is None:
        raise HTTPException(404, "unknown job")
    p: Progress = j["progress"]
    v = {"job": job_id, "status": j["status"], "stage": p.stage, "detail": p.detail,
         "elapsed_s": round(time.time() - j["created"], 1), "request": j["request"], "seq": p.seq}
    if j["status"] == "queued":                 # 1 = the next job to start
        v["queue_position"] = 1 + sum(1 for o in list(JOBS.values())
                                      if o["status"] == "queued" and o["created"] < j["created"])
    elif j["status"] == "running":
        snap = p.snapshot()
        if snap is not None:
            v["progress"] = snap
    if "requested" in j:
        v["requested"] = j["requested"]
        v["snapped"] = True
    if "result" in j:
        v["result"] = j["result"]
        if j["result"].get("png"):
            v["png_url"] = f"/files/{j['result']['png']}"
        if j["result"].get("bands"):
            v["bands_url"] = f"/files/{j['result']['bands']['file']}"
    if "error" in j:
        v["error"] = j["error"]
    if "error_region" in j:
        v["error_region"] = j["error_region"]
    return v


MIN_ANSWER_S = 1.0          # with since=: at most one answer per second for one poll


def _wait(job_id: str, timeout: float, since: int | None = None) -> dict:
    """Wait until the job ends or the timeout. With since: also return when its seq grows
    (stage, detail or progress changed), but not before MIN_ANSWER_S."""
    t0 = time.time()
    end = t0 + timeout
    p: Progress = JOBS[job_id]["progress"]
    while time.time() < end and JOBS[job_id]["status"] in ("queued", "running"):
        if since is not None and p.seq > since and time.time() - t0 >= min(MIN_ANSWER_S, timeout):
            break
        time.sleep(0.1 if since is not None else 0.25)
    return _job_view(job_id)


@app.get("/health")
def health():
    return {"ok": True, "root": str(CFG.root), "jobs": len(JOBS), "gpu_daemon": daemon_health()}


@app.get("/coverage")
def coverage(ra: float, dec: float, w: float = 10.0, h: float = 10.0, filters: str = "F213,F158,F062",
             program: int | None = None):
    req = _req(ra, dec, w, h, 0.11, filters, program, "flux", 1.0, False)
    cells = local_cells(_man(), req)
    return {"request": asdict(req), "local_skycells": {f: sorted(c["skycell"] for c in v) for f, v in cells.items()}}


@app.get("/jwst/coverage")
def jwst_coverage(ra: float, dec: float, w: float = 10.0, h: float = 10.0, program: int | None = None,
                  search: bool = True):
    """Public JWST L3 images (i2d) that overlap a box, per filter, and the automatic filter choice.

    search=true runs the MAST search first (about 16 s; a search circle is reused for 7 days)."""
    from . import jwst

    req = _req(ra, dec, w, h, 0.11, None, program, "flux", 1.0, False, telescope="jwst")
    man = _man()
    q = jwst.query(man, req.ra, req.dec, max(3.0, math.hypot(w, h) / 2 + 1.0)) if search else None
    c = jwst.candidates(man, req)
    out, cover = {}, {}
    for f, rows in sorted(c["by_filter"].items()):
        chosen, cover[f] = jwst.choose_products(req, rows)
        out[f] = {"coverage": round(cover[f], 3), "products": [
            {"filename": r["filename"], "obs_id": r["obs_id"], "program": r["proposal_id"],
             "instrument": r["instrument"], "target": r["target"], "t_exptime": r["t_exptime"],
             "size": r["size"], "local": bool(r["local_path"]), "chosen": any(r is x for x in chosen)}
            for r in sorted(rows, key=lambda r: -(r["t_exptime"] or 0))]}
    return {"request": {"ra": req.ra, "dec": req.dec, "w": w, "h": h, "program": program}, "search": q,
            "filters": out, "auto_filters": list(jwst.auto_filters(cover)),
            "exclusive_access_products": c["exclusive_access"]}


@app.post("/skybox")
def skybox_post(body: dict):
    """Body: BoxRequest fields, plus "snap" (default true: grid-aligned box for cache hits)."""
    body = dict(body)
    snap = body.pop("snap", True)
    try:
        req = BoxRequest(**{k: (tuple(v) if k == "filters" and v is not None and not isinstance(v, str) else v)
                            for k, v in body.items()}).normalised()
    except (ValueError, TypeError) as e:
        raise HTTPException(400, str(e)) from e
    return _start(*_snapped(req, bool(snap)))


_RENDERABLE_CACHE: dict = {}   # (filters, cone, mast) -> (version, json bytes, gzip bytes)
_RENDERABLE_LOCK = threading.Lock()


def _data_version(man: Manifest) -> str:
    from .renderable import data_version

    return data_version(man)


def _renderable_bytes(fl: list[str] | None, cone, mast: bool) -> tuple[bytes, bytes]:
    import gzip

    from .renderable import renderable

    man = _man()
    key = (tuple(fl) if fl else None, cone, mast)
    ver = _data_version(man)
    hit = _RENDERABLE_CACHE.get(key)
    if hit and hit[0] == ver:
        return hit[1], hit[2]
    with _RENDERABLE_LOCK:  # one computation per key and version
        hit = _RENDERABLE_CACHE.get(key)
        if hit and hit[0] == ver:
            return hit[1], hit[2]
        body = json.dumps(renderable(man, fl, cone, include_mast=mast), separators=(",", ":")).encode()
        gz = gzip.compress(body, compresslevel=6)
        if len(_RENDERABLE_CACHE) > 32:
            _RENDERABLE_CACHE.clear()
        _RENDERABLE_CACHE[key] = (ver, body, gz)
        return body, gz


@app.get("/renderable")
def renderable_get(request: Request, filters: str | None = None, ra: float | None = None, dec: float | None = None,
                   radius: float | None = Query(None, gt=0, le=180), mast: bool = True):
    """L3 skycells per (program, skycell) with a status per filter: local | registered | mast.
    With filters=F213,F158,F062 each entry also has ready (all local) and renderable (all known).
    ra, dec, radius (deg): only skycells with their centre in that cone.
    The result is cached per parameter set until the manifest, inventory or object index change."""
    fl = [f.strip().upper() for f in filters.split(",") if f.strip()] if filters else None
    cone = (ra, dec, radius) if None not in (ra, dec, radius) else None
    body, gz = _renderable_bytes(fl, cone, mast)
    if "gzip" in request.headers.get("accept-encoding", ""):
        return Response(gz, media_type="application/json",
                        headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
    return Response(body, media_type="application/json", headers={"Vary": "Accept-Encoding"})


_TILE_SEM = threading.BoundedSemaphore(8)  # tile preparations on the C240 at the same time


def _layers_available() -> list[dict]:
    from . import tiles

    have = {c["f"] for c in tiles._all_local_cells(_man())}
    out = []
    trip = [f for f in ("F213", "F158", "F062") if f in have]
    if len(trip) == 3:
        for p in ("core", "lens", "ratio"):
            out.append({"layer": f"{p}__{'-'.join(trip)}", "profile": p, "filters": trip})
        for p in ("lsb", "detection"):
            out.append({"layer": f"{p}__{'-'.join(trip)}", "profile": p, "filters": trip})
    for f in sorted(have):
        out.append({"layer": f"lsb__{f}", "profile": "lsb", "filters": [f]})
    return out


@app.get("/hips")
def hips_list(request: Request):
    """Dynamic HiPS layers (rendered on demand from local data). Any preset profile with 1 or 3
    filters works as <profile>__<F1>-<F2>-<F3>; this list gives the common ones."""
    # Relative to the API root (no host): a client behind its proxy (which adds the token header)
    # joins it with its own API base, and no LAN address leaves in an answer.
    return {"layers": [{**d, "url": f"hips/{d['layer']}"} for d in _layers_available()]}


@app.get("/hips/{layer}/properties", response_class=PlainTextResponse)
def hips_properties(layer: str, request: Request):
    from . import tiles

    try:
        tiles.parse_layer(layer)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    return tiles.properties(CFG, _man(), layer, "")   # hips_service_url without a host


@app.get("/hips/{layer}/Moc.fits")
def hips_moc(layer: str):
    from . import tiles
    from .hips import _write_moc_fits

    try:
        _, filters = tiles.parse_layer(layer)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    cells = tiles.layer_cells(_man(), filters)
    p = CFG.products_dir / "hipsdyn" / layer / tiles.epoch(cells) / "Moc.fits"
    if not p.exists():
        p.parent.mkdir(parents=True, exist_ok=True)
        _write_moc_fits(p, tiles.coverage_moc(cells))
    return FileResponse(p, media_type="application/fits")


# Tile requests run in their own small set of pool threads. A plain `def` route takes one of the
# 40 shared pool threads at once; a burst of uncached tiles (Aladin asks for dozens) then held
# all of them, most only waiting for a _TILE_SEM slot, and /files and the job routes waited up to
# 19 s for a thread (measured 2026-12-09). Extra tile requests now wait in the event loop.
_TILE_THREADS = 12          # _TILE_SEM renders + field preparation
_TILE_LIMITER = None        # anyio.CapacityLimiter, made on the first request (needs the event loop)


def _tile_lookup(layer: str, order: int, npix: int):
    """(path, None) for a stored tile, else (None, (path, empty marker)). Fast: no render."""
    from . import tiles

    try:
        _, filters = tiles.parse_layer(layer)
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    man = _man()
    cells = tiles.layer_cells(man, filters)
    p = tiles.tile_file(CFG, layer, tiles.epoch(cells), order, npix)
    empty = p.with_suffix(".empty")
    if p.exists():
        return p, None
    if empty.exists():
        raise HTTPException(404, "no data")
    return None, (p, empty)


def _tile_render(layer: str, order: int, npix: int, p: Path, empty: Path) -> Path:
    from . import tiles

    man = _man()                         # per thread: a SQLite connection stays in its own thread
    if p.exists():                       # another request rendered it while this one waited
        return p
    webp, info = tiles.render_tile(CFG, man, layer, order, npix, sem=_TILE_SEM)
    p.parent.mkdir(parents=True, exist_ok=True)
    if webp is None:
        empty.write_text(json.dumps(info))
        raise HTTPException(404, info.get("reason", "no data"))
    tmp = p.with_suffix(f".{threading.get_ident()}.tmp")
    tmp.write_bytes(webp)
    tmp.replace(p)
    return p


@app.get("/hips/{layer}/Norder{order}/Dir{d}/Npix{npix}.webp")
async def hips_tile(layer: str, order: int, d: int, npix: int):
    global _TILE_LIMITER
    if _TILE_LIMITER is None:
        _TILE_LIMITER = anyio.CapacityLimiter(_TILE_THREADS)
    p, todo = await anyio.to_thread.run_sync(lambda: _tile_lookup(layer, order, npix))
    if p is None:
        p = await anyio.to_thread.run_sync(lambda: _tile_render(layer, order, npix, *todo), limiter=_TILE_LIMITER)
    return FileResponse(p, media_type="image/webp", headers={"Cache-Control": "max-age=3600"})


def _warm_fields() -> None:
    """Background: field values for every listed layer and region, at start and when the
    local data change (new epoch). The work runs in a separate low-priority process
    (`nice -n 10 rp tiles --layer ...`), not in the API process: on 2026-12-09 a field
    computation inside the API (a 32-process pool) blocked a restart for 90 s."""
    import subprocess
    import sys

    from . import tiles

    rp = str(Path(sys.executable).with_name("rp"))
    time.sleep(10)
    cache_epoch = None
    while True:
        try:  # /renderable for the default filter set and for no filter, before the app asks
            _renderable_bytes(["F213", "F158", "F062"], None, True)
            _renderable_bytes(None, None, True)
        except Exception as e:  # noqa: BLE001
            log.warning("renderable warm-up: %s", e)
        try:  # binned caches of all local cells: at start and when the local data change
            man = _man()
            ep_all = tiles.epoch(tiles._all_local_cells(man))
            if ep_all != cache_epoch:
                r = subprocess.run(["nice", "-n", "10", "ionice", "-c", "3", rp, "tiles-cache"],
                                   capture_output=True, text=True, timeout=6 * 3600)
                log.info("binned caches for epoch %s: rc=%s %s", ep_all, r.returncode,
                         (r.stdout.strip().replace("\n", " ")[-300:] if r.returncode == 0
                          else (r.stderr.strip().splitlines() or [""])[-1][:300]))
                if r.returncode == 0:
                    cache_epoch = ep_all
        except Exception as e:  # noqa: BLE001 - keep the warm-up alive
            log.warning("binned cache warm-up: %s", e)
        try:
            man = _man()
            for d in _layers_available():
                _, filters = tiles.parse_layer(d["layer"])
                cells = tiles.layer_cells(man, filters)
                ep = tiles.epoch(cells)
                if all(tiles.field_ready(man, d["layer"], r, ep) for r in {c["region"] for c in cells}):
                    continue
                r = subprocess.run(["nice", "-n", "10", rp, "tiles", "--layer", d["layer"]],
                                   capture_output=True, text=True, timeout=3600)
                log.info("tile fields warmed for %s: rc=%s%s", d["layer"], r.returncode,
                         f" ({(r.stderr.strip().splitlines() or [''])[-1][:300]})" if r.returncode else "")
        except Exception as e:  # noqa: BLE001 - keep the warm-up alive
            log.warning("tile field warm-up: %s", e)
        time.sleep(120)


threading.Thread(target=_warm_fields, name="tile-field-warmup", daemon=True).start()


@app.get("/skycell/{name}/objects")
def skycell_objects_get(name: str, limit: int = Query(50, ge=1, le=500)):
    """Major catalogued objects in one skycell (OpenNGC, Bright Star Catalog, Harris), ranked."""
    from .objects import skycell_objects

    return {"skycell": name, "objects": skycell_objects(_man(), name, limit)}


@app.get("/objects")
def objects_get(ra: float, dec: float, radius: float = Query(0.5, gt=0, le=10), limit: int = Query(200, ge=1, le=2000)):
    """Catalogued objects in a cone (deg), ranked, each with the skycells that contain it."""
    from .objects import objects_in_cone

    return {"ra": ra, "dec": dec, "radius": radius, "objects": objects_in_cone(_man(), ra, dec, radius, limit)}


@app.get("/resolve")
def resolve_get(name: str):
    """Name lookup (NGC 1316, M 42, Fornax A, 47 Tuc, HR 1713, ...) -> objects with their skycells."""
    from .objects import resolve

    return {"query": name, "matches": resolve(_man(), name)}


@app.get("/datasets")
def datasets():
    """STScI recommended commissioning datasets (A-R) with program IDs, and the inventory state per program."""
    from .inventory import datasets_view

    return datasets_view(_man())


@app.get("/profiles")
def profiles(filters: str = "F213,F158,F062"):
    """The preset profiles for these filters (weights resolved). Formulas: docs/profiles.md."""
    from .profile_core import profiles_view

    return profiles_view([f.strip().upper() for f in filters.split(",") if f.strip()])


@app.get("/skybox")
def skybox_get(ra: float, dec: float, w: float = 10.0, h: float = 10.0, scale: float = 0.11,
               filters: str | None = None, program: int | None = None, balance: str = "flux",
               black_sigma: float = 1.0, fetch: bool = False, profile: str | None = None,
               profile_json: str | None = None, bands: bool = False, interp: str = "bilinear",
               telescope: str = "roman", snap: bool = True, wait: float = Query(0, ge=0, le=300)):
    """Render a box. filters: Roman default F213,F158,F062; JWST default = automatic choice.
    telescope=jwst gives the identical output grid as telescope=roman for the same box.
    snap (default true): the box grows to a grid-aligned box (scale 0.055 * 2**(k/2) "/px,
    edges on 256-pixel steps), so nearby requests reuse one stored render; the result's
    WCS and corners describe the rendered box. snap=false renders the box exactly."""
    v = _start(*_snapped(_req(ra, dec, w, h, scale, filters, program, balance, black_sigma, fetch, profile,
                              profile_json, bands, interp, telescope), snap))
    return _wait(v["job"], wait) if wait else v


@app.get("/skybox.png")
def skybox_png(ra: float, dec: float, w: float = 10.0, h: float = 10.0, scale: float = 0.11,
               filters: str | None = None, program: int | None = None, balance: str = "flux",
               black_sigma: float = 1.0, fetch: bool = False, profile: str | None = None,
               profile_json: str | None = None, interp: str = "bilinear", telescope: str = "roman",
               snap: bool = True):
    v = _start(*_snapped(_req(ra, dec, w, h, scale, filters, program, balance, black_sigma, fetch, profile,
                              profile_json, False, interp, telescope), snap))
    v = _wait(v["job"], 300)
    res = v.get("result") or {}
    if res.get("png"):
        return FileResponse(CFG.products_dir / "skybox" / res["png"], media_type="image/png",
                            headers={"X-Skybox-Key": res.get("key", "")})
    if v["status"] == "empty":
        raise HTTPException(404, res.get("reason", "no data"))
    return JSONResponse(v, status_code=202 if v["status"] in ("queued", "running") else 500)


@app.get("/jobs/{job_id}")
def job(job_id: str, wait: float = Query(0, ge=0, le=300), since: int | None = Query(None, ge=0)):
    if job_id not in JOBS:
        raise HTTPException(404, "unknown job")
    return _wait(job_id, wait, since) if wait else _job_view(job_id)


@app.get("/downloads")
def downloads():
    """Active MAST transfers of this server: whole files and page-cache reads, with the jobs that
    wait for each."""
    from . import transfers

    return {"downloads": transfers.snapshot()}


@app.get("/files/{name}")
def files(name: str):
    if "/" in name or not name.endswith((".png", ".json", ".bin", ".fits")):
        raise HTTPException(400, "bad name")
    p = CFG.products_dir / "skybox" / name
    if not p.exists():
        raise HTTPException(404, "not found")
    mt = {".png": "image/png", ".json": "application/json", ".bin": "application/octet-stream",
          ".fits": "application/fits"}
    # The name is a content key (request + input files): its bytes never change.
    return FileResponse(p, media_type=mt[p.suffix], headers={"Cache-Control": "public, max-age=31536000, immutable"})


# --- batches, exports, composites (batch.py, export.py) ----------------------------------

_QUEUE = None
_QUEUE_LOCK = threading.Lock()


def _queue():
    global _QUEUE
    with _QUEUE_LOCK:
        if _QUEUE is None:
            from .batch import WorkQueue

            _QUEUE = WorkQueue(CFG)
        return _QUEUE


threading.Thread(target=_queue, name="work-queue-start", daemon=True).start()


def _work_view(wid: str, kind: str, wait: float, since: int | None = None) -> dict:
    q = _queue()
    try:
        v = q.wait(wid, wait, since) if wait else q.view(wid)
    except KeyError as e:
        raise HTTPException(404, f"unknown {kind} {wid}") from e
    if v["kind"] != kind:
        raise HTTPException(404, f"{wid} is a {v['kind']}, not a {kind}")
    return v


@app.post("/batch")
def batch_post(body: dict):
    """Many skybox renders: {tiles:[{ra,dec,w,h,scale}] | skycells:[names], filters, profile, fetch,
    interp, telescope, scale (skycells, default 0.055), label, budget_gb (default 100)}."""
    try:
        return _queue().submit_batch(body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/batch/{wid}")
def batch_get(wid: str, wait: float = Query(0, ge=0, le=300), since: int | None = Query(None, ge=0)):
    return _work_view(wid, "batch", wait, since)


@app.delete("/batch/{wid}")
def batch_delete(wid: str):
    _work_view(wid, "batch", 0)
    return _queue().cancel(wid)


@app.get("/batches")
def batches(limit: int = Query(50, ge=1, le=500)):
    return _queue().list("batch", limit)


@app.post("/export")
def export_post(body: dict):
    """A stitched export: {ra, dec, w, h, scale | batch: id} plus telescope, filters, profile (default core),
    fetch, interp, formats [tiff, png, fits], overlay {telescope, filters, profile, opacity}, label, budget_gb."""
    try:
        return _queue().submit_export(body)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/export/{wid}")
def export_get(wid: str, wait: float = Query(0, ge=0, le=300), since: int | None = Query(None, ge=0)):
    return _work_view(wid, "export", wait, since)


@app.delete("/export/{wid}")
def export_delete(wid: str):
    _work_view(wid, "export", 0)
    return _queue().cancel(wid)


@app.post("/renders/{key}/fits")
def render_fits(key: str):
    """FITS of a stored skybox render (<key>.fits next to its PNG): the render's own plan and cells
    (MAST partial reads included), float32 science values in MJy/sr, one extension per filter, the
    render's WCS, header RENDKEY. The answer is a job; follow it with GET /jobs/{id}; the file is
    served at /files/<key>.fits."""

    from .cloud.jobs import KEY_RE

    if not KEY_RE.fullmatch(key):
        raise HTTPException(400, "render key: 16 hex characters")
    p = CFG.products_dir / "skybox" / f"{key}.json"
    if not p.exists():
        raise HTTPException(404, "no such render on this host")
    from .skybox import render_fits

    info = json.loads(p.read_text())
    r = info.get("request") or {}
    req = BoxRequest(ra=r["ra"], dec=r["dec"], width_arcmin=r["width_arcmin"], height_arcmin=r["height_arcmin"],
                     scale_arcsec=r["scale_arcsec"], filters=tuple(r.get("filters") or ()) or None)
    return _start(req, work=lambda prog: render_fits(CFG, _man(), key, prog), link=lambda res: [("fits", key)])


RE_HASH = re.compile(r"[0-9a-f]{12}")


@app.post("/renders/{key}/analyze")
def render_analyze(key: str, body: dict | None = None):
    """Phase 1 analysis of a stored render (docs/analysis-design.md): the render's FITS (made if
    missing), then background, empty-aperture noise, depth, sources, SB map and colours on the CPU.
    Body {"params": {...}} (optional). The answer is a job (GET /jobs/{id}); its result names the
    files under /files/analysis/<key>/<hash>/ and holds the summary inline."""
    from .cloud.analysis_params import AnalysisError, normalise_params
    from .cloud.jobs import KEY_RE

    if not KEY_RE.fullmatch(key):
        raise HTTPException(400, "render key: 16 hex characters")
    p = CFG.products_dir / "skybox" / f"{key}.json"
    if not p.exists():
        raise HTTPException(404, "no such render on this host")
    try:
        params = normalise_params((body or {}).get("params"))
    except AnalysisError as e:
        raise HTTPException(400, str(e)) from e
    from fastapi.responses import JSONResponse

    from .cloud.analysis_params import full_hash
    from .cloud.regions import RegionError, normalise_regions

    rinfo = json.loads(p.read_text())
    w = rinfo.get("wcs") or {}
    try:
        regions = normalise_regions((body or {}).get("regions"), w, w.get("naxis"))
    except RegionError as e:
        return JSONResponse(status_code=400, content={"error": str(e), "region": e.region})
    h = full_hash(params, regions)

    def work(prog):
        from .render_analysis import FILES, run_analysis, summary
        from .skybox import render_fits

        render_fits(CFG, _man(), key, prog)
        res, _out_dir, cached = run_analysis(CFG.products_dir, key, rinfo, params, regions, prog)
        prog.set("done", "analysis")
        return {"status": "done", "key": key, "hash": h, "analysis_id": res["analysis_id"], "dir": f"analysis/{key}/{h}",
                "files": {n: f"/files/analysis/{key}/{h}/{n}" for n in FILES}, "analysis": summary(res),
                "cached": cached}

    info = json.loads(p.read_text())
    r = info.get("request") or {}
    req = BoxRequest(ra=r["ra"], dec=r["dec"], width_arcmin=r["width_arcmin"], height_arcmin=r["height_arcmin"],
                     scale_arcsec=r["scale_arcsec"], filters=tuple(r.get("filters") or ()) or None)
    return _start(req, work=work, link=lambda res: [("analysis", res["analysis_id"])])


@app.get("/files/analysis/{key}/{h}/{name}")
def analysis_file(key: str, h: str, name: str):
    from .cloud.analysis_params import FILES
    from .cloud.jobs import KEY_RE

    if not (KEY_RE.fullmatch(key) and RE_HASH.fullmatch(h) and name in FILES):
        raise HTTPException(400, "bad name")
    p = CFG.products_dir / "analysis" / key / h / name
    if not p.exists():
        raise HTTPException(404, "not found")
    mt = {".json": "application/json", ".png": "image/png", ".ecsv": "text/plain; charset=utf-8",
          ".fits": "application/fits"}[p.suffix]
    return FileResponse(p, media_type=mt, headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/exports")
def exports(limit: int = Query(50, ge=1, le=500)):
    return _queue().list("export", limit)


# --- stored renders, composites and exports (GET /renders) ---------------------------------------

EXPORT_FILES = ("image.tif", "image.png", "image.fits", "meta.json")
_RENDERS = {"sig": None, "items": []}
_RENDERS_LOCK = threading.Lock()


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _profile_name(p) -> str | None:
    return p.get("name") if isinstance(p, dict) else p


def _wcs_part(w) -> dict | None:
    if not isinstance(w, dict):
        return None
    return {k: w[k] for k in ("crval", "cdelt", "naxis", "corners_display_order") if k in w} or None


def _stored_items() -> list[dict]:
    """Every stored render, composite and finished export, newest first. Rebuilt only when the
    directory listings change (a new render or export changes its directory's mtime)."""
    sky, exp = CFG.products_dir / "skybox", CFG.products_dir / "exports"
    subdirs = sorted((x.name, x.stat().st_mtime_ns) for x in exp.iterdir() if x.is_dir()) if exp.is_dir() else []
    sig = (sky.stat().st_mtime_ns if sky.is_dir() else 0, tuple(subdirs))
    with _RENDERS_LOCK:
        if _RENDERS["sig"] == sig:
            return _RENDERS["items"]
    items = []
    for j in (sky.glob("*.json") if sky.is_dir() else []):
        try:
            m = json.loads(j.read_text())
            png = sky / m["png"]
            st_png = png.stat()
        except (OSError, ValueError, KeyError, TypeError):
            continue                                   # half-written or foreign file
        key = m.get("key") or j.stem
        req = m.get("request") or {}
        comp = isinstance(m.get("base"), dict) and isinstance(m.get("top"), dict)
        it = {"key": key, "kind": "composite" if comp else "render", "t": j.stat().st_mtime,
              "telescope": "composite" if comp else (m.get("telescope") or req.get("telescope") or "roman"),
              "filters": req.get("filters"), "profile": _profile_name(m.get("profile") or req.get("profile")),
              "skycells": sorted({c for v in (m.get("cells") or {}).values() for c in v}),
              "programs": m.get("programs"), "wcs": _wcs_part(m.get("wcs")),
              "png_url": f"/files/{png.name}", "json_url": f"/files/{j.name}",
              "bytes": st_png.st_size + j.stat().st_size}
        bands = (m.get("bands") or {}).get("file") if isinstance(m.get("bands"), dict) else None
        if bands and (sky / bands).exists():
            it["bands_url"] = f"/files/{bands}"
            it["bytes"] += (sky / bands).stat().st_size
        if comp:
            it["base"], it["top"] = m["base"].get("key"), m["top"].get("key")
        items.append(it)
    for name, _ in subdirs:
        d = exp / name
        try:
            m = json.loads((d / "meta.json").read_text())    # written last: only finished exports
        except (OSError, ValueError):
            continue
        req = m.get("request") or {}
        files = {f: {"url": f"/exports/{name}/{f}", "bytes": (d / f).stat().st_size}
                 for f in EXPORT_FILES if (d / f).is_file()}
        items.append({"key": name, "kind": "export", "t": (d / "meta.json").stat().st_mtime,
                      "telescope": req.get("telescope") or "roman", "filters": req.get("filters"),
                      "profile": _profile_name(req.get("profile")), "skycells": [], "size": m.get("size"),
                      "wcs": _wcs_part(m.get("wcs")), "files": files})
    items.sort(key=lambda x: (-x["t"], x["key"]))
    with _RENDERS_LOCK:
        _RENDERS.update(sig=sig, items=items)
    return items


def _since(v: str | None) -> float | None:
    if not v:
        return None
    try:
        return float(v)
    except ValueError:
        pass
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, "since must be ISO 8601 or epoch seconds") from None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()


def _cursor_enc(it: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps([it["t"], it["key"]]).encode()).decode().rstrip("=")


def _cursor_dec(c: str) -> tuple[float, str]:
    try:
        t, k = json.loads(base64.urlsafe_b64decode(c + "=" * (-len(c) % 4)))
        return float(t), str(k)
    except (ValueError, TypeError):
        raise HTTPException(400, "bad cursor") from None


@app.get("/renders")
def renders_list(limit: int = Query(200, ge=1, le=1000), cursor: str | None = None, kind: str | None = None,
                 telescope: str | None = None, skycell: str | None = None, since: str | None = None):
    """Stored renders, composites and finished exports, newest first, paged. No owner filter yet:
    renders are content-addressed and shared; a per-owner view needs an ownership record."""
    if kind is not None and kind not in ("render", "composite", "export"):
        raise HTTPException(400, "kind must be render, composite or export")
    t0 = _since(since)
    sel = [x for x in _stored_items()
           if (kind is None or x["kind"] == kind) and (telescope is None or x["telescope"] == telescope)
           and (skycell is None or skycell in x["skycells"]) and (t0 is None or x["t"] >= t0)]
    if cursor:
        ct, ck = _cursor_dec(cursor)
        sel_after = [x for x in sel if (-x["t"], x["key"]) > (-ct, ck)]
    else:
        sel_after = sel
    page = sel_after[:limit]
    nxt = _cursor_enc(page[-1]) if len(sel_after) > limit else None
    out = [{**{k: v for k, v in x.items() if k != "t"}, "created": _iso(x["t"])} for x in page]
    return {"renders": out, "next": nxt, "total": len(sel)}


@app.get("/exports/{wid}/{name}")
def export_file(wid: str, name: str):
    if not wid.isalnum() or name not in ("image.tif", "image.png", "image.fits", "meta.json"):
        raise HTTPException(400, "bad name")
    p = CFG.products_dir / "exports" / wid / name
    if not p.exists():
        raise HTTPException(404, "not found")
    mt = {".tif": "image/tiff", ".png": "image/png", ".fits": "application/fits", ".json": "application/json"}
    return FileResponse(p, media_type=mt[p.suffix], filename=f"{wid}_{name}")


@app.post("/composite")
def composite(body: dict):
    """Blend two skybox renders of the same grid: {base: key, top: key, opacity: 0.7, mode: "overlay"}."""
    from .export import composite_skybox

    try:
        res = composite_skybox(CFG, str(body.get("base", "")), str(body.get("top", "")),
                               float(body.get("opacity", 0.7)), str(body.get("mode", "overlay")))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    target_links.notify("composite", res["key"])
    return {**res, "png_url": f"/files/{res['png']}"}


# --- target registry, T1 (docs/targets-design.md) -------------------------------------------------
# The records live in the cloud table (owner decision D1). Every local write acts as ROMAN_LOCAL_OWNER
# (D5, accepted risk). Settings in /etc/roman/api.env: ROMAN_TARGETS_TABLE, ROMAN_LOCAL_OWNER (Cognito
# sub), ROMAN_LOCAL_ADMIN ("1" = the owner is an admin), ROMAN_TARGETS_KEY_ID / ROMAN_TARGETS_KEY_SECRET
# (the IAM key of the local API: this table and the thumbnail path only). Missing: 503 not_configured.
# Cloud down: 503 (D6; no local queue, no stale cache). Plain def: boto3 blocks.
_TSTORE: dict = {}


def _targets_store():
    table, owner = os.environ.get("ROMAN_TARGETS_TABLE"), os.environ.get("ROMAN_LOCAL_OWNER")
    kid, secret = os.environ.get("ROMAN_TARGETS_KEY_ID"), os.environ.get("ROMAN_TARGETS_KEY_SECRET")
    if not (table and owner and kid and secret):
        return None
    if "s" not in _TSTORE:
        import boto3
        from botocore.config import Config as BotoConfig

        from .cloud.targets import TargetStore

        sess = boto3.Session(aws_access_key_id=kid, aws_secret_access_key=secret, region_name="us-east-1")
        # account_id_endpoint_mode disabled: dynamodb.us-east-1.amazonaws.com, the name the LAB allow-list has
        cfg = BotoConfig(connect_timeout=5, read_timeout=10, retries={"mode": "standard", "max_attempts": 2},
                         account_id_endpoint_mode="disabled")
        _TSTORE["s"] = TargetStore(table, session=sess, client_config=cfg)
    return _TSTORE["s"]


def _target_render_info(kind: str, key: str, link: bool = False) -> dict | None:
    """Footprint, filters and programs of a local render, composite, analysis (its render, plus the
    analysis numbers) or export."""
    info, _png = target_links.product_info(CFG.products_dir, kind, key)
    if info is None:
        return None
    lk = target_links._LINKER.get("l")
    if lk is not None and link:         # a manual link from here also gets its public thumbnail
        info["thumb"] = lk.ensure_thumb(kind, key)
    return info


@app.api_route("/targets", methods=["GET", "POST"])
@app.api_route("/targets/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def targets_route(request: Request, rest: str = "", body: dict | None = Body(None)):
    """The target routes of docs/targets-design.md section 10.1, the same answers as /api/targets on the
    site (one handler: cloud/targets.handle)."""
    from .cloud.targets import handle

    caller = {"owner": os.environ.get("ROMAN_LOCAL_OWNER", ""), "admin": os.environ.get("ROMAN_LOCAL_ADMIN") == "1"}
    parts = [x for x in rest.split("/") if x]

    def thumb_bytes(ln: dict) -> bytes | None:          # dossier.html: thumbnails from the local images
        _info, png = target_links.product_info(CFG.products_dir, ln["kind"], ln["key"])
        return target_links.make_thumb(png)

    code, out = handle(_targets_store(), request.method, parts, dict(request.query_params), body, caller,
                       render_info=_target_render_info, where="local", vocab_public=True, thumb_bytes=thumb_bytes)
    if isinstance(out, dict) and out.get("__raw__"):    # dossier and export: a download
        return Response(content=out["body"], media_type=out["content_type"], status_code=code,
                        headers={"Content-Disposition": f'attachment; filename="{out["filename"]}"',
                                 "Cache-Control": "no-store"})
    return JSONResponse(status_code=code, content=out, headers={"Cache-Control": "no-store"})
