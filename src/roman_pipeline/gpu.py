"""Send source detection to the big-dumb A100s.

Data path: the C240 loads each image (load_frame: DQ mask, MJy/sr), writes a
float32 .npy into a local job directory, and copies the job to big-dumb over
ssh (LAB to LAB, about 108 MB/s on the 1 GbE link). One worker process per GPU
runs gpu_worker.py. The C240 copies the results back, converts pixel
positions to RA/Dec with the gwcs of each image, and writes Parquet catalogs.

The link speed limits this path: one L3 skycell is 100 MB as float32 (about
1 s on the link) and one L2 detector image is 67 MB.

GPU policy (user decision 2026-12-08): the A100s are free to use. This module
does not stop other GPU workloads. It reports the GPU memory in use before it
starts, so that a conflict is visible.
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from .analysis import ab_mag, fwhm_pixels, pixel_area_sr
from .config import Config
from .imaging import load_frame
from .manifest import Manifest

log = logging.getLogger(__name__)
STAGE = "gpu_detect"
WORKER_SRC = Path(__file__).with_name("gpu_worker.py")


def _ssh(cfg: Config, cmd: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["ssh", cfg.gpu.host, cmd], check=check, text=True, capture_output=True, **kw)


def gpu_status(cfg: Config) -> list[dict]:
    r = _ssh(cfg, "nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu "
                  "--format=csv,noheader,nounits")
    out = []
    for line in r.stdout.strip().splitlines():
        i, name, used, total, util = [s.strip() for s in line.split(",")]
        out.append({"index": int(i), "name": name, "mem_used_mib": int(used),
                    "mem_total_mib": int(total), "util_pct": int(util)})
    return out


def install_worker(cfg: Config) -> None:
    subprocess.run(["scp", "-q", str(WORKER_SRC), f"{cfg.gpu.host}:{cfg.gpu.worker}"], check=True)


def run_gpu_detect(cfg: Config, paths: list[Path], out_dir: Path, nsigma: float = 1.5,
                   npixels: int = 5, box: int = 128, keep_remote: bool = False, save_maps: bool = False) -> dict:
    """save_maps: also bring back <name>_maps.npz (segment labels, matched-filter image, background) into
    out_dir, for the CPU deblending of det-2 (classifier). Off by default."""
    status = gpu_status(cfg)
    for g in status:
        if g["mem_used_mib"] > 1024:
            log.warning("GPU %d already has %d MiB in use", g["index"], g["mem_used_mib"])
    install_worker(cfg)
    job_id = f"job-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    t0 = time.time()
    frames = {}
    with tempfile.TemporaryDirectory(prefix="rp-gpu-", dir=str(cfg.root / "tmp") if (cfg.root / "tmp").exists() else None) as tmp:
        job = Path(tmp) / job_id
        job.mkdir()
        fw = {}

        def _prep(p: Path):
            f = load_frame(p)
            name = p.name.rsplit(".", 1)[0]
            np.save(job / f"{name}.npy", f.data)
            return name, f

        with ThreadPoolExecutor(max_workers=8) as ex:
            for name, f in ex.map(_prep, paths):
                frames[name] = f
                fw[name] = fwhm_pixels(f)
                f.data = None  # free the array; the wcs and meta stay
        (job / "job.json").write_text(json.dumps({"fwhm_px": fw, "nsigma": nsigma,
                                                  "npixels": npixels, "box": box, "save_maps": save_maps}))
        t_prep = time.time() - t0
        remote = f"{cfg.gpu.scratch}/{job_id}"
        t1 = time.time()
        # Copy with tar over ssh: one stream, no per-file handshake.
        tar = subprocess.Popen(["tar", "-C", str(job), "-cf", "-", "."], stdout=subprocess.PIPE)
        subprocess.run(["ssh", cfg.gpu.host, f"mkdir -p {remote} && tar -C {remote} -xf -"],
                       stdin=tar.stdout, check=True)
        tar.wait()
        t_up = time.time() - t1
        t2 = time.time()
        devs = cfg.gpu.devices
        # A device is a CUDA index or a GPU UUID ("GPU-..."). The CUDA order can differ from the
        # nvidia-smi order, so a UUID is the safe choice (docs/classifier-design.md 11): the worker then
        # sees only that GPU, as its device 0.
        cmd = " & ".join(
            (f"CUDA_VISIBLE_DEVICES={d} {cfg.gpu.python} {cfg.gpu.worker} {remote} 0 {k} {len(devs)}"
             if str(d).startswith("GPU-") else f"{cfg.gpu.python} {cfg.gpu.worker} {remote} {d} {k} {len(devs)}")
            for k, d in enumerate(devs)
        ) + " & wait"
        r = _ssh(cfg, cmd, check=False)
        if r.returncode != 0 or r.stderr.strip():
            log.warning("worker stderr: %s", r.stderr[-2000:])
        t_gpu = time.time() - t2
        t3 = time.time()
        res_dir = Path(tmp) / "results"
        res_dir.mkdir()
        dl = subprocess.Popen(["ssh", cfg.gpu.host, f"cd {remote} && tar -cf - *.det.npz done.*.json"
                               + (" *.maps.npz" if save_maps else "")], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-C", str(res_dir), "-xf", "-"], stdin=dl.stdout, check=True)
        dl.wait()
        if not keep_remote:
            _ssh(cfg, f"rm -rf {remote}", check=False)
        t_down = time.time() - t3
        worker_s = {}
        for dj in res_dir.glob("done.*.json"):
            worker_s.update(json.loads(dj.read_text())["seconds"])
        out_dir.mkdir(parents=True, exist_ok=True)
        results = {}
        for name, f in frames.items():
            npz = res_dir / f"{name}.det.npz"
            if not npz.exists():
                results[name] = {"error": "no result"}
                continue
            d = dict(np.load(npz))
            import pandas as pd

            x, y = d["x"], d["y"]
            ra, dec = (f.wcs(x, y) if len(x) else (np.zeros(0), np.zeros(0)))
            df = pd.DataFrame({"x": x, "y": y, "ra": np.asarray(ra), "dec": np.asarray(dec),
                               "flux_mjy_sr_sum": d["flux"], "area": d["area"], "peak": d["peak"],
                               "fwhm_px": d["fwhm"], "ellipticity": d["ellipticity"]})
            df["mag_segment_ab"] = ab_mag(df["flux_mjy_sr_sum"], pixel_area_sr(f))
            cat = out_dir / f"{name}_gpucat.parquet"
            df.to_parquet(cat)
            if save_maps and (res_dir / f"{name}.maps.npz").exists():
                import shutil

                shutil.move(str(res_dir / f"{name}.maps.npz"), str(out_dir / f"{name}_maps.npz"))
            results[name] = {"catalog": str(cat), "n_sources": len(df), "n_raw_segments": int(d["n_raw"]),
                             "sky_median": float(d.get("sky_median", np.nan)),
                             "rms_median": float(d.get("rms_median", np.nan)),
                             "gpu_seconds": round(worker_s.get(name, float("nan")), 3)}
    timing = {"images": len(paths), "prep_s": round(t_prep, 1), "upload_s": round(t_up, 1),
              "gpu_wall_s": round(t_gpu, 1), "download_s": round(t_down, 1),
              "total_s": round(time.time() - t0, 1),
              "gpu_compute_s_sum": round(sum(worker_s.values()), 2)}
    return {"job": job_id, "gpus_before": status, "timing": timing, "results": results}


def gpu_detect(cfg: Config, man: Manifest, where: str = "1=1", params=(), suffixes=("coadd", "cal"),
               batch: int = 32) -> dict:
    sfx = ",".join(f"'{s}'" for s in suffixes)
    rows = man.files(f"f.suffix IN ({sfx}) AND f.status='done' AND ({where})", params)
    out = {"batches": []}
    import socket

    for i in range(0, len(rows), batch):
        chunk = rows[i:i + batch]
        res = run_gpu_detect(cfg, [Path(r["local_path"]) for r in chunk],
                             cfg.products_dir / "gpu_detect")
        for r in chunk:
            name = r["filename"].rsplit(".", 1)[0]
            info = res["results"].get(name, {"error": "missing"})
            man.record_stage(STAGE, r["filename"], info.get("catalog"),
                             "failed" if "error" in info else "done", socket.gethostname(),
                             info.get("gpu_seconds", 0) or 0, info)
        out["batches"].append(res["timing"])
        log.info("gpu batch %d: %s", i // batch, res["timing"])
    return out


def cleanup_remote(cfg: Config) -> None:
    _ssh(cfg, f"rm -rf {cfg.gpu.scratch}/job-*", check=False)


__all__ = ["gpu_status", "run_gpu_detect", "gpu_detect", "cleanup_remote"]
