#!/usr/bin/env python3
"""GPU source detection worker. Runs on big-dumb (A100) with CuPy.

This file has no dependency on the rest of the package: the orchestrator
(gpu.py, on the C240) copies it to big-dumb and runs it there.

Input: a job directory with <name>.npy files (float32, MJy/sr, NaN = bad) and
job.json {"fwhm_px": {...}, "nsigma": 1.5, "npixels": 5, "box": 128}.
Output: <name>.det.npz per image (source table columns) and done.json.

Method, per image (all on the GPU):
1. Background mesh: boxes of `box` px; 3 iterations of 3-sigma clipping
   about the median; median and MAD-sigma per box; NaN-aware. A 3x3 median
   filter smooths the mesh; bilinear zoom gives full-resolution maps.
2. Normalized Gaussian convolution of (data - background), NaN-masked.
3. Threshold at nsigma x RMS; 8-connected labelling; minimum area npixels.
4. Per label: flux sum, area, peak, flux-weighted centroid and second
   moments (FWHM and ellipticity from the moments).
There is no deblending. Touching sources stay one segment.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import cupy as cp
import cupyx.scipy.ndimage as ndi
import numpy as np


def _clipped_mesh(d: cp.ndarray, box: int, iters: int = 3):
    H, W = d.shape
    ny, nx = -(-H // box), -(-W // box)
    pad = cp.full((ny * box, nx * box), cp.nan, cp.float32)
    pad[:H, :W] = d
    blocks = pad.reshape(ny, box, nx, box).transpose(0, 2, 1, 3).reshape(ny, nx, box * box)
    v = blocks
    for _ in range(iters):
        med = cp.nanmedian(v, axis=-1, keepdims=True)
        sig = 1.4826 * cp.nanmedian(cp.abs(v - med), axis=-1, keepdims=True)
        v = cp.where(cp.abs(v - med) <= 3 * sig, v, cp.nan)
    med = cp.nanmedian(v, axis=-1)
    sig = 1.4826 * cp.nanmedian(cp.abs(v - med[..., None]), axis=-1)
    good = cp.isfinite(blocks).sum(-1) > 0.2 * box * box
    # Fill empty boxes with the global median, then smooth the mesh.
    gmed = cp.nanmedian(med[good]) if bool(good.any()) else cp.float32(0)
    gsig = cp.nanmedian(sig[good]) if bool(good.any()) else cp.float32(1)
    med = cp.where(good & cp.isfinite(med), med, gmed)
    sig = cp.where(good & cp.isfinite(sig) & (sig > 0), sig, gsig)
    med = ndi.median_filter(med, size=3, mode="nearest")
    sig = ndi.median_filter(sig, size=3, mode="nearest")
    zy, zx = (ny * box) / ny, (nx * box) / nx
    bkg = ndi.zoom(med, (zy, zx), order=1, mode="nearest", grid_mode=True)[:H, :W]
    rms = ndi.zoom(sig, (zy, zx), order=1, mode="nearest", grid_mode=True)[:H, :W]
    return bkg.astype(cp.float32), rms.astype(cp.float32)


def _lsum(w: cp.ndarray, lab: cp.ndarray, n: int) -> cp.ndarray:
    """Sum of w per label 1..n. cupy.bincount with weights; ndi.sum_labels
    took 14 s for 235k labels on a 4088 x 4088 image (measured 2026-12-08)."""
    return cp.bincount(lab.ravel(), weights=w.ravel().astype(cp.float64), minlength=n + 1)[1:n + 1]


def detect(arr: np.ndarray, fwhm_px: float, nsigma: float, npixels: int, box: int, maps: bool = False) -> dict:
    """maps=True also returns the segment label map ("seg", int32, 0 = none, label k = row k-1), the
    matched-filter image ("conv") and the background ("bkg"): det-2 deblends on the CPU from them."""
    d = cp.asarray(arr, dtype=cp.float32)
    mask = ~cp.isfinite(d)
    bkg, rms = _clipped_mesh(d, box)
    sub = cp.where(mask, 0, d - bkg)
    sigma = fwhm_px / 2.3548
    w = (~mask).astype(cp.float32)
    num = ndi.gaussian_filter(sub, sigma, mode="constant", truncate=3.0)
    den = ndi.gaussian_filter(w, sigma, mode="constant", truncate=3.0)
    conv = cp.where(den > 0.3, num / cp.maximum(den, 1e-6), 0)
    det = (conv > nsigma * rms) & ~mask
    lab, n = ndi.label(det, structure=cp.ones((3, 3), bool))
    n = int(n)
    out = {"n_raw": n}
    if n == 0:
        return {**out, **{k: np.zeros(0) for k in ("x", "y", "flux", "area", "peak", "fwhm", "ellipticity")}}
    area = _lsum(cp.ones_like(sub), lab, n)
    keep = area >= npixels
    # Relabel to the kept segments only.
    remap = cp.zeros(n + 1, cp.int32)
    kept = cp.nonzero(keep)[0] + 1
    remap[kept] = cp.arange(1, kept.size + 1, dtype=cp.int32)
    lab = remap[lab]
    m = int(kept.size)
    idx = cp.arange(1, m + 1)
    H, W = sub.shape
    yy, xx = cp.mgrid[0:H, 0:W].astype(cp.float32)
    wpos = cp.where(lab > 0, cp.maximum(sub, 0), 0)
    s = _lsum(wpos, lab, m)
    flux = _lsum(sub, lab, m)
    sx = _lsum(wpos * xx, lab, m)
    sy = _lsum(wpos * yy, lab, m)
    s_safe = cp.maximum(s, 1e-30)
    x = sx / s_safe
    y = sy / s_safe
    # Second moments about the centroid.
    xc = cp.zeros(m + 1, cp.float32); xc[1:] = x
    yc = cp.zeros(m + 1, cp.float32); yc[1:] = y
    dx = xx - xc[lab]
    dy = yy - yc[lab]
    mxx = _lsum(wpos * dx * dx, lab, m) / s_safe
    myy = _lsum(wpos * dy * dy, lab, m) / s_safe
    mxy = _lsum(wpos * dx * dy, lab, m) / s_safe
    tr = mxx + myy
    det2 = cp.sqrt(cp.maximum(((mxx - myy) / 2) ** 2 + mxy ** 2, 0))
    a2 = cp.maximum(tr / 2 + det2, 1e-12)
    b2 = cp.maximum(tr / 2 - det2, 1e-12)
    fwhm = 2.3548 * cp.sqrt((a2 + b2) / 2)
    ell = 1 - cp.sqrt(b2 / a2)
    peak = ndi.maximum(cp.where(lab > 0, sub, -cp.inf), lab, idx)
    area_k = _lsum(cp.ones_like(sub), lab, m)
    rms_med = float(cp.median(rms[~mask])) if bool((~mask).any()) else float("nan")
    if maps:
        out = {**out, "seg": cp.asnumpy(lab).astype(np.int32), "conv": cp.asnumpy(conv).astype(np.float32),
               "bkg": cp.asnumpy(bkg).astype(np.float32)}
    return {**out, "x": cp.asnumpy(x), "y": cp.asnumpy(y), "flux": cp.asnumpy(flux),
            "area": cp.asnumpy(area_k), "peak": cp.asnumpy(peak), "fwhm": cp.asnumpy(fwhm),
            "ellipticity": cp.asnumpy(ell), "rms_median": np.float64(rms_med),
            "sky_median": np.float64(float(cp.median(bkg[~mask])) if bool((~mask).any()) else np.nan)}


def main(job_dir: str, device: int, part: int, nparts: int) -> None:
    job = Path(job_dir)
    cfg = json.loads((job / "job.json").read_text())
    names = sorted(p.stem for p in job.glob("*.npy"))[part::nparts]
    times = {}
    with cp.cuda.Device(device):
        for name in names:
            t0 = time.time()
            arr = np.load(job / f"{name}.npy", mmap_mode="r")
            res = detect(np.asarray(arr), cfg["fwhm_px"][name], cfg["nsigma"], cfg["npixels"], cfg["box"],
                         maps=bool(cfg.get("save_maps")))
            cp.cuda.Device().synchronize()
            times[name] = time.time() - t0
            mp = {k: res.pop(k) for k in ("seg", "conv", "bkg") if k in res}
            np.savez(job / f"{name}.det.npz", **res)
            if mp:
                np.savez_compressed(job / f"{name}.maps.npz", **mp)
            cp.get_default_memory_pool().free_all_blocks()
    (job / f"done.{part}.json").write_text(json.dumps({"device": device, "seconds": times}))


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
