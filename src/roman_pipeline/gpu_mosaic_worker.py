#!/usr/bin/env python3
"""GPU mosaic worker. Runs on big-dumb (A100) with CuPy and Pillow.

gpu_imaging.py (on the C240) copies this file and profile_core.py to big-dumb
and runs it there.

Input job directory:
  job.json  {"name", "filters": [red, green, blue] or [one], "shape": [H, W],
             "trim": t (binned px), "scale_arcsec": output pixel,
             "cells": {"<cell>": {"x": X, "y": Y}} (binned px, row 0 = south),
             "offsets": {"<filter>": {"<cell>": MJy/sr}} (sky matching, from the C240),
             "profile": {...} (profile_core), "fill_holes": true,
             "tile", "quality", "preview_max", "block_rows"}
  <filter>__<cell>.npy   float16, binned skycell, NaN = no data

Output (in <job>/out): <name>.dzi, <name>_files/, <name>_preview.png,
<name>_valid.png (1 bit, display order), <name>.json.

The mosaic does not have to fit in GPU memory. It is processed in blocks of
rows (with margins for the hole filling, PSF matching and smoothing):
  pass 1  on sampled blocks: band sky/sigma after PSF matching, the rgb
          normalisation intensity, or the gray/chi stretch limits;
  pass 2  every block with those global values -> uint8 rows in host memory.
Then the Deep Zoom pyramid (2 x 2 means on the GPU, in chunks) and JPEG tiles.
A 62,600 x 77,000 px mosaic (binning 1) is 14.5 GB as uint8 RGB in host RAM.
"""

from __future__ import annotations

import json
import math
import multiprocessing as mp
import sys
import time
from pathlib import Path

import cupy as cp
import cupyx.scipy.ndimage as ndi
import numpy as np
from PIL import Image

try:
    from roman_pipeline import profile_core as pc
except ImportError:
    import profile_core as pc

Image.MAX_IMAGE_PIXELS = None
LEVELS: dict[int, np.ndarray] = {}  # read by the forked tile encoders
MARGIN = 32


def fill_holes(b: cp.ndarray, size: int = 5, iters: int = 2) -> cp.ndarray:
    """Display only: fill small NaN holes with the normalised local mean."""
    for _ in range(iters):
        fin = cp.isfinite(b)
        if bool(fin.all()):
            break
        num = ndi.uniform_filter(cp.where(fin, b, 0).astype(cp.float32), size=size, mode="constant")
        den = ndi.uniform_filter(fin.astype(cp.float32), size=size, mode="constant")
        b = cp.where(fin, b, cp.where(den > 0.2, num / cp.maximum(den, 1e-6), cp.nan))
    return b


class Mosaic:
    def __init__(self, job: Path, cfg: dict):
        self.job, self.cfg = job, cfg
        self.H, self.W = cfg["shape"]
        self.t = cfg["trim"]
        self.filters = cfg["filters"]
        self.prof = cfg["profile"]
        self.cells = {}
        for f in self.filters:
            for cell, pos in cfg["cells"].items():
                p = job / f"{f}__{cell}.npy"
                if p.exists():
                    mm = np.load(p, mmap_mode="r")
                    self.cells[(f, cell)] = (pos["x"], pos["y"], mm, float(cfg["offsets"].get(f, {}).get(cell, 0.0)))

    def assemble(self, f: str, y0: int, y1: int) -> cp.ndarray:
        """Rows [y0, y1) of one band. Overlap pixels first, then cores over them."""
        W, t = self.W, self.t
        out = cp.full((y1 - y0, W), cp.nan, cp.float32)
        core_done = cp.zeros((y1 - y0, W), bool)
        for core in (False, True):
            for (ff, _), (x, y, mm, off) in self.cells.items():
                if ff != f:
                    continue
                h, w = mm.shape
                r0, r1 = (t, h - t) if core else (0, h)
                c0, c1 = (t, w - t) if core else (0, w)
                ya, yb = max(y0, y + r0), min(y1, y + r1)
                if yb <= ya:
                    continue
                xa, xb = x + c0, min(W, x + c1)
                src = cp.asarray(np.asarray(mm[ya - y:yb - y, c0:c0 + (xb - xa)], dtype=np.float32)) - off
                tgt = out[ya - y0:yb - y0, xa:xb]
                cd = core_done[ya - y0:yb - y0, xa:xb]
                fin = cp.isfinite(src)
                put = fin if core else (fin & ~cd)
                tgt[put] = src[put]
                if core:
                    cd |= fin
        return out

    def block(self, y0: int, y1: int):
        """Processed bands for rows [y0, y1) (computed with margins), the valid mask, the crop."""
        ya, yb = max(0, y0 - MARGIN), min(self.H, y1 + MARGIN)
        bands = [self.assemble(f, ya, yb) for f in self.filters]
        if self.cfg.get("fill_holes", True):
            bands = [fill_holes(b) for b in bands]
        valid = cp.zeros(bands[0].shape, bool)
        for b in bands:
            valid |= cp.isfinite(b)
        if self.prof.get("psf_match"):
            bands, _ = pc.psf_match(cp, bands, self.filters, self.cfg["scale_arcsec"])
        s = slice(y0 - ya, y0 - ya + (y1 - y0))
        return bands, valid, s


def half_host(a: np.ndarray, rows: int = 4096) -> np.ndarray:
    """2 x 2 mean of a host uint8 image on the GPU, in chunks of rows (even).
    An odd last row or column repeats."""
    H, W = a.shape[:2]
    out = np.empty(((H + 1) // 2, (W + 1) // 2) + a.shape[2:], np.uint8)
    for r in range(0, H, rows):
        blk = cp.asarray(a[r:min(H, r + rows)])
        if blk.shape[0] % 2:
            blk = cp.concatenate([blk, blk[-1:]], axis=0)
        if W % 2:
            blk = cp.concatenate([blk, blk[:, -1:]], axis=1)
        f = blk.astype(cp.float32)
        s = f[0::2, 0::2] + f[1::2, 0::2] + f[0::2, 1::2] + f[1::2, 1::2]
        out[r // 2:r // 2 + s.shape[0]] = cp.asnumpy((s / 4 + 0.5).astype(cp.uint8))
    return out


def _encode(args) -> int:
    level, row, tile, outdir, quality = args
    a = LEVELS[level]
    H, W = a.shape[:2]
    y0 = row * tile
    n = 0
    for col in range(math.ceil(W / tile)):
        x0 = col * tile
        Image.fromarray(np.ascontiguousarray(a[y0:min(H, y0 + tile), x0:min(W, x0 + tile)])).save(
            Path(outdir) / str(level) / f"{col}_{row}.jpg", quality=quality)
        n += 1
    return n


def main(job_dir: str, device: int = 0) -> None:
    job = Path(job_dir)
    cfg = json.loads((job / "job.json").read_text())
    name, tile, quality = cfg["name"], cfg.get("tile", 512), cfg.get("quality", 90)
    R = int(cfg.get("block_rows", 4096))
    out = job / "out"
    files = out / f"{name}_files"
    timing, t0 = {}, time.time()
    with cp.cuda.Device(device):
        m = Mosaic(job, cfg)
        H, W, prof, filters = m.H, m.W, m.prof, m.filters
        blocks = [(y, min(H, y + R)) for y in range(0, H, R)]
        # --- pass 1: global values from sampled blocks ------------------------------
        step = max(1, len(blocks) // 8)
        sample_blocks = blocks[::step]
        rng = cp.random.default_rng(1)
        band_vals = [[] for _ in filters]
        trip = [[] for _ in filters]
        for y0, y1 in sample_blocks:
            bands, valid, s = m.block(y0, y1)
            v = valid[s].ravel()
            if int(v.sum()) < 1000:
                continue
            idx = cp.nonzero(v)[0]
            idx = idx[rng.integers(0, idx.size, min(500_000, idx.size))]
            for k, b in enumerate(bands):
                fv = b[s].ravel()[idx]
                trip[k].append(fv)
                band_vals[k].append(fv[cp.isfinite(fv)])
        stats = [pc.sky_stats(cp, cp.concatenate(v)) for v in band_vals]
        global_info = {"sky_stats": stats, "sample_blocks": len(sample_blocks), "blocks": len(blocks)}
        ip, prm = None, None
        if prof["mode"] == "rgb":
            ip = pc.rgb_ip(cp, [cp.concatenate(t) for t in trip], filters, prof, stats)
            global_info["i_percentile"] = ip
        else:
            vals = []
            for y0, y1 in sample_blocks:
                bands, valid, s = m.block(y0, y1)
                img = pc.scalar_image(cp, bands, stats, prof)[s].ravel()
                img = img[cp.isfinite(img)]
                if img.size:
                    vals.append(img[rng.integers(0, img.size, min(500_000, img.size))])
            prm = pc.scalar_params(cp, cp.concatenate(vals), prof)
            global_info.update(prm)
        del band_vals, trip
        cp.get_default_memory_pool().free_all_blocks()
        timing["pass1_s"] = time.time() - t0
        # --- pass 2: render every block ---------------------------------------------
        t1 = time.time()
        top = np.zeros((H, W, 3), np.uint8)
        valid_host = np.zeros((H, W), bool)
        for y0, y1 in blocks:
            bands, valid, s = m.block(y0, y1)
            if prof["mode"] == "rgb":
                y = pc.rgb_block(cp, [b[s] for b in bands], filters, prof, stats, ip)
            else:
                x = pc.scalar_stretch(cp, pc.scalar_image(cp, bands, stats, prof)[s], prm, prof)
                y = cp.stack([x, x, x], axis=-1)
            u8 = pc.to_u8(cp, y)
            # Display order: row 0 = north. Rows [y0, y1) (south up) -> [H - y1, H - y0), reversed.
            top[H - y1:H - y0] = cp.asnumpy(u8[::-1])
            valid_host[H - y1:H - y0] = cp.asnumpy(valid[s][::-1])
            del bands, valid, y, u8
            cp.get_default_memory_pool().free_all_blocks()
        timing["pass2_s"] = time.time() - t1
        # --- pyramid -------------------------------------------------------------------
        t2 = time.time()
        lv = math.ceil(math.log2(max(H, W)))
        LEVELS[lv] = top
        cur = top
        for level in range(lv - 1, -1, -1):
            cur = half_host(cur)
            LEVELS[level] = cur
        timing["pyramid_s"] = time.time() - t2
    # --- tiles ---------------------------------------------------------------------------
    t3 = time.time()
    tasks = []
    for level, a in LEVELS.items():
        (files / str(level)).mkdir(parents=True, exist_ok=True)
        tasks += [(level, row, tile, str(files), quality) for row in range(math.ceil(a.shape[0] / tile))]
    with mp.get_context("fork").Pool(min(48, mp.cpu_count())) as pool:
        ntiles = sum(pool.imap_unordered(_encode, tasks, chunksize=2))
    timing["tiles_s"] = time.time() - t3
    (out / f"{name}.dzi").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Image xmlns="http://schemas.microsoft.com/deepzoom/2008" Format="jpg" Overlap="0" '
        f'TileSize="{tile}"><Size Width="{W}" Height="{H}"/></Image>\n')
    pmax = cfg.get("preview_max", 8192)
    plev = max(k for k, a in LEVELS.items() if max(a.shape[:2]) <= pmax)
    Image.fromarray(LEVELS[plev]).save(out / f"{name}_preview.png")
    Image.fromarray(valid_host).save(out / f"{name}_valid.png", optimize=True)
    timing["total_worker_s"] = time.time() - t0
    info = {"name": name, "filters": filters, "profile": prof, "shape": [H, W], "levels": lv + 1,
            "tiles": ntiles, "global": global_info, "valid_fraction": float(valid_host.mean()),
            "valid_mask": f"{name}_valid.png", "preview_shape": list(LEVELS[plev].shape[:2]),
            "block_rows": R, "timing": {k: round(v, 2) for k, v in timing.items()}}
    (out / f"{name}.json").write_text(json.dumps(info, indent=2))
    print(json.dumps(info))


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 0)
