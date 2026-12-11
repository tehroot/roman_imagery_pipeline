#!/usr/bin/env python3
"""Skybox render daemon. Runs on big-dumb (A100) and stays running.

The process keeps CUDA initialised and the kernels compiled, so a request
costs only the transfer and the computation. It listens on 127.0.0.1 only.
The C240 reaches it through an ssh tunnel (key roman_pipeline).

This file has no dependency on the rest of the package (cupy, numpy, PIL).

POST /render   body: an .npz file
  "spec"      uint8 array of UTF-8 JSON (see below)
  "cell_<i>"  float16 (h, w), one binned skycell (NaN = no data)
  spec = {
    "out": {"ra": deg, "dec": deg, "width": px, "height": px, "scale": deg/px},
    "filters": [red, green, blue] or [single],
    "cells": [{"i": index, "filter": "F158", "name": "052m38x31y55",
               "crval": [ra, dec], "crpix0": [x, y] (0-based, binned px),
               "cdelt": deg/px (binned), "pc": [[..],[..]],
               "core": [xmin, xmax, ymin, ymax] (core of the uncropped cell, this frame)}],
    "balance": "flux" | "noise", "black_sigma": 1.0, "q": 8.0, "stretch_sigma": 40.0,
    "match": true, "return_data": false
  }
Answer: .npz with "png" (uint8 bytes), "info" (UTF-8 JSON) and, with
return_data, "data_<filter>" float32 (height, width), row 0 = south.

Method:
1. The output grid is a north-up gnomonic (TAN) projection at (ra, dec):
   x increases to the west (east is left), y to the north.
2. For each cell: the output pixels inside the cell footprint go to RA/Dec
   and then to cell pixels through the cell TAN projection (analytic, the
   same transform as the skycell gwcs). Bilinear sampling.
3. Sky matching between cells of one filter: median difference on the
   output pixels that both cells cover; least-squares offsets, mean 0.
4. Combination: a core pixel (inside the trimmed cell) wins over an
   overlap pixel.
5. Lupton RGB (flux balance, black point per band) or asinh for one band.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cupy as cp
import cupyx.scipy.ndimage as ndi
import numpy as np
from PIL import Image

try:  # in the package (tests, C240)
    from roman_pipeline import profile_core
except ImportError:  # on big-dumb: profile_core.py is copied next to this file
    import profile_core

LOCK = threading.Lock()          # /render: one large render at a time per card (RENDER_LOCKS)
FALLBACK = -1                    # --fallback-device: a larger card for renders that do not fit (-1: none)
RENDER_LOCKS: dict[int, threading.Lock] = {}
TILE_SEM = threading.BoundedSemaphore(4)   # /tile: GPU workers at the same time (--tile-workers)
DEVICE = 0
STATS = {"requests": 0, "started": time.time(), "tiles": 0, "tiles_empty": 0, "tile_gpu_s": 0.0,
         "tile_encode_s": 0.0}
_STATS_LOCK = threading.Lock()


def _count(**kw) -> None:
    with _STATS_LOCK:
        for k, v in kw.items():
            STATS[k] = STATS.get(k, 0) + v


# --- projections -----------------------------------------------------------

def tan_inverse(xi, eta, ra0, dec0):
    """Gnomonic (xi, eta in radians) -> RA, Dec in radians."""
    rho = cp.sqrt(xi * xi + eta * eta)
    c = cp.arctan(rho)
    sinc, cosc = cp.sin(c), cp.cos(c)
    sd0, cd0 = math.sin(dec0), math.cos(dec0)
    with np.errstate(invalid="ignore", divide="ignore"):
        dec = cp.arcsin(cosc * sd0 + cp.where(rho > 0, eta * sinc * cd0 / cp.where(rho > 0, rho, 1), 0))
    ra = ra0 + cp.arctan2(xi * sinc, rho * cd0 * cosc - eta * sd0 * sinc)
    return ra, dec


def tan_forward(ra, dec, ra0, dec0):
    """RA, Dec (radians) -> gnomonic xi, eta (radians) about (ra0, dec0)."""
    cd = cp.cos(dec)
    cosc = math.sin(dec0) * cp.sin(dec) + math.cos(dec0) * cd * cp.cos(ra - ra0)
    xi = cd * cp.sin(ra - ra0) / cosc
    eta = (math.cos(dec0) * cp.sin(dec) - math.sin(dec0) * cd * cp.cos(ra - ra0)) / cosc
    return xi, eta, cosc


def _centre(out):
    """Pixel of the projection centre (ra, dec). Default: the image centre. An export block
    gives the centre of the whole region in its own pixel frame (cx, cy), so all blocks
    share one projection and fit together without seams."""
    return out.get("cx", (out["width"] - 1) / 2), out.get("cy", (out["height"] - 1) / 2)


def out_to_sky(x, y, out):
    """Output pixel (x, y), 0-based, y up -> RA, Dec (radians)."""
    s = math.radians(out["scale"])
    cx, cy = _centre(out)
    xi = -(x - cx) * s  # east is left: RA increases to the left
    eta = (y - cy) * s
    return tan_inverse(xi, eta, math.radians(out["ra"]), math.radians(out["dec"]))


def sky_to_out(ra, dec, out):
    s = math.radians(out["scale"])
    cx, cy = _centre(out)
    xi, eta, cosc = tan_forward(ra, dec, math.radians(out["ra"]), math.radians(out["dec"]))
    return cx - xi / s, cy + eta / s, cosc


def sky_to_cell(ra, dec, cell):
    """RA, Dec -> 0-based cell pixel. FITS TAN: (xi, eta) = cdelt * PC @ (p - crpix)."""
    xi, eta, cosc = tan_forward(ra, dec, math.radians(cell["crval"][0]), math.radians(cell["crval"][1]))
    d = math.radians(cell["cdelt"])
    pinv = np.linalg.inv(np.array(cell["pc"], float))
    u = pinv[0, 0] * xi / d + pinv[0, 1] * eta / d
    v = pinv[1, 0] * xi / d + pinv[1, 1] * eta / d
    return cell["crpix0"][0] + u, cell["crpix0"][1] + v, cosc


def cell_to_sky(x, y, cell):
    d = math.radians(cell["cdelt"])
    pc = np.array(cell["pc"], float)
    dx, dy = x - cell["crpix0"][0], y - cell["crpix0"][1]
    xi = d * (pc[0, 0] * dx + pc[0, 1] * dy)
    eta = d * (pc[1, 0] * dx + pc[1, 1] * dy)
    return tan_inverse(xi, eta, math.radians(cell["crval"][0]), math.radians(cell["crval"][1]))


# --- resampling ------------------------------------------------------------

def resample_cell(arr: cp.ndarray, cell: dict, out: dict, order: int = 1):
    """Return (y0, x0, layer, core) on the output grid, or None if no overlap."""
    h, w = arr.shape
    # Footprint on the output grid from a ring of cell edge points.
    t = cp.linspace(0, 1, 33)
    ex = cp.concatenate([t * (w - 1), cp.full(33, w - 1.0), (1 - t) * (w - 1), cp.zeros(33)])
    ey = cp.concatenate([cp.zeros(33), t * (h - 1), cp.full(33, h - 1.0), (1 - t) * (h - 1)])
    ra, dec = cell_to_sky(ex, ey, cell)
    ox, oy, cosc = sky_to_out(ra, dec, out)
    if not bool((cosc > 0).all()):
        return None
    x0 = max(0, int(math.floor(float(ox.min()))) - 1)
    x1 = min(out["width"], int(math.ceil(float(ox.max()))) + 2)
    y0 = max(0, int(math.floor(float(oy.min()))) - 1)
    y1 = min(out["height"], int(math.ceil(float(oy.max()))) + 2)
    if x1 <= x0 or y1 <= y0:
        return None
    yy, xx = cp.mgrid[y0:y1, x0:x1].astype(cp.float64)
    ra, dec = out_to_sky(xx, yy, out)
    cx, cy, _ = sky_to_cell(ra, dec, cell)
    coords = cp.stack([cy.astype(cp.float32), cx.astype(cp.float32)])  # cupyx needs one array, not a list
    # order 1 = bilinear; order 0 = nearest (exact pixel values, blocks when zoomed in)
    layer = ndi.map_coordinates(arr.astype(cp.float32), coords, order=order, mode="constant", cval=cp.nan)
    if "core" in cell:  # core of the uncropped cell, in this (cropped) frame
        cx0, cx1, cy0, cy1 = cell["core"]
    else:
        tr = cell.get("trim", 0)
        cx0, cx1, cy0, cy1 = tr, w - 1 - tr, tr, h - 1 - tr
    core = (cx >= cx0) & (cx <= cx1) & (cy >= cy0) & (cy <= cy1) & cp.isfinite(layer)
    if not bool(cp.isfinite(layer).any()):
        return None
    return y0, x0, layer, core


def match_layers(layers: list, min_pix: int = 200) -> tuple[list[float], dict]:
    n = len(layers)
    rows, rhs, wts = [], [], []
    for i in range(n):
        yi, xi, li, _ = layers[i]
        for j in range(i + 1, n):
            yj, xj, lj, _ = layers[j]
            ya, yb = max(yi, yj), min(yi + li.shape[0], yj + lj.shape[0])
            xa, xb = max(xi, xj), min(xi + li.shape[1], xj + lj.shape[1])
            if yb <= ya or xb <= xa:
                continue
            a = li[ya - yi:yb - yi, xa - xi:xb - xi]
            b = lj[ya - yj:yb - yj, xa - xj:xb - xj]
            ok = cp.isfinite(a) & cp.isfinite(b)
            k = int(ok.sum())
            if k < min_pix:
                continue
            r = np.zeros(n)
            r[i], r[j] = 1, -1
            rows.append(r)
            rhs.append(float(cp.median((a - b)[ok])))
            wts.append(math.sqrt(k))
    if not rows:
        return [0.0] * n, {"pairs": 0}
    w = np.array(wts) / max(wts)
    M = np.vstack([np.array(rows) * w[:, None], np.ones(n)])
    o = np.linalg.lstsq(M, np.concatenate([np.array(rhs) * w, [0.0]]), rcond=None)[0]
    return [float(v) for v in o], {"pairs": len(rows), "offset_range": [float(o.min()), float(o.max())]}


def combine(layers: list, offsets: list[float], H: int, W: int) -> cp.ndarray:
    out = cp.full((H, W), cp.nan, cp.float32)
    is_core = cp.zeros((H, W), bool)
    for (y0, x0, layer, core), off in zip(layers, offsets):
        h, w = layer.shape
        tgt = out[y0:y0 + h, x0:x0 + w]
        tc = is_core[y0:y0 + h, x0:x0 + w]
        val = layer - off
        put = cp.isfinite(val) & (core | ~tc)
        tgt[put] = val[put]
        tc |= core
    return out


# --- stretch (same as gpu_mosaic_worker) -------------------------------------

def sky_stats(a: cp.ndarray, n: int = 4_000_000, iters: int = 5) -> tuple[float, float]:
    v = a[cp.isfinite(a)]
    if v.size == 0:
        return 0.0, 1.0
    if v.size > n:
        v = v[cp.random.default_rng(0).integers(0, v.size, n)]
    for _ in range(iters):
        med, sd = cp.median(v), cp.std(v)
        v = v[cp.abs(v - med) <= 3 * sd]
    return float(cp.median(v)), float(max(cp.std(v), 1e-12))


def fill_holes(b: cp.ndarray, size: int = 5, iters: int = 2) -> cp.ndarray:
    """Display only: fill small NaN holes (pixels flagged in the coadd, e.g. by
    outlier detection on a steep galaxy core) with the normalized local mean.
    A hole larger than about size x iters px, or an area with no coverage,
    stays NaN, because its window has no finite pixel."""
    for _ in range(iters):
        fin = cp.isfinite(b)
        if bool(fin.all()):
            break
        num = ndi.uniform_filter(cp.where(fin, b, 0).astype(cp.float32), size=size, mode="constant")
        den = ndi.uniform_filter(fin.astype(cp.float32), size=size, mode="constant")
        b = cp.where(fin, b, cp.where(den > 0.2, num / cp.maximum(den, 1e-6), cp.nan))
    return b


def fill_partial(ch: list) -> list:
    """Pixels with data in some bands only (saturated cores are masked in
    different pixels per band) get the brightest of their finite bands in the
    missing bands, so they show as saturated white, not as a false colour."""
    fin = [cp.isfinite(c) for c in ch]
    partial = (fin[0] | fin[1] | fin[2]) & ~(fin[0] & fin[1] & fin[2])
    m = cp.maximum(cp.maximum(cp.where(fin[0], ch[0], -cp.inf), cp.where(fin[1], ch[1], -cp.inf)),
                   cp.where(fin[2], ch[2], -cp.inf))
    return [cp.nan_to_num(cp.where(partial & ~f, m, c), nan=0.0) for c, f in zip(ch, fin)]


FILTER_WL = {"F062": 0.6340, "F087": 0.8719, "F106": 1.0595, "F129": 1.2936,
             "F146": 1.4724, "F158": 1.5791, "F184": 1.8418, "F213": 2.1255}


def band_scales(bands, stats, balance: str, filters: list[str]) -> tuple[list[float], dict]:
    """Divisor per band (a larger divisor makes the band weaker).

    flux:   one common divisor (median sky sigma): colour = f_nu ratios (MJy/sr).
    noise:  each band's own sky sigma: equal noise weight per band.
    photon: f_nu -> photon rate, x (lambda_ref / lambda): F062 gains 2.5x, F213 0.74x
            relative to F158. Still physical.
    white:  the median of the bright pixels (> 5 sigma in all bands, below the 99.9th
            percentile) becomes neutral. A display white balance: an average object
            is white, and bluer or redder objects keep their difference from it.
    """
    sig = [sd for _, sd in stats]
    common = float(np.median(sig))
    info = {"balance": balance}
    if balance == "noise":
        return sig, info
    if balance == "photon":
        wl = [FILTER_WL.get(f, 1.0) for f in filters]
        ref = wl[len(wl) // 2]
        return [common * w / ref for w in wl], info  # band x ref/w  ==  divide by w/ref
    if balance == "white":
        sub = [b - s for b, (s, _) in zip(bands, stats)]
        ok = cp.ones(bands[0].shape, bool)
        for x, sd in zip(sub, sig):
            ok &= cp.isfinite(x) & (x > 5 * sd)
        n = int(ok.sum())
        info["white_pixels"] = n
        if n >= 500:
            tot = sum(sub)
            hi = cp.percentile(tot[ok], 99.9)
            ok &= tot < hi
            med = [float(cp.median(x[ok])) for x in sub]
            mean = float(np.mean(med))
            info["white_medians"] = med
            return [common * m / mean for m in med], info
        info["white_fallback"] = "flux (too few bright pixels)"
    return [common] * len(sig), info


def lupton_u8(bands, stats, q, stretch_sigma, balance, black_sigma, filters):
    scales, binfo = band_scales(bands, stats, balance, filters)
    STATS["last_balance"] = binfo
    ch = [(b - s - black_sigma * sd) / k for b, (s, sd), k in zip(bands, stats, scales)]
    ch = fill_partial(ch)
    i = (ch[0] + ch[1] + ch[2]) / 3.0
    i_safe = cp.where(i <= 0, 1e-12, i)
    f = cp.arcsinh(q * i_safe / stretch_sigma) / (q * i_safe)
    rgb = cp.stack([c * f for c in ch], axis=-1)
    rgb[i <= 0] = 0
    m = rgb.max(axis=-1, keepdims=True)
    rgb = cp.where(m > 1, rgb / cp.maximum(m, 1e-12), rgb)
    return (cp.clip(rgb, 0, 1) * 255 + 0.5).astype(cp.uint8)


def asinh_u8(band, stats, softening=3.0):
    sky, sig = stats
    v = band[cp.isfinite(band)]
    hi = float(cp.percentile(v[:: max(1, v.size // 4_000_000)], 99.95)) if v.size else 1.0
    lo = sky - sig
    beta = max(softening * sig, 1e-12)
    x = cp.arcsinh((band - lo) / beta) / math.asinh(max((hi - lo) / beta, 1e-6))
    return (cp.nan_to_num(cp.clip(x, 0, 1), nan=0.0) * 255 + 0.5).astype(cp.uint8)


# --- request handling ------------------------------------------------------

def render(npz) -> tuple[bytes, dict, dict]:
    spec = json.loads(bytes(npz["spec"]).decode())
    out = spec["out"]
    H, W = out["height"], out["width"]
    t0 = time.time()
    bands, band_info, data = [], {}, {}
    for filt in spec["filters"]:
        layers, used = [], []
        for cell in spec["cells"]:
            if cell["filter"] != filt:
                continue
            arr = cp.asarray(npz[f"cell_{cell['i']}"])
            r = resample_cell(arr, cell, out, 0 if spec.get("interp") == "nearest" else 1)
            if r is not None:
                layers.append(r)
                used.append(cell)
        if not layers:
            bands.append(cp.full((H, W), cp.nan, cp.float32))
            band_info[filt] = {"cells_used": 0}
            continue
        if spec.get("fixed_offsets"):  # export blocks: offsets from the whole region (cell["offset"])
            offs, minfo = [float(c.get("offset", 0.0)) for c in used], {"fixed": True}
        elif spec.get("match", True):
            offs, minfo = match_layers(layers)
        else:
            offs, minfo = [0.0] * len(layers), {"pairs": 0}
        b = combine(layers, offs, H, W)
        bands.append(b)
        band_info[filt] = {"cells_used": len(layers), "match": minfo,
                           "offsets": {c.get("name", str(c["i"])): o for c, o in zip(used, offs)}}
        del layers
    t_resample = time.time() - t0
    if spec.get("return_data"):
        for f, b in zip(spec["filters"], bands):
            data[f"data_{f}"] = cp.asnumpy(b)  # science values: no hole filling
    if spec.get("fill_holes", True):
        bands = [fill_holes(b) for b in bands]
    valid = cp.zeros((H, W), bool)
    for b in bands:
        valid |= cp.isfinite(b)
    prof = spec.get("profile")
    psf_info = None
    if prof and prof.get("psf_match"):
        bands, psf_info = profile_core.psf_match(cp, bands, spec["filters"], out["scale"] * 3600)
    fixed = spec.get("fixed")  # export blocks: band stats and stretch limits of the whole region
    stats = [tuple(v) for v in fixed["stats"]] if fixed else [sky_stats(b) for b in bands]
    if spec.get("return_display_bands"):
        # For the WebGL shader: display-ready bands (sky-matched, holes filled, PSF-matched
        # if the profile asks), float16, display order (row 0 = north), NaN = no data.
        data["display_bands"] = cp.asnumpy(cp.stack([b[::-1] for b in bands]).astype(cp.float16))
    prof_info = None
    if prof and fixed:
        if prof["mode"] == "rgb":
            y = profile_core.rgb_block(cp, bands, spec["filters"], prof, stats, fixed.get("ip"))
        else:
            x = profile_core.scalar_stretch(cp, profile_core.scalar_image(cp, bands, stats, prof), fixed["prm"], prof)
            y = cp.stack([x, x, x], axis=-1)
        prof_info = {"profile": prof.get("name"), "mode": prof["mode"], "fixed": True}
        img = profile_core.to_u8(cp, y)
        if len(bands) == 3 or spec.get("raw_rgba"):
            img = cp.concatenate([img, (valid * 255).astype(cp.uint8)[..., None]], axis=-1)
            mode = "RGBA"
        else:
            img = cp.stack([img[..., 0], (valid * 255).astype(cp.uint8)], axis=-1)
            mode = "LA"
    elif prof:
        y, prof_info = profile_core.apply(cp, bands, spec["filters"], prof, stats=stats)
        img = profile_core.to_u8(cp, y)
        if len(bands) == 3:
            img = cp.concatenate([img, (valid * 255).astype(cp.uint8)[..., None]], axis=-1)
            mode = "RGBA"
        else:
            img = cp.stack([img[..., 0], (valid * 255).astype(cp.uint8)], axis=-1)
            mode = "LA"
    elif len(bands) == 3:
        img = lupton_u8(bands, stats, spec.get("q", 8.0), spec.get("stretch_sigma", 40.0),
                        spec.get("balance", "flux"), spec.get("black_sigma", 1.0), spec["filters"])
        alpha = (valid * 255).astype(cp.uint8)[..., None]
        img = cp.concatenate([img, alpha], axis=-1)
        mode = "RGBA"
    else:
        img = asinh_u8(bands[0], stats[0])
        img = cp.stack([img, (valid * 255).astype(cp.uint8)], axis=-1)
        mode = "LA"
    img = cp.asnumpy(img[::-1])  # display order: row 0 = north
    t_stretch = time.time() - t0 - t_resample
    buf = io.BytesIO()
    if spec.get("raw_rgba"):  # export blocks: the array, no PNG encoding
        data["rgba"] = img if mode == "RGBA" else np.concatenate(
            [np.repeat(img[..., :1], 3, axis=-1), img[..., 1:]], axis=-1)
    else:
        Image.fromarray(img, mode=mode).save(buf, format="PNG", compress_level=3)
    info = {"width": W, "height": H, "filters": spec["filters"], "bands": band_info,
            "balance": STATS.get("last_balance") if (len(bands) == 3 and not prof) else None,
            "profile": prof_info, "psf_match": psf_info, "display_stats": stats,
            "sky_stats": stats, "valid_fraction": float(valid.mean()),
            "timing": {"resample_s": round(t_resample, 3), "stretch_s": round(t_stretch, 3),
                       "total_gpu_s": round(time.time() - t0, 3)}}
    return buf.getvalue(), info, data


MIN_ALPHA = 1  # Aladin Lite 3.9.5 does not composite alpha-0 tile pixels over the layers below (hips.py)


def render_tile(npz) -> bytes | None:
    """One HiPS tile as WebP bytes (None: no data). See render_tile_rgba."""
    rgba = render_tile_rgba(npz)
    return None if rgba is None else encode_webp(rgba)


def encode_webp(rgba: np.ndarray) -> bytes:
    """WebP of an RGBA tile, on the CPU (outside the GPU slot)."""
    buf = io.BytesIO()
    Image.fromarray(rgba, mode="RGBA").save(buf, "WEBP", quality=85, method=4, exact=True)
    return buf.getvalue()


def render_tile_rgba(npz) -> np.ndarray | None:
    """One HiPS tile (512 x 512, [row, col], row 0 = top) as RGBA uint8 on the host. Fixed field
    values from the C240: per-cell sky offset, band stats, rgb normalisation (ip) or gray/chi
    limits (prm). Several threads may run this at once, each on its own CUDA stream."""
    spec = json.loads(bytes(npz["spec"]).decode())
    t = spec["tile"]
    ra, dec = tan_inverse(cp.asarray(npz["xi"], cp.float64), cp.asarray(npz["eta"], cp.float64),
                          math.radians(t["ra0"]), math.radians(t["dec0"]))
    H, W = ra.shape
    bands = []
    for filt in spec["filters"]:
        out = cp.full((H, W), cp.nan, cp.float32)
        is_core = cp.zeros((H, W), bool)
        for cell in spec["cells"]:
            if cell["filter"] != filt:
                continue
            arr = cp.asarray(npz[f"cell_{cell['i']}"]).astype(cp.float32)
            h, w = arr.shape
            cx, cy, cosc = sky_to_cell(ra, dec, cell)
            cx = cp.where(cosc > 0, cx, -1e9)
            layer = ndi.map_coordinates(arr, cp.stack([cy.astype(cp.float32), cx.astype(cp.float32)]), order=1,
                                        mode="constant", cval=cp.nan) - float(cell.get("offset", 0.0))
            x0, x1, y0, y1 = cell["core"]
            core = (cx >= x0) & (cx <= x1) & (cy >= y0) & (cy <= y1) & cp.isfinite(layer)
            put = cp.isfinite(layer) & (core | ~is_core)
            out[put] = layer[put]
            is_core |= core
        bands.append(fill_holes(out))
    valid = cp.zeros((H, W), bool)
    for b in bands:
        valid |= cp.isfinite(b)
    if not bool(valid.any()):
        return None
    prof = spec["profile"]
    stats = [tuple(s) for s in spec["stats"]]
    if prof.get("psf_match"):
        bands, _ = profile_core.psf_match(cp, bands, spec["filters"], t["scale_arcsec"])
    if prof["mode"] == "rgb":
        y = profile_core.rgb_block(cp, bands, spec["filters"], prof, stats, spec.get("ip"))
    else:
        x = profile_core.scalar_stretch(cp, profile_core.scalar_image(cp, bands, stats, prof), spec["prm"], prof)
        y = cp.stack([x, x, x], axis=-1)
    rgba = cp.concatenate([profile_core.to_u8(cp, y),
                           cp.maximum(valid.astype(cp.uint8) * 255, MIN_ALPHA).astype(cp.uint8)[..., None]], axis=-1)
    return cp.asnumpy(rgba)


def render_any(npz):
    """A render on the main card (DEVICE); if it runs out of GPU memory there, again on FALLBACK.
    Owner decision 2026-12-11: tiles and renders use the A4500 first, an A100 only when needed."""
    devices = [DEVICE] + ([FALLBACK] if FALLBACK >= 0 and FALLBACK != DEVICE else [])
    for i, dev in enumerate(devices):
        lock = RENDER_LOCKS.setdefault(dev, threading.Lock())
        with lock, cp.cuda.Device(dev):
            try:
                png, info, data = render(npz)
                info["gpu"] = cp.cuda.runtime.getDeviceProperties(dev)["name"].decode()
                return png, info, data
            except cp.cuda.memory.OutOfMemoryError:
                if i == len(devices) - 1:
                    raise
                _count(renders_moved=1)
                print(f"render: out of memory on device {dev}; again on device {devices[i + 1]}", flush=True)
            finally:
                cp.get_default_memory_pool().free_all_blocks()
                cp.get_default_pinned_memory_pool().free_all_blocks()
    raise RuntimeError("no device")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # quiet
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            with cp.cuda.Device(DEVICE):
                free, total = cp.cuda.runtime.memGetInfo()
            with _STATS_LOCK:
                st = dict(STATS)
            body = json.dumps({"ok": True, "device": DEVICE, "gpu_free_mib": free // 2**20,
                               "gpu_total_mib": total // 2**20, **st}).encode()
            self._send(200, body, "application/json")
        else:
            self._send(404, b"{}", "application/json")

    def do_POST(self):
        if self.path not in ("/render", "/tile"):
            self._send(404, b"{}", "application/json")
            return
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        if self.path == "/tile":
            # Several tiles at once (TILE_SEM), each on its own blocking CUDA stream: host reads
            # (bool(), asnumpy) on the legacy stream wait for that work, so results are the same as
            # one at a time. The WebP encode runs after the GPU slot is free.
            try:
                npz = np.load(io.BytesIO(raw))
                t0 = time.time()
                with TILE_SEM, cp.cuda.Device(DEVICE), cp.cuda.Stream(non_blocking=False) as stream:
                    rgba = render_tile_rgba(npz)
                    stream.synchronize()
                t1 = time.time()
                webp = None if rgba is None else encode_webp(rgba)
                _count(tiles=1, tiles_empty=int(webp is None), tile_gpu_s=t1 - t0, tile_encode_s=time.time() - t1)
                if webp is None:
                    self.send_response(204)
                    self.end_headers()
                else:
                    self._send(200, webp, "image/webp")
            except Exception as e:  # noqa: BLE001
                import traceback

                self._send(500, json.dumps({"error": str(e), "trace": traceback.format_exc()[-3000:]}).encode(),
                           "application/json")
            return
        try:
            png, info, data = render_any(np.load(io.BytesIO(raw)))
            _count(requests=1)
            buf = io.BytesIO()
            np.savez(buf, png=np.frombuffer(png, np.uint8), info=np.frombuffer(json.dumps(info).encode(), np.uint8),
                     **data)
            self._send(200, buf.getvalue(), "application/octet-stream")
        except Exception as e:  # noqa: BLE001 - report to the caller
            import traceback

            self._send(500, json.dumps({"error": str(e), "trace": traceback.format_exc()[-3000:]}).encode(),
                       "application/json")


def main() -> None:
    global DEVICE, TILE_SEM, FALLBACK
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8771)
    ap.add_argument("--device", type=int, default=0,
                    help="CUDA device number; pin the card with CUDA_VISIBLE_DEVICES=<GPU UUID> (numbers differ "
                         "between CUDA and nvidia-smi and change when a card is added)")
    ap.add_argument("--tile-workers", type=int, default=4, help="tiles on the GPU at the same time")
    ap.add_argument("--fallback-device", type=int, default=-1,
                    help="CUDA device for renders that do not fit on --device (-1: none)")
    a = ap.parse_args()
    DEVICE = a.device
    FALLBACK = a.fallback_device
    TILE_SEM = threading.BoundedSemaphore(max(1, a.tile_workers))
    for dev in [DEVICE] + ([FALLBACK] if FALLBACK >= 0 and FALLBACK != DEVICE else []):
        with cp.cuda.Device(dev):  # warm-up: initialise CUDA and compile the common kernels per card
            z = cp.random.random((512, 512), dtype=cp.float32)
            ndi.map_coordinates(z, cp.stack([z * 511, z * 511]), order=1)
            cp.median(z)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    name = cp.cuda.runtime.getDeviceProperties(DEVICE)["name"].decode()
    fb = (f", render fallback GPU {FALLBACK} ({cp.cuda.runtime.getDeviceProperties(FALLBACK)['name'].decode()})"
          if FALLBACK >= 0 else "")
    print(f"skybox render daemon on 127.0.0.1:{a.port}, GPU {DEVICE} ({name}){fb}, tile workers {a.tile_workers}",
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
