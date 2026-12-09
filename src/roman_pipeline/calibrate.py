"""L1 -> L2 calibration with the romancal ExposurePipeline on our hardware.

Each _uncal file runs in its own worker process (max_tasks_per_child=1), so
that the memory of one run is freed before the next run starts.

CRDS: the reference files come from roman-crds.stsci.edu into
<root>/crds_cache. One detector needs about 2.4 GB of reference files
(dark, linearity, inverse linearity, refpix, flat, gain, readnoise, ...).
All 18 detectors in one filter need about 40 GB.

tweakreg: the absolute astrometry step queries gsss.stsci.edu (Gaia DR3).
That host is in the LAB egress list since 2026-12-08 21:45 EST, so tweakreg
runs by default. Without tweakreg (--no-tweakreg), the WCS comes from
assign_wcs and the commanded pointing only (39-56 mas from the STScI WCS).
"""

from __future__ import annotations

import logging
import os
import socket
import time
from .pool import run_pool
from pathlib import Path

import numpy as np

from .config import Config, crds_environment
from .manifest import Manifest

log = logging.getLogger(__name__)
STAGE = "calibrate"


def _run_one(uncal: str, out_dir: str, crds_server: str, crds_path: str,
             skip_tweakreg: bool, skip_source_catalog: bool) -> dict:
    os.environ["CRDS_SERVER_URL"] = crds_server
    os.environ["CRDS_PATH"] = crds_path
    os.environ.setdefault("OMP_NUM_THREADS", "4")
    from romancal.pipeline import ExposurePipeline

    t0 = time.time()
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    steps = {"tweakreg": {"skip": skip_tweakreg}, "source_catalog": {"skip": skip_source_catalog}}
    ExposurePipeline.call(uncal, output_dir=out_dir, save_results=True, steps=steps)
    out = Path(out_dir) / Path(uncal).name.replace("_uncal.asdf", "_cal.asdf")
    if not out.exists():
        raise FileNotFoundError(f"romancal wrote no {out.name}")
    return {"output": str(out), "seconds": time.time() - t0}


def compare_to_archive(local_cal: Path, archive_cal: Path) -> dict:
    """Compare our L2 with the STScI L2 of the same exposure and detector.

    Pixels with DO_NOT_USE in either file are excluded. The statistics are
    robust: median and MAD-based sigma of the difference, in DN/s and in units
    of the archive error array.
    """
    import roman_datamodels as rdm

    with rdm.open(local_cal) as a, rdm.open(archive_cal) as b:
        da, db = np.asarray(a.data, np.float32), np.asarray(b.data, np.float32)
        good = ((np.asarray(a.dq) & 1) == 0) & ((np.asarray(b.dq) & 1) == 0)
        good &= np.isfinite(da) & np.isfinite(db)
        err = np.asarray(b.err, np.float32)
        good &= err > 0
        diff = (da - db)[good]
        z = diff / err[good]
        mad = lambda x: float(1.4826 * np.median(np.abs(x - np.median(x))))  # noqa: E731
        return {
            "good_fraction": float(good.mean()),
            "diff_median_dn_s": float(np.median(diff)),
            "diff_sigma_dn_s": mad(diff),
            "z_median": float(np.median(z)),
            "z_sigma": mad(z),
            "frac_abs_z_gt_5": float((np.abs(z) > 5).mean()),
            "local_software": str(a.meta.calibration_software_version),
            "archive_software": str(b.meta.calibration_software_version),
            "local_crds": str(a.meta.ref_file.crds.context) if "crds" in a.meta.ref_file else None,
            "archive_crds": str(b.meta.ref_file.crds.context) if "crds" in b.meta.ref_file else None,
        }


def calibrate(cfg: Config, man: Manifest, where: str = "1=1", params=(),
              workers: int | None = None, force: bool = False,
              skip_tweakreg: bool = False, skip_source_catalog: bool = False) -> dict:
    crds_environment(cfg)
    rows = man.files(f"f.suffix='uncal' AND f.status='done' AND ({where})", params)
    todo = [r for r in rows if force or not man.stage_done(STAGE, r["filename"])]
    log.info("calibrate: %d uncal files (%d to run)", len(rows), len(todo))
    host = socket.gethostname()
    res = {"done": 0, "failed": 0}
    by_name = {r["filename"]: r for r in todo}
    jobs = [(r["filename"], (r["local_path"],
                             str(cfg.local_l2_dir / f"{int(r['program']):05d}" / r["dataset"]),
                             cfg.crds_server_url, str(cfg.crds_path), skip_tweakreg, skip_source_catalog))
            for r in todo]
    # One romancal run per worker process: the memory of a run is freed at exit.
    for name, out, err in run_pool(_run_one, jobs, workers or cfg.calibrate_workers, maxtasksperchild=1):
        r = by_name[name]
        if err:
            man.record_stage(STAGE, name, None, "failed", host, 0, {"error": err[:2000]})
            res["failed"] += 1
            log.error("calibration failed for %s: %s", name, err.splitlines()[0])
            continue
        info = {"seconds_romancal": round(out["seconds"], 1)}
        arch = man.files("f.dataset=? AND f.suffix='cal' AND f.status='done'", [r["dataset"]])
        if arch:
            try:
                info["vs_archive"] = compare_to_archive(Path(out["output"]), Path(arch[0]["local_path"]))
            except Exception as e:  # noqa: BLE001
                info["vs_archive_error"] = str(e)[:300]
        man.record_stage(STAGE, name, out["output"], "done", host, out["seconds"], info)
        res["done"] += 1
        log.info("calibrated %s in %.0f s", name, out["seconds"])
    return res
