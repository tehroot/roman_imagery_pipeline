"""Command-line interface: `rp <command>`. Run `rp --help` for the list."""

from __future__ import annotations

import json
import logging
from collections import defaultdict
from pathlib import Path
from typing import Optional

import typer

from .config import load_config
from .manifest import Manifest

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Roman WFI pipeline: MAST search, download, romancal L1->L2, imagery, analysis, GPU.")


def _ctx():
    cfg = load_config()
    return cfg, Manifest(cfg.manifest_path)


def _where(program: Optional[int] = None, filt: Optional[str] = None, suffix: Optional[str] = None,
           dataset: Optional[str] = None, detector: Optional[str] = None,
           skycell: Optional[str] = None) -> tuple[str, list]:
    w, p = ["1=1"], []
    if program is not None:
        w.append("d.program=?"); p.append(program)
    if filt:
        w.append("upper(d.optical_element)=?"); p.append(filt.upper())
    if suffix:
        sfx = suffix.split(",")
        w.append(f"f.suffix IN ({','.join('?' * len(sfx))})"); p.extend(sfx)
    if dataset:
        w.append("f.dataset GLOB ?"); p.append(dataset)
    if detector:
        w.append("upper(d.detector)=?"); p.append(detector.upper())
    if skycell:
        w.append("d.skycell GLOB ?"); p.append(skycell)
    return " AND ".join(w), p


def _print(obj) -> None:
    typer.echo(json.dumps(obj, indent=2, default=str))


@app.callback()
def main(verbose: bool = typer.Option(False, "-v", "--verbose")):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("stpipe", "romancal", "crds", "asdf"):  # not astroquery: it installs its own logger class
        logging.getLogger(noisy).setLevel(logging.WARNING if not verbose else logging.INFO)


@app.command()
def status():
    """Show the manifest summary."""
    cfg, man = _ctx()
    _print({"root": str(cfg.root), **man.summary()})


@app.command()
def search(program: list[int] = typer.Option(..., help="Program ID(s), e.g. 1060"),
           filt: Optional[str] = typer.Option(None, "--filter", help="Optical element, e.g. F158"),
           category: Optional[str] = typer.Option(None, help="detector or skycell"),
           detector: Optional[str] = typer.Option(None, help="WFI01..WFI18"),
           visit: Optional[str] = typer.Option(None, help="fileSetName glob, e.g. r0106001001001003001_000*"),
           register: bool = typer.Option(True, help="Write the results into the manifest")):
    """Search MAST and register the datasets and product files."""
    from . import mast

    cfg, man = _ctx()
    crit = {"program": ",".join(str(p) for p in program)}
    if filt:
        crit["optical_element"] = filt.upper()
    if category:
        crit["dataset_category"] = category
    if detector:
        crit["detector"] = detector.upper()
    t = mast.search(**crit)
    if visit and len(t):
        import fnmatch

        t = t[[fnmatch.fnmatch(str(n), visit) for n in t["fileSetName"]]]
    summary = defaultdict(int)
    for r in t:
        summary[f"{r['dataset_category']} {r['optical_element']}"] += 1
    out = {"criteria": crit, "datasets": len(t), "by_category_filter": dict(summary)}
    if register and len(t):
        out["registered"] = mast.register(man, t)
    _print(out)


@app.command()
def fetch(program: Optional[int] = None, filt: Optional[str] = typer.Option(None, "--filter"),
          suffix: str = typer.Option("cal,coadd,cat,asn", help="Comma list: uncal,cal,coadd,cat,segm,asn,wcs"),
          dataset: Optional[str] = typer.Option(None, help="Dataset glob"),
          detector: Optional[str] = None, skycell: Optional[str] = None,
          workers: Optional[int] = None, dry_run: bool = False):
    """Download registered files that are not yet local."""
    from .fetch import fetch as do_fetch

    cfg, man = _ctx()
    w, p = _where(program, filt, suffix, dataset, detector, skycell)
    _print(do_fetch(cfg, man, f"f.status!='done' AND {w}", p, workers=workers, dry_run=dry_run))


@app.command()
def calibrate(program: Optional[int] = None, filt: Optional[str] = typer.Option(None, "--filter"),
              dataset: Optional[str] = None, detector: Optional[str] = None,
              workers: Optional[int] = None, force: bool = False,
              tweakreg: bool = typer.Option(True, help="Run tweakreg against Gaia DR3 (gsss.stsci.edu)"),
              source_catalog: bool = typer.Option(True, help="Run the romancal source_catalog step")):
    """Run romancal ExposurePipeline on local _uncal files (L1 -> L2)."""
    from .calibrate import calibrate as do_cal

    cfg, man = _ctx()
    w, p = _where(program, filt, None, dataset, detector)
    _print(do_cal(cfg, man, w, p, workers=workers, force=force, skip_tweakreg=not tweakreg,
                  skip_source_catalog=not source_catalog))


@app.command()
def image(program: Optional[int] = None, filt: Optional[str] = typer.Option(None, "--filter"),
          suffix: str = "coadd", dataset: Optional[str] = None, detector: Optional[str] = None,
          skycell: Optional[str] = None, method: str = "asinh", binning: int = 1, tiff: bool = False,
          limit: int = 50):
    """Render single-band PNG (and optional 16-bit TIFF) images."""
    from .imaging import render_single
    from .pool import run_pool

    cfg, man = _ctx()
    w, p = _where(program, filt, suffix, dataset, detector, skycell)
    rows = man.files(f"f.status='done' AND {w}", p)[:limit]
    jobs = [(r["filename"], (Path(r["local_path"]),
                             cfg.products_dir / "images" / f"{int(r['program']):05d}" / r["suffix"],
                             method, binning, tiff)) for r in rows]
    out = [res if not err else {"filename": name, "error": err.splitlines()[0]}
           for name, res, err in run_pool(render_single, jobs, cfg.analysis_workers)]
    _print(out)


@app.command()
def rgb(program: int, skycell: Optional[str] = typer.Option(None, help="Skycell glob; default all"),
        filters: str = typer.Option("F213,F158,F087", help="3 filters, any order (longest = red)"),
        binning: int = 1, q: float = 8.0, stretch_sigma: float = 40.0, min_good: float = 0.2):
    """RGB composites from 3 L3 coadds of the same skycell."""
    from .imaging import render_rgb

    cfg, man = _ctx()
    fl = [f.strip().upper() for f in filters.split(",")]
    w, p = _where(program, None, "coadd", None, None, skycell)
    by_cell = defaultdict(dict)
    for r in man.files(f"f.status='done' AND {w}", p):
        if r["optical_element"].upper() in fl:
            by_cell[r["skycell"]][r["optical_element"].upper()] = Path(r["local_path"])
    out = []
    for cell, m in sorted(by_cell.items()):
        if len(m) < 3:
            continue
        dest = cfg.products_dir / "rgb" / f"{program:05d}" / f"{cell}_{'_'.join(fl)}_b{binning}.png"
        try:
            out.append(render_rgb([m[f] for f in fl], dest, binning, q, stretch_sigma))
        except Exception as e:  # noqa: BLE001
            out.append({"skycell": cell, "error": str(e)})
    _print({"skycells_with_3_filters": len(out), "results": out})


@app.command()
def mosaic(program: int, filt: Optional[str] = typer.Option(None, "--filter"), binning: int = 4,
           skycell: Optional[str] = None, dzi: bool = True, rgb_filters: Optional[str] = None,
           gpu: bool = typer.Option(False, help="Assemble, stretch and tile on the big-dumb GPU"),
           balance: str = typer.Option("flux", help="CPU path only: flux or noise"),
           black_sigma: float = typer.Option(1.0, help="CPU path only: black point per band"),
           profile: str = typer.Option("core", help="--gpu: profile preset (ratio, lens, core, lsb, detection)"),
           hips: bool = typer.Option(True, help="With --gpu: also build the HiPS for the sky map"),
           device: int = typer.Option(0, help="GPU index for --gpu")):
    """Assemble the L3 skycells of one program into a mosaic (PNG + deep-zoom tiles).

    With --rgb-filters F213,F158,F087 the mosaic is a colour composite and
    --filter is ignored. One mosaic is made for each projection region.
    """

    import numpy as np

    from .imaging import (FILTER_WAVELENGTH, lupton_rgb_u8, mosaic_skycells, save_png, stretch, to_uint8,
                          write_dzi, write_sidecar)

    if not (filt or rgb_filters):
        raise typer.BadParameter("give --filter or --rgb-filters")
    cfg, man = _ctx()
    out_dir = cfg.products_dir / "mosaics" / f"{program:05d}"
    fl = [f.strip().upper() for f in (rgb_filters.split(",") if rgb_filters else [filt])]
    # Longest wavelength first: red, green, blue.
    fl = sorted(fl, key=lambda f: FILTER_WAVELENGTH.get(f, 0), reverse=True)
    groups = defaultdict(lambda: defaultdict(list))  # region -> filter -> paths
    w, p = _where(program, None, "coadd", None, None, skycell)
    for r in man.files(f"f.status='done' AND {w}", p):
        fe = r["optical_element"].upper()
        if fe in fl and r["skycell"]:
            # The skycell name starts with the projection region: 048m38x31y55 -> 048m38.
            groups[r["skycell"].split("x")[0]][fe].append(Path(r["local_path"]))
    results = []
    for key, per_f in sorted(groups.items()):
        if any(f not in per_f for f in fl):
            continue
        # "_b<N>" stays last: hips.py reads the binning from the name.
        name = f"r{program:05d}_{key}_{'_'.join(fl)}" + (f"_{profile}" if gpu else "") + f"_b{binning}"
        if gpu:
            from .gpu_imaging import gpu_mosaic

            cells = set.intersection(*[{q.name.split('_')[3] for q in per_f[f]} for f in fl])
            sel = {f: [q for q in per_f[f] if q.name.split('_')[3] in cells] for f in fl}
            results.append(gpu_mosaic(cfg, program, sel, name, binning=binning, profile=profile, hips=hips,
                                      device=device))
            continue
        if rgb_filters:
            # One common set of skycells, so that the 3 mosaics share one grid.
            cells = set.intersection(*[{q.name.split('_')[3] for q in per_f[f]} for f in fl])
            imgs = {}
            for f in fl:
                img, info = mosaic_skycells([q for q in per_f[f] if q.name.split('_')[3] in cells], binning)
                imgs[f] = img
            x8 = lupton_rgb_u8(*(imgs[f] for f in fl), balance=balance, black_sigma=black_sigma)
            del imgs
        else:
            img, info = mosaic_skycells(per_f[fl[0]], binning)
            x8 = to_uint8(stretch(img, "asinh"))
            del img
        png = save_png(x8, out_dir / f"{name}.png")
        info.update({"filters": fl, "png": str(png)})
        if dzi:
            info["dzi"] = str(write_dzi(np.ascontiguousarray(x8[::-1]), out_dir / "dzi", name))
        del x8
        write_sidecar(png, info)
        results.append(info)
    _print(results)


@app.command()
def focalplane(exposure: str = typer.Argument(..., help="Exposure root, e.g. r0106001001001003001_0001"),
               suffix: str = "cal", block: int = 8):
    """Quick-look mosaic of all local L2 detectors of one exposure."""
    from .imaging import focal_plane_mosaic, save_png, stretch, write_sidecar

    cfg, man = _ctx()
    rows = man.files("f.status='done' AND f.suffix=? AND f.dataset GLOB ?", [suffix, f"{exposure}_wfi*"])
    if not rows:
        raise typer.BadParameter(f"no local {suffix} files for {exposure}")
    img, info = focal_plane_mosaic([Path(r["local_path"]) for r in rows], block=block)
    png = save_png(stretch(img, "asinh"), cfg.products_dir / "focalplane" / f"{exposure}_{rows[0]['optical_element']}.png")
    info["png"] = str(png)
    write_sidecar(png, info)
    _print(info)


@app.command()
def analyze(program: Optional[int] = None, filt: Optional[str] = typer.Option(None, "--filter"),
            suffix: str = "cal,coadd", dataset: Optional[str] = None, detector: Optional[str] = None,
            skycell: Optional[str] = None, workers: Optional[int] = None, deblend: bool = False,
            force: bool = False):
    """CPU analysis: background, detection, photometry, statistics, archive cross-match."""
    from .analysis import analyze as do_an

    cfg, man = _ctx()
    w, p = _where(program, filt, None, dataset, detector, skycell)
    _print(do_an(cfg, man, w, p, suffixes=tuple(suffix.split(",")), workers=workers,
                 deblend=deblend, force=force))


@app.command("gpu-status")
def gpu_status_cmd():
    """Show GPU memory and use on big-dumb."""
    from .gpu import gpu_status

    cfg, _ = _ctx()
    _print(gpu_status(cfg))


@app.command("gpu-detect")
def gpu_detect_cmd(program: Optional[int] = None, filt: Optional[str] = typer.Option(None, "--filter"),
                   suffix: str = "coadd", dataset: Optional[str] = None, skycell: Optional[str] = None,
                   batch: int = 32):
    """GPU source detection on big-dumb (CuPy)."""
    from .gpu import gpu_detect

    cfg, man = _ctx()
    w, p = _where(program, filt, None, dataset, None, skycell)
    _print(gpu_detect(cfg, man, w, p, suffixes=tuple(suffix.split(",")), batch=batch))


@app.command()
def inventory(program: list[int] = typer.Option(None, help="Extra program IDs"),
              scan: str = typer.Option("1000-1150", help="Program-number range to discover, e.g. 1000-1150; '' = none"),
              force: bool = typer.Option(False, help="Fetch every program even if its count is unchanged")):
    """Refresh the MAST inventory of L3 skycell datasets (for /renderable, status "mast")."""
    from .inventory import refresh

    cfg, man = _ctx()
    rng = tuple(int(x) for x in scan.split("-")) if scan else None
    _print(refresh(man, program or [], rng, force))


@app.command()
def objects(catalog_dir: str = typer.Option("", help="Catalog folder (default <root>/catalogs)"),
            associate_only: bool = typer.Option(False, help="Only link objects to skycells again")):
    """Load the object catalogs (OpenNGC, BSC, Harris) and link them to every known skycell."""
    from .objects import associate, build

    cfg, man = _ctx()
    if associate_only:
        _print(associate(man))
    else:
        _print(build(man, Path(catalog_dir) if catalog_dir else cfg.root / "catalogs"))


@app.command("tiles-cache")
def tiles_cache_cmd(binnings: str = typer.Option("1,2,4,8", help="Binnings to build (orders 13, 12, 11, 10)"),
                    workers: int = typer.Option(4, help="Worker processes")):
    """Build the missing binned caches of all local cells, so new tiles need no ASDF read."""
    from . import tiles as T

    cfg, man = _ctx()
    _print(T.ensure_caches(cfg, man, tuple(int(b) for b in binnings.split(",")), workers))


@app.command("tiles")
def tiles_cmd(layer: str = typer.Option("core__F213-F158-F062", help="Dynamic HiPS layer"),
              render_to: int = typer.Option(0, help="Also pre-render all tiles up to this order (0 = none)")):
    """Prepare a dynamic HiPS layer: field values for every region (and optional pre-render)."""
    import astropy.units as u
    from astropy_healpix.core import lonlat_to_healpix

    from . import tiles as T

    cfg, man = _ctx()
    _, filters = T.parse_layer(layer)
    cells = T.layer_cells(man, filters)
    ep = T.epoch(cells)
    out = {"layer": layer, "epoch": ep, "cells": len(cells), "fields": T.ensure_fields(cfg, man, layer), "tiles": {}}
    for k in range(T.ORDER_MIN, render_to + 1):
        ids = set()
        for c in cells:
            ids.add(int(lonlat_to_healpix(c["ra"] * u.deg, c["dec"] * u.deg, 1 << k, order="nested")))
        n = 0
        for npix in sorted(ids):
            p = T.tile_file(cfg, layer, ep, k, npix)
            if p.exists():
                continue
            webp, _ = T.render_tile(cfg, man, layer, k, npix)
            if webp:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(webp)
                n += 1
        out["tiles"][k] = n
    _print(out)


@app.command()
def report(program: Optional[int] = None, stage: str = "analyze"):
    """Table of stage results (JSON lines) for a program."""
    cfg, man = _ctx()
    q = ("SELECT s.input, s.status, s.seconds, s.info_json FROM stages s "
         "JOIN files f ON f.filename=s.input JOIN datasets d ON d.name=f.dataset WHERE s.stage=?")
    p: list = [stage]
    if program is not None:
        q += " AND d.program=?"
        p.append(program)
    for r in man.db.execute(q + " ORDER BY s.input", p):
        typer.echo(json.dumps({"input": r[0], "status": r[1], "seconds": r[2], **json.loads(r[3])}, default=str))


@app.command("cloud-worker")
def cloud_worker(name: str = typer.Option(None, help="Worker name in the heartbeats (default: host name)")):
    """Take cloud jobs from the DynamoDB job table and run them here (docs/cloud-design.md).

    Environment: ROMAN_JOBS_TABLE, ROMAN_BUCKET, and AWS credentials (the worker IAM user)."""
    from .cloud.aws import Cloud
    from .cloud.worker import Worker, worker_client_config

    cfg, _ = _ctx()
    import os
    from pathlib import Path as _P

    from . import target_links

    # T2 automatic target links for cloud products (ROMAN_TARGETS_TABLE in the worker env; else off)
    target_links.configure(cfg.products_dir, "cloud",
                           _P(os.environ.get("ROMAN_TARGETS_OUTBOX", "/var/lib/roman-worker/outbox.jsonl")))
    Worker(cfg, Cloud(client_config=worker_client_config()), name).run_forever()


@app.command("targets-backfill")
def targets_backfill(cloud: bool = typer.Option(False, help="Also mark renders of the cloud catalog as cloud "
                                                            "(needs S3 read of data/catalog/: the worker key)")):
    """Write the automatic target links of every stored render, composite, export and analysis
    (docs/targets-design.md 7). Idempotent; recovers links lost in a cloud outage. Environment as the
    local API (ROMAN_TARGETS_* ) or the worker (ROMAN_TARGETS_TABLE + its key)."""
    from . import target_links

    cfg, _ = _ctx()
    lk = target_links.configure(cfg.products_dir, "local", None, retry=False)
    if lk is None:
        raise typer.BadParameter("ROMAN_TARGETS_TABLE and a bucket (ROMAN_TARGETS_BUCKET or ROMAN_BUCKET) are not set")
    keys = None
    if cloud:
        o = lk.s3.get_object(Bucket=lk.bucket, Key="data/catalog/renders.json")
        cat = json.loads(o["Body"].read())
        items = cat.get("renders", cat) if isinstance(cat, dict) else cat
        keys = {str(x.get("key")) for x in items if isinstance(x, dict) and x.get("key")}
    _print(lk.backfill(keys))


@app.command("cloud-publish-manifest")
def cloud_publish_manifest(force: bool = typer.Option(False, help="Upload all files, also when unchanged")):
    """Publish the public site's static catalog (renderable, datasets) to S3 data/catalog/.

    Environment as rp cloud-worker (the worker IAM user may write data/). Only changed files are uploaded."""
    from .cloud.aws import Cloud
    from .cloud.publish import publish
    from .cloud.worker import worker_client_config

    from .cloud.publish import publish_hips

    cfg, man = _ctx()
    cloud = Cloud(client_config=worker_client_config())
    from .cloud.publish import cleanup_public_renders

    _print({**publish(cloud, man, force=force), **publish_hips(cloud, cfg), **cleanup_public_renders(cfg)})


if __name__ == "__main__":
    app()
