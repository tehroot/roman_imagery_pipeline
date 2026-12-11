"""Skybox: render an RA/Dec box from L3 skycells on demand.

Flow for one request (box centre, size, pixel scale, filters):
1. Select the skycells whose footprint (s_region in the manifest) overlaps
   the box, for each filter.
2. If a filter has no local skycell there and `fetch` is on, search MAST
   for skycells around the box, register them and download their _coadd.
3. Bin each skycell to the output scale (cache: <root>/cache/binned<b>/).
4. Send the binned cells and their TAN parameters to the GPU render daemon
   on big-dumb (ssh tunnel, 127.0.0.1:8771).
5. Write <root>/products/skybox/<key>.png (RGBA; alpha = coverage) and
   <key>.json (WCS, corners, timing). The key is a hash of the request and
   of the input files, so a repeated request returns the stored result.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import requests

from .config import Config
from .manifest import Manifest

log = logging.getLogger(__name__)

L3_SCALE_ARCSEC = 0.055
SKYCELL_PX = 5000
TRIM_PX = 100            # overlap border of a skycell, full-resolution px
MAX_SIDE_PX = 8192
MAX_CELLS = 400
MAX_FETCH_FILES = 60     # per request
MAX_FETCH_GB = 25.0      # per request; the tank/roman quota is 1 TB
DAEMON_URL = "http://127.0.0.1:8771"
DEFAULT_FILTERS = ("F213", "F158", "F062")
TELESCOPES = ("roman", "jwst", "mix")   # mix: each filter from its own telescope (by filter name)
BALANCES = ("flux", "noise", "photon", "white")


@dataclass
class BoxRequest:
    ra: float                      # box centre, deg
    dec: float
    width_arcmin: float = 10.0
    height_arcmin: float = 10.0
    scale_arcsec: float = 0.11     # output pixel
    filters: tuple[str, ...] | None = None   # None: DEFAULT_FILTERS for Roman, automatic for JWST
    program: int | None = None     # restrict to one program
    balance: str = "flux"
    black_sigma: float = 1.0
    q: float = 8.0
    stretch_sigma: float = 40.0
    match: bool = True
    fetch: bool = True             # download missing skycells from MAST
    profile: str | dict | None = None   # preset name or profile JSON (profile_core); overrides balance
    bands: bool = False            # also return display-ready float16 bands (for the WebGL shader)
    interp: str = "bilinear"       # or "nearest": exact coadd pixel values (no smoothing between pixels)
    telescope: str = "roman"       # "jwst": JWST L3 i2d mosaics on the same output grid (jwst.py);
                                   # "mix": Roman and JWST filters in one image, e.g. F444W,F158,F062

    def normalised(self, max_side: int = MAX_SIDE_PX) -> "BoxRequest":
        r = BoxRequest(**asdict(self))
        r.ra = float(self.ra) % 360.0
        r.telescope = (self.telescope or "roman").lower()
        if r.telescope not in TELESCOPES:
            raise ValueError(f"telescope must be one of {', '.join(TELESCOPES)}")
        if self.filters is None:  # the default of the telescope; JWST: chosen from the data
            if r.telescope == "mix":
                raise ValueError("telescope=mix needs filters, e.g. F444W,F158,F062")
            r.filters = DEFAULT_FILTERS if r.telescope == "roman" else ()
        if isinstance(r.filters, str):  # "F213,F158,F062" (POST bodies may send a comma string)
            r.filters = r.filters.split(",")
        r.filters = tuple(f.strip().upper() for f in r.filters if f.strip())
        if not (-90 <= r.dec <= 90):
            raise ValueError("dec out of range")
        if len(r.filters) not in (1, 3) and not (r.telescope == "jwst" and not r.filters):
            raise ValueError("give 1 or 3 filters" + (" (or none for JWST: automatic choice)"
                                                      if r.telescope == "jwst" else ""))
        from .profile_core import FILTER_WL, JWST_FILTER_WL

        known = (JWST_FILTER_WL if r.telescope == "jwst" else FILTER_WL if r.telescope == "mix"
                 else {k: v for k, v in FILTER_WL.items() if k not in JWST_FILTER_WL})
        bad = [f for f in r.filters if f not in known]
        if bad:
            raise ValueError(f"unknown {r.telescope.upper()} filter(s) {', '.join(bad)}")
        w = round(r.width_arcmin * 60 / r.scale_arcsec)
        h = round(r.height_arcmin * 60 / r.scale_arcsec)
        if w < 16 or h < 16 or w > max_side or h > max_side:
            raise ValueError(f"output {w} x {h} px; each side must be 16..{max_side} px")
        if r.balance not in BALANCES:
            raise ValueError(f"balance must be one of {', '.join(BALANCES)}")
        if r.interp not in ("bilinear", "nearest"):
            raise ValueError("interp must be bilinear or nearest")
        if r.profile is not None and r.filters:  # JWST automatic filters: resolved after the choice
            from .profile_core import resolve

            r.profile = resolve(r.profile, list(r.filters))
        return r

    @property
    def size_px(self) -> tuple[int, int]:
        return round(self.width_arcmin * 60 / self.scale_arcsec), round(self.height_arcmin * 60 / self.scale_arcsec)


SNAP_GRID_PX = 256      # interactive boxes: edges on whole steps of this many output pixels
SNAP_SCALE_BASE = L3_SCALE_ARCSEC   # scales snap to SNAP_SCALE_BASE * 2**(k/2)
SNAP_MAX_ABS_DEC = 85.0  # nearer the poles an RA grid degenerates: no snapping there


def snap_request(req: BoxRequest, grid_px: int = SNAP_GRID_PX, max_side: int = MAX_SIDE_PX) -> BoxRequest:
    """The grid-aligned box that contains a normalised request, for render-cache hits.

    The scale snaps to the nearest SNAP_SCALE_BASE * 2**(k/2) (at most 19 % finer or
    coarser). The box edges move outward to whole steps of grid_px output pixels: in
    declination from the equator, in right ascension from RA 0 with a step that depends
    only on the snapped centre declination, so every request in one declination band uses
    the same grid. Nearby and overlapping requests then often give the same box (same
    cache key); neighbouring sky falls into other boxes. Each side becomes a multiple of
    grid_px pixels. Returns the request unchanged near the poles or when the snapped box
    would exceed max_side. The result is normalised; the render reports its own WCS.
    """
    from dataclasses import replace

    eps = 1e-6                                                    # of a step: edges already on the grid stay
    k = round(2 * math.log2(req.scale_arcsec / SNAP_SCALE_BASE))
    s = SNAP_SCALE_BASE * 2 ** (k / 2)
    step = grid_px * s / 3600                                     # deg of declination per grid step
    jlo = math.floor((req.dec - req.height_arcmin / 120) / step + eps)
    jhi = math.ceil((req.dec + req.height_arcmin / 120) / step - eps)
    lo, hi = jlo * step, jhi * step
    dec_c = (lo + hi) / 2
    if lo < -90 or hi > 90 or abs(dec_c) > SNAP_MAX_ABS_DEC:
        return req
    cosd = math.cos(math.radians(dec_c))
    # A whole number of RA steps fits into 360 deg, so the grid is the same seen from either side of
    # RA 0 (the step differs from step / cosd by about 1e-5: far less than half a pixel per box).
    ra_step = 360.0 / max(1, round(360.0 * cosd / step))
    half_ra = req.width_arcmin / 120 / max(math.cos(math.radians(req.dec)), 1e-6)
    ilo = math.floor((req.ra - half_ra) / ra_step + eps)
    ihi = math.ceil((req.ra + half_ra) / ra_step - eps)
    ny, nx = jhi - jlo, ihi - ilo
    if ny * grid_px > max_side or nx * grid_px > max_side:
        return req
    snapped = replace(req, ra=((ilo + ihi) / 2 * ra_step) % 360, dec=dec_c, scale_arcsec=s,
                      width_arcmin=nx * ra_step * cosd * 60, height_arcmin=ny * grid_px * s / 60)
    return snapped.normalised(max_side=max_side)


@dataclass
class Progress:
    """Stage and detail of a job, and (while a measurable step runs) its counters.

    A step ("download", "partial", "bin", "blocks") counts files (coadds, skycells or blocks) and,
    for transfers, bytes; rate_bps is a moving average over RATE_WINDOW_S, and "slow" marks a
    step that has moved less than SLOW_BPS on average over the last SLOW_S. seq grows on every
    change, so a client can wait for the next one (GET /jobs/{id}?since=<seq>). Thread-safe:
    downloads run in several threads."""
    stage: str = "queued"
    detail: str = ""
    t0: float = field(default_factory=time.time)
    job: str | None = None
    seq: int = 0
    step: dict | None = field(default=None, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _samples: list = field(default_factory=list, repr=False)

    RATE_WINDOW_S = 5.0
    SLOW_S = 30.0
    SLOW_BPS = 1e6

    def set(self, stage: str, detail: str = "") -> None:
        with self._lock:
            self.stage, self.detail = stage, detail
            if self.step is not None and self.step["step"] != stage:
                self.step = None             # a new stage ends the measured step
            self.seq += 1
        log.info("skybox %s %s", stage, detail)

    def begin_step(self, step: str, files_total: int | None = None, bytes_total: int | None = None) -> None:
        now = time.time()
        with self._lock:
            self.step = {"step": step, "files_done": 0, "files_total": files_total, "bytes_done": 0,
                         "bytes_total": bytes_total, "shared_files": 0, "t": now}
            self._samples = [(now, 0)]
            self.seq += 1

    def add_bytes(self, n: int) -> None:
        """Add (or, to correct a restarted download, subtract) bytes of the running step."""
        if n == 0:
            return
        now = time.time()
        with self._lock:
            if self.step is None:
                return
            self.step["bytes_done"] += n
            self._samples.append((now, self.step["bytes_done"]))
            while len(self._samples) > 2 and now - self._samples[1][0] > self.SLOW_S:
                self._samples.pop(0)
            self.seq += 1

    def file_done(self, n: int = 1) -> None:
        with self._lock:
            if self.step is not None:
                self.step["files_done"] += n
                self.seq += 1

    def set_files(self, step: str, done: int, total: int | None) -> None:
        """Absolute file counts (binning, export blocks); starts the step if needed."""
        with self._lock:
            if self.step is None or self.step["step"] != step:
                now = time.time()
                self.step = {"step": step, "files_done": 0, "files_total": total, "bytes_done": 0,
                             "bytes_total": None, "shared_files": 0, "t": now}
                self._samples = [(now, 0)]
            self.step["files_done"], self.step["files_total"] = done, total
            self.seq += 1

    def shared(self, d: int) -> None:
        """A file that another job downloads now: this job waits for it (+1), or no longer (-1)."""
        with self._lock:
            if self.step is not None:
                self.step["shared_files"] = max(0, self.step["shared_files"] + d)
                self.seq += 1

    def snapshot(self) -> dict | None:
        """The progress object of the job view, or None while no measurable step runs."""
        now = time.time()
        with self._lock:
            if self.step is None:
                return None
            st, samples = dict(self.step), list(self._samples)
            seq = self.seq
        out = {k: st[k] for k in ("step", "files_done", "files_total") if st[k] is not None}
        if st["step"] in ("download", "partial"):
            out["bytes_done"] = st["bytes_done"]
            if st["bytes_total"]:
                out["bytes_total"] = st["bytes_total"]
            recent = [x for x in samples if now - x[0] <= self.RATE_WINDOW_S] or samples[-1:]
            t0, b0 = recent[0]
            rate = (st["bytes_done"] - b0) / max(now - t0, 1e-3) if now - t0 >= 0.5 else None
            out["rate_bps"] = None if rate is None else round(rate)
            left = (st["bytes_total"] or 0) - st["bytes_done"]
            out["eta_s"] = round(left / rate) if rate and rate > 0 and st["bytes_total"] else None
            if now - st["t"] >= self.SLOW_S:
                old = [x for x in samples if now - x[0] <= self.SLOW_S]
                ta, ba = old[0] if old else samples[0]
                out["slow"] = (st["bytes_done"] - ba) / max(now - ta, 1e-3) < self.SLOW_BPS
            else:
                out["slow"] = False
            out["shared_files"] = st["shared_files"]
        out["seq"] = seq
        return out


# --- geometry --------------------------------------------------------------

_POLY = re.compile(r"POLYGON\s+(?:ICRS\s+)?([-\d.eE\s]+)", re.I)


def parse_s_region(s: str | None) -> np.ndarray | None:
    if not s:
        return None
    m = _POLY.search(s)
    if not m:
        return None
    v = np.array(m.group(1).split(), float)
    return v.reshape(-1, 2) if v.size >= 6 and v.size % 2 == 0 else None


def tan_project(ra: np.ndarray, dec: np.ndarray, ra0: float, dec0: float) -> tuple[np.ndarray, np.ndarray]:
    """Gnomonic projection in arcmin; xi positive to the east."""
    r, d, r0, d0 = map(np.radians, (ra, dec, ra0, dec0))
    cosc = np.sin(d0) * np.sin(d) + np.cos(d0) * np.cos(d) * np.cos(r - r0)
    xi = np.cos(d) * np.sin(r - r0) / cosc
    eta = (np.cos(d0) * np.sin(d) - np.sin(d0) * np.cos(d) * np.cos(r - r0)) / cosc
    xi = np.where(cosc > 0, xi, np.inf)
    return np.degrees(xi) * 60, np.degrees(eta) * 60


def overlaps_box(poly: np.ndarray, req: BoxRequest) -> bool:
    xi, eta = tan_project(poly[:, 0], poly[:, 1], req.ra, req.dec)
    if not np.all(np.isfinite(xi)):
        return False
    hw, hh = req.width_arcmin / 2, req.height_arcmin / 2
    return xi.max() >= -hw and xi.min() <= hw and eta.max() >= -hh and eta.min() <= hh


def output_wcs(req: BoxRequest) -> dict:
    W, H = req.size_px
    s = req.scale_arcsec / 3600
    lon = lambda xi, eta: tan_inverse_deg(xi, eta, req.ra, req.dec)  # noqa: E731
    cx, cy = (W - 1) / 2, (H - 1) / 2
    # Corners in display order (PNG row 0 = north): top-left, top-right, bottom-right, bottom-left.
    corners = []
    for x, y in ((0, H - 1), (W - 1, H - 1), (W - 1, 0), (0, 0)):
        corners.append(list(lon(-(x - cx) * s, (y - cy) * s)))
    return {
        "ctype": ["RA---TAN", "DEC--TAN"], "crval": [req.ra, req.dec],
        "crpix": [cx + 1, cy + 1], "cdelt": [s, s], "pc": [[-1.0, 0.0], [0.0, 1.0]],
        "naxis": [W, H],
        "orientation": "WCS for row 0 = south (FITS). The PNG is flipped: PNG row 0 = north, east is left.",
        "corners_display_order": corners,
    }


def tan_inverse_deg(xi_deg: float, eta_deg: float, ra0: float, dec0: float) -> tuple[float, float]:
    xi, eta = math.radians(xi_deg), math.radians(eta_deg)
    r0, d0 = math.radians(ra0), math.radians(dec0)
    rho = math.hypot(xi, eta)
    c = math.atan(rho)
    dec = math.asin(math.cos(c) * math.sin(d0) + (eta * math.sin(c) * math.cos(d0) / rho if rho else 0))
    ra = r0 + math.atan2(xi * math.sin(c), rho * math.cos(d0) * math.cos(c) - eta * math.sin(d0) * math.sin(c))
    return math.degrees(ra) % 360, math.degrees(dec)


# --- data selection --------------------------------------------------------

def local_cells(man: Manifest, req: BoxRequest) -> dict[str, list]:
    """Local skycell _coadd files that overlap the box, per filter."""
    w = ["f.suffix='coadd'", "f.status='done'", "d.category='skycell'"]
    p: list = []
    w.append(f"upper(d.optical_element) IN ({','.join('?' * len(req.filters))})")
    p += list(req.filters)
    if req.program is not None:
        w.append("d.program=?")
        p.append(req.program)
    # Coarse prefilter on the dataset centre (a skycell is 4.6' on a side).
    rad = math.hypot(req.width_arcmin, req.height_arcmin) / 2 / 60 + 0.1
    w.append("d.dec BETWEEN ? AND ?")
    p += [req.dec - rad, req.dec + rad]
    rows = man.db.execute(
        "SELECT f.local_path, f.dataset, d.optical_element, d.skycell, d.s_region, d.program, d.ra, d.dec, "
        "d.exposure_time FROM files f JOIN datasets d ON d.name=f.dataset WHERE " + " AND ".join(w), p).fetchall()
    # One dataset per (footprint, filter): several programs and visits cover the same
    # skycell (the LMC calibration field has thousands), and MAST lists some footprints under
    # two names (footprints.py). Keep the deepest one; report the canonical name.
    from .footprints import aliases

    al = aliases(man)
    best: dict[tuple, dict] = {}
    for r in rows:
        poly = parse_s_region(r["s_region"])
        if poly is None or not overlaps_box(poly, req):
            continue
        sky = al.get(r["skycell"], r["skycell"])
        k = (sky, r["optical_element"].upper())
        if k not in best or (r["exposure_time"] or 0) > (best[k]["exposure_time"] or 0):
            best[k] = {**dict(r), "skycell": sky}
    out: dict[str, list] = {f: [] for f in req.filters}
    for (_, f), r in best.items():
        out[f].append(r)
    return out


def fetch_missing(cfg: Config, man: Manifest, req: BoxRequest, prog: Progress, max_files: int = MAX_FETCH_FILES,
                  max_gb: float = MAX_FETCH_GB, download: bool = True) -> dict:
    """Search MAST around the box; register and download the overlapping _coadd files.
    download=False: register only (the partial-read path reads the rows it needs); the
    result then has "datasets", the registered dataset names."""
    import astropy.units as u
    from astropy.coordinates import SkyCoord

    from . import mast
    from .fetch import fetch

    radius = math.hypot(req.width_arcmin, req.height_arcmin) / 2 + 4.0  # + skycell half-diagonal
    prog.set("mast_search", f"radius {radius:.1f} arcmin")
    m = mast._missions()
    crit = {"dataset_category": "skycell"}
    if req.program is not None:
        crit["program"] = str(req.program)
    t = m.query_region(SkyCoord(req.ra * u.deg, req.dec * u.deg), radius=radius * u.arcmin, limit=5000, **crit)
    if len(t) == 0:
        return {"mast_datasets": 0}
    t = t[[str(f).upper() in req.filters for f in t["optical_element"]]]
    keep = [i for i, r in enumerate(t) if (pg := parse_s_region(str(r["s_region"]))) is not None
            and overlaps_box(pg, req)]
    t = t[keep]
    if len(t) == 0:
        return {"mast_datasets": 0}
    # One dataset per (footprint, filter): the deepest (largest exposure_time); two MAST names of
    # one footprint count as one (footprints.py).
    from .footprints import aliases

    al = aliases(man)
    best: dict[tuple, int] = {}
    for i, r in enumerate(t):
        sky = mast.dataset_row(r)["skycell"]
        sky = al.get(sky, sky)
        k = (sky, str(r["optical_element"]).upper())
        et = float(r["exposure_time"]) if "exposure_time" in t.colnames and r["exposure_time"] else 0.0
        if k not in best or et > best[k][1]:
            best[k] = (i, et)
    n_all = len(t)
    t = t[sorted(i for i, _ in best.values())]
    prog.set("mast_register", f"{len(t)} skycell datasets ({n_all} before one-per-skycell)")
    mast.register(man, t, suffixes={"skycell": ("coadd",)})
    names = [str(n) for n in t["fileSetName"]]
    if not download:
        return {"mast_datasets": len(t), "mast_datasets_before_dedup": n_all, "datasets": names}
    q = ",".join("?" * len(names))
    where = f"f.status!='done' AND f.suffix='coadd' AND f.dataset IN ({q})"
    todo = man.files(where, names)
    gb = sum(r["size"] or 0 for r in todo) / 1e9
    if len(todo) > max_files or gb > max_gb:
        raise ValueError(f"this box needs {len(todo)} new coadds ({gb:.1f} GB) from MAST; the limit per "
                         f"request is {max_files} files and {max_gb:.0f} GB. Use a smaller box, or "
                         f"fetch=false to render only local data.")
    prog.set("download", f"{len(todo)} coadds, {gb:.1f} GB")
    res = fetch(cfg, man, where, names, prog=prog)
    return {"mast_datasets": len(t), "mast_datasets_before_dedup": n_all, "download": res, "download_gb": round(gb, 2)}


def binning_for(scale_arcsec: float) -> int:
    return max(1, min(32, int(round(scale_arcsec / L3_SCALE_ARCSEC))))


def cell_wcs(meta: dict, path: str, cache_json: Path | None = None) -> dict:
    """Add the TAN parameters to a cache entry that lacks them, and store them."""
    if "pixel_scale_ref" in meta:
        return meta
    import roman_datamodels as rdm

    from .gpu_imaging import _wcs_meta, atomic_write

    with rdm.open(path) as mdl:
        meta = {**meta, **_wcs_meta(mdl.meta.wcsinfo)}
    if cache_json is not None and cache_json.exists():
        stored = json.loads(cache_json.read_text())
        stored.update({k: meta[k] for k in ("ra_ref", "dec_ref", "pixel_scale_ref", "rotation_matrix")})
        atomic_write(cache_json, lambda fh: fh.write(json.dumps(stored).encode()))
    return meta


def box_in_cell(req: BoxRequest, crval: list, crpix0: list, cdelt_deg: float, pc: list,
                shape: tuple[int, int], margin: int = 4) -> tuple[int, int, int, int] | None:
    """Pixel bounds (x0, x1, y0, y1) of the output box inside one cell, or None."""
    hw, hh = req.width_arcmin / 120, req.height_arcmin / 120  # half sides, deg
    t = np.linspace(-1, 1, 33)
    xi = np.concatenate([t * hw, np.full(33, hw), t * hw, np.full(33, -hw)])
    eta = np.concatenate([np.full(33, -hh), t * hh, np.full(33, hh), t * hh])
    pts = [tan_inverse_deg(a, b, req.ra, req.dec) for a, b in zip(xi, eta)]
    ra = np.array([p[0] for p in pts])
    dec = np.array([p[1] for p in pts])
    cxi, ceta = tan_project(ra, dec, crval[0], crval[1])  # arcmin
    if not np.all(np.isfinite(cxi)):
        return None
    pinv = np.linalg.inv(np.array(pc, float))
    d = cdelt_deg * 60
    u = pinv[0, 0] * cxi / d + pinv[0, 1] * ceta / d + crpix0[0]
    v = pinv[1, 0] * cxi / d + pinv[1, 1] * ceta / d + crpix0[1]
    h, w = shape
    x0, x1 = max(0, int(np.floor(u.min())) - margin), min(w, int(np.ceil(u.max())) + margin + 1)
    y0, y1 = max(0, int(np.floor(v.min())) - margin), min(h, int(np.ceil(v.max())) + margin + 1)
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, x1, y0, y1


def prepare_cells(cfg: Config, cells: dict[str, list], b: int, prog: Progress,
                  req: BoxRequest) -> tuple[dict, list]:
    """Bin the cells (cached) and build the spec entries for the daemon."""
    import os
    import tempfile

    from .gpu_imaging import _load_bin
    from .pool import run_pool

    remote_jobs = [(f"{filt}__{r['skycell']}", r) for filt, rows in cells.items() for r in rows if not r.get("local_path")]
    remote, partial_info = {}, None
    if remote_jobs:
        from . import partial

        remote, partial_info, unreadable = partial.load_remote_cells(cfg, remote_jobs, b, req=req, prog=prog)
        for r in unreadable:                       # the fast path cannot read it: download it whole
            r["local_path"] = str(download_whole(cfg, r))
    tmp = Path(tempfile.mkdtemp(prefix="skybox-", dir=cfg.root / "tmp"))
    jobs = []
    for filt, rows in cells.items():
        for r in rows:
            if not r.get("local_path"):
                continue
            key = f"{filt}__{r['skycell']}"
            jobs.append((key, (r["local_path"], b, str(tmp / f"{key}.npy"), str(cfg.root / "cache" / f"binned{b}"))))
    if jobs:
        prog.set("bin", f"{len(jobs)} skycells at binning {b}")
    arrays, spec_cells = {}, []
    metas = {}
    for key, meta, err in (run_pool(_load_bin, jobs, min(32, max(1, len(jobs))), maxtasksperchild=16) if jobs else []):
        if err:
            raise RuntimeError(f"{key}: {err.splitlines()[0]}")
        metas[key] = meta
        prog.set_files("bin", len(metas), len(jobs))
    paths = {k: a[0] for k, a in jobs}
    cache_dir = cfg.root / "cache" / f"binned{b}"
    i = 0
    for key, meta in sorted(metas.items()):
        meta = cell_wcs(meta, paths[key], cache_dir / (Path(paths[key]).name.rsplit(".", 1)[0] + ".json"))
        filt, name = key.split("__")
        full = np.load(tmp / f"{key}.npy", mmap_mode="r")
        # Binned pixel j has its centre at full-resolution b*j + (b-1)/2; x_ref is 0-based.
        crpix0 = [(meta["x_ref"] - (b - 1) / 2) / b, (meta["y_ref"] - (b - 1) / 2) / b]
        cdelt = meta["pixel_scale_ref"] * b
        bounds = box_in_cell(req, [meta["ra_ref"], meta["dec_ref"]], crpix0, cdelt, meta["rotation_matrix"],
                             full.shape)
        if bounds is not None:
            x0, x1, y0, y1 = bounds
            h, w = full.shape
            tr = TRIM_PX / b
            arrays[f"cell_{i}"] = np.ascontiguousarray(full[y0:y1, x0:x1])
            spec_cells.append({
                "i": i, "filter": filt, "name": name, "crval": [meta["ra_ref"], meta["dec_ref"]],
                "crpix0": [crpix0[0] - x0, crpix0[1] - y0], "cdelt": cdelt, "pc": meta["rotation_matrix"],
                # Core of the uncropped cell, in the cropped pixel frame: [xmin, xmax, ymin, ymax].
                "core": [tr - x0, w - 1 - tr - x0, tr - y0, h - 1 - tr - y0],
            })
            i += 1
        del full
        os.unlink(tmp / f"{key}.npy")
    tmp.rmdir()
    for key, (arr, spec) in sorted(remote.items()):
        filt, name = key.split("__")
        arrays[f"cell_{i}"] = np.ascontiguousarray(arr)
        spec_cells.append({"i": i, "filter": filt, "name": name, **spec})
        i += 1
    if partial_info is not None:
        prog.partial = partial_info
    return arrays, spec_cells


def download_whole(cfg: Config, row: dict) -> Path:
    """Download one registered coadd (through the MAST page cache) and mark it done."""
    from .fetch import local_path
    from .manifest import Manifest
    from .mastpages import page_cache

    man = Manifest(cfg.manifest_path)
    r = man.db.execute("SELECT f.filename, f.dataset, f.uri, f.size, d.program, f.category AS dcat FROM files f "
                       "JOIN datasets d ON d.name=f.dataset WHERE f.filename=?", [row["filename"]]).fetchone()
    dest = local_path(cfg, {"program": r["program"], "dcat": "skycell", "dataset": r["dataset"], "filename": r["filename"]})
    if not dest.exists():
        page_cache(cfg, r["filename"], r["uri"], r["size"]).complete(dest)
    man.mark_file(r["filename"], "done", str(dest))
    return dest


# --- the render call ---------------------------------------------------------

def _cell_ids(cells: dict[str, list]) -> list:
    """What a render's pixels depend on: local files with their mtime, remote coadds by name and size."""
    return sorted((r["local_path"], Path(r["local_path"]).stat().st_mtime) if r.get("local_path")
                  else (f"mast:{r['filename']}", int(r["size"])) for rows in cells.values() for r in rows)


def request_key(req: BoxRequest, cells: dict[str, list]) -> str:
    files = _cell_ids(cells)
    h = hashlib.sha1(json.dumps([asdict(req), files], sort_keys=True, default=str).encode()).hexdigest()
    return h[:16]


def daemon_health(timeout: float = 3.0) -> dict:
    try:
        return requests.get(f"{DAEMON_URL}/health", timeout=timeout).json()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": str(e)}


def split_filters(filters) -> tuple[tuple, tuple]:
    """(Roman filters, JWST filters) by name."""
    from .profile_core import JWST_FILTER_WL

    return (tuple(f for f in filters if f not in JWST_FILTER_WL), tuple(f for f in filters if f in JWST_FILTER_WL))


def plan_box(cfg: Config, man: Manifest, req: BoxRequest, prog: Progress, max_fetch_files: int = MAX_FETCH_FILES,
             max_fetch_gb: float = MAX_FETCH_GB) -> dict:
    """Data selection for a normalised request (and the downloads, if fetch): no pixel work.

    Returns {"req", "key", "roman": {...} | None, "jwst": selection | None, "empty": reason | None}.
    For JWST with automatic filters, req.filters is set here.
    """
    from dataclasses import replace

    from .profile_core import resolve

    roman_f, jwst_f = split_filters(req.filters)
    use_roman = req.telescope == "roman" or (req.telescope == "mix" and roman_f)
    use_jwst = req.telescope == "jwst" or (req.telescope == "mix" and jwst_f)
    out: dict = {"roman": None, "jwst": None, "empty": None}
    reasons = []
    if use_roman:
        sub = replace(req, filters=roman_f)
        prog.set("select")
        cells = local_cells(man, sub)
        fetched = None
        if req.fetch and any(not v for v in cells.values()):
            from . import partial

            if partial.use_partial(sub):   # a small box: read only its rows (partial.py), no whole downloads
                remote = partial.remote_cells(man, sub, None, cells)      # registered earlier: no MAST search
                if all(cells.get(f) or remote.get(f) for f in sub.filters):
                    fetched = {"mode": "partial", "mast_search": "skipped (coadds registered earlier)"}
                else:
                    fetched = fetch_missing(cfg, man, sub, prog, max_fetch_files, max_fetch_gb, download=False)
                    remote = partial.remote_cells(man, sub, fetched.pop("datasets", []), cells)
                    fetched["mode"] = "partial"
                cells = {f: cells.get(f, []) + remote.get(f, []) for f in sub.filters}
            else:
                fetched = fetch_missing(cfg, man, sub, prog, max_fetch_files, max_fetch_gb)
                cells = local_cells(man, sub)
        n_cells = sum(len(v) for v in cells.values())
        if n_cells > MAX_CELLS:
            raise ValueError(f"{n_cells} skycells; the limit is {MAX_CELLS}. Use a smaller box or a coarser scale.")
        if n_cells:
            out["roman"] = {"sub": sub, "cells": cells, "fetch": fetched}
        else:
            reasons.append("no Roman L3 skycell overlaps this box")
            out["roman_fetch"] = fetched
    if use_jwst:
        from . import jwst

        sub = replace(req, filters=jwst_f if req.telescope == "mix" else req.filters)
        sel = jwst.select(cfg, man, sub, prog, max_gb=max_fetch_gb)
        if sel["filters"] and any(sel["plans"].get(f) for f in sel["filters"]):
            out["jwst"] = sel
            if req.telescope == "jwst" and not req.filters:
                req.filters = tuple(sel["filters"])
                if req.profile is not None:
                    req.profile = resolve(req.profile, list(req.filters))
        else:
            reasons.append("no public JWST L3 image overlaps this box" if req.fetch else
                           "no local JWST data for this box (fetch=false)")
            out["jwst_info"] = sel["info"]
    if out["roman"] is None and out["jwst"] is None:
        out["empty"] = "; ".join(reasons) or "no data"
    out["req"] = req
    if out["empty"] is None:
        from . import jwst

        files = _cell_ids((out["roman"] or {}).get("cells", {}))
        used = sorted((f, it["row"]["filename"], it["b"], list(it["bounds"]))
                      for f, v in (out["jwst"] or {}).get("plans", {}).items() for it in v)
        out["key"] = hashlib.sha1(json.dumps([asdict(req), files, used, jwst.CUTOUT_VERSION], sort_keys=True,
                                             default=str).encode()).hexdigest()[:16]
    return out


def load_box(cfg: Config, man: Manifest, plan: dict, prog: Progress, pedestals: dict | None = None
             ) -> tuple[dict, list, dict]:
    """Pixel data of a plan: (daemon arrays, spec cells, result fields)."""
    arrays, spec_cells = {}, []
    extra: dict = {"cells": {}, "binning": {}, "programs": {}}

    def add(arrs: dict, cells: list) -> None:
        for c in cells:
            j = len(spec_cells)
            arrays[f"cell_{j}"] = arrs[f"cell_{c['i']}"]
            spec_cells.append({**c, "i": j})

    if plan["roman"]:
        rp = plan["roman"]
        b = binning_for(plan["req"].scale_arcsec)
        arrs, cells = prepare_cells(cfg, rp["cells"], b, prog, rp["sub"])
        add(arrs, cells)
        if getattr(prog, "partial", None):     # remote coadds read in pieces (partial.py)
            extra["partial"] = prog.partial
        extra["binning"]["roman"] = b
        extra["cells"].update({f: sorted(c["skycell"] for c in v) for f, v in rp["cells"].items()})
        extra["programs"]["roman"] = sorted({int(c["program"]) for v in rp["cells"].values() for c in v})
        extra["fetch"] = rp["fetch"]
    if plan["jwst"]:
        from . import jwst

        sel = plan["jwst"]
        arrs, cells, reads = jwst.load(cfg, man, sel, prog, pedestals=pedestals)
        add(arrs, cells)
        rows = [it["row"] for v in sel["plans"].values() for it in v]
        extra["binning"]["jwst"] = {fn: r["binning"] for fn, r in reads.items()}
        extra["cells"].update({f: [it["row"]["obs_id"] for it in v] for f, v in sel["plans"].items()})
        extra["programs"]["jwst"] = sorted({int(r["proposal_id"]) for r in rows if r["proposal_id"] is not None})
        extra["jwst"] = {**sel["info"], "reads": reads}
    # The Roman-only result keeps its old field types (binning: int, programs: list).
    tel = plan["req"].telescope
    if tel in ("roman", "jwst"):
        extra["binning"] = extra["binning"].get(tel)
        extra["programs"] = extra["programs"].get(tel, [])
    return arrays, spec_cells, extra


def render_box(cfg: Config, man: Manifest, req: BoxRequest, prog: Progress | None = None,
               max_fetch_gb: float = MAX_FETCH_GB) -> dict:
    prog = prog or Progress()
    req = req.normalised()
    t0 = time.time()
    plan = plan_box(cfg, man, req, prog, max_fetch_gb=max_fetch_gb)
    req = plan["req"]
    if plan["empty"]:
        prog.set("empty", plan["empty"])
        return {"status": "empty", "reason": plan["empty"], "request": asdict(req),
                "fetch": plan.get("roman_fetch"), "jwst": plan.get("jwst_info")}
    stored = _stored(cfg, plan["key"], prog)
    if stored:
        return stored
    t_sel = time.time() - t0
    arrays, spec_cells, extra = load_box(cfg, man, plan, prog)
    t_bin = time.time() - t0 - t_sel
    units = {"roman": "MJy/sr, sky-matched between skycells, small holes filled",
             "jwst": "MJy/sr (JWST i2d), sky-matched between products, small holes filled",
             "mix": "MJy/sr (Roman L3 and JWST i2d), sky-matched, small holes filled"}[req.telescope]
    return _render_and_store(cfg, req, plan["key"], arrays, spec_cells, extra, t0, t_sel, t_bin, prog, units)


def render_fits(cfg: Config, man: Manifest, key: str, prog: Progress | None = None,
                max_fetch_gb: float = MAX_FETCH_GB) -> dict:
    """FITS of a stored render (<key>.fits next to its PNG): the same plan, cells and sky matching as
    the render (MAST partial reads included), with the daemon's float32 science planes (MJy/sr) on
    the render's pixel grid; no hole filling (no invented values). Refuses when the data under the
    render changed since it was made (the plan key differs): then make a new render first."""
    import dataclasses

    from .export import write_fits

    prog = prog or Progress()
    d = cfg.products_dir / "skybox"
    js, out = d / f"{key}.json", d / f"{key}.fits"
    info = json.loads(js.read_text())
    if out.exists():
        prog.set("done", "stored FITS")
        return {"status": "done", "key": key, "fits": out.name, "bytes": out.stat().st_size, "wcs": info.get("wcs"),
                "cached": True}
    names = {f.name for f in dataclasses.fields(BoxRequest)}
    r = {k: v for k, v in (info.get("request") or {}).items() if k in names}
    if r.get("filters"):
        r["filters"] = tuple(r["filters"])
    req = BoxRequest(**r)
    plan = plan_box(cfg, man, req, prog, max_fetch_gb=max_fetch_gb)
    if plan["empty"]:
        raise ValueError(f"no data for this render now: {plan['empty']}")
    if plan["key"] != key:
        raise ValueError("the data under this render changed since it was made; make a new render, then its FITS")
    req = plan["req"]
    arrays, spec_cells, _extra = load_box(cfg, man, plan, prog)
    W, H = req.size_px
    spec = {"out": {"ra": req.ra, "dec": req.dec, "width": W, "height": H, "scale": req.scale_arcsec / 3600},
            "filters": list(req.filters), "cells": spec_cells, "balance": req.balance,
            "black_sigma": req.black_sigma, "q": req.q, "stretch_sigma": req.stretch_sigma, "match": req.match,
            "profile": req.profile, "interp": req.interp, "fill_holes": False, "return_data": True}
    prog.set("gpu", f"{len(spec_cells)} cells, science planes")
    res, _ginfo = daemon_render(spec, arrays)
    cube = np.stack([np.asarray(res[f"data_{f}"], dtype=np.float32) for f in req.filters])
    prog.set("write", "FITS")
    write_fits(cube, list(req.filters), req, out,
               "sky-matched between skycells as the render; no hole filling; no stretch", render_key=key)
    prog.set("done", f"{out.stat().st_size / 1e6:.1f} MB")
    return {"status": "done", "key": key, "fits": out.name, "bytes": out.stat().st_size, "wcs": info.get("wcs"),
            "cached": False}


def daemon_render(spec: dict, arrays: dict, timeout: float = 900) -> tuple[np.lib.npyio.NpzFile, dict]:
    """POST one render to the GPU daemon; returns (npz result, info)."""
    buf = io.BytesIO()
    np.savez(buf, spec=np.frombuffer(json.dumps(spec).encode(), np.uint8), **arrays)
    r = requests.post(f"{DAEMON_URL}/render", data=buf.getvalue(), timeout=timeout,
                      headers={"Content-Type": "application/octet-stream"})
    if r.status_code != 200:
        raise RuntimeError(f"GPU daemon {r.status_code}: {r.text[:2000]}")
    res = np.load(io.BytesIO(r.content))
    return res, json.loads(bytes(res["info"]).decode())


def _stored(cfg: Config, key: str, prog: Progress) -> dict | None:
    out_dir = cfg.products_dir / "skybox"
    png, js = out_dir / f"{key}.png", out_dir / f"{key}.json"
    if png.exists() and js.exists():
        info = json.loads(js.read_text())
        info["cached"] = True
        prog.set("done", "stored result")
        return info
    return None


def _render_and_store(cfg: Config, req: BoxRequest, key: str, arrays: dict, spec_cells: list, extra: dict,
                      t0: float, t_sel: float, t_bin: float, prog: Progress, units: str) -> dict:
    out_dir = cfg.products_dir / "skybox"
    out_dir.mkdir(parents=True, exist_ok=True)
    png, js = out_dir / f"{key}.png", out_dir / f"{key}.json"
    W, H = req.size_px
    spec = {"out": {"ra": req.ra, "dec": req.dec, "width": W, "height": H, "scale": req.scale_arcsec / 3600},
            "filters": list(req.filters), "cells": spec_cells, "balance": req.balance,
            "black_sigma": req.black_sigma, "q": req.q, "stretch_sigma": req.stretch_sigma, "match": req.match,
            "profile": req.profile, "return_display_bands": req.bands, "interp": req.interp,
            # Exact pixel inspection: with nearest, do not fill holes (no invented values).
            "fill_holes": req.interp != "nearest"}
    buf = io.BytesIO()
    np.savez(buf, spec=np.frombuffer(json.dumps(spec).encode(), np.uint8), **arrays)
    body = buf.getvalue()
    prog.set("gpu", f"{len(spec_cells)} cells, {len(body) / 1e6:.0f} MB to the GPU host")
    t1 = time.time()
    r = requests.post(f"{DAEMON_URL}/render", data=body, timeout=600,
                      headers={"Content-Type": "application/octet-stream"})
    if r.status_code != 200:
        raise RuntimeError(f"GPU daemon {r.status_code}: {r.text[:2000]}")
    t_gpu = time.time() - t1
    res = np.load(io.BytesIO(r.content))
    png.write_bytes(bytes(res["png"]))
    gpu_info = json.loads(bytes(res["info"]).decode())
    bands_info = None
    if "display_bands" in res.files:
        arr = res["display_bands"]
        bpath = out_dir / f"{key}_bands.bin"
        bpath.write_bytes(arr.astype("<f2").tobytes())
        bands_info = {"file": bpath.name, "dtype": "float16", "byte_order": "little",
                      "shape": list(arr.shape), "filters": list(req.filters),
                      "layout": "band-major; row 0 = north; column 0 = east (left); NaN = no data",
                      "units": units + (", PSF-matched" if req.profile and req.profile.get("psf_match") else ""),
                      "stats": gpu_info.get("display_stats")}
    info = {"status": "done", "key": key, "png": png.name, "telescope": req.telescope, "request": asdict(req),
            "wcs": output_wcs(req), **extra, "gpu": gpu_info, "bands": bands_info, "profile": req.profile,
            "timing": {"select_s": round(t_sel, 2), "bin_s": round(t_bin, 2), "upload_mb": round(len(body) / 1e6, 1),
                       "gpu_roundtrip_s": round(t_gpu, 2), "total_s": round(time.time() - t0, 2)},
            "cached": False}
    js.write_text(json.dumps(info, indent=2, default=str))
    prog.set("done", f"{info['timing']['total_s']} s")
    return info
