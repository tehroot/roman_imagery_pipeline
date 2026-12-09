"""HiPS tile sets from pipeline images, for the sky map (skymap/app, Aladin Lite).

A HiPS (IVOA Hierarchical Progressive Survey) is a HEALPix tile pyramid. Aladin
Lite draws it on the GPU at all zoom levels, in the correct sky position, over
the background surveys. This module turns one display image (uint8 RGB) plus
its coverage mask and its TAN WCS into a HiPS directory:

  <out>/properties                      HiPS metadata (Aladin reads it first)
  <out>/Norder<k>/Dir<D>/Npix<N>.webp   512 x 512 tiles, lossy WebP with alpha
  <out>/Moc.fits, <out>/Moc.json        coverage (written tiles). Aladin reads Moc.fits
                                        and then requests only covered tiles
  <out>/hips.json                       product record for the sky map index

Geometry (checked on 2026-12-08 against reproject 0.21 tile_header on 21 random
tiles, orders 1 to 12): in tile N of order k with width 2**m, the image pixel at
column x and row y (row 0 = top of the stored image) is the HEALPix NESTED pixel
N * 4**m + interleave(x, y) of order k + m, where x gives the odd bits and y the
even bits of the sub-index.

Sampling: order K (the deepest) samples the full image. Order k < K samples the
image binned by 2**(K - k) (a mean over valid pixels only). Each order is
independent, so the tiles are made in parallel and are never decoded again.
Coverage is carried as a fraction (0..255) through the pyramid: colour = coverage-weighted
mean, alpha = coverage. Edges are anti-aliased, and coarse tiles are a true reduced copy
(no opaque halo around the data; see _half).

Dependencies: numpy, Pillow (with WebP), astropy_healpix. No other package
import, so a GPU worker can import this file after scp.

WCS dict (FITS convention, for the UNFLIPPED array, row 0 = south):
  {"crval": [ra, dec], "crpix": [c1, c2] (1-based), "cdelt": [d1, d2] (deg),
   "pc": [[p11, p12], [p21, p22]], "naxis": [W, H]}   projection TAN only
"""

from __future__ import annotations

import json
import math
import multiprocessing as mp
import os
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from PIL import Image

Image.MAX_IMAGE_PIXELS = None

TILE_ORDER = 9  # 512 px tiles

# Smallest alpha in any tile pixel. Aladin Lite 3.9.5 does not composite a tile pixel with alpha exactly 0 over
# the layers below: such pixels erased the background survey (DSS) and the black sky-off base, and the canvas
# showed transparent "holes" around every Roman image (measured 2026-12-09: 44.6 % of a 1.4 deg view with
# alpha 0; 2.7 % with alpha >= 1). Alpha 1 of 255 is invisible.
MIN_ALPHA = 1
TILE = 1 << TILE_ORDER
# Lowest order written. Aladin Lite 3.9.5 draws the coarse orders (0 to 3) and Norder3/Allsky of a layer as a
# base under its finer tiles; their transparent area then ERASED the survey below (DSS), and with the sky off
# grey and transparent bands showed around every image (measured 2026-12-09: 36 to 45 % of a 1.4 deg view;
# 0.0 % for the same tiles with hips_order_min 4 and no Allsky). At wide views the sky map shows the outline.
HIPS_ORDER_MIN = 4

# Shared with the forked tile workers (copy-on-write).
_PYR: list[tuple[np.ndarray, np.ndarray]] = []  # per level L: (rgb uint8 (H, W, 3) row 0 = top, valid bool)
_JOB: dict = {}


# --- geometry -----------------------------------------------------------------

def _interleave_table(m: int) -> np.ndarray:
    """Sub-index of each tile pixel, shape (2**m, 2**m), indexed [row, col], row 0 = top."""
    n = 1 << m
    y, x = np.mgrid[0:n, 0:n].astype(np.int64)
    r = np.zeros_like(x)
    for b in range(m):
        r |= ((x >> b) & 1) << (2 * b + 1)
        r |= ((y >> b) & 1) << (2 * b)
    return r


def pixel_size_arcsec(order: int) -> float:
    """HiPS pixel size at tile order `order` (512 px tiles)."""
    return math.degrees(math.sqrt(4 * math.pi / (12 * 4 ** (order + TILE_ORDER)))) * 3600


def choose_order(pixel_arcsec: float) -> int:
    """Deepest order whose HiPS pixel is not more than 1.25 x finer than the image pixel."""
    k = 0
    while pixel_size_arcsec(k + 1) * 1.25 >= pixel_arcsec:
        k += 1
    return k


def tan_world_to_pix(ra: np.ndarray, dec: np.ndarray, wcs: dict) -> tuple[np.ndarray, np.ndarray]:
    """(ra, dec) degrees to 0-based pixel (x, y) of the unflipped array. Gnomonic (TAN).

    Points more than 90 deg from the tangent point give NaN.
    """
    a0, d0 = (math.radians(v) for v in wcs["crval"])
    a, d = np.radians(ra), np.radians(dec)
    cosc = math.sin(d0) * np.sin(d) + math.cos(d0) * np.cos(d) * np.cos(a - a0)
    with np.errstate(divide="ignore", invalid="ignore"):
        xi = np.degrees(np.cos(d) * np.sin(a - a0) / cosc)
        eta = np.degrees((math.cos(d0) * np.sin(d) - math.sin(d0) * np.cos(d) * np.cos(a - a0)) / cosc)
    xi = np.where(cosc > 0, xi, np.nan)
    # intermediate world (x_int, y_int) = CDELT * PC * (p - crpix); TAN gives x_int = xi (east), y_int = eta
    m = np.asarray(wcs["pc"], float) * np.asarray(wcs["cdelt"], float)[:, None]
    inv = np.linalg.inv(m)
    px = inv[0, 0] * xi + inv[0, 1] * eta + wcs["crpix"][0] - 1
    py = inv[1, 0] * xi + inv[1, 1] * eta + wcs["crpix"][1] - 1
    return px, py


def tan_pix_to_world(px: np.ndarray, py: np.ndarray, wcs: dict) -> tuple[np.ndarray, np.ndarray]:
    """0-based pixel of the unflipped array to (ra, dec) degrees."""
    m = np.asarray(wcs["pc"], float) * np.asarray(wcs["cdelt"], float)[:, None]
    dx, dy = np.asarray(px, float) - (wcs["crpix"][0] - 1), np.asarray(py, float) - (wcs["crpix"][1] - 1)
    xi = np.radians(m[0, 0] * dx + m[0, 1] * dy)
    eta = np.radians(m[1, 0] * dx + m[1, 1] * dy)
    a0, d0 = (math.radians(v) for v in wcs["crval"])
    rho = np.hypot(xi, eta)
    c = np.arctan(rho)
    with np.errstate(invalid="ignore", divide="ignore"):
        dec = np.arcsin(np.cos(c) * math.sin(d0) + np.where(rho > 0, eta * np.sin(c) * math.cos(d0) / rho, 0))
        ra = a0 + np.arctan2(xi * np.sin(c), rho * math.cos(d0) * np.cos(c) - eta * math.sin(d0) * np.sin(c))
    return np.degrees(ra) % 360, np.degrees(dec)


# --- image pyramid --------------------------------------------------------------

def _half(rgb: np.ndarray, cov: np.ndarray, threads: int = 16) -> tuple[np.ndarray, np.ndarray]:
    """One pyramid level down, for a display-order array (row 0 = top).

    cov is the data coverage of each pixel, 0..255 (level 0: 0 or 255). The output pixel gets the mean
    coverage of its 4 source pixels and the coverage-weighted mean colour. So a coarse pixel half covered by
    data is half transparent, with the colour of its data only, and the total coverage is the same at every
    level. (A yes/no coverage, "valid if any source pixel is", gave the coarse tiles an opaque dark halo up
    to about 0.4 deg beyond the data. Aladin draws a coarse ancestor tile where a fine tile is missing, that
    is outside the coverage, so the halo showed on the map, clearly so with the background sky off.)

    Level pixel i' must cover full-resolution pixels [2 i', 2 i' + 1] of the
    UNFLIPPED array (row 0 = south), so the pairs start at the south edge. For an
    odd height the empty pad row therefore goes at display row 0 (north). For
    an odd width the pad column goes at the right (columns are not flipped).
    """
    H, W = cov.shape
    ph, pw = H % 2, W % 2
    if ph or pw:
        rgb = np.pad(rgb, ((ph, 0), (0, pw), (0, 0)))
        cov = np.pad(cov, ((ph, 0), (0, pw)))
    h, w = cov.shape[0] // 2, cov.shape[1] // 2
    out = np.empty((h, w, 3), np.uint8)
    cout = np.empty((h, w), np.uint8)

    def rows(r0: int, r1: int) -> None:  # output rows [r0, r1); numpy releases the GIL in these loops
        c4 = cov[2 * r0:2 * r1].reshape(r1 - r0, 2, w, 2).astype(np.uint32)
        n = c4.sum(axis=(1, 3))  # 0 .. 1020
        for ch in range(3):
            s = (rgb[2 * r0:2 * r1, :, ch].reshape(r1 - r0, 2, w, 2).astype(np.uint32) * c4).sum(axis=(1, 3))
            out[r0:r1, :, ch] = np.where(n > 0, (s + n // 2) // np.maximum(n, 1), 0).astype(np.uint8)
        cout[r0:r1] = ((n + 2) // 4).astype(np.uint8)

    step = 256
    if threads > 1 and h > step:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(threads) as ex:
            list(ex.map(lambda r: rows(r, min(h, r + step)), range(0, h, step)))
    else:
        rows(0, h)
    return out, cout


# --- tiles --------------------------------------------------------------------

def tile_path(out: Path, order: int, npix: int, ext: str = "webp") -> Path:
    return out / f"Norder{order}" / f"Dir{(npix // 10000) * 10000}" / f"Npix{npix}.{ext}"


def _sample(level: int, px: np.ndarray, py: np.ndarray) -> np.ndarray:
    """Bilinear RGBA sample of pyramid level `level` at unflipped full-resolution pixel coords.

    Alpha = the bilinear coverage; colour = the coverage-weighted bilinear colour. Edges are therefore
    smooth (anti-aliased) at all orders, and fully transparent where there is no data.
    """
    rgb, cov = _PYR[level]
    Hl, Wl = cov.shape
    f = 1 << level
    # full-res pixel i -> level pixel (i + 0.5) / f - 0.5 (unflipped); display row = Hl - 1 - y
    x = (px + 0.5) / f - 0.5
    y = (Hl - 1) - ((py + 0.5) / f - 0.5)
    ok = np.isfinite(x) & np.isfinite(y) & (x > -1) & (x < Wl) & (y > -1) & (y < Hl)
    x = np.where(ok, x, -10.0)
    y = np.where(ok, y, -10.0)
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    fx = (x - x0).astype(np.float32)
    fy = (y - y0).astype(np.float32)
    acc = np.zeros(px.shape + (3,), np.float32)
    wsum = np.zeros(px.shape, np.float32)
    for dy, wy in ((0, 1 - fy), (1, fy)):
        for dx, wx in ((0, 1 - fx), (1, fx)):
            xi, yi = x0 + dx, y0 + dy
            inside = ok & (xi >= 0) & (xi < Wl) & (yi >= 0) & (yi < Hl)
            xi, yi = np.clip(xi, 0, Wl - 1), np.clip(yi, 0, Hl - 1)
            w = np.where(inside, wx * wy * (cov[yi, xi].astype(np.float32) / 255.0), 0).astype(np.float32)
            acc += rgb[yi, xi].astype(np.float32) * w[..., None]
            wsum += w
    out = np.zeros(px.shape + (4,), np.uint8)
    a = np.clip(wsum * 255.0 + 0.5, 0, 255).astype(np.uint8)
    out[..., :3] = np.where((a > 0)[..., None], np.clip(acc / np.maximum(wsum, 1e-6)[..., None] + 0.5, 0, 255), 0)
    out[..., 3] = np.maximum(a, MIN_ALPHA)
    return out


def _make_tile(task: tuple[int, int]) -> int | None:
    """Sample one tile. Returns npix if written, None if the tile has no valid pixel."""
    from astropy_healpix.core import healpix_to_lonlat

    order, npix = task
    j = _JOB
    sub = j["sub"]
    nside = 1 << (order + TILE_ORDER)
    lon, lat = healpix_to_lonlat(npix * (TILE * TILE) + sub, nside, order="nested")
    px, py = tan_world_to_pix(lon.to_value("deg"), lat.to_value("deg"), j["wcs"])
    rgba = _sample(j["max_order"] - order, px, py).reshape(TILE, TILE, 4)  # sub is [row, col] raveled
    if not (rgba[..., 3] > MIN_ALPHA).any():
        return None
    p = tile_path(Path(j["out"]), order, npix)
    p.parent.mkdir(parents=True, exist_ok=True)
    Image.fromarray(rgba).save(p, "WEBP", quality=j["quality"], method=4, exact=True)
    return npix


def _tiles_for(order_max: int, wcs: dict, valid: np.ndarray) -> np.ndarray:
    """Order-`order_max` tiles that can touch a valid pixel (a superset)."""
    import astropy.units as u
    from astropy_healpix.core import lonlat_to_healpix, neighbours

    H = valid.shape[0]
    # sample the valid area on a grid finer than a quarter tile
    tile_deg = pixel_size_arcsec(order_max) * TILE / 3600
    pix_deg = abs(wcs["cdelt"][0])
    step = max(1, int(tile_deg / 4 / pix_deg))
    vv = valid[::step, ::step]
    rows, cols = np.nonzero(vv)
    rows, cols = rows * step, cols * step
    # display row -> unflipped y
    ra, dec = tan_pix_to_world(cols.astype(float), (H - 1 - rows).astype(float), wcs)
    nside = 1 << order_max
    ids = np.unique(lonlat_to_healpix(ra * u.deg, dec * u.deg, nside, order="nested"))
    nb = neighbours(ids, nside, order="nested").ravel()
    return np.unique(np.concatenate([ids, nb[nb >= 0]]))


def _moc_json(order: int, npix: np.ndarray) -> dict:
    """MOC JSON ({"order": [cells]}) with complete sibling groups merged upward."""
    cur = {int(n) for n in npix}
    moc: dict[str, list[int]] = {}
    for k in range(order, -1, -1):
        parents: dict[int, int] = {}
        for n in cur:
            parents[n >> 2] = parents.get(n >> 2, 0) + 1
        full = {p for p, c in parents.items() if c == 4}
        keep = sorted(n for n in cur if (n >> 2) not in full)
        if keep:
            moc[str(k)] = keep
        cur = full
        if not cur:
            break
    return dict(sorted(moc.items(), key=lambda kv: int(kv[0])))


def _write_moc_fits(path: Path, moc: dict) -> None:
    """IVOA MOC 1.1 FITS file (NUNIQ binary table) without astropy.io.fits."""
    uniq = sorted(4 * 4 ** int(k) + n for k, cells in moc.items() for n in cells)
    order = max(int(k) for k in moc) if moc else 0
    def card(k: str, v) -> bytes:
        if isinstance(v, bool):
            val = f"{'T' if v else 'F':>20}"
        elif isinstance(v, int):
            val = f"{v:>20}"
        else:
            val = f"'{v:<8}'".ljust(20)
        return f"{k:<8}= {val}".ljust(80).encode()
    def block(cards: list[bytes]) -> bytes:
        b = b"".join(cards) + b"END".ljust(80)
        return b + b" " * (-len(b) % 2880)
    primary = block([card("SIMPLE", True), card("BITPIX", 8), card("NAXIS", 0), card("EXTEND", True)])
    data = np.asarray(uniq, ">i8").tobytes()
    ext = block([card("XTENSION", "BINTABLE"), card("BITPIX", 8), card("NAXIS", 2), card("NAXIS1", 8),
                 card("NAXIS2", len(uniq)), card("PCOUNT", 0), card("GCOUNT", 1), card("TFIELDS", 1),
                 card("TTYPE1", "UNIQ"), card("TFORM1", "1K"), card("PIXTYPE", "HEALPIX"), card("ORDERING", "NUNIQ"),
                 card("COORDSYS", "C"), card("MOCORDER", order), card("MOCVERS", "1.1"), card("MOCDIM", "SPACE"),
                 card("MOCORD_S", order), card("MOCTOOL", "roman_pipeline")])
    path.write_bytes(primary + ext + data + b"\0" * (-len(data) % 2880))


def finish_hips(out: str | Path, quality: int = 85) -> dict:
    """Clean-up for Aladin Lite 3.9.5: no orders below HIPS_ORDER_MIN, no Allsky, no placeholder tiles.

    Earlier versions of this module wrote coarse orders 0 to 3, Norder3/Allsky.webp and placeholder tiles;
    all of them made Aladin erase the survey under the layer. All 768 order-3 tiles at 64 x 64 px, 27 tiles
      per row, in pixel-number order (HiPS 1.0, section 4.3.2). Tiles without data stay transparent.
    Safe to run again on an existing HiPS; it does not touch the data tiles.
    """
    out = Path(out)
    # No placeholder tiles. Measured 2026-12-09 with Aladin Lite 3.9.5: a missing tile (404) never erases the
    # layers below, but a uniform transparent tile does (it is drawn as a hole through the background survey,
    # like alpha 0 pixels). An earlier version of this function wrote such tiles; remove them.
    n_removed = 0
    for p in out.glob("Norder*/Dir*/Npix*.webp"):
        if p.stat().st_size > 2000:
            continue  # data tiles are larger; placeholders are about 100 to 700 bytes
        a = np.asarray(Image.open(p).convert("RGBA"))
        if a[..., :3].max() == 0 and a[..., 3].max() <= MIN_ALPHA:
            p.unlink()
            n_removed += 1
    # coarse orders and the Allsky preview: removed (see HIPS_ORDER_MIN)
    import shutil

    n_coarse = 0
    for k in range(HIPS_ORDER_MIN):
        d = out / f"Norder{k}"
        if d.exists():
            n_coarse += sum(1 for _ in d.rglob("*.webp"))
            shutil.rmtree(d)
    props = out / "properties"
    if props.exists():
        lines = props.read_text().splitlines()
        lines = [f"{'hips_order_min':<20} = {HIPS_ORDER_MIN}" if ln.startswith("hips_order_min") else ln for ln in lines]
        props.write_text("\n".join(lines) + "\n")
    hj = out / "hips.json"
    if hj.exists():
        rec = json.loads(hj.read_text())
        rec["hips_order_min"] = HIPS_ORDER_MIN
        rec["tiles_per_order"] = {k: v for k, v in rec.get("tiles_per_order", {}).items() if int(k) >= HIPS_ORDER_MIN}
        rec["tiles"] = sum(rec["tiles_per_order"].values())
        hj.write_text(json.dumps(rec, indent=2))
    return {"placeholder_tiles_removed": n_removed, "coarse_tiles_removed": n_coarse}


def _realpha_one(path: str) -> int:
    a = np.asarray(Image.open(path).convert("RGBA"))
    if a[..., 3].min() >= MIN_ALPHA:
        return 0
    a = a.copy()
    a[..., 3] = np.maximum(a[..., 3], MIN_ALPHA)
    lossless = path.endswith(".webp") and a[..., :3].max() == 0  # placeholders stay tiny
    Image.fromarray(a).save(path, "WEBP", **({"lossless": True} if lossless else {"quality": 90}), exact=True)
    return 1


def realpha(out: str | Path, workers: int | None = None) -> int:
    """Give every pixel of an existing HiPS alpha >= MIN_ALPHA (see MIN_ALPHA). Re-encodes only tiles that need it."""
    files = [str(p) for p in Path(out).rglob("*.webp")]
    with mp.get_context("fork").Pool(workers or min(48, os.cpu_count() or 4)) as pool:
        return sum(pool.imap_unordered(_realpha_one, files, chunksize=16))


def write_hips(rgb: np.ndarray, valid: np.ndarray, wcs: dict, out: str | Path, *, title: str,
               record: dict | None = None, max_order: int | None = None, min_order: int = HIPS_ORDER_MIN,
               quality: int = 85, workers: int | None = None, keep_deepest: bool = False) -> dict:
    """Write a HiPS for one display image.

    rgb: uint8 (H, W, 3), display order (row 0 = north/top). valid: bool (H, W), same order.
    wcs: TAN WCS dict for the UNFLIPPED array (see the module docstring).
    record: extra fields for hips.json (program, filters, source, ...).
    keep_deepest: keep the existing tiles of the deepest order (most of the work) and rebuild only the
    coarser orders; the coarser order directories are removed first, so no stale tile stays.
    """
    global _PYR, _JOB
    out = Path(out)
    t0 = time.time()
    H, W = valid.shape
    if rgb.shape[:2] != (H, W) or tuple(wcs["naxis"]) != (W, H):
        raise ValueError(f"shape mismatch: rgb {rgb.shape}, valid {valid.shape}, wcs naxis {wcs['naxis']}")
    pix_arcsec = abs(wcs["cdelt"][0]) * 3600
    K = max_order if max_order is not None else choose_order(pix_arcsec)
    min_order = min(min_order, K)
    pyr = [(rgb, valid.astype(np.uint8) * np.uint8(255))]  # coverage 0..255 (see _half)
    for _ in range(K - min_order):
        pyr.append(_half(*pyr[-1]))
    t_pyr = time.time() - t0
    _PYR = pyr
    _JOB = {"wcs": wcs, "max_order": K, "out": str(out), "quality": quality,
            "sub": _interleave_table(TILE_ORDER).ravel()}

    deep = _tiles_for(K, wcs, valid)
    tasks = []
    for k in range(K - 1 if keep_deepest else K, min_order - 1, -1):
        tasks += [(k, int(n)) for n in np.unique(deep >> (2 * (K - k)))]
    # biggest orders first: they have the most tiles, and the pool stays busy
    out.mkdir(parents=True, exist_ok=True)
    written: dict[int, list[int]] = {k: [] for k in range(min_order, K + 1)}
    if keep_deepest:
        import shutil

        written[K] = sorted(int(p.stem[4:]) for p in (out / f"Norder{K}").glob("Dir*/Npix*.webp"))
        if not written[K]:
            raise FileNotFoundError(f"keep_deepest: no Norder{K} tiles in {out}")
        for k in range(min_order, K):
            shutil.rmtree(out / f"Norder{k}", ignore_errors=True)
    nproc = workers or min(48, os.cpu_count() or 4)
    t1 = time.time()
    with mp.get_context("fork").Pool(nproc) as pool:
        for (k, _), res in zip(tasks, pool.imap(_make_tile, tasks, chunksize=8)):
            if res is not None:
                written[k].append(res)
    t_tiles = time.time() - t1
    _PYR, _JOB = [], {}

    # footprint and centre
    ra_c, dec_c = tan_pix_to_world(np.array([(W - 1) / 2]), np.array([(H - 1) / 2]), wcs)
    cx = np.array([0, W - 1, W - 1, 0], float)
    cy = np.array([0, 0, H - 1, H - 1], float)
    cra, cdec = tan_pix_to_world(cx, cy, wcs)
    fov = max(abs(wcs["cdelt"][0]) * W, abs(wcs["cdelt"][1]) * H) * 1.2
    moc = _moc_json(K, np.array(written[K]))
    (out / "Moc.json").write_text(json.dumps(moc))
    _write_moc_fits(out / "Moc.fits", moc)
    finish_hips(out, quality)
    n_tiles = sum(len(v) for v in written.values())
    area = len(written[K]) * 4 * math.pi * (180 / math.pi) ** 2 / (12 * 4 ** K)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%MZ")
    props = {
        "creator_did": f"ivo://local/roman-pipeline/{out.name}",
        "obs_title": title,
        "obs_collection": "Roman WFI (local pipeline)",
        "obs_description": (record or {}).get("description", title),
        "dataproduct_type": "image",
        "hips_version": "1.4",
        "hips_release_date": now,
        "hips_status": "private master unclonable",
        "hips_tile_format": "webp",
        "hips_tile_width": str(TILE),
        "hips_order": str(K),
        "hips_order_min": str(min_order),
        "hips_frame": "equatorial",
        "hips_pixel_scale": f"{pixel_size_arcsec(K) / 3600:.6g}",
        "s_pixel_scale": f"{pix_arcsec / 3600:.6g}",
        "hips_initial_ra": f"{float(ra_c[0]):.6f}",
        "hips_initial_dec": f"{float(dec_c[0]):.6f}",
        "hips_initial_fov": f"{fov:.4f}",
        "moc_sky_fraction": f"{len(written[K]) / (12 * 4 ** K):.6g}",
        "hips_builder": "roman_pipeline.hips",
    }
    (out / "properties").write_text("".join(f"{k:<20} = {v}\n" for k, v in props.items()))
    info = {
        "id": out.name,
        "title": title,
        "path": out.name,
        "ra": round(float(ra_c[0]), 6),
        "dec": round(float(dec_c[0]), 6),
        "fov_deg": round(fov, 4),
        "corners": [[round(float(a), 6), round(float(b), 6)] for a, b in zip(cra, cdec)],
        "hips_order": K,
        "hips_order_min": min_order,
        "hips_pixel_arcsec": round(pixel_size_arcsec(K), 4),
        "image_pixel_arcsec": round(pix_arcsec, 4),
        "image_shape": [H, W],
        "tiles": n_tiles,
        "tiles_per_order": {str(k): len(v) for k, v in written.items()},
        "area_deg2": round(area, 4),
        "format": "webp",
        "built": now,
        "timing_s": {"pyramid": round(t_pyr, 1), "tiles": round(t_tiles, 1), "total": round(time.time() - t0, 1)},
        **(record or {}),
    }
    (out / "hips.json").write_text(json.dumps(info, indent=2))
    return info


def write_index(hips_root: str | Path) -> dict:
    """Collect every <hips_root>/*/hips.json into <hips_root>/index.json for the sky map."""
    root = Path(hips_root)
    items = []
    for p in sorted(root.glob("*/hips.json")):
        try:
            items.append(json.loads(p.read_text()))
        except (OSError, json.JSONDecodeError):
            continue
    items.sort(key=lambda r: (r.get("program", 0), r.get("id", "")))
    idx = {"generated": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "products": items}
    tmp = root / "index.json.tmp"
    tmp.write_text(json.dumps(idx, indent=1))
    os.replace(tmp, root / "index.json")
    return idx


# --- existing GPU mosaic products ------------------------------------------------

def _read_dzi_level(dzi: Path, W: int, H: int, workers: int = 32) -> np.ndarray:
    """Full-size display image (row 0 = top) from the deepest level of a Deep Zoom pyramid."""
    import xml.etree.ElementTree as ET
    from concurrent.futures import ThreadPoolExecutor

    root = ET.fromstring(dzi.read_text())
    tile = int(root.get("TileSize"))
    fmt = root.get("Format")
    top = math.ceil(math.log2(max(W, H)))
    d = dzi.with_name(dzi.stem + "_files") / str(top)
    img = np.zeros((H, W, 3), np.uint8)

    def load(rc):
        r, c = rc
        a = np.asarray(Image.open(d / f"{c}_{r}.{fmt}").convert("RGB"))
        img[r * tile:r * tile + a.shape[0], c * tile:c * tile + a.shape[1]] = a

    rcs = [(r, c) for r in range(math.ceil(H / tile)) for c in range(math.ceil(W / tile))]
    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(load, rcs))
    return img


def from_gpu_mosaic(sidecar: Path, cache_root: Path, cell_glob: str | None = None) -> tuple[np.ndarray, np.ndarray, dict, dict]:
    """Rebuild (rgb, valid, wcs, record) for a mosaic made by gpu_imaging.gpu_mosaic.

    Sidecars from 2026-12-08 21:42 EST on have a "wcs" block and a full-size
    <name>_valid.png mask (display order); this function uses them.
    Older sidecars have neither. Then this function takes both from the binned
    float16 cache (<root>/cache/binned<b>/<coadd>.npy and .json) with the same
    placement rule as gpu_imaging.gpu_mosaic, and checks that the rebuilt size
    equals the sidecar shape. It reads the cache only. The WCS then needs
    pixel_scale_ref from one skycell ASDF file (all cells of one projection
    region share it); old cache entries do not hold it.
    """
    info = json.loads(sidecar.read_text())
    name = info["name"]
    H, W = info["shape"]
    # the sidecar field first; the "_b<N>" name suffix only for old sidecars without it
    b = int(info["binning"]) if "binning" in info else int(name.rsplit("_b", 1)[1].split("_")[0])
    filters = [f.lower() for f in info["filters"]]
    if "wcs" in info:  # the pipeline writes it (newer runs)
        wcs = info["wcs"]
        cells = None
    else:
        cell_prefix = cell_glob or name.split("_")[1]  # r01060_052m38_... -> 052m38
        cdir = cache_root / f"binned{b}"
        cells = {}
        for f in filters:
            for j in sorted(cdir.glob(f"*_{cell_prefix}x*_{f}_coadd.json")):
                cells[j] = json.loads(j.read_text())
        if not cells:
            raise FileNotFoundError(f"no cache entries for {cell_prefix} in {cdir}")
        regions = {m["region"] for m in cells.values()}
        if len(regions) != 1:
            raise ValueError(f"cells span {len(regions)} projection regions")
        xmin = min(-m["x_ref"] for m in cells.values())
        ymin = min(-m["y_ref"] for m in cells.values())
        ra_ref, dec_ref = (float(v) for v in next(iter(regions)).split(","))
        scale = _pixel_scale_ref(next(iter(cells)), b)
        wcs = {"ctype": ["RA---TAN", "DEC--TAN"], "crval": [ra_ref, dec_ref], "cdelt": [scale * b, scale * b],
               "pc": [[-1.0, 0.0], [0.0, 1.0]],
               "crpix": [(-xmin - (b - 1) / 2) / b + 1, (-ymin - (b - 1) / 2) / b + 1], "naxis": [W, H]}
    mask_png = sidecar.with_name(f"{name}_valid.png")
    if cells is None:
        # newer runs: the worker writes the full-size mask, display order (row 0 = north)
        if not mask_png.exists():
            raise FileNotFoundError(f"{mask_png} missing: the sidecar has a wcs block but no coverage mask")
        valid = np.asarray(Image.open(mask_png).convert("1"), dtype=bool)
        if valid.shape != (H, W):
            raise ValueError(f"{mask_png.name} is {valid.shape}, sidecar shape is {(H, W)}")
        valid = valid[::-1].copy()  # to unflipped, as the cache path below; flipped back after
    else:
        valid = np.zeros((H, W), bool)  # unflipped
    nb = 5000 // b
    if cells is not None:
        for j, m in cells.items():
            x = round(-m["x_ref"] - xmin) // b
            y = round(-m["y_ref"] - ymin) // b
            if x + nb > W or y + nb > H:
                raise ValueError(f"cell {j.name} at ({x}, {y}) is outside the sidecar shape {W} x {H}: wrong cell set")
            a = np.load(j.with_suffix(".npy"), mmap_mode="r")
            valid[y:y + a.shape[0], x:x + a.shape[1]] |= np.isfinite(a)
        xs = {round(-m["x_ref"] - xmin) // b for m in cells.values()}
        ys = {round(-m["y_ref"] - ymin) // b for m in cells.values()}
        if max(xs) + nb != W or max(ys) + nb != H:
            raise ValueError(f"rebuilt size {max(xs) + nb} x {max(ys) + nb} != sidecar {W} x {H}: wrong cell set")
    valid = valid[::-1].copy()
    rgb = _read_dzi_level(Path(info["dzi"]), W, H)
    rgb[~valid] = 0
    prog = int(name.split("_")[0][1:])
    record = {"program": prog, "filters": info["filters"], "kind": "mosaic", "binning": b,
              "rgb": len(info["filters"]) == 3, "balance": info.get("balance"),
              "region": f"{wcs['crval'][0]:.6f},{wcs['crval'][1]:.6f}",
              "n_cells": len({j.name.split("_")[3] for j in cells}) if cells else len(info.get("cells", [])),
              "source": {"sidecar": str(sidecar), "dzi": info.get("dzi"), "preview": info.get("preview")},
              "description": f"Roman WFI program {prog}, {'/'.join(info['filters'])} mosaic, binning {b}, "
                             "made by the local pipeline from STScI L3 coadds. Display stretch, not photometric."}
    return rgb, valid, wcs, record


def _pixel_scale_ref(cache_json: Path, b: int) -> float:
    """pixel_scale_ref (deg) from the ASDF skycell of a cache entry."""
    import roman_datamodels as rdm

    stem = cache_json.stem  # r01060_p_v..._052m38x57y62_f213_coadd
    parts = stem.split("_")
    prog = parts[0][1:]
    root = cache_json.parents[2]  # <root>/cache/binned<b>/x.json -> <root>
    asdf = root / "archive" / prog.zfill(5) / "skycell" / stem.rsplit("_", 1)[0] / f"{stem}.asdf"
    with rdm.open(asdf) as m:
        return float(m.meta.wcsinfo["pixel_scale_ref"])


def build_from_sidecar(sidecar: str | Path, root: str | Path = "/tank/roman", out: str | Path | None = None,
                       max_order: int | None = None, quality: int = 85, workers: int | None = None,
                       keep_deepest: bool = False) -> dict:
    """HiPS for one GPU mosaic sidecar, then index.json again. The pipeline hook.

    Call it after gpu_imaging.gpu_mosaic has written <name>.json, <name>_valid.png
    and the Deep Zoom tiles. Output: <root>/products/hips/<name>/ (replaced).
    Returns the hips.json record. Takes about 2 min for a 31300 x 38500 mosaic.
    """
    import shutil

    sidecar, root = Path(sidecar), Path(root)
    t0 = time.time()
    rgb, valid, wcs, record = from_gpu_mosaic(sidecar, root / "cache")
    sidecar_info = json.loads(sidecar.read_text())
    name = sidecar_info["name"]
    if isinstance(sidecar_info.get("profile"), dict):
        record["profile"] = sidecar_info["profile"]  # provenance: the resolved display profile
    out = Path(out) if out else root / "products" / "hips" / name
    if out.exists() and not keep_deepest:  # a rebuild: old tiles outside the new coverage must not stay
        props = out / "properties"
        if not (props.exists() and "hips_builder         = roman_pipeline.hips" in props.read_text()):
            raise FileExistsError(f"{out} exists and is not a HiPS from this module; remove it by hand")
        shutil.rmtree(out)
    # r01060_052m38_F213_F158_F062_core_b1 -> region 052m38, profile "core" (tokens that are not filters or b<N>)
    toks = name.split("_")
    extra = [t for t in toks[2:] if not (t[:1] == "F" and t[1:].isdigit()) and not (t[:1] == "b" and t[1:].isdigit())]
    prof = (sidecar_info.get("profile") or {}).get("name") if isinstance(sidecar_info.get("profile"), dict) else None
    prof = prof or (" ".join(extra) if extra else None)
    if prof:
        record["profile_name"] = prof
    title = f"Roman {record['program']} {'/'.join(record['filters'])} ({toks[1]}{', ' + prof if prof else ''}, b{record['binning']})"
    info = write_hips(rgb, valid, wcs, out, title=title, record={**record, "wcs": wcs},
                      max_order=max_order, quality=quality, workers=workers, keep_deepest=keep_deepest)
    info["timing_s"]["load"] = round(time.time() - t0 - info["timing_s"]["total"], 1)
    (out / "hips.json").write_text(json.dumps(info, indent=2))
    write_index(out.parent)
    return info


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m roman_pipeline.hips", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("mosaic", help="HiPS from a GPU mosaic sidecar (<name>.json next to <name>.dzi)")
    b.add_argument("sidecar", type=Path)
    b.add_argument("--root", type=Path, default=Path("/tank/roman"))
    b.add_argument("--out", type=Path, default=None, help="default <root>/products/hips/<name>")
    b.add_argument("--max-order", type=int, default=None)
    b.add_argument("--quality", type=int, default=85)
    b.add_argument("--workers", type=int, default=None)
    b.add_argument("--keep-deepest", action="store_true",
                   help="keep the existing deepest-order tiles; rebuild only the coarser orders")
    f = sub.add_parser("finish", help="clean existing HiPS dirs for Aladin: remove orders below HIPS_ORDER_MIN, Allsky and placeholders")
    f.add_argument("dirs", type=Path, nargs="+")
    r = sub.add_parser("realpha", help="set alpha >= 1 in every tile of existing HiPS dirs (Aladin alpha-0 problem)")
    r.add_argument("dirs", type=Path, nargs="+")
    i = sub.add_parser("index", help="write <root>/products/hips/index.json")
    i.add_argument("--root", type=Path, default=Path("/tank/roman"))
    a = ap.parse_args(argv)
    if a.cmd == "mosaic":
        info = build_from_sidecar(a.sidecar, a.root, a.out, a.max_order, a.quality, a.workers, a.keep_deepest)
        print(json.dumps({k: info[k] for k in ("id", "hips_order", "tiles", "tiles_per_order", "area_deg2", "timing_s")}))
    elif a.cmd == "realpha":
        for d in a.dirs:
            print(d.name, realpha(d), "tiles re-encoded", flush=True)
    elif a.cmd == "finish":
        for d in a.dirs:
            print(d.name, finish_hips(d))
    else:
        idx = write_index(a.root / "products" / "hips")
        print(f"{len(idx['products'])} products")


if __name__ == "__main__":
    main()
