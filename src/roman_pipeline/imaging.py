"""Imagery from WFI L2 (_cal) and L3 (_coadd) products.

Units:
- L2 `data` is DN/s. meta.photometry.conversion_megajanskys converts DN/s to
  MJy/sr. This module converts L2 to MJy/sr so that L2 and L3 images share
  one scale.
- L3 `data` is MJy/sr. Pixels outside the input coverage are NaN (an edge
  skycell can be 95 % NaN).

Masks: an L2 pixel is bad if DQ has DO_NOT_USE (bit 0) or the value is not
finite. An L3 pixel is bad if the value is not finite or the weight is 0.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image

log = logging.getLogger(__name__)
Image.MAX_IMAGE_PIXELS = None

DO_NOT_USE = 1

# Mean wavelength in micrometres (Roman data handbook, WFI optical elements).
FILTER_WAVELENGTH = {
    "F062": 0.6340, "F087": 0.8719, "F106": 1.0595, "F129": 1.2936,
    "F146": 1.4724, "F158": 1.5791, "F184": 1.8418, "F213": 2.1255,
}


@dataclass
class Frame:
    data: np.ndarray          # float32, MJy/sr, NaN where bad
    wcs: object               # gwcs.WCS
    meta: dict                # small, JSON-safe summary
    path: Path


def _meta_get(meta, dotted, default=None):
    o = meta
    try:
        for part in dotted.split("."):
            o = o[part]
        return o
    except (KeyError, TypeError, AttributeError):
        return default


def load_frame(path: str | Path) -> Frame:
    import roman_datamodels as rdm

    path = Path(path)
    with rdm.open(path) as m:
        kind = type(m).__name__
        data = np.array(m.data, dtype=np.float32)
        meta = m.meta
        if kind == "ImageModel":  # L2
            conv = _meta_get(meta, "photometry.conversion_megajanskys")
            bad = ((np.asarray(m.dq) & DO_NOT_USE) != 0) | ~np.isfinite(data)
            if conv:
                data *= np.float32(conv)
            units = "MJy/sr" if conv else "DN/s"
        elif kind == "MosaicModel":  # L3
            bad = ~np.isfinite(data) | (np.asarray(m.weight) <= 0)
            units = "MJy/sr"
        else:
            raise ValueError(f"{path.name}: unsupported model type {kind}")
        data[bad] = np.nan
        summary = {
            "model": kind,
            "filename": path.name,
            "optical_element": str(_meta_get(meta, "instrument.optical_element")),
            "detector": str(_meta_get(meta, "instrument.detector", "")) or None,
            "program": int(_meta_get(meta, "observation.program", 0) or 0),
            "skycell": _meta_get(meta, "wcsinfo.skycell_name"),
            "units": units,
            "start_time": str(_meta_get(meta, "exposure.start_time", "") or _meta_get(meta, "coadd_info.time_first", "")),
            "pixel_area_sr": _meta_get(meta, "photometry.pixel_area"),
            "shape": list(data.shape),
        }
        wcs = meta.wcs
    return Frame(data=data, wcs=wcs, meta=summary, path=path)


# --- stretch ---------------------------------------------------------------

def robust_limits(data: np.ndarray, lo: float = 0.5, hi: float = 99.8,
                  sample: int = 2_000_000) -> tuple[float, float]:
    v = data[np.isfinite(data)]
    if v.size == 0:
        return 0.0, 1.0
    if v.size > sample:
        v = np.random.default_rng(0).choice(v, sample, replace=False)
    a, b = np.percentile(v, [lo, hi])
    return float(a), float(b if b > a else a + 1e-6)


def sky_level(data: np.ndarray, sample: int = 2_000_000) -> tuple[float, float]:
    """Sigma-clipped median and sigma of the sky."""
    from astropy.stats import sigma_clipped_stats

    v = data[np.isfinite(data)]
    if v.size > sample:
        v = np.random.default_rng(1).choice(v, sample, replace=False)
    _, med, std = sigma_clipped_stats(v, sigma=3.0, maxiters=5)
    return float(med), float(std)


def stretch(data: np.ndarray, method: str = "asinh", lo: float | None = None,
            hi: float | None = None, softening: float = 3.0) -> np.ndarray:
    """Return float32 in [0, 1]; NaN pixels become 0.

    asinh: the sky level maps to 0 and the softening (in sky sigma) sets where
    the curve changes from linear to logarithmic.
    """
    if method == "asinh":
        sky, sig = sky_level(data)
        lo = sky - 1.0 * sig if lo is None else lo
        _, hi_auto = robust_limits(data, 0.5, 99.95)
        hi = hi_auto if hi is None else hi
        beta = max(softening * sig, 1e-12)
        x = np.arcsinh((data - lo) / beta) / np.arcsinh((hi - lo) / beta)
    elif method == "linear":
        lo_a, hi_a = robust_limits(data)
        lo, hi = (lo_a if lo is None else lo), (hi_a if hi is None else hi)
        x = (data - lo) / (hi - lo)
    elif method == "log":
        lo_a, hi_a = robust_limits(data, 1.0, 99.9)
        lo, hi = (lo_a if lo is None else lo), (hi_a if hi is None else hi)
        x = np.log10(1 + 999 * np.clip((data - lo) / (hi - lo), 0, 1)) / 3.0
    else:
        raise ValueError(method)
    x = np.nan_to_num(np.clip(x, 0, 1), nan=0.0)
    return x.astype(np.float32)


def bin_image(data: np.ndarray, factor: int) -> np.ndarray:
    """Block mean that ignores NaN pixels."""
    if factor <= 1:
        return data
    import warnings

    ny, nx = (s // factor * factor for s in data.shape[:2])
    d = data[:ny, :nx].reshape(ny // factor, factor, nx // factor, factor, *data.shape[2:])
    with np.errstate(invalid="ignore"), warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN blocks give NaN: that is the intent
        return np.nanmean(d, axis=(1, 3), dtype=np.float32).astype(np.float32)


def to_uint8(x01: np.ndarray) -> np.ndarray:
    return (np.clip(x01, 0, 1) * 255 + 0.5).astype(np.uint8)


def save_png(x01: np.ndarray, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Flip vertically: array row 0 is the bottom of the sky image.
    arr = x01[::-1] if x01.dtype == np.uint8 else to_uint8(x01[::-1])
    Image.fromarray(np.ascontiguousarray(arr)).save(path, optimize=True)
    return path


def save_tiff16(x01: np.ndarray, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    arr = (np.clip(x01[::-1], 0, 1) * 65535 + 0.5).astype(np.uint16)
    if arr.ndim == 2:
        Image.fromarray(arr, mode="I;16").save(path, compression="tiff_deflate")
    else:  # RGB 16-bit: write with tifffile when present, else 8-bit
        try:
            import tifffile

            tifffile.imwrite(path, arr, compression="deflate", photometric="rgb")
        except ImportError:
            Image.fromarray((arr >> 8).astype(np.uint8)).save(path, compression="tiff_deflate")
    return path


# --- products --------------------------------------------------------------

def render_single(path: Path, out_dir: Path, method: str = "asinh", binning: int = 1,
                  tiff: bool = False) -> dict:
    f = load_frame(path)
    d = bin_image(f.data, binning)
    x = stretch(d, method)
    stem = path.name.rsplit(".", 1)[0]
    png = save_png(x, out_dir / f"{stem}_{method}_b{binning}.png")
    out = {"png": str(png), **f.meta}
    if tiff:
        out["tiff"] = str(save_tiff16(x, out_dir / f"{stem}_{method}_b{binning}.tif"))
    return out


def lupton_rgb_u8(r: np.ndarray, g: np.ndarray, b: np.ndarray, q: float = 8.0,
                  stretch_sigma: float = 40.0, rows: int = 1024, balance: str = "flux",
                  black_sigma: float = 1.0) -> np.ndarray:
    """Same result as to_uint8(lupton_rgb(...)), with low memory use.

    The sky statistics come from the full bands once. The composite is then
    made in strips of `rows` rows, so the only full-size output is the uint8
    array (3 bytes per pixel). A mosaic of 31,301 x 38,501 px used more than
    64 GB with lupton_rgb (2026-12-08).
    """
    stats = [sky_level(c) for c in (r, g, b)]
    H, W = r.shape
    out = np.empty((H, W, 3), np.uint8)
    for y0 in range(0, H, rows):
        sl = slice(y0, min(H, y0 + rows))
        out[sl] = to_uint8(lupton_rgb(r[sl], g[sl], b[sl], q, stretch_sigma, sky_stats=stats, balance=balance,
                                      black_sigma=black_sigma))
    return out


def band_scales(stats: list, balance: str) -> list[float]:
    """Divisor per band.

    flux:  one common divisor (the median of the 3 sky sigmas). The bands are
           in MJy/sr (f_nu per solid angle), so the colour follows the f_nu
           ratios between the filters.
    noise: each band divided by its own sky sigma. The noise has the same
           weight in each band. Bands with high sky noise (F213, thermal) then
           look weak (measured 2026-12-08: sigma F213 0.035, F158 0.015,
           F062 0.006 MJy/sr gave green-cyan galaxies).
    """
    sig = [max(s[1], 1e-12) for s in stats]
    if balance == "noise":
        return sig
    if balance == "flux":
        return [float(np.median(sig))] * len(sig)
    raise ValueError(balance)


def lupton_rgb(r: np.ndarray, g: np.ndarray, b: np.ndarray, q: float = 8.0,
               stretch_sigma: float = 40.0, sky_stats: list | None = None,
               balance: str = "flux", black_sigma: float = 1.0) -> np.ndarray:
    """Lupton et al. (2004) asinh colour composite with a common stretch.

    Each band gets a black point at sky + black_sigma x (sky sigma of that
    band), then is divided by the scale from band_scales(). With one common
    divisor, the noise of the bands differs in display units (F213 2.4x,
    F062 0.4x of F158 in program 1060), and the positive half of the noise
    tinted the background. A black point in units of each band's own sigma
    removes the same fraction of the noise in each band, so the background
    is neutral. sky_stats: [(sky, sigma)] x 3, to use the same values for each
    strip of a large image.
    """
    stats = sky_stats or [sky_level(c) for c in (r, g, b)]
    scales = band_scales(stats, balance)
    chans = []
    for k, c in enumerate((r, g, b)):
        black = stats[k][0] + black_sigma * stats[k][1]
        chans.append(np.nan_to_num((c - black) / scales[k], nan=0.0))
    r_, g_, b_ = chans
    i = (r_ + g_ + b_) / 3.0
    i_safe = np.where(i <= 0, 1e-12, i)
    f = np.arcsinh(q * i_safe / stretch_sigma) / (q * i_safe)
    rgb = np.stack([r_ * f, g_ * f, b_ * f], axis=-1)
    rgb[i <= 0] = 0
    m = rgb.max(axis=-1, keepdims=True)
    rgb = np.where(m > 1, rgb / np.maximum(m, 1e-12), rgb)
    return np.clip(rgb, 0, 1).astype(np.float32)


def same_grid(frames: list[Frame]) -> bool:
    shapes = {tuple(f.data.shape) for f in frames}
    cells = {f.meta.get("skycell") for f in frames}
    return len(shapes) == 1 and len(cells) == 1 and None not in cells


def render_rgb(paths: list[Path], out_path: Path, binning: int = 1, q: float = 8.0,
               stretch_sigma: float = 40.0) -> dict:
    """RGB from 3 L3 coadds of the same skycell (same pixel grid).

    The paths are sorted by wavelength: the longest wavelength is red.
    """
    frames = [load_frame(p) for p in paths]
    if len(frames) != 3:
        raise ValueError("give 3 coadds")
    if not same_grid(frames):
        raise ValueError("RGB needs 3 coadds of one skycell (same pixel grid)")
    frames.sort(key=lambda f: FILTER_WAVELENGTH.get(f.meta["optical_element"], 0), reverse=True)
    r, g, b = (bin_image(f.data, binning) for f in frames)
    rgb = lupton_rgb(r, g, b, q=q, stretch_sigma=stretch_sigma)
    save_png(rgb, out_path)
    return {"png": str(out_path), "red": frames[0].meta["optical_element"],
            "green": frames[1].meta["optical_element"], "blue": frames[2].meta["optical_element"],
            "skycell": frames[0].meta["skycell"]}


# --- skycell mosaics -------------------------------------------------------

def skycell_origin(path: Path) -> tuple[str, float, float]:
    """Projection region key and the pixel origin of this skycell in it.

    All skycells of one projection region share one tangent plane, one pixel
    scale and one orientation. So their pixel grids differ only by an integer
    shift. The shift comes from the projection centre position in each skycell
    frame. In the L3 file, meta.wcsinfo gives it as x_ref, y_ref (the _asn.json
    calls the same values x0_projection, y0_projection), and ra_ref, dec_ref is
    the projection centre (checked on romancal 1.2.0 products, 2026-12-08).
    """
    import roman_datamodels as rdm

    with rdm.open(path) as m:
        w = m.meta.wcsinfo
        key = f"{float(w['ra_ref']):.6f},{float(w['dec_ref']):.6f}"
        return key, float(w["x_ref"]), float(w["y_ref"])


def mosaic_skycells(paths: list[Path], binning: int = 4, trim: int = 100) -> tuple[np.ndarray, dict]:
    """Assemble L3 skycells of one filter and one projection region.

    trim: remove this many pixels on each side (the 100 px overlap border of a
    5000 px skycell, about 5 arcsec), so that each sky position comes from one
    skycell core. Where a core pixel is NaN, the overlap pixel of a neighbour
    fills it if available.
    """
    origins = {}
    for p in paths:
        key, x0, y0 = skycell_origin(p)
        origins[p] = (key, -x0, -y0)
    keys = {v[0] for v in origins.values()}
    if len(keys) != 1:
        raise ValueError(f"skycells span {len(keys)} projection regions; mosaic one region at a time")
    xs = [v[1] for v in origins.values()]
    ys = [v[2] for v in origins.values()]
    n = 5000
    xmin, ymin = min(xs), min(ys)
    W = int(round(max(xs) - xmin)) + n
    H = int(round(max(ys) - ymin)) + n
    Wb, Hb = W // binning + 1, H // binning + 1
    log.info("mosaic %d skycells -> %d x %d px (binned %d: %d x %d)", len(paths), W, H, binning, Wb, Hb)
    out = np.full((Hb, Wb), np.nan, np.float32)
    filled_core = np.zeros((Hb, Wb), bool)
    for p in paths:
        _, ox, oy = origins[p]
        f = load_frame(p)
        d = f.data
        X0, Y0 = int(round(ox - xmin)), int(round(oy - ymin))
        # Place the overlap first, then the core over it.
        for core in (False, True):
            t = trim if core else 0
            sub = d[t:n - t, t:n - t]
            xb0, yb0 = (X0 + t) // binning, (Y0 + t) // binning
            sb = bin_image(sub, binning)
            hh, ww = sb.shape
            hh, ww = min(hh, Hb - yb0), min(ww, Wb - xb0)
            tgt = out[yb0:yb0 + hh, xb0:xb0 + ww]
            src = sb[:hh, :ww]
            fc = filled_core[yb0:yb0 + hh, xb0:xb0 + ww]
            put = np.isfinite(src) & (~fc if not core else True)
            tgt[put] = src[put]
            if core:
                fc |= np.isfinite(src)
    info = {"n_skycells": len(paths), "projection_region": next(iter(keys)),
            "full_size_px": [W, H], "binning": binning, "shape": list(out.shape)}
    return out, info


# --- exposure focal-plane mosaic (18 detectors) -----------------------------

def focal_plane_mosaic(paths: list[Path], block: int = 8, oversize: float = 1.5) -> tuple[np.ndarray, dict]:
    """Quick-look mosaic of the L2 detectors of one exposure.

    Each detector is block-averaged (block x block). The forward WCS maps the
    block centres to the sky. A tangent projection at the mean position takes
    them to an output grid whose pixel is `oversize` times larger than a block,
    so each output pixel gets at least one sample. This is a display product:
    it does not conserve flux and it does not resample with drizzle.
    """
    frames = [load_frame(p) for p in paths]
    pts = []
    for f in frames:
        b = bin_image(f.data, block)
        ny, nx = b.shape
        yy, xx = np.mgrid[0:ny, 0:nx]
        xc, yc = xx * block + (block - 1) / 2, yy * block + (block - 1) / 2
        ra, dec = f.wcs(xc.ravel(), yc.ravel())
        pts.append((np.asarray(ra), np.asarray(dec), b.ravel()))
    ra = np.concatenate([p[0] for p in pts])
    dec = np.concatenate([p[1] for p in pts])
    val = np.concatenate([p[2] for p in pts])
    ra0 = math.degrees(math.atan2(np.mean(np.sin(np.radians(ra))), np.mean(np.cos(np.radians(ra)))))
    dec0 = float(np.mean(dec))
    # Gnomonic projection.
    r, d, r0, d0 = np.radians(ra), np.radians(dec), math.radians(ra0), math.radians(dec0)
    cosc = np.sin(d0) * np.sin(d) + np.cos(d0) * np.cos(d) * np.cos(r - r0)
    xi = np.degrees(np.cos(d) * np.sin(r - r0) / cosc)
    eta = np.degrees((np.cos(d0) * np.sin(d) - np.sin(d0) * np.cos(d) * np.cos(r - r0)) / cosc)
    scale_deg = 0.11 / 3600 * block * oversize
    ix = np.floor((-xi - (-xi).min()) / scale_deg).astype(int)  # east to the left
    iy = np.floor((eta - eta.min()) / scale_deg).astype(int)
    W, H = ix.max() + 1, iy.max() + 1
    acc = np.zeros((H, W), np.float64)
    cnt = np.zeros((H, W), np.int32)
    ok = np.isfinite(val)
    np.add.at(acc, (iy[ok], ix[ok]), val[ok])
    np.add.at(cnt, (iy[ok], ix[ok]), 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        img = (acc / cnt).astype(np.float32)
    img[cnt == 0] = np.nan
    info = {"n_detectors": len(frames), "center_ra": ra0, "center_dec": dec0,
            "pixel_arcsec": 0.11 * block * oversize, "shape": [int(H), int(W)],
            "detectors": sorted(f.meta["detector"] or "" for f in frames)}
    return img, info


# --- deep-zoom tiles -------------------------------------------------------

def write_dzi(img8: np.ndarray, out_dir: Path, name: str, tile: int = 512, fmt: str = "jpg",
              quality: int = 90) -> Path:
    """Write a Deep Zoom Image pyramid (OpenSeadragon format).

    img8: uint8 array (H, W) or (H, W, 3), already flipped to display order.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    files = out_dir / f"{name}_files"
    H0, W0 = img8.shape[:2]
    max_level = math.ceil(math.log2(max(H0, W0)))
    im = Image.fromarray(img8)
    for level in range(max_level, -1, -1):
        if level < max_level:  # each level is half the size of the level above it
            im = im.resize((max(1, math.ceil(im.width / 2)), max(1, math.ceil(im.height / 2))),
                           Image.Resampling.LANCZOS)
        w, h = im.width, im.height
        ld = files / str(level)
        ld.mkdir(parents=True, exist_ok=True)
        for ty in range(math.ceil(h / tile)):
            for tx in range(math.ceil(w / tile)):
                box = (tx * tile, ty * tile, min((tx + 1) * tile, w), min((ty + 1) * tile, h))
                t = im.crop(box)
                if fmt == "jpg":
                    t.convert("RGB").save(ld / f"{tx}_{ty}.jpg", quality=quality)
                else:
                    t.save(ld / f"{tx}_{ty}.png")
    dzi = out_dir / f"{name}.dzi"
    dzi.write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Image xmlns="http://schemas.microsoft.com/deepzoom/2008" Format="{fmt}" Overlap="0" '
        f'TileSize="{tile}"><Size Width="{W0}" Height="{H0}"/></Image>\n'
    )
    return dzi


def write_sidecar(path: Path, info: dict) -> None:
    path.with_suffix(".json").write_text(json.dumps(info, indent=2, default=str))
