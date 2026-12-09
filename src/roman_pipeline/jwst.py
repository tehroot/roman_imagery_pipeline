"""JWST L3 imaging for a skybox: the same box and the same output grid as Roman.

A JWST skybox request (BoxRequest.telescope = "jwst") goes through the same
GPU render daemon and the same profiles as a Roman request. Only the data
selection and the data read differ:

1. MAST CAOM search (astroquery Observations): obs_collection JWST,
   calib_level 3, dataproduct_type image, intentType science, instruments
   NIRCAM/IMAGE, MIRI/IMAGE, NIRISS/IMAGE. The rows go to the table
   jwst_products; a search circle is reused for QUERY_TTL_S.
2. One product per observation: <obs_id>_i2d.fits (resampled mosaic, SCI in
   MJy/sr, TAN WCS, NaN where there is no data).
3. Per filter, the products that overlap the box are chosen greedily by
   exposure time until the box is covered (MAX_PRODUCTS_PER_FILTER). The
   daemon gets them shallowest first, so the deepest product wins where
   products overlap.
4. Read: a product of at most WHOLE_FILE_MAX bytes downloads whole (kept in
   <root>/jwst/files/). A larger product (NIRCam mosaics are up to 31 GB) is
   read with HTTP range requests: only the SCI rows (or row segments) of the
   box. The binned cutout is kept in <root>/jwst/cutouts/ (LRU, CUTOUT_CACHE_GB).

Measured 2026-12-09 from the C240: CAOM cone search 16 s; MAST answers range
requests (206); one 64 MB range 92 MB/s; 256 row segments of 16 KB in 1.1 s
with 8 threads; 32 threads gave HTTP 429 (rate limit). Data rights: only
PUBLIC rows are used; EXCLUSIVE_ACCESS rows are counted, not read.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import requests

from .config import Config
from .manifest import Manifest

log = logging.getLogger(__name__)

DL_URL = "https://mast.stsci.edu/api/v0.1/Download/file?uri=mast:JWST/product/{}"
INSTRUMENTS = ("NIRCAM/IMAGE", "MIRI/IMAGE", "NIRISS/IMAGE")
QUERY_TTL_S = 7 * 86400
WHOLE_FILE_MAX = 1.5e9          # bytes; larger products are read by range requests
MAX_PRODUCTS_PER_FILTER = 12
CUTOUT_CACHE_GB = 100.0
HTTP_THREADS = 6                 # 32 gave HTTP 429 from MAST
RANGE_CHUNK = 32 << 20           # bytes per range request in band mode
ALIGN_BINNED_PX = 512            # cutout bounds snap to this grid (binned px) for cache reuse
WHT_FRAC = 0.3                   # mask SCI where WHT < WHT_FRAC x the product's median WHT
LAYOUT_VERSION = 2               # layout_json from an older version is read again
CUTOUT_VERSION = "v2"            # cutouts with the WHT mask
FILTER_RE = re.compile(r"^F\d{3,4}(W2|W|M|N|LP)$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jwst_products (
    filename      TEXT PRIMARY KEY,      -- <obs_id>_i2d.fits
    obs_id        TEXT,
    proposal_id   INTEGER,
    instrument    TEXT,                  -- NIRCAM/IMAGE, MIRI/IMAGE, NIRISS/IMAGE
    filter        TEXT,                  -- effective filter, e.g. F444W, F162M
    ra            REAL,
    dec           REAL,
    s_region      TEXT,
    t_exptime     REAL,
    t_obs_release REAL,                  -- MJD
    data_rights   TEXT,                  -- PUBLIC, EXCLUSIVE_ACCESS
    target        TEXT,
    size          INTEGER,               -- bytes (HTTP HEAD); -1 = no such product
    layout_json   TEXT,                  -- SCI data offset, shape, TAN WCS
    local_path    TEXT,                  -- whole-file download
    queried_at    REAL
);
CREATE INDEX IF NOT EXISTS jwst_products_dec ON jwst_products(dec);
CREATE TABLE IF NOT EXISTS jwst_queries (
    ra REAL, dec REAL, radius_arcmin REAL, n INTEGER, queried_at REAL
);
"""

_FILE_LOCKS: dict[str, threading.Lock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def file_lock(name: str) -> threading.Lock:
    """One lock per file name: two jobs never write the same file at the same time."""
    with _FILE_LOCKS_GUARD:
        return _FILE_LOCKS.setdefault(name, threading.Lock())


def ensure_schema(man: Manifest) -> None:
    man.db.executescript(SCHEMA)


def effective_filter(obs_id: str) -> str | None:
    """jw01727-o099_t093_nircam_clear-f277w -> F277W; f405n-f444w -> F405N; f150w2-f162m -> F162M.

    The narrowest element sets the band: N before M before W/W2/LP. Other elements
    (grisms, weak lenses, coronagraph masks) give None: not a plain image.
    """
    part = obs_id.rsplit("_", 1)[-1]
    toks = [t.upper() for t in part.split("-") if t.lower() != "clear"]
    if not toks or not all(FILTER_RE.match(t) for t in toks):
        return None
    rank = {"N": 0, "M": 1, "W2": 2, "LP": 2, "W": 3}
    return min(toks, key=lambda t: rank[FILTER_RE.match(t).group(1)])


# --- MAST search ---------------------------------------------------------------

def _covered_by_query(man: Manifest, ra: float, dec: float, radius_arcmin: float) -> bool:
    rows = man.db.execute("SELECT ra, dec, radius_arcmin FROM jwst_queries WHERE queried_at > ? AND "
                          "dec BETWEEN ? AND ?", [time.time() - QUERY_TTL_S, dec - 2, dec + 2]).fetchall()
    for r in rows:
        if _sep_arcmin(ra, dec, r[0], r[1]) + radius_arcmin <= r[2]:
            return True
    return False


def _sep_arcmin(ra1, dec1, ra2, dec2) -> float:
    r1, d1, r2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c)))) * 60


def query(man: Manifest, ra: float, dec: float, radius_arcmin: float, force: bool = False) -> dict:
    """CAOM cone search for JWST L3 images; store the rows in jwst_products."""
    ensure_schema(man)
    if not force and _covered_by_query(man, ra, dec, radius_arcmin):
        return {"cached": True}
    import astropy.units as u
    from astropy.coordinates import SkyCoord
    from astroquery.mast import Observations

    t0 = time.time()
    t = Observations.query_criteria(coordinates=SkyCoord(ra * u.deg, dec * u.deg), radius=radius_arcmin * u.arcmin,
                                    obs_collection="JWST", calib_level=3, dataproduct_type="image",
                                    intentType="science")
    rows, skipped = [], 0
    now = time.time()
    for r in t:
        inst = str(r["instrument_name"]).upper()
        obs_id = str(r["obs_id"])
        filt = effective_filter(obs_id)
        if inst not in INSTRUMENTS or filt is None:
            skipped += 1
            continue

        def num(c):
            try:
                v = float(r[c])
                return v if math.isfinite(v) else None
            except (TypeError, ValueError):
                return None

        rows.append((f"{obs_id}_i2d.fits", obs_id, int(r["proposal_id"]) if str(r["proposal_id"]).isdigit() else None,
                     inst, filt, num("s_ra"), num("s_dec"), str(r["s_region"]), num("t_exptime"),
                     num("t_obs_release"), str(r["dataRights"]).upper(), str(r["target_name"]), now))
    with man.tx():
        # Keep size, layout and local_path of known products: they do not change.
        man.db.executemany(
            "INSERT INTO jwst_products (filename, obs_id, proposal_id, instrument, filter, ra, dec, s_region, "
            "t_exptime, t_obs_release, data_rights, target, queried_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(filename) DO UPDATE SET s_region=excluded.s_region, t_exptime=excluded.t_exptime, "
            "t_obs_release=excluded.t_obs_release, data_rights=excluded.data_rights, queried_at=excluded.queried_at",
            rows)
        man.db.execute("INSERT INTO jwst_queries VALUES (?,?,?,?,?)", [ra, dec, radius_arcmin, len(rows), now])
    return {"cached": False, "rows": len(rows), "skipped_not_plain_image": skipped, "seconds": round(time.time() - t0, 1)}


# --- selection -------------------------------------------------------------------

def _box_samples(req, n: int | None = None):
    """Sample points of the box in its own tangent plane (arcmin). About 6" apart (24 to 256
    per side): a coarser grid misses a small field (a MIRI image is about 1.2' x 1.9') in a
    large box."""
    hw, hh = req.width_arcmin / 2, req.height_arcmin / 2
    if n is None:
        n = int(np.clip(np.ceil(max(req.width_arcmin, req.height_arcmin) / 0.1), 24, 256))
    g = (np.arange(n) + 0.5) / n * 2 - 1
    xx, yy = np.meshgrid(g * hw, g * hh)
    return np.column_stack([xx.ravel(), yy.ravel()])


def _covers(poly, req, pts) -> np.ndarray:
    from matplotlib.path import Path as MPath

    from .skybox import tan_project

    xi, eta = tan_project(poly[:, 0], poly[:, 1], req.ra, req.dec)
    if not np.all(np.isfinite(xi)):
        return np.zeros(len(pts), bool)
    return MPath(np.column_stack([xi, eta])).contains_points(pts)


def candidates(man: Manifest, req) -> dict:
    """All JWST products in jwst_products that overlap the box, grouped by filter."""
    from .skybox import overlaps_box, parse_s_region

    ensure_schema(man)
    rad = math.hypot(req.width_arcmin, req.height_arcmin) / 2 / 60 + 0.5
    w, p = ["dec BETWEEN ? AND ?", "(size IS NULL OR size >= 0)"], [req.dec - rad, req.dec + rad]
    if req.program is not None:
        w.append("proposal_id=?")
        p.append(req.program)
    out: dict[str, list] = {}
    excl = 0
    mjd_now = time.time() / 86400 + 40587.0
    for r in man.db.execute("SELECT * FROM jwst_products WHERE " + " AND ".join(w), p):
        poly = parse_s_region(r["s_region"])
        if poly is None or not overlaps_box(poly, req):
            continue
        if r["data_rights"] != "PUBLIC" or (r["t_obs_release"] or 0) > mjd_now:
            excl += 1
            continue
        d = dict(r)
        d["_poly"] = poly
        out.setdefault(r["filter"], []).append(d)
    return {"by_filter": out, "exclusive_access": excl}


def choose_products(req, rows: list) -> tuple[list, float]:
    """Greedy cover of the box: deepest first; returns (shallowest-first list, covered fraction)."""
    pts = _box_samples(req)
    covered = np.zeros(len(pts), bool)
    chosen = []
    for r in sorted(rows, key=lambda r: -(r["t_exptime"] or 0)):
        m = _covers(r["_poly"], req, pts)
        new = int((m & ~covered).sum())
        # Skip a product that adds nothing, or little that is mostly coverage we have already.
        # A small product that is mostly new is kept, also when it is a small part of the box.
        if new == 0 or (new < 0.005 * len(pts) and new < 0.5 * m.sum()):
            continue
        chosen.append(r)
        covered |= m
        if covered.all() or len(chosen) >= MAX_PRODUCTS_PER_FILTER:
            break
    return chosen[::-1], float(covered.mean())


def auto_filters(cover: dict[str, float]) -> tuple[str, ...]:
    """Three filters (red, green, blue) from the filters that cover the box, or one.

    Candidates cover at least half of the best coverage. Broad filters (W, W2) are
    preferred when there are 3; near-infrared (< 5 um) is preferred over MIRI when
    there are 3, because PSF matching to a MIRI band blurs the NIRCam bands.
    """
    from .profile_core import FILTER_WL

    cover = {f: c for f, c in cover.items() if c > 0}
    if not cover:
        return ()
    best = max(cover.values())
    cand = [f for f, c in cover.items() if c >= 0.5 * best and f in FILTER_WL]
    for pref in (lambda f: FILTER_WL[f] < 5 and f.endswith(("W", "W2")), lambda f: FILTER_WL[f] < 5,
                 lambda f: f.endswith(("W", "W2"))):
        sub = [f for f in cand if pref(f)]
        if len(sub) >= 3:
            cand = sub
            break
    cand.sort(key=lambda f: FILTER_WL[f])
    if len(cand) < 3:
        # One band: the filter with the best coverage (the longer wavelength on a tie).
        return (max(cand, key=lambda f: (cover[f], FILTER_WL[f])),) if cand else ()
    lo, hi = cand[0], cand[-1]
    mid_wl = math.sqrt(FILTER_WL[lo] * FILTER_WL[hi])
    mid = min(cand[1:-1], key=lambda f: abs(math.log(FILTER_WL[f] / mid_wl)))
    return (hi, mid, lo)


# --- remote FITS reads --------------------------------------------------------------

class Reader:
    """Byte reads from a local file or from MAST by HTTP range requests."""

    def __init__(self, filename: str, local: str | None = None):
        self.filename, self.local = filename, local
        self.url = DL_URL.format(filename)
        self._tls = threading.local()
        self.bytes_read = 0
        self.requests = 0

    def _session(self) -> requests.Session:
        if not hasattr(self._tls, "s"):
            self._tls.s = requests.Session()
        return self._tls.s

    def read(self, off: int, n: int) -> bytes:
        if self.local:
            with open(self.local, "rb") as fh:
                return os.pread(fh.fileno(), n, off)
        last = None
        for attempt in range(8):
            try:
                r = self._session().get(self.url, headers={"Range": f"bytes={off}-{off + n - 1}"}, timeout=(20, 180))
                if r.status_code == 206 and len(r.content) == n:
                    self.bytes_read += n
                    self.requests += 1
                    return r.content
                if r.status_code in (429, 500, 502, 503, 504):
                    wait = float(r.headers.get("Retry-After") or min(30, 1.5 ** attempt))
                    last = f"HTTP {r.status_code}"
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"{self.filename}: range read HTTP {r.status_code}, {len(r.content)} bytes")
            except requests.RequestException as e:
                last = str(e)
                time.sleep(min(30, 1.5 ** attempt))
        raise RuntimeError(f"{self.filename}: range read failed: {last}")


def product_size(filename: str) -> int:
    r = requests.head(DL_URL.format(filename), timeout=30, allow_redirects=True)
    if r.status_code == 404:
        return -1
    r.raise_for_status()
    return int(r.headers["Content-Length"])


def read_layout(reader: Reader) -> dict:
    """Walk the HDU headers: SCI data offset, shape and TAN WCS; WHT data offset."""
    from astropy.io.fits import Header
    from astropy.wcs import WCS

    off = 0
    lay: dict = {}
    for _ in range(12):
        blk = b""
        while True:
            blk += reader.read(off + len(blk), 2880 * 4)
            cards = [blk[j:j + 80] for j in range(0, len(blk) - 79, 80)]
            ends = [i for i, c in enumerate(cards) if c[:8] == b"END     "]
            if ends:
                break
        hlen = ((ends[0] + 1) * 80 + 2879) // 2880 * 2880
        h = Header.fromstring(blk[:hlen].decode("ascii"))
        naxis = [int(h.get(f"NAXIS{k}", 0)) for k in range(1, int(h.get("NAXIS", 0)) + 1)]
        nbytes = abs(int(h.get("BITPIX", 8))) // 8 * (math.prod(naxis) if naxis else 0)
        ext = h.get("EXTNAME")
        if ext == "SCI":
            if int(h["BITPIX"]) != -32 or len(naxis) != 2:
                raise RuntimeError(f"{reader.filename}: SCI is BITPIX {h['BITPIX']} NAXIS {naxis}")
            w = WCS(h)
            if w.sip is not None or not all(c.endswith("TAN") for c in w.wcs.ctype):
                raise RuntimeError(f"{reader.filename}: SCI WCS is not plain TAN ({w.wcs.ctype})")
            cd = w.pixel_scale_matrix  # deg/px, includes PC and CDELT
            lay = {"v": LAYOUT_VERSION, "sci_off": off + hlen, "W": naxis[0], "H": naxis[1],
                   "crval": [float(v) for v in w.wcs.crval],
                   "crpix0": [float(w.wcs.crpix[0]) - 1, float(w.wcs.crpix[1]) - 1],
                   "cd": [[float(cd[0, 0]), float(cd[0, 1])], [float(cd[1, 0]), float(cd[1, 1])]],
                   "bunit": h.get("BUNIT"), "pixar_a2": h.get("PIXAR_A2"), "wht_off": None}
        elif ext == "WHT" and lay and int(h.get("BITPIX", 0)) == -32 and naxis == [lay["W"], lay["H"]]:
            lay["wht_off"] = off + hlen
            return lay
        off += hlen + (nbytes + 2879) // 2880 * 2880
    if lay:
        return lay  # no WHT: SCI only (no weight mask)
    raise RuntimeError(f"{reader.filename}: no SCI extension in the first 12 HDUs")


def wht_reference(reader: Reader, lay: dict, nrows: int = 48) -> float | None:
    """Median of the positive WHT values in nrows rows spread over the product."""
    if not lay.get("wht_off"):
        return None
    W, H = lay["W"], lay["H"]
    ys = sorted({int(round(y)) for y in np.linspace(0, H - 1, nrows + 2)[1:-1]})

    def one(y):
        v = np.frombuffer(reader.read(lay["wht_off"] + y * W * 4, W * 4), ">f4")
        return v[np.isfinite(v) & (v > 0)]

    with ThreadPoolExecutor(1 if reader.local else 4) as ex:
        v = np.concatenate(list(ex.map(one, ys)))
    return float(np.median(v)) if v.size else None


def mask_low_weight(sci: np.ndarray, wht: np.ndarray, wht_ref: float) -> np.ndarray:
    """NaN where the weight is below WHT_FRAC of the product's median weight.

    The edges of a mosaic (few dithers) have a noise several times that of the
    centre. Without the mask they show as coloured rectangles, and they hide a
    deeper product of the same filter under them in the combination.
    """
    return np.where(wht >= WHT_FRAC * wht_ref, sci, np.float32(np.nan)).astype(np.float32)


def _tan_params(lay: dict) -> tuple[float, list]:
    cd = np.array(lay["cd"])
    cdelt = math.sqrt(abs(np.linalg.det(cd)))
    return cdelt, (cd / cdelt).tolist()


def _bin_block(a: np.ndarray, b: int) -> np.ndarray:
    from .imaging import bin_image

    if b == 1:
        return a.astype(np.float32)
    ny, nx = -(-a.shape[0] // b) * b, -(-a.shape[1] // b) * b
    if (ny, nx) != a.shape:
        p = np.full((ny, nx), np.nan, np.float32)
        p[:a.shape[0], :a.shape[1]] = a
        a = p
    return bin_image(a.astype(np.float32), b)


def read_cutout(reader: Reader, lay: dict, x0: int, x1: int, y0: int, y1: int, b: int) -> tuple[np.ndarray, dict]:
    """SCI[y0:y1, x0:x1] binned by b (x0, y0 on the b grid). Chooses full-row bands or row segments."""
    W = lay["W"]
    nrow = y1 - y0
    # Time model from the C240 measurements: 92 MB/s per stream; ~4 ms per small request at 6-8 threads.
    t_band = nrow * W * 4 / 92e6 / min(HTTP_THREADS, 4) * 1.5
    t_rows = nrow * 0.006 + nrow * (x1 - x0) * 4 / 92e6
    mode = "band" if (reader.local or t_band <= t_rows) else "rows"
    rows_per = max(b, (RANGE_CHUNK // (W * 4)) // b * b) if mode == "band" else b * max(1, 64 // b)
    starts = list(range(y0, y1, rows_per))

    exts = ["sci_off"] + (["wht_off"] if lay.get("wht_off") and lay.get("wht_ref") else [])

    def get(ext: str, ys: int, ye: int) -> np.ndarray:
        if mode == "band":
            raw = reader.read(lay[ext] + ys * W * 4, (ye - ys) * W * 4)
            return np.frombuffer(raw, ">f4").reshape(ye - ys, W)[:, x0:x1]
        a = np.empty((ye - ys, x1 - x0), np.float32)
        for k, y in enumerate(range(ys, ye)):
            a[k] = np.frombuffer(reader.read(lay[ext] + (y * W + x0) * 4, (x1 - x0) * 4), ">f4")
        return a

    def one(ys: int) -> np.ndarray:
        ye = min(y1, ys + rows_per)
        a = get("sci_off", ys, ye)
        if len(exts) == 2:
            a = mask_low_weight(a, get("wht_off", ys, ye), lay["wht_ref"])
        return _bin_block(a, b)

    t0 = time.time()
    with ThreadPoolExecutor(1 if reader.local else (4 if mode == "band" else HTTP_THREADS)) as ex:
        parts = list(ex.map(one, starts))
    out = np.vstack(parts) if parts else np.empty((0, 0), np.float32)
    return out, {"mode": mode, "seconds": round(time.time() - t0, 2), "mb": round(reader.bytes_read / 1e6, 1),
                 "requests": reader.requests}


# --- cache and preparation ---------------------------------------------------------

def _prune_cutouts(root: Path) -> None:
    files = [(p.stat().st_mtime, p.stat().st_size, p) for p in root.rglob("*.npy")]
    total = sum(s for _, s, _ in files)
    for _, s, p in sorted(files):
        if total <= CUTOUT_CACHE_GB * 1e9:
            break
        p.unlink(missing_ok=True)
        p.with_suffix(".json").unlink(missing_ok=True)
        total -= s


def _bounds(req, lay: dict, b: int) -> tuple[int, int, int, int] | None:
    from .skybox import box_in_cell

    cdelt, pc = _tan_params(lay)
    bb = box_in_cell(req, lay["crval"], lay["crpix0"], cdelt, pc, (lay["H"], lay["W"]), margin=4 * b)
    if bb is None:
        return None
    g = ALIGN_BINNED_PX * b
    x0, x1, y0, y1 = bb
    return (x0 // g * g, min(lay["W"], -(-x1 // g) * g), y0 // g * g, min(lay["H"], -(-y1 // g) * g))


def ensure_meta(cfg: Config, man: Manifest, r: dict) -> dict | None:
    """Size and SCI layout of one product (two small requests, stored in the table)."""
    if r.get("size") is None:
        r["size"] = product_size(r["filename"])
        man.db.execute("UPDATE jwst_products SET size=? WHERE filename=?", [r["size"], r["filename"]])
    if r["size"] < 0:
        return None
    lay = json.loads(r["layout_json"]) if r.get("layout_json") else {}
    if lay.get("v") != LAYOUT_VERSION:
        rd = Reader(r["filename"], r.get("local_path") if r.get("local_path") and Path(r["local_path"]).exists()
                    else None)
        lay = read_layout(rd)
        lay["wht_ref"] = wht_reference(rd, lay)
        r["layout_json"] = json.dumps(lay)
        man.db.execute("UPDATE jwst_products SET layout_json=? WHERE filename=?", [r["layout_json"], r["filename"]])
    return lay


def binning_for(out_scale_arcsec: float, native_arcsec: float) -> int:
    """Largest block size that keeps the binned pixel at or below the output pixel."""
    return max(1, min(32, int(math.floor(out_scale_arcsec / native_arcsec + 1e-6))))


def plan(cfg: Config, man: Manifest, req, rows: list) -> list[dict]:
    """For each chosen product: binning, bounds, cache state and bytes to transfer."""
    out = []
    for r in rows:
        lay = ensure_meta(cfg, man, r)
        if lay is None:
            continue
        cdelt, pc = _tan_params(lay)
        b = binning_for(req.scale_arcsec, cdelt * 3600)
        bnd = _bounds(req, lay, b)
        if bnd is None:
            continue
        x0, x1, y0, y1 = bnd
        whole = r["size"] <= WHOLE_FILE_MAX
        local = bool(r.get("local_path")) and Path(r["local_path"]).exists()
        cdir = cfg.root / "jwst" / "cutouts" / CUTOUT_VERSION / f"b{b}" / r["filename"].removesuffix(".fits")
        hit = None
        if not local and cdir.exists():
            for js in cdir.glob("*.json"):
                m = json.loads(js.read_text())
                bx0, bx1, by0, by1 = m["bounds"]
                if bx0 <= x0 and bx1 >= x1 and by0 <= y0 and by1 >= y1 and js.with_suffix(".npy").exists():
                    hit = (js.with_suffix(".npy"), m["bounds"])
                    break
        if local or hit:
            transfer = 0
        elif whole:
            transfer = r["size"]
        else:
            # Upper bound (band mode): SCI rows, plus the same WHT rows.
            transfer = (y1 - y0) * lay["W"] * 4 * (2 if lay.get("wht_off") and lay.get("wht_ref") else 1)
        out.append({"row": r, "layout": lay, "b": b, "bounds": bnd, "whole": whole, "local": local, "hit": hit,
                    "cache_dir": cdir, "transfer": transfer, "cdelt": cdelt, "pc": pc})
    return out


def load_planned(cfg: Config, man: Manifest, it: dict) -> tuple[np.ndarray, dict]:
    """The binned cutout of one planned product (download or range read if needed)."""
    from .fetch import _download

    r, lay, b = it["row"], it["layout"], it["b"]
    x0, x1, y0, y1 = it["bounds"]
    if it["hit"]:
        npy, (bx0, bx1, by0, by1) = it["hit"]
        os.utime(npy)
        a = np.load(npy, mmap_mode="r")
        sx, sy = (x0 - bx0) // b, (y0 - by0) // b
        return np.ascontiguousarray(a[sy:sy + -(-(y1 - y0) // b), sx:sx + -(-(x1 - x0) // b)]), {"source": "cutout-cache"}
    with file_lock(r["filename"]):
        info = {}
        if it["whole"] and not it["local"]:
            dest = cfg.root / "jwst" / "files" / f"{r['proposal_id'] or 0:05d}" / r["filename"]
            if not dest.exists():
                t0 = time.time()
                _download(DL_URL.format(r["filename"]), dest, r["size"])
                info["download_s"] = round(time.time() - t0, 1)
            r["local_path"] = str(dest)
            man.db.execute("UPDATE jwst_products SET local_path=? WHERE filename=?", [str(dest), r["filename"]])
        if r.get("local_path") and Path(r["local_path"]).exists():
            mm = np.memmap(r["local_path"], ">f4", "r", offset=lay["sci_off"], shape=(lay["H"], lay["W"]))
            a = np.asarray(mm[y0:y1, x0:x1], np.float32)
            if lay.get("wht_off") and lay.get("wht_ref"):
                mw = np.memmap(r["local_path"], ">f4", "r", offset=lay["wht_off"], shape=(lay["H"], lay["W"]))
                a = mask_low_weight(a, np.asarray(mw[y0:y1, x0:x1]), lay["wht_ref"])
                del mw
            a = _bin_block(a, b)
            del mm
            return a, {**info, "source": "file"}
        a, rinfo = read_cutout(Reader(r["filename"]), lay, x0, x1, y0, y1, b)
        it["cache_dir"].mkdir(parents=True, exist_ok=True)
        stem = it["cache_dir"] / f"{x0}_{x1}_{y0}_{y1}"
        tmp = stem.with_suffix(".npy.tmp")
        with open(tmp, "wb") as fh:
            np.save(fh, a.astype(np.float16))
        os.replace(tmp, stem.with_suffix(".npy"))
        stem.with_suffix(".json").write_text(json.dumps({"bounds": [x0, x1, y0, y1], "b": b, "filename": r["filename"],
                                                         "created": time.time()}))
        _prune_cutouts(cfg.root / "jwst" / "cutouts")
        return a, {**rinfo, "source": "range"}


def _subtract_pedestal(a: np.ndarray, min_pix: int = 2000) -> tuple[np.ndarray, float | None]:
    """Subtract the sigma-clipped sky median of one product cutout.

    JWST i2d mosaics keep different sky pedestals (skymatch works inside one
    observation only). Without this step, products of one filter show as
    rectangular blocks of a different level. The daemon then matches the
    remaining offsets in the overlaps. A cutout with few sky pixels keeps its level.
    """
    v = a[np.isfinite(a)].astype(np.float32)
    if v.size < min_pix:
        return a, None
    if v.size > 1_000_000:
        v = v[np.random.default_rng(0).integers(0, v.size, 1_000_000)]
    for _ in range(5):
        med, sd = np.median(v), np.std(v)
        v = v[np.abs(v - med) <= 3 * sd]
    sky = float(np.median(v))
    return (a.astype(np.float32) - sky).astype(a.dtype), round(sky, 6)


def _crop_to_box(req, a: np.ndarray, c: dict) -> tuple[np.ndarray, dict]:
    """Cut a binned cutout (cache-aligned, so larger than the box) to the box plus a margin."""
    from .skybox import box_in_cell

    bb = box_in_cell(req, c["crval"], c["crpix0"], c["cdelt"], c["pc"], a.shape, margin=4)
    if bb is None:
        return a, c
    x0, x1, y0, y1 = bb
    return (np.ascontiguousarray(a[y0:y1, x0:x1]),
            {**c, "crpix0": [c["crpix0"][0] - x0, c["crpix0"][1] - y0]})


def spec_cell(i: int, filt: str, it: dict) -> dict:
    lay, b = it["layout"], it["b"]
    x0, _, y0, _ = it["bounds"]
    # Binned pixel j has its centre at full-resolution x0 + b*j + (b-1)/2 (0-based).
    crpix0 = [(lay["crpix0"][0] - x0 - (b - 1) / 2) / b, (lay["crpix0"][1] - y0 - (b - 1) / 2) / b]
    return {"i": i, "filter": filt, "name": it["row"]["obs_id"], "crval": lay["crval"], "crpix0": crpix0,
            "cdelt": it["cdelt"] * b, "pc": it["pc"]}


# --- the skybox entry points ---------------------------------------------------------

def select(cfg: Config, man: Manifest, req, prog, max_gb: float | None = None) -> dict:
    """MAST search (if fetch), filter choice, product choice and read plan for a box.

    Returns {"filters", "plans": {filter: [plan items]}, "info"}. The filters are the
    request filters, or an automatic choice when the request has none.
    """
    from .skybox import MAX_FETCH_GB

    max_gb = MAX_FETCH_GB if max_gb is None else max_gb
    ensure_schema(man)
    info: dict = {}
    radius = math.hypot(req.width_arcmin, req.height_arcmin) / 2 + 1.0
    if req.fetch:
        prog.set("mast_search", f"JWST L3 images, radius {radius:.1f} arcmin")
        info["query"] = query(man, req.ra, req.dec, max(radius, 3.0))
    c = candidates(man, req)
    info["exclusive_access_products"] = c["exclusive_access"]
    chosen, cover = {}, {}
    for f, rows in c["by_filter"].items():
        chosen[f], cover[f] = choose_products(req, rows)
    info["available"] = {f: {"products": len(c["by_filter"][f]), "chosen": len(chosen[f]),
                             "coverage": round(cover[f], 3)} for f in sorted(cover)}
    filters = tuple(req.filters) if req.filters else auto_filters(cover)
    info["filters_auto"] = not req.filters
    plans = {}
    if filters:
        prog.set("plan", f"{sum(len(chosen.get(f, [])) for f in filters)} JWST products in {', '.join(filters)}")
    for f in filters:
        plans[f] = plan(cfg, man, req, chosen.get(f, []))
    transfer = sum(it["transfer"] for v in plans.values() for it in v)
    if not req.fetch:
        plans = {f: [it for it in v if it["transfer"] == 0] for f, v in plans.items()}
        transfer = 0
    elif transfer > max_gb * 1e9:
        raise ValueError(f"this JWST box needs up to {transfer / 1e9:.1f} GB from MAST; the limit per request is "
                         f"{max_gb:.0f} GB. Use a smaller box, a coarser scale, or fewer filters.")
    info["transfer_gb_max"] = round(transfer / 1e9, 2)
    return {"filters": filters, "plans": plans, "info": info, "req": req}


def load(cfg: Config, man: Manifest, sel: dict, prog, pedestals: dict | None = None) -> tuple[dict, list, dict]:
    """Read the planned cutouts; return the daemon arrays, the spec cells and the read log."""
    items = [(f, it) for f in sel["filters"] for it in sel["plans"].get(f, [])]
    prog.set("read", f"{len(items)} JWST cutouts")
    arrays, cells, reads = {}, [], {}
    # Products are read one after the other: each range read already uses 4-6 connections.
    for i, (f, it) in enumerate(items):
        a, rinfo = load_planned(cfg, man, it)
        c = spec_cell(i, f, it)
        a, c = _crop_to_box(sel["req"], a, c)
        fn = it["row"]["filename"]
        if pedestals is not None and fn in pedestals:  # export blocks: the pedestal of the whole region
            sky = pedestals[fn]
            a = (a.astype(np.float32) - (sky or 0.0)).astype(a.dtype)
        else:
            a, sky = _subtract_pedestal(a)
        arrays[f"cell_{i}"] = a.astype(np.float16)   # as the Roman cells: half the upload to big-dumb
        cells.append(c)
        reads[it["row"]["filename"]] = {**rinfo, "binning": it["b"], "shape": list(a.shape), "pedestal": sky}
        prog.set("read", f"{i + 1}/{len(items)} JWST cutouts")
    return arrays, cells, reads
