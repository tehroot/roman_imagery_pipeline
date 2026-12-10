"""Render cells from Roman L3 coadds that are not on tank: read only the rows a box needs.

For a small box in a new field, downloading whole coadds (27-400 MB each) costs MAST
egress for rows the box never shows. Here a coadd is opened through the MAST page cache
(mastpages.py: every byte fetched once), and the vendored astrocut-lite engine
(vendor/asdf_partial_read.py) decompresses only the lz4 chunks of the needed rows of
`data` and `weight`. The cell is binned and cropped exactly as skybox.prepare_cells does
for a local file (same bounds, same binning alignment), so the pixels are identical.
"""

from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor

import numpy as np

PARTIAL_MAX_BOX_ARCMIN = 4.0   # box diagonal up to this: partial reads; larger boxes download whole coadds
PARTIAL_THREADS = 4


class PartialUnavailable(RuntimeError):
    """The fast path cannot read this coadd (layout or compression): download it whole."""


def use_partial(req) -> bool:
    return math.hypot(req.width_arcmin, req.height_arcmin) <= PARTIAL_MAX_BOX_ARCMIN


def remote_cells(man, req, names: list[str] | None, have: dict[str, list]) -> dict[str, list]:
    """Registered, not downloaded skycell coadds that overlap the box, one per (skycell, filter)
    (the deepest), except those already covered by `have`. names: only these datasets; None: every
    registered dataset near the box (no MAST search needed when they cover all filters)."""
    from .skybox import overlaps_box, parse_s_region

    sql = ("SELECT f.filename, f.uri, f.size, f.dataset, d.optical_element, d.skycell, d.s_region, d.program, d.ra, "
           "d.dec, d.exposure_time FROM files f JOIN datasets d ON d.name=f.dataset WHERE f.suffix='coadd' "
           "AND f.status!='done' AND d.category='skycell' AND f.size IS NOT NULL AND f.uri IS NOT NULL")
    if names is not None:
        if not names:
            return {f: [] for f in req.filters}
        rows = man.db.execute(sql + f" AND f.dataset IN ({','.join('?' * len(names))})", names).fetchall()
    else:
        rad = math.hypot(req.width_arcmin, req.height_arcmin) / 2 / 60 + 0.1   # as skybox.local_cells
        sql += " AND d.dec BETWEEN ? AND ?" + (" AND d.program=?" if req.program is not None else "")
        args = [req.dec - rad, req.dec + rad] + ([req.program] if req.program is not None else [])
        rows = man.db.execute(sql, args).fetchall()
    from .footprints import aliases

    al = aliases(man)                      # two MAST names of one footprint count as one
    covered = {(al.get(r["skycell"], r["skycell"]), f) for f, v in have.items() for r in v}
    best: dict[tuple, dict] = {}
    for r in rows:
        f = str(r["optical_element"]).upper()
        sky = al.get(r["skycell"], r["skycell"])
        if f not in req.filters or (sky, f) in covered:
            continue
        poly = parse_s_region(r["s_region"])
        if poly is None or not overlaps_box(poly, req):
            continue
        k = (sky, f)
        if k not in best or (r["exposure_time"] or 0) > (best[k]["exposure_time"] or 0):
            best[k] = {**dict(r), "skycell": sky, "local_path": None, "remote": True}
    out: dict[str, list] = {f: [] for f in req.filters}
    for (_, f), r in best.items():
        out[f].append(r)
    return out


def load_remote_cell(cfg, row: dict, b: int, req, prog=None) -> tuple[np.ndarray, dict, dict] | None:
    """(binned float16 crop, spec fields, info) for one remote coadd, or None if the box misses it.
    Raises PartialUnavailable when the engine cannot read the arrays in pieces."""
    import asdf

    from .gpu_imaging import _wcs_meta
    from .imaging import bin_image
    from .mastpages import PagedFile, page_cache
    from .skybox import TRIM_PX, box_in_cell
    from .vendor.asdf_partial_read import read_row_band

    cache = page_cache(cfg, row["filename"], row["uri"], row["size"])
    if prog is not None:                       # MAST bytes of this cell count in the job's progress
        cache.job, cache.on_bytes = getattr(prog, "job", None), prog.add_bytes
    with PagedFile(cache) as fh, asdf.open(fh, lazy_load=True, memmap=False) as af:
        node = af["roman"]
        w = node["meta"]["wcsinfo"]
        meta = {"x_ref": float(w["x_ref"]), "y_ref": float(w["y_ref"]), **_wcs_meta(w)}
        H, W = (int(n) for n in node["data"].shape)
        # The same bounds as prepare_cells computes on the binned local cell.
        crpix0 = [(meta["x_ref"] - (b - 1) / 2) / b, (meta["y_ref"] - (b - 1) / 2) / b]
        cdelt = meta["pixel_scale_ref"] * b
        bounds = box_in_cell(req, [meta["ra_ref"], meta["dec_ref"]], crpix0, cdelt, meta["rotation_matrix"],
                             (H // b, W // b))
        if bounds is None:
            return None
        x0, x1, y0, y1 = bounds
        rows = (y0 * b, min(H, y1 * b))
        d = read_row_band(node["data"], *rows)
        wt = read_row_band(node["weight"], *rows)
        if d is None or wt is None:
            raise PartialUnavailable(f"{row['filename']}: arrays are not readable in pieces")
    data = np.array(d[:, x0 * b:x1 * b], dtype=np.float32)
    data[~np.isfinite(data) | (wt[:, x0 * b:x1 * b] <= 0)] = np.nan       # as imaging.load_frame for L3
    arr = bin_image(data, b).astype(np.float16)
    tr = TRIM_PX / b
    spec = {"crval": [meta["ra_ref"], meta["dec_ref"]], "crpix0": [crpix0[0] - x0, crpix0[1] - y0], "cdelt": cdelt,
            "pc": meta["rotation_matrix"],
            "core": [tr - x0, W // b - 1 - tr - x0, tr - y0, H // b - 1 - tr - y0]}
    info = {"rows": list(rows), "mast_bytes": cache.fetched, "file_bytes": int(row["size"])}
    return arr, spec, info


def load_remote_cells(cfg, jobs: list[tuple[str, dict]], b: int, req, prog) -> tuple[dict, dict, list]:
    """Load (key, row) jobs in parallel. Returns ({key: (arr, spec)}, info, unreadable rows)."""
    prog.set("partial", f"{len(jobs)} remote coadds: reading only the rows of the box")
    prog.begin_step("partial", files_total=len(jobs))
    out, unreadable = {}, []
    info = {"files": 0, "mast_bytes": 0, "file_bytes": 0}

    def one(job):
        key, row = job
        try:
            return key, row, load_remote_cell(cfg, row, b, req, prog), None
        except PartialUnavailable as e:
            return key, row, None, e
        finally:
            prog.file_done()

    with ThreadPoolExecutor(min(PARTIAL_THREADS, max(1, len(jobs)))) as ex:
        for key, row, res, err in ex.map(one, jobs):
            if err is not None:
                unreadable.append(row)
                continue
            if res is None:
                continue
            arr, spec, inf = res
            out[key] = (arr, spec)
            info["files"] += 1
            info["mast_bytes"] += inf["mast_bytes"]
            info["file_bytes"] += inf["file_bytes"]
    return out, info, unreadable
