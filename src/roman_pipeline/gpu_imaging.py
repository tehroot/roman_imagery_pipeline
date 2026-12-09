"""Mosaics on the big-dumb GPUs.

The C240 does only the work that must stay next to the data: it opens each
ASDF skycell, applies the mask, bins it and writes float16 (in parallel, one
process per file). float16 is enough for display: at the sky level of about
0.22 MJy/sr its spacing is 1.2e-4 MJy/sr, and the sky noise is about 7e-3.
The job goes to big-dumb as one zstd-compressed tar stream over ssh.
gpu_mosaic_worker.py assembles, stretches and tiles on the GPU. The tiles and
the preview come back into <root>/products/mosaics/<program>/.
"""

from __future__ import annotations

import json
import os
import logging
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import numpy as np

from .config import Config
from .pool import run_pool

log = logging.getLogger(__name__)
WORKER_SRC = Path(__file__).with_name("gpu_mosaic_worker.py")
SKYCELL_PX = 5000


def _wcs_meta(w) -> dict:
    return {"ra_ref": float(w["ra_ref"]), "dec_ref": float(w["dec_ref"]),
            "pixel_scale_ref": float(w["pixel_scale_ref"]),
            "rotation_matrix": [[float(v) for v in row] for row in w["rotation_matrix"]]}


def _region_wcs(meta: dict, any_path: Path) -> dict:
    """ra_ref, dec_ref, pixel_scale_ref and rotation of a projection region.

    Cache entries written before 2026-12-08 21:45 lack these keys; then read
    them from one skycell file (all cells of one region share them).
    """
    for m in meta.values():
        if "pixel_scale_ref" in m:
            return {k: m[k] for k in ("ra_ref", "dec_ref", "pixel_scale_ref", "rotation_matrix")}
    import roman_datamodels as rdm

    with rdm.open(any_path) as m:
        return _wcs_meta(m.meta.wcsinfo)


def _load_bin(path: str, binning: int, out_npy: str, cache_dir: str) -> dict:
    """Binned float16 skycell plus its placement data.

    The result is cached in cache_dir (<root>/cache/binned<b>/). The cache
    entry is valid while the size and mtime of the ASDF file are unchanged.
    A hard link puts it into the job directory (same ZFS dataset).
    """
    import os

    import roman_datamodels as rdm

    from .imaging import bin_image, load_frame

    src = Path(path)
    st = src.stat()
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    c_npy = cdir / (src.name.rsplit(".", 1)[0] + ".npy")
    c_meta = c_npy.with_suffix(".json")
    meta = cached_bin_meta(c_npy, st)
    if meta is not None:
        os.link(c_npy, out_npy)
        return {**meta, "cached": True}
    binned = None
    # A coarser binning comes from a finer cached binning when one divides it: a block
    # mean of block means. Pixel centres agree: (b/b2) blocks of b2 px centre at b*k+(b-1)/2.
    for b2 in sorted((d for d in range(1, binning) if binning % d == 0), reverse=True):
        f_npy = cdir.parent / f"binned{b2}" / c_npy.name
        m2 = cached_bin_meta(f_npy, st)
        if m2 is not None:
            try:
                binned = bin_image(np.load(f_npy).astype(np.float32), binning // b2)
            except (OSError, ValueError, EOFError):  # replaced or damaged since the check
                continue
            meta = {k: v for k, v in m2.items() if k != "cached"}
            break
    if binned is None:
        f = load_frame(path)
        binned = bin_image(f.data, binning)
        meta = None
    cached = "derived"
    if meta is None:
        cached = False
        with rdm.open(path) as m:
            w = m.meta.wcsinfo
            meta = {"region": f"{float(w['ra_ref']):.6f},{float(w['dec_ref']):.6f}",
                    "x_ref": float(w["x_ref"]), "y_ref": float(w["y_ref"]),
                    **_wcs_meta(w), "src_size": st.st_size, "src_mtime": st.st_mtime}
    # Other threads and processes (API tile threads, `rp tiles`, exports) can build the same
    # entry at the same time: each writer uses its own temporary name, and each file appears
    # whole (os.replace). The .npy goes first; the .json makes the entry valid.
    atomic_write(c_npy, lambda fh: np.save(fh, binned.astype(np.float16)))
    atomic_write(c_meta, lambda fh: fh.write(json.dumps(meta).encode()))
    os.link(c_npy, out_npy)
    return {**meta, "cached": cached}


def atomic_write(path: Path, write) -> None:
    """write(fh) into a temporary file of this process and thread, then rename it to path."""
    import threading

    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            write(fh)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def cached_bin_meta(c_npy: Path, st=None) -> dict | None:
    """The metadata of a binned cache entry, or None when the entry is missing, damaged,
    or older than the source file (st: os.stat of the ASDF file)."""
    try:
        meta = json.loads(c_npy.with_suffix(".json").read_text())
        if st is not None and (meta.get("src_size") != st.st_size or meta.get("src_mtime") != st.st_mtime):
            return None
        a = np.load(c_npy, mmap_mode="r")  # reads the header only; a damaged file raises here
        if a.ndim != 2 or a.dtype != np.float16 or c_npy.stat().st_size < a.nbytes:
            return None
        return meta
    except (OSError, ValueError, EOFError):  # JSONDecodeError is a ValueError
        return None


def _cache_key(meta: dict, src_name: str) -> str:
    """Name of a binned cell in the big-dumb cache: source stem + size + mtime."""
    stem = src_name.rsplit(".", 1)[0]
    return f"{stem}__{int(meta['src_size'])}_{int(meta['src_mtime'])}.npy"


def upload_cells(cfg: Config, job: Path, meta: dict, binning: int, remote: str) -> float:
    """Put the job on big-dumb. Cells go to a persistent cache there (only the
    missing ones travel); the remote job directory gets symlinks to them.
    Returns the MB sent. LRU pruning keeps the cache under cfg.gpu.cell_cache_gb.
    """
    host = cfg.gpu.host
    cdir = f"{cfg.gpu.cell_cache}/binned{binning}"
    links = {}  # job file name -> cache key
    for (f, cell), m in meta.items():
        links[f"{f}__{cell}.npy"] = _cache_key(m, m["src_name"])
    r = subprocess.run(["ssh", host, f"mkdir -p {cdir} {remote}/out && ls {cdir}"], check=True,
                       text=True, capture_output=True)
    have = set(r.stdout.split())
    missing = {k: j for j, k in links.items() if k not in have}
    sent = 0.0
    with tempfile.TemporaryDirectory(prefix="rp-up-", dir=job.parent) as up:
        up = Path(up)
        for k, j in missing.items():
            os.link(job / j, up / k)
            sent += (up / k).stat().st_size / 1e6
        (up / "job.json").write_bytes((job / "job.json").read_bytes())
        # Cells into the cache, job.json into the job directory.
        tar = subprocess.Popen(["tar", "-C", str(up), "-I", "zstd -1 -T16", "-cf", "-", "."], stdout=subprocess.PIPE)
        subprocess.run(["ssh", host, f"tar -C {cdir} -I zstd -xf - && mv {cdir}/job.json {remote}/job.json"],
                       stdin=tar.stdout, check=True)
        if tar.wait():
            raise RuntimeError("tar upload failed")
    script = "set -e\n" + "".join(f"ln -s {cdir}/{k} {remote}/{j}\ntouch -c {cdir}/{k}\n" for j, k in links.items())
    prune = (f"{cfg.gpu.python} -c \"import os,glob; fs=sorted(glob.glob('{cfg.gpu.cell_cache}/*/*.npy'), "
             f"key=os.path.getmtime, reverse=True); t=0\nfor f in fs:\n    t+=os.path.getsize(f)\n"
             f"    if t>{cfg.gpu.cell_cache_gb}*1e9: os.remove(f)\"\n")
    subprocess.run(["ssh", host, "sh -s"], input=script + prune, text=True, check=True)
    return round(sent, 1)


def skycell_offsets(cfg: Config, paths_by_filter: dict[str, list[Path]], b: int = 2, workers: int = 32,
                    min_pix: int = 500) -> tuple[dict, dict]:
    """Additive sky offset per skycell and filter (MJy/sr) from the overlap strips.

    For each pair of neighbour skycells: d = median(A - B) on the common finite
    pixels; weighted least squares gives o_A - o_B = d with mean(o) = 0. The
    offsets do not depend on the binning, so binning 2 (cached) serves every
    mosaic binning.
    """
    import shutil

    offsets, info = {}, {}
    tmp = Path(tempfile.mkdtemp(prefix="rp-offsets-", dir=cfg.root / "tmp"))
    try:
        jobs = [((f, p.name.split("_")[3]), (str(p), b, str(tmp / f"{f}__{p.name.split('_')[3]}.npy"),
                                            str(cfg.root / "cache" / f"binned{b}")))
                for f, paths in paths_by_filter.items() for p in paths]
        meta = {}
        for key, res, err in run_pool(_load_bin, jobs, workers, maxtasksperchild=8):
            if err:
                raise RuntimeError(f"load failed for {key}: {err.splitlines()[0]}")
            meta[key] = res
        for f in paths_by_filter:
            keys = sorted(k for k in meta if k[0] == f)
            names = [k[1] for k in keys]
            pos = {k[1]: (int(round(-meta[k]["x_ref"])) // b, int(round(-meta[k]["y_ref"])) // b) for k in keys}
            arr = {k[1]: np.load(tmp / f"{f}__{k[1]}.npy").astype(np.float32) for k in keys}
            idx = {n: i for i, n in enumerate(names)}
            rows, rhs, wts = [], [], []
            for i, a in enumerate(names):
                (xa, ya), A = pos[a], arr[a]
                for c in names[i + 1:]:
                    (xc, yc), C = pos[c], arr[c]
                    x0, x1 = max(xa, xc), min(xa + A.shape[1], xc + C.shape[1])
                    y0, y1 = max(ya, yc), min(ya + A.shape[0], yc + C.shape[0])
                    if x1 <= x0 or y1 <= y0:
                        continue
                    sa = A[y0 - ya:y1 - ya, x0 - xa:x1 - xa]
                    sc = C[y0 - yc:y1 - yc, x0 - xc:x1 - xc]
                    ok = np.isfinite(sa) & np.isfinite(sc)
                    n = int(ok.sum())
                    if n < min_pix:
                        continue
                    r = np.zeros(len(names))
                    r[idx[a]], r[idx[c]] = 1, -1
                    rows.append(r)
                    rhs.append(float(np.median((sa - sc)[ok])))
                    wts.append(np.sqrt(n))
            if rows:
                w = np.array(wts) / max(wts)
                M = np.vstack([np.array(rows) * w[:, None], np.ones(len(names))])
                o = np.linalg.lstsq(M, np.concatenate([np.array(rhs) * w, [0.0]]), rcond=None)[0]
                resid = np.array(rows) @ o - np.array(rhs)
                offsets[f] = {n: float(o[idx[n]]) for n in names}
                info[f] = {"pairs": len(rows), "offset_range": [float(o.min()), float(o.max())],
                           "pair_residual_median_abs": float(np.median(np.abs(resid)))}
            else:
                offsets[f] = {n: 0.0 for n in names}
                info[f] = {"pairs": 0}
            del arr
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return offsets, info


def gpu_mosaic(cfg: Config, program: int, paths_by_filter: dict[str, list[Path]], name: str,
               binning: int = 2, trim: int = 100, profile: str | dict | None = "core", hips: bool = True,
               device: int = 0, workers: int = 32, keep_remote: bool = False, block_rows: int = 4096) -> dict:
    """paths_by_filter: {filter: [coadd paths]} for ONE projection region.

    With 3 filters the result is an RGB composite; the caller gives the filters
    in red, green, blue order. `profile` is a profile_core preset or JSON.
    """
    from .profile_core import resolve

    if trim % binning:
        raise ValueError("trim must be a multiple of binning")
    filters = list(paths_by_filter)
    prof = resolve(profile, filters)
    t0 = time.time()
    offsets, match_info = skycell_offsets(cfg, paths_by_filter, 2, workers)
    t_off = time.time() - t0
    tmp_root = cfg.root / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rp-gpumosaic-", dir=tmp_root) as tmp:
        job = Path(tmp) / "job"
        job.mkdir()
        jobs = []
        for f, paths in paths_by_filter.items():
            for p in paths:
                cell = p.name.split("_")[3]
                jobs.append(((f, cell), (str(p), binning, str(job / f"{f}__{cell}.npy"),
                                         str(cfg.root / "cache" / f"binned{binning}"))))
        meta = {}
        src_names = {k: Path(a[0]).name for k, a in jobs}
        for key, res, err in run_pool(_load_bin, jobs, workers, maxtasksperchild=8):
            if err:
                raise RuntimeError(f"load failed for {key}: {err.splitlines()[0]}")
            meta[key] = {**res, "src_name": src_names[key]}
        regions = {m["region"] for m in meta.values()}
        if len(regions) != 1:
            raise ValueError(f"{len(regions)} projection regions; give one region")
        cells = {}
        for (f, cell), m in meta.items():
            cells[cell] = (-m["x_ref"], -m["y_ref"])
        xmin = min(v[0] for v in cells.values())
        ymin = min(v[1] for v in cells.values())
        pos = {c: {"x": int(round(x - xmin)) // binning, "y": int(round(y - ymin)) // binning}
               for c, (x, y) in cells.items()}
        nb = SKYCELL_PX // binning
        W = max(p["x"] for p in pos.values()) + nb
        H = max(p["y"] for p in pos.values()) + nb
        rw = _region_wcs(meta, Path(jobs[0][1][0]))
        b = binning
        # FITS TAN WCS of the UNFLIPPED binned mosaic (row 0 = south). The projection
        # centre is at full-resolution pixel (-xmin, -ymin) (0-based); binned pixel i
        # has its centre at full-resolution b*i + (b-1)/2.
        wcs = {"ctype": ["RA---TAN", "DEC--TAN"], "crval": [rw["ra_ref"], rw["dec_ref"]],
               "cdelt": [rw["pixel_scale_ref"] * b, rw["pixel_scale_ref"] * b],
               "pc": rw["rotation_matrix"],
               "crpix": [(-xmin - (b - 1) / 2) / b + 1, (-ymin - (b - 1) / 2) / b + 1],
               "naxis": [W, H], "orientation": "row 0 = south (unflipped); DZI and PNG are flipped"}
        (job / "job.json").write_text(json.dumps({
            "name": name, "filters": filters, "shape": [H, W], "trim": trim // binning,
            "scale_arcsec": rw["pixel_scale_ref"] * 3600 * b, "cells": pos, "offsets": offsets,
            "profile": prof, "fill_holes": True, "tile": 512, "quality": 90, "preview_max": 8192,
            "block_rows": block_rows}))
        t_load = time.time() - t0
        n_cached = sum(1 for m in meta.values() if m.get("cached"))
        log.info("gpu mosaic %s: %d files (%d from cache) loaded in %.0f s; mosaic %d x %d px",
                 name, len(jobs), n_cached, t_load, W, H)

        remote = f"{cfg.gpu.scratch}/mosaic-{uuid.uuid4().hex[:8]}"
        worker = f"{Path(cfg.gpu.worker).parent}/gpu_mosaic_worker.py"
        subprocess.run(["scp", "-q", str(WORKER_SRC), str(WORKER_SRC.with_name("profile_core.py")),
                        f"{cfg.gpu.host}:{Path(cfg.gpu.worker).parent}/"], check=True)
        t1 = time.time()
        sent_mb = upload_cells(cfg, job, meta, binning, remote)
        t_up = time.time() - t1
        t2 = time.time()
        r = subprocess.run(["ssh", cfg.gpu.host, f"{cfg.gpu.python} {worker} {remote} {device}"],
                           text=True, capture_output=True)
        if r.returncode:
            raise RuntimeError(f"GPU worker failed: {r.stderr[-3000:]}")
        info = json.loads(r.stdout.strip().splitlines()[-1])
        t_gpu = time.time() - t2
        t3 = time.time()
        dest = cfg.products_dir / "mosaics" / f"{program:05d}" / "dzi"
        dest.mkdir(parents=True, exist_ok=True)
        dl = subprocess.Popen(["ssh", cfg.gpu.host, f"tar -C {remote}/out -cf - ."], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-C", str(dest), "-xf", "-"], stdin=dl.stdout, check=True)
        if dl.wait():
            raise RuntimeError("tar download failed")
        if not keep_remote:
            subprocess.run(["ssh", cfg.gpu.host, f"rm -rf {remote}"], check=False)
        t_down = time.time() - t3
    info["skycell_match"] = match_info
    info["timing_c240"] = {"offsets_s": round(t_off, 1), "load_bin_s": round(t_load - t_off, 1),
                           "files_from_cache": n_cached, "upload_s": round(t_up, 1), "upload_mb": sent_mb,
                           "remote_wall_s": round(t_gpu, 1), "download_s": round(t_down, 1),
                           "total_s": round(time.time() - t0, 1)}
    info.update({"program": program, "region": next(iter(regions)), "cells": sorted(cells),
                 "binning": binning, "wcs": wcs})
    info["dzi"] = str(dest / f"{name}.dzi")
    info["preview"] = str(dest / f"{name}_preview.png")
    (dest / f"{name}.json").write_text(json.dumps(info, indent=2))
    if hips:
        # HiPS for the sky map (hips.py, by the sky-map session): reads the sidecar,
        # the valid mask and the DZI top level; writes <root>/products/hips/<name>/.
        from .hips import build_from_sidecar

        t4 = time.time()
        build_from_sidecar(dest / f"{name}.json", root=cfg.root)
        info["hips"] = str(cfg.root / "products" / "hips" / name)
        info["timing_c240"]["hips_s"] = round(time.time() - t4, 1)
        (dest / f"{name}.json").write_text(json.dumps(info, indent=2))
    return info
