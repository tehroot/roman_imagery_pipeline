"""Dynamic HiPS: tiles rendered on demand from the local L3 skycells.

A layer is a preset profile plus a filter set: "<profile>__<F1>-<F2>-<F3>" (or one
filter), e.g. "core__F213-F158-F062". Aladin loads it as a normal HiPS:
  /hips/<layer>/properties, /hips/<layer>/Moc.fits,
  /hips/<layer>/Norder<k>/Dir<d>/Npix<n>.webp
Each tile is rendered the first time it is requested (GPU daemon on big-dumb) and
stored under <root>/products/hipsdyn/<layer>/<epoch>/; the epoch is a hash of the
local cell set, so new downloads give new tiles.

Order 13 (about 0.050"/px, 512 px tiles) is the native L3 pixel (0.055"). A tile of
order k uses cells binned by 2**(13 - k) (the binned cache), so coarse tiles read
little data. Orders below ORDER_MIN are not rendered.

Consistent tiles: the sky offsets between skycells (overlap matching), the band
sky/sigma and the profile globals (rgb normalisation, gray/chi limits) are fixed per
field (projection region, from the binning-2 cache) and stored in `tile_fields`.
A tile uses the values of the field that holds most of its cells, so tiles of one
field agree exactly; a seam can show only where two projection regions meet.
"""

from __future__ import annotations

import collections
import hashlib
import io
import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import requests

from .config import Config
from .manifest import Manifest
from .skybox import DAEMON_URL, parse_s_region, tan_project

log = logging.getLogger(__name__)

ORDER_MAX = 13
ORDER_MIN = 4
TILE_ORDER = 9
TILE = 1 << TILE_ORDER
MAX_CELLS_PER_FILTER = 1500
LAYER_RE = re.compile(r"^(?P<profile>[a-z]+)__(?P<filters>F\d{3}(?:-F\d{3}){0,2})$")
_LOCK = threading.Lock()
_CELLS_CACHE: dict = {"t": 0.0, "cells": None}
_CELLS_REFRESH = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tile_fields (
    key        TEXT PRIMARY KEY,   -- layer|region|epoch
    value      TEXT,
    created_at REAL
);
"""


def parse_layer(layer: str) -> tuple[str, list[str]]:
    m = LAYER_RE.match(layer)
    if not m:
        raise ValueError(f"layer must look like core__F213-F158-F062, got {layer!r}")
    return m.group("profile"), m.group("filters").split("-")


def binning_for_order(order: int) -> int:
    return 1 << max(0, ORDER_MAX - order)


def pixel_size_arcsec(order: int) -> float:
    return math.degrees(math.sqrt(4 * math.pi / (12 * 4 ** (order + TILE_ORDER)))) * 3600


# --- local cells ------------------------------------------------------------------

def _all_local_cells(man: Manifest) -> list[dict]:
    """All local coadds, one per (skycell, filter) (the deepest), with centre and radius.
    Cached for 30 s. One thread at a time computes the list: it takes about 0.2 s alone, but
    40 tile lookups computing it at once took 16 s (GIL) and held all API pool threads
    (measured 2026-12-09). When the cache is old, the other threads take the old list."""
    cached = _CELLS_CACHE["cells"]
    if cached is not None and time.time() - _CELLS_CACHE["t"] < 30:
        return cached
    if cached is not None:
        if not _CELLS_REFRESH.acquire(blocking=False):
            return cached                      # another thread refreshes it now
    else:
        _CELLS_REFRESH.acquire()               # first list: wait for the thread that computes it
    try:
        if _CELLS_CACHE["cells"] is not None and time.time() - _CELLS_CACHE["t"] < 30:
            return _CELLS_CACHE["cells"]
        return _compute_local_cells(man)
    finally:
        _CELLS_REFRESH.release()


def _compute_local_cells(man: Manifest) -> list[dict]:
    now = time.time()
    rows = man.db.execute(
        "SELECT f.local_path, f.dataset, upper(d.optical_element) f, d.skycell, d.s_region, d.program, "
        "d.exposure_time FROM files f JOIN datasets d ON d.name=f.dataset "
        "WHERE f.suffix='coadd' AND f.status='done' AND d.category='skycell' AND d.skycell IS NOT NULL").fetchall()
    from .footprints import aliases

    al = aliases(man)                      # two MAST names of one footprint count as one
    best: dict[tuple, dict] = {}
    for r in rows:
        sky = al.get(r["skycell"], r["skycell"])
        k = (sky, r["f"])
        if k not in best or (r["exposure_time"] or 0) > (best[k]["exposure_time"] or 0):
            best[k] = {**dict(r), "skycell": sky}
    cells = []
    for r in best.values():
        poly = parse_s_region(r["s_region"])
        if poly is None:
            continue
        cra = math.degrees(math.atan2(np.mean(np.sin(np.radians(poly[:, 0]))), np.mean(np.cos(np.radians(poly[:, 0])))))
        cdec = float(np.mean(poly[:, 1]))
        px, py = tan_project(poly[:, 0], poly[:, 1], cra, cdec)
        cells.append({**r, "ra": cra, "dec": cdec, "radius_arcmin": float(np.max(np.hypot(px, py))),
                      "region": r["skycell"].split("x")[0], "mtime": Path(r["local_path"]).stat().st_mtime})
    _CELLS_CACHE.update(t=now, cells=cells)
    return cells


def layer_cells(man: Manifest, filters: list[str]) -> list[dict]:
    return [c for c in _all_local_cells(man) if c["f"] in filters]


def epoch(cells: list[dict]) -> str:
    h = hashlib.sha1(json.dumps(sorted((c["local_path"], int(c["mtime"])) for c in cells)).encode())
    return h.hexdigest()[:12]


def _sep_arcmin(ra1, dec1, ra2, dec2):
    r1, d1, r2, d2 = map(np.radians, (ra1, dec1, ra2, dec2))
    c = np.sin(d1) * np.sin(d2) + np.cos(d1) * np.cos(d2) * np.cos(r1 - r2)
    return np.degrees(np.arccos(np.clip(c, -1, 1))) * 60


# --- tile geometry ------------------------------------------------------------------

_SUB = None


def tile_lonlat(order: int, npix: int) -> tuple[np.ndarray, np.ndarray]:
    """RA, Dec (deg) of each tile pixel, shape (512, 512), [row, col], row 0 = top
    (the HiPS tile layout; same as hips.py)."""
    global _SUB
    from astropy_healpix.core import healpix_to_lonlat

    from .hips import _interleave_table

    if _SUB is None:
        _SUB = _interleave_table(TILE_ORDER)
    nside = 1 << (order + TILE_ORDER)
    lon, lat = healpix_to_lonlat(npix * (TILE * TILE) + _SUB.ravel(), nside, order="nested")
    return lon.to_value("deg").reshape(TILE, TILE), lat.to_value("deg").reshape(TILE, TILE)


def tile_centre_radius(order: int, npix: int) -> tuple[float, float, float]:
    from astropy_healpix.core import boundaries_lonlat, healpix_to_lonlat

    nside = 1 << order
    lon, lat = healpix_to_lonlat(np.array([npix]), nside, order="nested")
    blon, blat = boundaries_lonlat(np.array([npix]), 1, nside, order="nested")
    ra, dec = float(lon.to_value("deg")[0]), float(lat.to_value("deg")[0])
    r = float(np.max(_sep_arcmin(ra, dec, blon.to_value("deg").ravel(), blat.to_value("deg").ravel())))
    return ra, dec, r


# --- field statistics (fixed per field, so tiles agree) ------------------------------

def field_offsets(cfg: Config, man: Manifest, filters: list[str], region: str, cells: list[dict], ep: str) -> dict:
    """Sky offsets per skycell of one region (overlap matching, binning 2). They depend only
    on the filters and the cells, so all profiles of a filter set share them."""
    from .gpu_imaging import skycell_offsets

    man.db.executescript(SCHEMA)
    key = f"offsets|{'-'.join(filters)}|{region}|{ep}"
    row = man.db.execute("SELECT value FROM tile_fields WHERE key=?", [key]).fetchone()
    if row:
        return json.loads(row[0])
    rc = [c for c in cells if c["region"] == region]
    paths = {f: [Path(c["local_path"]) for c in rc if c["f"] == f] for f in filters}
    paths = {f: v for f, v in paths.items() if v}
    # 8 workers: the C240 also serves production Qdrant.
    offsets, _ = skycell_offsets(cfg, paths, 2, workers=8) if paths else ({}, {})
    with man.tx():
        man.db.execute("INSERT OR REPLACE INTO tile_fields VALUES (?,?,?)", [key, json.dumps(offsets), time.time()])
    return offsets


def field_ready(man: Manifest, layer: str, region: str, ep: str) -> bool:
    man.db.executescript(SCHEMA)
    return man.db.execute("SELECT 1 FROM tile_fields WHERE key=?", [f"{layer}|{region}|{ep}"]).fetchone() is not None


def ensure_fields(cfg: Config, man: Manifest, layer: str) -> dict:
    """Field values for every region of a layer (the API warm-up and `rp tiles`)."""
    _, filters = parse_layer(layer)
    cells = layer_cells(man, filters)
    ep = epoch(cells)
    out = {}
    for region in sorted({c["region"] for c in cells}):
        if not field_ready(man, layer, region, ep):
            out[region] = field_values(cfg, man, layer, region, cells, ep).get("seconds")
    return out


def tile_region(man: Manifest, layer: str, order: int, npix: int) -> tuple[str | None, str, list[dict]]:
    """The region that holds most cells of a tile (None if no local cell), the epoch, the cells."""
    _, filters = parse_layer(layer)
    cells = layer_cells(man, filters)
    ra, dec, rad = tile_centre_radius(order, npix)
    sel = [c for c in cells if _sep_arcmin(ra, dec, c["ra"], c["dec"]) <= rad + c["radius_arcmin"]]
    regions: dict[str, int] = {}
    for c in sel:
        regions[c["region"]] = regions.get(c["region"], 0) + 1
    return (max(regions, key=regions.get) if regions else None), epoch(cells), cells


def field_values(cfg: Config, man: Manifest, layer: str, region: str, cells: list[dict], ep: str) -> dict:
    """Sky offsets per skycell, band stats and profile globals for one projection region.
    Computed once per (layer, region, epoch) from the binning-2 cache and stored."""
    from . import profile_core as pc
    from .gpu_imaging import _load_bin

    man.db.executescript(SCHEMA)
    key = f"{layer}|{region}|{ep}"
    row = man.db.execute("SELECT value FROM tile_fields WHERE key=?", [key]).fetchone()
    if row:
        return json.loads(row[0])
    with _LOCK:  # one computation per field at a time
        row = man.db.execute("SELECT value FROM tile_fields WHERE key=?", [key]).fetchone()
        if row:
            return json.loads(row[0])
        t0 = time.time()
        profile, filters = parse_layer(layer)
        prof = pc.resolve(profile, filters)
        rc = [c for c in cells if c["region"] == region]
        offsets = field_offsets(cfg, man, filters, region, cells, ep)
        # Samples per band from the cells (binning 2), after the offsets; the same pixel
        # positions in all bands of one skycell (one skycell grid for all filters).
        rng = np.random.default_rng(0)
        samples = {f: [] for f in filters}
        by_cell: dict[str, dict] = {}
        for c in rc:
            by_cell.setdefault(c["skycell"], {})[c["f"]] = c
        tmp = Path(tempfile.mkdtemp(prefix="rp-field-", dir=cfg.root / "tmp"))
        try:
            for sky, per_f in by_cell.items():
                arrs = {}
                for f, c in per_f.items():
                    out = tmp / f"{f}__{sky}.npy"
                    _load_bin(c["local_path"], 2, str(out), str(cfg.root / "cache" / "binned2"))
                    arrs[f] = np.load(out).astype(np.float32) - offsets.get(f, {}).get(sky, 0.0)
                    out.unlink()
                shape = next(iter(arrs.values())).shape
                idx = rng.integers(0, shape[0] * shape[1], 20000)
                for f in filters:
                    a = arrs.get(f)
                    samples[f].append(a.ravel()[idx] if a is not None else np.full(idx.size, np.nan, np.float32))
                if prof["mode"] != "rgb":
                    bands = [arrs.get(f, np.full(shape, np.nan, np.float32)) for f in filters]
                    by_cell[sky] = {"_bands": bands}
        finally:
            for p in tmp.glob("*"):
                p.unlink()
            tmp.rmdir()
        samp = {f: np.concatenate(v) if v else np.zeros(0, np.float32) for f, v in samples.items()}
        stats = [pc.sky_stats(np, samp[f][np.isfinite(samp[f])]) if samp[f].size else (0.0, 1.0) for f in filters]
        val = {"layer": layer, "region": region, "epoch": ep, "filters": filters, "profile": prof,
               "stats": stats, "offsets": offsets, "cells": len(rc)}
        if prof["mode"] == "rgb":
            val["ip"] = pc.rgb_ip(np, [samp[f] for f in filters], filters, prof, stats)
        else:
            vals = []
            for sky, d in by_cell.items():
                if "_bands" in d:
                    img = pc.scalar_image(np, d["_bands"], stats, prof).ravel()
                    img = img[np.isfinite(img)]
                    if img.size:
                        vals.append(img[rng.integers(0, img.size, min(20000, img.size))])
            val["prm"] = pc.scalar_params(np, np.concatenate(vals), prof) if vals else \
                {"lo": 0.0, "soft": 1.0, "hi": 1.0, "sigma": 1.0}
        val["seconds"] = round(time.time() - t0, 1)
        with man.tx():
            man.db.execute("INSERT OR REPLACE INTO tile_fields VALUES (?,?,?)", [key, json.dumps(val), time.time()])
        log.info("tile field %s ready in %.1f s", key, val["seconds"])
        return val


# --- binned caches -------------------------------------------------------------------

CACHE_BINNINGS = (1, 2, 4, 8)   # orders 13, 12, 11, 10; coarser ones derive from binned8 in ms


def _cache_one(root: str, local_path: str, binnings: tuple[int, ...]) -> list[int]:
    """Build the missing binned caches of one cell, finest first (the coarser ones derive from it).
    Returns the binnings that were built. Runs in a worker process."""
    import os
    import tempfile as tf

    from .gpu_imaging import _load_bin, cached_bin_meta

    st = os.stat(local_path)
    stem = Path(local_path).name.rsplit(".", 1)[0]
    built = []
    for b in sorted(binnings):
        cdir = Path(root) / "cache" / f"binned{b}"
        if cached_bin_meta(cdir / f"{stem}.npy", st) is not None:
            continue
        with tf.TemporaryDirectory(dir=Path(root) / "tmp") as t:
            _load_bin(local_path, b, str(Path(t) / "x.npy"), str(cdir))
        built.append(b)
    return built


def ensure_caches(cfg: Config, man: Manifest, binnings: tuple[int, ...] = CACHE_BINNINGS,
                  workers: int = 4) -> dict:
    """Build every missing binned cache of all local cells (all filters), so that a first view
    does not wait for an ASDF read (measured 2026-12-11: 1.1 s per cell and binning, 75 % of
    the time of new tiles). Several processes; the API keeps working meanwhile."""
    from concurrent.futures import ProcessPoolExecutor

    paths = sorted({c["local_path"] for c in _all_local_cells(man)})
    (cfg.root / "tmp").mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    counts = {b: 0 for b in binnings}
    errors = 0
    with ProcessPoolExecutor(max(1, workers)) as ex:
        futs = [ex.submit(_cache_one, str(cfg.root), p, tuple(binnings)) for p in paths]
        for f in futs:
            try:
                for b in f.result():
                    counts[b] += 1
            except Exception as e:  # noqa: BLE001 - one damaged file must not stop the rest
                errors += 1
                log.warning("binned cache: %s", e)
    return {"cells": len(paths), "built": counts, "errors": errors, "seconds": round(time.time() - t0, 1)}


# --- whole cells in memory -----------------------------------------------------------

# A crop reads about 240 short rows spread through a 22-50 MB cache file: on the tank HDD pool
# that is seek-bound (measured 2026-12-11: 142 ms per crop, about 100 reads/s). Tiles of one
# view come from the same few cells, so each cell is read once, whole (one sequential read),
# and kept here. Least recently used first out; RP_TILE_CELL_CACHE_GB (default 8).
CELL_CACHE_BYTES = int(float(os.environ.get("RP_TILE_CELL_CACHE_GB", "8")) * 2**30)
_CELL_CACHE: "collections.OrderedDict[tuple, np.ndarray]" = collections.OrderedDict()
_CELL_CACHE_LOCK = threading.Lock()
_CELL_LOADING: dict[tuple, threading.Lock] = {}
CELL_CACHE_STATS = {"hits": 0, "misses": 0, "bytes": 0}


def cell_array(npy: Path) -> np.ndarray:
    """The whole binned cell as an in-memory array (read-only). One load per file version,
    also when several threads ask at once."""
    st = npy.stat()
    key = (str(npy), st.st_mtime_ns, st.st_size)
    with _CELL_CACHE_LOCK:
        a = _CELL_CACHE.get(key)
        if a is not None:
            _CELL_CACHE.move_to_end(key)
            CELL_CACHE_STATS["hits"] += 1
            return a
        lk = _CELL_LOADING.setdefault(key, threading.Lock())
    with lk:
        with _CELL_CACHE_LOCK:
            a = _CELL_CACHE.get(key)
            if a is not None:
                CELL_CACHE_STATS["hits"] += 1
                return a
        a = np.load(npy)
        a.flags.writeable = False
        with _CELL_CACHE_LOCK:
            CELL_CACHE_STATS["misses"] += 1
            if a.nbytes <= CELL_CACHE_BYTES:
                _CELL_CACHE[key] = a
                CELL_CACHE_STATS["bytes"] += a.nbytes
                while CELL_CACHE_STATS["bytes"] > CELL_CACHE_BYTES and _CELL_CACHE:
                    _, old = _CELL_CACHE.popitem(last=False)
                    CELL_CACHE_STATS["bytes"] -= old.nbytes
            _CELL_LOADING.pop(key, None)
        return a


# --- one tile -------------------------------------------------------------------------

def _crop(cfg: Config, c: dict, b: int, lon: np.ndarray, lat: np.ndarray, margin: int = 3):
    """The binned cell (cache), cropped to the tile, with its TAN parameters in the crop frame."""
    from .gpu_imaging import _load_bin, cached_bin_meta
    from .skybox import cell_wcs

    cache_dir = cfg.root / "cache" / f"binned{b}"
    stem = Path(c["local_path"]).name.rsplit(".", 1)[0]
    npy, js = cache_dir / f"{stem}.npy", cache_dir / f"{stem}.json"
    if cached_bin_meta(npy) is None:  # missing or damaged: (re)build it
        with tempfile.TemporaryDirectory(dir=cfg.root / "tmp") as t:
            _load_bin(c["local_path"], b, str(Path(t) / "x.npy"), str(cache_dir))
    meta = cell_wcs(json.loads(js.read_text()), c["local_path"], js)
    arr = cell_array(npy)
    crpix0 = [(meta["x_ref"] - (b - 1) / 2) / b, (meta["y_ref"] - (b - 1) / 2) / b]
    cdelt = meta["pixel_scale_ref"] * b
    # Tile boundary pixels -> cell pixels (TAN about the cell projection centre).
    edge = np.concatenate([lon[0], lon[-1], lon[:, 0], lon[:, -1]]), np.concatenate([lat[0], lat[-1], lat[:, 0], lat[:, -1]])
    xi, eta = tan_project(edge[0], edge[1], meta["ra_ref"], meta["dec_ref"])  # arcmin
    if not np.all(np.isfinite(xi)):
        return None
    pinv = np.linalg.inv(np.array(meta["rotation_matrix"], float))
    d = cdelt * 60
    u = pinv[0, 0] * xi / d + pinv[0, 1] * eta / d + crpix0[0]
    v = pinv[1, 0] * xi / d + pinv[1, 1] * eta / d + crpix0[1]
    h, w = arr.shape
    x0, x1 = max(0, int(np.floor(u.min())) - margin), min(w, int(np.ceil(u.max())) + margin + 1)
    y0, y1 = max(0, int(np.floor(v.min())) - margin), min(h, int(np.ceil(v.max())) + margin + 1)
    if x1 <= x0 or y1 <= y0:
        return None
    tr = 100 / b
    spec = {"crval": [meta["ra_ref"], meta["dec_ref"]], "crpix0": [crpix0[0] - x0, crpix0[1] - y0],
            "cdelt": cdelt, "pc": meta["rotation_matrix"],
            "core": [tr - x0, w - 1 - tr - x0, tr - y0, h - 1 - tr - y0]}
    return np.ascontiguousarray(arr[y0:y1, x0:x1]), spec


def render_tile(cfg: Config, man: Manifest, layer: str, order: int, npix: int,
                sem: threading.Semaphore | None = None) -> tuple[bytes | None, dict]:
    """WebP bytes of one tile (None if the tile has no local data) and info. The field values
    are computed (if needed) before `sem` is taken, so a slow field does not hold a slot."""
    t0 = time.time()
    profile, filters = parse_layer(layer)
    if order < ORDER_MIN or order > ORDER_MAX:
        return None, {"reason": f"orders {ORDER_MIN}..{ORDER_MAX} only"}
    cells = layer_cells(man, filters)
    ra, dec, rad = tile_centre_radius(order, npix)
    sel = [c for c in cells if _sep_arcmin(ra, dec, c["ra"], c["dec"]) <= rad + c["radius_arcmin"]]
    if not sel:
        return None, {"reason": "no local data"}
    if max(sum(1 for c in sel if c["f"] == f) for f in filters) > MAX_CELLS_PER_FILTER:
        return None, {"reason": f"more than {MAX_CELLS_PER_FILTER} cells per filter; zoom in"}
    ep = epoch(cells)
    regions = {}
    for c in sel:
        regions[c["region"]] = regions.get(c["region"], 0) + 1
    region = max(regions, key=regions.get)
    fv = field_values(cfg, man, layer, region, cells, ep)
    if sem is not None:
        with sem:
            return _render_tile_ready(cfg, layer, order, npix, sel, region, fv, ra, dec, t0)
    return _render_tile_ready(cfg, layer, order, npix, sel, region, fv, ra, dec, t0)


def _render_tile_ready(cfg, layer, order, npix, sel, region, fv, ra, dec, t0):
    filters = fv["filters"]
    lon, lat = tile_lonlat(order, npix)
    b = binning_for_order(order)
    arrays, spec_cells = {}, []
    for c in sel:
        r = _crop(cfg, c, b, lon, lat)
        if r is None:
            continue
        arr, sp = r
        i = len(spec_cells)
        arrays[f"cell_{i}"] = arr
        off = fv["offsets"].get(c["f"], {}).get(c["skycell"], 0.0) if c["region"] == region else 0.0
        spec_cells.append({"i": i, "filter": c["f"], "name": c["skycell"], "offset": off, **sp})
    if not spec_cells:
        return None, {"reason": "no overlap"}
    # Pixel positions as float32 offsets in a TAN plane at the tile centre (radians); the
    # daemon converts them back to RA/Dec in float64.
    xi, eta = tan_project(lon.ravel(), lat.ravel(), ra, dec)
    spec = {"tile": {"order": order, "npix": npix, "ra0": ra, "dec0": dec,
                     "scale_arcsec": pixel_size_arcsec(order)},
            "filters": filters, "cells": spec_cells, "profile": fv["profile"], "stats": fv["stats"],
            "ip": fv.get("ip"), "prm": fv.get("prm")}
    buf = io.BytesIO()
    np.savez(buf, spec=np.frombuffer(json.dumps(spec).encode(), np.uint8),
             xi=np.radians(xi / 60).astype(np.float32).reshape(TILE, TILE),
             eta=np.radians(eta / 60).astype(np.float32).reshape(TILE, TILE), **arrays)
    r = requests.post(f"{DAEMON_URL}/tile", data=buf.getvalue(), timeout=120,
                      headers={"Content-Type": "application/octet-stream"})
    if r.status_code == 204:
        return None, {"reason": "empty after resampling"}
    if r.status_code != 200:
        raise RuntimeError(f"GPU daemon {r.status_code}: {r.text[:1000]}")
    return r.content, {"cells": len(spec_cells), "region": region, "binning": b,
                       "seconds": round(time.time() - t0, 3)}


# --- layer files ---------------------------------------------------------------------

def tile_file(cfg: Config, layer: str, ep: str, order: int, npix: int) -> Path:
    return (cfg.products_dir / "hipsdyn" / layer / ep / f"Norder{order}" / f"Dir{(npix // 10000) * 10000}"
            / f"Npix{npix}.webp")


def coverage_moc(cells: list[dict], order: int = 10) -> dict:
    """MOC (JSON) of the local cells of a layer, from their polygons."""
    import astropy.units as u
    from astropy_healpix.core import lonlat_to_healpix, neighbours

    from .hips import _moc_json

    ids = set()
    nside = 1 << order
    for c in cells:
        poly = parse_s_region(c["s_region"])
        if poly is None:
            continue
        # A grid inside the polygon (corners interpolated), finer than one HEALPix cell.
        t = np.linspace(0, 1, 24)
        a, b, cc, d = poly[0], poly[1], poly[2], poly[3]
        uu, vv = np.meshgrid(t, t)
        pts = ((1 - uu)[..., None] * ((1 - vv)[..., None] * a + vv[..., None] * d)
               + uu[..., None] * ((1 - vv)[..., None] * b + vv[..., None] * cc)).reshape(-1, 2)
        ids.update(int(x) for x in lonlat_to_healpix(pts[:, 0] * u.deg, pts[:, 1] * u.deg, nside, order="nested"))
    if not ids:
        return {}
    arr = np.array(sorted(ids))
    nb = neighbours(arr, nside, order="nested").ravel()
    arr = np.unique(np.concatenate([arr, nb[nb >= 0]]))
    return _moc_json(order, arr)


def properties(cfg: Config, man: Manifest, layer: str, base_url: str) -> str:
    profile, filters = parse_layer(layer)
    cells = layer_cells(man, filters)
    if cells:
        # Initial view: the region with most cells.
        reg = {}
        for c in cells:
            reg.setdefault(c["region"], []).append(c)
        big = max(reg.values(), key=len)
        ra0 = float(np.degrees(np.arctan2(np.mean(np.sin(np.radians([c["ra"] for c in big]))),
                                          np.mean(np.cos(np.radians([c["ra"] for c in big]))))) % 360)
        dec0 = float(np.mean([c["dec"] for c in big]))
    else:
        ra0, dec0 = 0.0, 0.0
    lines = {
        "creator_did": f"ivo://roman-pipeline/hipsdyn/{layer}",
        "obs_title": f"Roman WFI {'/'.join(filters)} ({profile}), dynamic",
        "obs_description": "Rendered on demand from the local L3 skycells (roman_pipeline.tiles)",
        "dataproduct_type": "image",
        "hips_version": "1.4",
        "hips_release_date": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime()),
        "hips_status": "private master unclonable",
        "hips_frame": "equatorial",
        "hips_order": str(ORDER_MAX),
        "hips_order_min": str(ORDER_MIN),
        "hips_tile_width": str(TILE),
        "hips_tile_format": "webp",
        "hips_pixel_scale": f"{pixel_size_arcsec(ORDER_MAX) / 3600:.6e}",
        "hips_initial_ra": f"{ra0:.5f}",
        "hips_initial_dec": f"{dec0:.5f}",
        "hips_initial_fov": "0.5",
        "hips_service_url": f"{base_url}/hips/{layer}",
        "obs_regime": "Infrared",
        "em_min": "5.8e-7", "em_max": "2.3e-6",
    }
    return "".join(f"{k:<20} = {v}\n" for k, v in lines.items())
