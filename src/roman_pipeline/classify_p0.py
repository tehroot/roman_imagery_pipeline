"""Classifier pilot P0 on the C240 (docs/classifier-design.md 4-8, 10.1, 13). Private: nothing goes to
the registry, S3 or the site. Existing archive files are never deleted.

    python -m roman_pipeline.classify_p0 [--cells 30]

Steps (each timed): select the skycells, GPU detection on the two A100s (by UUID), the per-object
STScI cross-match with flags, cutout spec v1, the encoder and the anomaly score on the A4500
(classify_encode.py in its own environment on big-dumb), the reference cross-match (Gaia DR4, SIMBAD,
NED), the records (Parquet for each skycell) and the report with PNGs.

Output: /tank/roman/products/classify/p0/ (objects/, emb/, summary.parquet, reference.json,
report.json, report.md, png/). Scratch: work/ here and a job folder on big-dumb, both removed.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import math
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

log = logging.getLogger("roman_pipeline.classify_p0")

A4500 = "GPU-b674f71d-17e7-f721-424c-ef445b4775a1"
A100S = ["GPU-065b234b-e13f-1689-3660-931a68aeff36", "GPU-bde0d3b9-cef2-0c35-e716-66fc01b26930"]
REMOTE = "/srv_big/roman-classify"
OUT = Path("/tank/roman/products/classify/p0")
PROGRAM, FILTER = 1060, "F158"
NGC1316 = (50.673825, -37.208227)
PIX_ARCSEC = 0.055
MATCH_ARCSEC = 0.2

DET = {"version": "det-1", "nsigma": 1.5, "npixels": 5, "box": 128, "devices": "2 x A100 by UUID",
       "segment": "no segmentation map: a segment is the circle of the same area (radius sqrt(area/pi))"}
CUT = {"version": "cut-1", "band": FILTER, "pixels": 224,
       "size_rule": "side = clip(8 * r, 32, 384) px, r = sqrt(area/pi) (ours) or sqrt(segment_area/pi) (STScI)",
       "stretch": "y = clip(asinh((I - sky)/0.01) / asinh(10/0.01), 0, 1); I in MJy/sr; sky = clipped median "
                  "of the skycell (one value per skycell)", "soft_mjy_sr": 0.01, "max_mjy_sr": 10.0,
       "mask": "NaN and weight <= 0 -> 0; masked_frac in the row", "resample": "skimage resize, anti-aliased",
       "quantisation": "uint8", "edge": "the box crosses the image border"}
SEL = {"area_min_px": 20, "mag_max_ab": 24.5}
ENC = {"version": "enc-1", "model": "mwalmsley/zoobot-encoder-greyscale-convnext_nano",
       "loader": "timm convnext_nano(in_chans=1, num_classes=0), pytorch_model.bin with weights_only=True",
       "input": "[0, 1], no ImageNet mean/std (assumption: the model card gives no normalisation)"}
ANOM = {"version": "anom-1", "method": "standardised embeddings of all pilot objects, 32 whitened principal "
                                       "components, mean distance to the 10 nearest neighbours"}
REF = {"version": "ref-1", "gaia": "gaiadr4.gaia_source (+ galaxy_candidates, qso_candidates)",
       "radii": "Gaia clip(5 sigma(position, pm x dt) + 0.05, 0.1, 0.5)\"; SIMBAD clip(3 coo_err, 0.15, 0.5)\" "
                "(0.3\" without error); NED clip(3 uncmaja, 0.15, 0.5)\" (0.3\"): dense fields (0.11 classified "
                "objects per arcsec2 at NGC 1316) give chance matches at 1\"; galaxies also inside our segment "
                "(equal-area circle) when its radius <= 3\"", "objects": "classified objects only (with a cutout)",
       "simbad": "SIMBAD basic (Harvard mirror TAP)", "ned": "NEDTAP.objdir", "shift_arcmin": 1.0}


# --- helpers ---------------------------------------------------------------------------------------

class TapUnavailable(RuntimeError):
    """A catalogue service answered, but not with data (maintenance page, outage)."""


def _tap(url: str, query: str, timeout: int = 180, tries: int = 4) -> list[dict]:
    """A synchronous TAP query (CSV). 503 and 408 (the Gaia archive under load) are retried with backoff."""
    from urllib.error import HTTPError

    data = urllib.parse.urlencode({"REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": "csv", "QUERY": query}).encode()
    for k in range(tries):
        req = urllib.request.Request(url, data=data, headers={"User-Agent": "roman-imagery-pipeline/p0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                ctype = r.headers.get("Content-Type", "")
                txt = r.read().decode("utf-8", "replace")
            if "csv" not in ctype and "text/plain" not in ctype:
                # e.g. the Gaia archive's maintenance page (HTML, HTTP 200; seen 2026-12-14)
                raise TapUnavailable(f"{url}: answer is {ctype or 'untyped'}, not CSV: {txt[:120]!r}")
            return list(csv.DictReader(io.StringIO(txt)))
        except HTTPError as e:
            if e.code not in (408, 429, 500, 502, 503, 504) or k == tries - 1:
                raise
            time.sleep(15 * (k + 1))
    return []


def _f(v):
    try:
        x = float(v)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _polygon(s_region: str) -> list[tuple[float, float]]:
    t = s_region.replace(",", " ").split()
    nums = [float(x) for x in t if x.replace(".", "", 1).replace("-", "", 1).replace("e", "", 1).isdigit()]
    return list(zip(nums[0::2], nums[1::2]))


def _adql_poly(poly) -> str:
    return "POLYGON('ICRS', " + ", ".join(f"{a:.6f}, {d:.6f}" for a, d in poly) + ")"


def _adql_circle(poly) -> str:
    """The circle around a polygon: the Gaia archive answers CONTAINS(POINT, CIRCLE) in seconds through its
    sky index, a POLYGON in DR4 times out (measured 2026-12-12). Rows are then kept by _in_poly."""
    from .cloud import skygeom as sg

    c = sg.centre(poly)
    r = max(sg.separation(*c, a, d) for a, d in poly) * 1.01
    return f"CIRCLE('ICRS', {c[0]:.6f}, {c[1]:.6f}, {r:.5f})"


def _in_poly(rows: list[dict], poly, ra="ra", dec="dec") -> list[dict]:
    from .cloud import skygeom as sg

    c = sg.centre(poly)
    pp = [sg.project(a, d, *c) for a, d in poly]
    out = []
    for r in rows:
        a, d = _f(r.get(ra)), _f(r.get(dec))
        if a is not None and d is not None and sg.point_in(sg.project(a, d, *c), pp):
            out.append(r)
    return out


def _decimal_year(iso: str) -> float:
    from astropy.time import Time

    return float(Time(iso).decimalyear)


# --- 1. cells ------------------------------------------------------------------------------------------

def select_cells(n: int, min_bytes: float = 400e6) -> list[dict]:
    """n F158 skycells of program 1060 on /tank: the NGC 1316 cell, then the most SIMBAD galaxies, then a
    spread in exposure time. Full-size coadds only."""
    import os
    import sqlite3

    from .cloud import skygeom as sg

    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    q = """SELECT d.skycell, d.exposure_time, d.s_region, d.start_time, f.suffix, f.local_path, f.filename, f.size
           FROM datasets d JOIN files f ON f.dataset = d.name
           WHERE d.program = ? AND d.category = 'skycell' AND d.optical_element = ? AND f.suffix IN ('coadd','cat')
           AND f.status = 'done'"""
    cells: dict = {}
    for sc, et, sreg, st, suf, lp, fn, sz in db.execute(q, [PROGRAM, FILTER]):
        c = cells.setdefault(sc, {"skycell": sc, "exptime": et, "s_region": sreg, "start_time": st})
        c[suf] = lp
        c[suf + "_name"], c[suf + "_size"] = fn, sz
    ok = [c for c in cells.values() if c.get("coadd") and c.get("cat") and os.path.exists(c["coadd"])
          and os.path.getsize(c["coadd"]) > min_bytes]
    for c in ok:
        c["poly"] = _polygon(c["s_region"])
    lo_ra = min(a for c in ok for a, _ in c["poly"]) - 0.01
    hi_ra = max(a for c in ok for a, _ in c["poly"]) + 0.01
    lo_d = min(d for c in ok for _, d in c["poly"]) - 0.01
    hi_d = max(d for c in ok for _, d in c["poly"]) + 0.01
    # SIMBAD objects that are not plain stars (the NGC 1316 field: globular clusters, planetary nebulae,
    # X-ray sources, galaxies)
    gal = _tap("https://simbad.harvard.edu/simbad/sim-tap/sync",
               f"SELECT ra, dec, otype FROM basic WHERE ra BETWEEN {lo_ra} AND {hi_ra} AND dec BETWEEN {lo_d} AND {hi_d}"
               " AND otype <> '*'")
    for c in ok:
        plane_c = sg.centre(c["poly"])
        pp = [sg.project(a, d, *plane_c) for a, d in c["poly"]]
        c["simbad_galaxies"] = sum(1 for g in gal if sg.separation(*plane_c, float(g["ra"]), float(g["dec"])) < 0.1
                                   and sg.point_in(sg.project(float(g["ra"]), float(g["dec"]), *plane_c), pp))
        c["has_ngc1316"] = sg.point_in(sg.project(*NGC1316, *plane_c), pp) and sg.separation(*plane_c, *NGC1316) < 0.1
    first = [c for c in ok if c["has_ngc1316"]]
    rest = sorted((c for c in ok if not c["has_ngc1316"]), key=lambda c: -c["simbad_galaxies"])
    pick = first + rest[: n // 2 - len(first)]
    others = sorted((c for c in ok if c not in pick), key=lambda c: c["exptime"] or 0)
    step = max(1, len(others) // max(1, n - len(pick)))
    pick += others[::step][: n - len(pick)]
    return pick


# --- 3-4. per cell: cross-match, cutouts --------------------------------------------------------------

def _sky(data: np.ndarray) -> tuple[float, float]:
    v = data[np.isfinite(data)]
    if v.size > 2_000_000:
        v = np.random.default_rng(0).choice(v, 2_000_000, replace=False)
    med = float(np.median(v))
    for _ in range(3):
        s = 1.4826 * float(np.median(np.abs(v - med)))
        v = v[np.abs(v - med) < 3 * s]
        med = float(np.median(v))
    return med, 1.4826 * float(np.median(np.abs(v - med)))


def _stretch(a: np.ndarray, sky: float) -> np.ndarray:
    y = np.arcsinh((a - sky) / CUT["soft_mjy_sr"]) / np.arcsinh(CUT["max_mjy_sr"] / CUT["soft_mjy_sr"])
    return np.clip(y, 0.0, 1.0)


def process_cell(c: dict, det_cat: str, work: str) -> dict:
    """Cross-match, flags, cutouts and the object rows (without scores) of one skycell."""
    import astropy.units as u
    import pandas as pd
    import pyarrow.parquet as pq
    import roman_datamodels as rdm
    from astropy.coordinates import SkyCoord
    from skimage.transform import resize

    t0 = time.time()
    with rdm.open(c["coadd"]) as m:
        data = np.array(m.data, dtype=np.float32)
        weight = np.array(m.weight, dtype=np.float32)
        software = str(getattr(m.meta, "calibration_software_version", "") or "")
        time_first = str(getattr(getattr(m.meta, "coadd_info", None), "time_first", "") or c.get("start_time") or "")
    bad = ~np.isfinite(data) | (weight <= 0)
    data[bad] = np.nan
    H, W = data.shape
    sky, rms = _sky(data)
    med_weight = float(np.median(weight[~bad])) if (~bad).any() else 0.0
    t_load = time.time() - t0
    t1 = time.time()
    ours = pd.read_parquet(det_cat)
    st = pq.read_table(c["cat"]).to_pandas()
    st = st[np.isfinite(st["ra"]) & np.isfinite(st["dec"])].reset_index(drop=True)
    a = SkyCoord(ours["ra"].to_numpy() * u.deg, ours["dec"].to_numpy() * u.deg)
    b = SkyCoord(st["ra"].to_numpy() * u.deg, st["dec"].to_numpy() * u.deg)
    r_ours = np.sqrt(ours["area"].to_numpy() / np.pi)
    if len(st) and len(ours):
        idx, sep, _ = a.match_to_catalog_sky(b)
        matched = sep.arcsec < MATCH_ARCSEC
        bidx, bsep, _ = b.match_to_catalog_sky(a)
        st_matched = bsep.arcsec < MATCH_ARCSEC
        # blend: 2 or more STScI sources inside our segment (equal-area circle, at least the match radius)
        rad = np.maximum(r_ours * PIX_ARCSEC, MATCH_ARCSEC)
        ia, ib, d2, _ = b.search_around_sky(a, rad.max() * u.arcsec)
        inside = d2.arcsec < rad[ia]
        n_in = np.bincount(ia[inside], minlength=len(ours))
        if "n_stsci_seg" in ours.columns:            # det-2: the real segment (or deblended part)
            n_in = ours["n_stsci_seg"].to_numpy().astype(int)
    else:
        idx = np.zeros(len(ours), int)
        matched = np.zeros(len(ours), bool)
        st_matched = np.zeros(len(st), bool)
        n_in = np.zeros(len(ours), int)
    stsci_id = np.where(matched, st["label"].to_numpy()[idx] if len(st) else -1, -1)
    rows = pd.DataFrame({
        "object_id": [f"{c['skycell']}:o{i}" for i in range(len(ours))], "source": "ours",
        "stsci_id": stsci_id.astype(np.int64), "matched": matched, "ours_only": ~matched,
        "stsci_only": False, "blend": n_in >= 2, "n_stsci_inside": n_in,
        "ra": ours["ra"].to_numpy(), "dec": ours["dec"].to_numpy(), "x": ours["x"].to_numpy(), "y": ours["y"].to_numpy(),
        "size_px": r_ours, "flux_mjy_sr_sum": ours["flux_mjy_sr_sum"].to_numpy(), "mag_ab": ours["mag_segment_ab"].to_numpy(),
        "fwhm_px": ours["fwhm_px"].to_numpy(), "ellipticity": ours["ellipticity"].to_numpy()})
    if "level" in ours.columns:                      # det-2: parent / child / single, linked
        rows["level"] = ours["level"].to_numpy()
        rows["n_children"] = ours["n_children"].to_numpy()
        pr = ours["parent_row"].to_numpy()
        rows["parent_id"] = [f"{c['skycell']}:o{int(v)}" if v >= 0 else None for v in pr]
    so = st[~st_matched]
    rows = pd.concat([rows, pd.DataFrame({
        "object_id": [f"{c['skycell']}:s{int(v)}" for v in so["label"]], "source": "stsci",
        "stsci_id": so["label"].astype(np.int64).to_numpy(), "matched": False, "ours_only": False, "stsci_only": True,
        "blend": False, "n_stsci_inside": 0, "ra": so["ra"].to_numpy(), "dec": so["dec"].to_numpy(),
        "x": so["x_centroid"].to_numpy(), "y": so["y_centroid"].to_numpy(),
        "size_px": np.sqrt(so["segment_area"].to_numpy() / np.pi), "flux_mjy_sr_sum": np.nan,
        "mag_ab": so["kron_abmag"].to_numpy(), "fwhm_px": so["fwhm"].to_numpy(), "ellipticity": so["ellipticity"].to_numpy()})],
        ignore_index=True)
    t_xm = time.time() - t1
    # cutouts
    t2 = time.time()
    area = np.pi * rows["size_px"].to_numpy() ** 2
    sel = (area >= SEL["area_min_px"]) & (rows["mag_ab"].to_numpy() <= SEL["mag_max_ab"])
    rows["cutout"] = sel
    rows["edge"] = False
    rows["masked_frac"] = np.nan
    imgs, ids = [], []
    for i in np.flatnonzero(sel):
        r = rows.iloc[i]
        side = int(np.clip(8 * r["size_px"], 32, 384)) // 2 * 2
        x0, y0 = int(round(r["x"])) - side // 2, int(round(r["y"])) - side // 2
        box = np.full((side, side), np.nan, np.float32)
        sx0, sy0, sx1, sy1 = max(x0, 0), max(y0, 0), min(x0 + side, W), min(y0 + side, H)
        if sx1 > sx0 and sy1 > sy0:
            box[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = data[sy0:sy1, sx0:sx1]
        rows.iat[i, rows.columns.get_loc("edge")] = bool(x0 < 0 or y0 < 0 or x0 + side > W or y0 + side > H)
        nanm = ~np.isfinite(box)
        rows.iat[i, rows.columns.get_loc("masked_frac")] = float(nanm.mean())
        y = _stretch(np.where(nanm, sky, box), sky)
        y[nanm] = 0.0
        y = resize(y[::-1], (224, 224), anti_aliasing=side > 224, preserve_range=True)   # row 0 = north
        imgs.append(np.clip(np.round(y * 255), 0, 255).astype(np.uint8))
        ids.append(r["object_id"])
    Path(work, "cells").mkdir(parents=True, exist_ok=True)
    np.savez_compressed(Path(work, "cells", f"{c['skycell']}.npz"), img=np.stack(imgs) if imgs else np.zeros((0, 224, 224), np.uint8),
             ids=np.array(ids))
    t_cut = time.time() - t2
    # address and versions on every row
    if "level" in rows.columns:
        rows.loc[rows["source"] == "stsci", "level"] = "stsci"
    for k, v in {"skycell": c["skycell"], "program": PROGRAM, "filter": FILTER, "mast_file": c["coadd_name"],
                 "file_size": int(c["coadd_size"] or 0), "cal_software": software, "stsci_catalog": c["cat_name"],
                 "detection_version": c.get("detection_version", DET["version"]), "cutout_version": CUT["version"]}.items():
        rows[k] = v
    summary = {"skycell": c["skycell"], "filter": FILTER, "program": PROGRAM, "exptime_s": c["exptime"],
               "median_weight": med_weight, "sky_mjy_sr": sky, "pixel_rms_mjy_sr": rms, "time_first": time_first,
               "n_ours": int(len(ours)), "n_stsci": int(len(st)), "n_matched": int(matched.sum()),
               "n_ours_only": int((~matched).sum()), "n_stsci_only": int(len(so)), "n_blend": int((n_in >= 2).sum()),
               "n_cutouts": int(sel.sum()), "simbad_galaxies": c["simbad_galaxies"],
               "seconds": {"load": round(t_load, 2), "crossmatch": round(t_xm, 2), "cutouts": round(t_cut, 2)}}
    return {"rows": rows, "summary": summary, "poly": c["poly"]}


# --- 6. reference set ------------------------------------------------------------------------------------

GALAXY_TYPES = {"G", "IG", "PaG", "GrG", "CGG", "ClG", "LSB", "bCG", "AGN", "Sy1", "Sy2", "QSO", "EmG", "SBG", "BiC",
                "GiC", "GiG", "LIN", "rG", "H2G", "gLS", "LeG", "G?", "AG?", "Q?", "C?G"}


def reference_cell(rows, summary: dict, poly) -> dict:
    """Gaia DR4, SIMBAD and NED labels for the objects of one skycell; the shifted-position test."""
    import astropy.units as u
    from astropy.coordinates import SkyCoord

    t0 = time.time()
    P = _adql_poly(poly)
    CI = _adql_circle(poly)
    gaia = _in_poly(_tap("https://gea.esac.esa.int/tap-server/tap/sync",
                "SELECT source_id, ra, dec, ref_epoch, ra_error, dec_error, pmra, pmdec, pmra_error, pmdec_error, "
                "parallax, parallax_error, phot_g_mean_mag FROM gaiadr4.gaia_source "
                f"WHERE 1 = CONTAINS(POINT('ICRS', ra, dec), {CI})"), poly)
    gal_ids = {r["source_id"] for r in _in_poly(_tap("https://gea.esac.esa.int/tap-server/tap/sync",
               "SELECT c.source_id, g.ra, g.dec FROM gaiadr4.galaxy_candidates AS c JOIN gaiadr4.gaia_source AS g "
               f"ON g.source_id = c.source_id WHERE 1 = CONTAINS(POINT('ICRS', g.ra, g.dec), {CI})"), poly)}
    qso_ids = {r["source_id"] for r in _in_poly(_tap("https://gea.esac.esa.int/tap-server/tap/sync",
               "SELECT c.source_id, g.ra, g.dec FROM gaiadr4.qso_candidates AS c JOIN gaiadr4.gaia_source AS g "
               f"ON g.source_id = c.source_id WHERE 1 = CONTAINS(POINT('ICRS', g.ra, g.dec), {CI})"), poly)}
    simbad = _tap("https://simbad.harvard.edu/simbad/sim-tap/sync",
                  "SELECT main_id, ra, dec, otype, coo_err_maj, rvz_redshift, rvz_type, rvz_qual, nbref FROM basic "
                  f"WHERE 1 = CONTAINS(POINT('ICRS', ra, dec), {P})")
    try:
        ned = _tap("https://ned.ipac.caltech.edu/tap/sync",
                   "SELECT prefname, prefphytype, ra, dec, uncmaja, z, zflag FROM NEDTAP.objdir "
                   f"WHERE 1 = CONTAINS(POINT('J2000', ra, dec), {P})", tries=2)
        ned_ok = True
    except Exception:  # noqa: BLE001 - NED down (2026-12-14): the cell gets no NED labels, marked as such
        ned, ned_ok = [], False
    t_query = time.time() - t0
    year = _decimal_year(summary["time_first"]) if summary.get("time_first") else 2026.5
    # Labels are for the classified objects (with a cutout): matching the ~1 per arcsec2 faint detections
    # gives mostly chance matches (2-cell trial: 50 % false matches for SIMBAD at 1").
    ours = rows[(rows["source"] == "ours") & rows["cutout"]].reset_index(drop=True)
    A = SkyCoord(ours["ra"].to_numpy() * u.deg, ours["dec"].to_numpy() * u.deg)
    seg = np.maximum(ours["size_px"].to_numpy() * PIX_ARCSEC, MATCH_ARCSEC)       # segment radius, arcsec

    def gaia_cat(shift):
        out = []
        for g in gaia:
            ra, dec = _f(g["ra"]), _f(g["dec"])
            if ra is None:
                continue
            dt = year - (_f(g["ref_epoch"]) or 2017.5)
            pmra, pmdec = _f(g["pmra"]) or 0.0, _f(g["pmdec"]) or 0.0
            ra += pmra * dt / 3.6e6 / math.cos(math.radians(dec))
            dec += pmdec * dt / 3.6e6
            sig_pos = math.hypot(_f(g["ra_error"]) or 1, _f(g["dec_error"]) or 1)
            sig_pm = math.hypot(_f(g["pmra_error"]) or 0, _f(g["pmdec_error"]) or 0) * abs(dt)
            r = float(np.clip(5 * math.hypot(sig_pos, sig_pm) / 1000 + 0.05, 0.1, 0.5))
            plx, eplx = _f(g["parallax"]), _f(g["parallax_error"])
            pm_sig = math.hypot(pmra / (_f(g["pmra_error"]) or 1e9), pmdec / (_f(g["pmdec_error"]) or 1e9))
            star = (plx is not None and eplx and plx / eplx > 5) or pm_sig > 5
            kind = "star" if star else ("galaxy_cand" if g["source_id"] in gal_ids else
                                        ("qso_cand" if g["source_id"] in qso_ids else "gaia_other"))
            out.append((ra, dec + shift, r, kind, g["source_id"], _f(g["phot_g_mean_mag"])))
        return out

    def simbad_cat(shift):
        out = []
        for s in simbad:
            ra, dec = _f(s["ra"]), _f(s["dec"])
            if ra is None:
                continue
            e = _f(s["coo_err_maj"])
            r = float(np.clip(3 * e / 1000, 0.15, 0.5)) if e else 0.3
            out.append((ra, dec + shift, r, s["otype"], s["main_id"], s))
        return out

    def ned_cat(shift):
        out = []
        for s in ned:
            ra, dec = _f(s["ra"]), _f(s["dec"])
            if ra is None:
                continue
            e = _f(s["uncmaja"])
            out.append((ra, dec + shift, float(np.clip(3 * e, 0.15, 0.5)) if e else 0.3, s["prefphytype"], s["prefname"], s))
        return out

    def match(cat, galaxy_rule):
        """For each catalogue entry: the nearest of our objects within its radius, or (galaxies) the object
        whose segment contains it. Returns {our row: entry}."""
        if not cat or len(ours) == 0:            # a small edge cell can have no classified object
            return {}
        C = SkyCoord(np.array([e[0] for e in cat]) * u.deg, np.array([e[1] for e in cat]) * u.deg)
        idx, sep, _ = C.match_to_catalog_sky(A)
        out = {}
        for j, e in enumerate(cat):
            i, s = int(idx[j]), sep[j].arcsec
            gal = galaxy_rule(e)
            if s <= e[2] or (gal and seg[i] <= 3.0 and s <= seg[i]):     # no giant merged segments
                if i not in out or s < out[i][1]:
                    out[i] = (e, s)
        return out

    shift = REF["shift_arcmin"] / 60.0
    res = {}
    for shifted in (False, True):
        sh = shift if shifted else 0.0
        mg = match(gaia_cat(sh), lambda e: e[3] in ("galaxy_cand", "qso_cand"))
        ms = match(simbad_cat(sh), lambda e: e[3] in GALAXY_TYPES)
        mn = match(ned_cat(sh), lambda e: (e[3] or "").strip() in ("G", "GPair", "GTrpl", "GGroup", "QSO", "GClstr"))
        res[shifted] = (mg, ms, mn)
    mg, ms, mn = res[False]
    labels = []
    for i in range(len(ours)):
        lab = {"object_id": ours["object_id"].iat[i]}
        if i in mg:
            e, s = mg[i]
            lab.update(gaia_source_id=e[4], gaia_class=e[3], gaia_g=e[5], gaia_sep_arcsec=round(s, 3),
                       tier="confirmed" if e[3] == "star" else "catalogue")
        if i in ms:
            e, s = ms[i]
            sb = e[5]
            lab.update(simbad_id=e[4], simbad_type=e[3], simbad_sep_arcsec=round(s, 3), simbad_nbref=sb.get("nbref"))
            if sb.get("rvz_type") == "z" and sb.get("rvz_qual") in ("A", "B", "C") and _f(sb.get("rvz_redshift")) is not None:
                lab.update(z=_f(sb["rvz_redshift"]), z_source="simbad", tier="confirmed")
            lab.setdefault("tier", "catalogue")
        if i in mn:
            e, s = mn[i]
            nb = e[5]
            lab.update(ned_name=e[4], ned_type=(e[3] or "").strip(), ned_sep_arcsec=round(s, 3), ned_zflag=nb.get("zflag"))
            if "z" not in lab and _f(nb.get("z")) is not None:
                lab.update(z=_f(nb["z"]), z_source="ned")
            lab.setdefault("tier", "catalogue")
        if len(lab) > 1:
            labels.append(lab)
    mag = ours["mag_ab"].to_numpy()
    mags = {("shift" if sh else "true"): {k: [round(float(mag[i]), 3) for i in v] for k, v in
                                          zip(("gaia", "simbad", "ned"), res[sh])} for sh in (False, True)}
    n_true = {k: len(v) for k, v in zip(("gaia", "simbad", "ned"), res[False])}
    n_shift = {k: len(v) for k, v in zip(("gaia", "simbad", "ned"), res[True])}
    # completeness: Gaia stars G < 20 and SIMBAD galaxies inside the footprint with a detection of ours
    stars = [e for e in gaia_cat(0.0) if e[3] == "star" and (e[5] or 99) < 20]
    star_found = sum(1 for i, (e, _s) in mg.items() if e[3] == "star" and (e[5] or 99) < 20)
    gals = [e for e in simbad_cat(0.0) if e[3] in GALAXY_TYPES]
    gal_found = sum(1 for i, (e, _s) in ms.items() if e[3] in GALAXY_TYPES)
    return {"labels": labels, "n_catalogue": {"gaia": len(gaia), "gaia_galaxy_cand": len(gal_ids), "gaia_qso_cand": len(qso_ids),
                                              "simbad": len(simbad), "ned": len(ned)},
            "matched": n_true, "matched_shifted": n_shift,
            "completeness": {"gaia_stars_g20": [star_found, len(stars)], "simbad_galaxies": [gal_found, len(gals)]},
            "seconds": {"queries": round(t_query, 1), "match": round(time.time() - t0 - t_query, 1)},
            "match_mags": mags,
            "roman_epoch": round(year, 3), "ned_available": ned_ok}


# --- the run -----------------------------------------------------------------------------------------------

def run(n_cells: int = 30, detector: str = "det-1", cells_from: Path | None = None) -> dict:
    """detector "det-2": the same GPU detection with its segment map, then CPU deblending (classify_det2).
    cells_from: a summary.parquet whose skycells are used (the same cells as an earlier run)."""
    import pandas as pd

    from .config import load_config
    from .gpu import run_gpu_detect

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    T: dict = {}
    OUT.mkdir(parents=True, exist_ok=True)
    work = OUT / "work"
    work.mkdir(exist_ok=True)
    t = time.time()
    cells = select_cells(128 if cells_from else n_cells)
    if cells_from:
        want = list(pd.read_parquet(cells_from)["skycell"])
        cells = [c for c in cells if c["skycell"] in want]
        missing = set(want) - {c["skycell"] for c in cells}
        if missing:
            raise RuntimeError(f"cells not found: {sorted(missing)}")
    if detector == "det-2":
        from .classify_det2 import DET2

        detector = DET2["version"]                   # det-2.1 since 2026-12-14
    for c in cells:
        c["detection_version"] = detector
    T["select_s"] = round(time.time() - t, 1)
    log.info("cells: %d (%s)", len(cells), ", ".join(c["skycell"] for c in cells[:5]))
    # 2. detection on the A100s (by UUID); fixed settings = detection version det-1
    cfg = load_config()
    cfg.gpu.devices = list(A100S)
    t = time.time()
    det = run_gpu_detect(cfg, [Path(c["coadd"]) for c in cells], OUT / "det", DET["nsigma"], DET["npixels"], DET["box"],
                         save_maps=detector.startswith("det-2"))
    T["detection"] = {**det["timing"], "wall_s": round(time.time() - t, 1)}
    (OUT / "timing.json").write_text(json.dumps(T))
    if detector.startswith("det-2"):
        from .classify_det2 import deblend_cell

        t = time.time()
        with ProcessPoolExecutor(max_workers=8) as ex:
            futs = [ex.submit(deblend_cell, Path(c["coadd"]).name.rsplit(".", 1)[0], c["coadd"], c["cat"], str(OUT / "det"))
                    for c in cells]
            dres = [f.result() for f in futs]
        T["deblend"] = {"wall_s": round(time.time() - t, 1), "split_parents": sum(d["split_parents"] for d in dres),
                        "children": sum(d["children"] for d in dres), "segments": sum(d["segments"] for d in dres),
                        "per_cell_deblend_s_mean": round(float(np.mean([d["deblend_s"] for d in dres])), 1)}
        (OUT / "timing.json").write_text(json.dumps(T))
    DET["worker_sha"] = hashlib.sha256(Path(__file__).with_name("gpu_worker.py").read_bytes()).hexdigest()[:12]
    # 3-4. cross-match and cutouts (8 processes)
    t = time.time()
    per = {}
    with ProcessPoolExecutor(max_workers=8) as ex:
        futs = {}
        for c in cells:
            name = Path(c["coadd"]).name.rsplit(".", 1)[0]
            futs[ex.submit(process_cell, c, str(OUT / "det" / f"{name}_gpucat.parquet"), str(work))] = c["skycell"]
        for f, sc in futs.items():
            per[sc] = f.result()
    T["crossmatch_cutouts_wall_s"] = round(time.time() - t, 1)
    (OUT / "timing.json").write_text(json.dumps(T))
    # 5. encoder + anomaly on the A4500
    t = time.time()
    job = f"{REMOTE}/job-p0-{time.strftime('%Y%m%d-%H%M%S')}"
    subprocess.run(["scp", "-q", str(Path(__file__).with_name("classify_encode.py")), f"{cfg.gpu.host}:{REMOTE}/classify_encode.py"],
                   check=True)
    tar = subprocess.Popen(["tar", "-C", str(work), "-cf", "-", "cells"], stdout=subprocess.PIPE)
    subprocess.run(["ssh", cfg.gpu.host, f"mkdir -p {job} && tar -C {job} -xf -"], stdin=tar.stdout, check=True)
    tar.wait()
    t_up = time.time() - t
    weights = (f"$(ls {REMOTE}/hf/hub/models--mwalmsley--zoobot-encoder-greyscale-convnext_nano/snapshots/*/pytorch_model.bin"
               " | head -1)")
    r = subprocess.run(["ssh", cfg.gpu.host, f"CUDA_VISIBLE_DEVICES={A4500} {REMOTE}/.venv/bin/python "
                        f"{REMOTE}/classify_encode.py {job} {weights}"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"encoder failed: {r.stderr[-2000:]}")
    dl = subprocess.Popen(["ssh", cfg.gpu.host, f"cd {job} && tar -cf - emb anomaly.npz timing.json"], stdout=subprocess.PIPE)
    (OUT / "emb").mkdir(exist_ok=True)
    subprocess.run(["tar", "-C", str(work), "-xf", "-"], stdin=dl.stdout, check=True)
    dl.wait()
    subprocess.run(["ssh", cfg.gpu.host, f"rm -rf {job}"], check=False)
    enc = json.loads((work / "timing.json").read_text())
    T["encoder"] = {**{k: v for k, v in enc.items() if k != "per_cell"}, "upload_s": round(t_up, 1),
                    "wall_s": round(time.time() - t, 1)}
    an = np.load(work / "anomaly.npz")
    score = dict(zip(an["ids"].tolist(), an["score"].tolist()))
    # 6. reference set
    t = time.time()
    refs = {}
    for sc, p in per.items():
        try:
            refs[sc] = reference_cell(p["rows"], p["summary"], p["poly"])
        except Exception as e:  # noqa: BLE001 - one cell's queries must not stop the pilot
            log.exception("reference %s", sc)
            refs[sc] = {"error": str(e)[:300]}
    T["reference_wall_s"] = round(time.time() - t, 1)
    # 7. records
    t = time.time()
    (OUT / "objects").mkdir(exist_ok=True)
    sizes, all_rows = {}, []
    for sc, p in per.items():
        rows = p["rows"]
        rows["anomaly"] = rows["object_id"].map(score)
        rows["encoder_version"], rows["anomaly_version"] = ENC["version"], ANOM["version"]
        lab = pd.DataFrame(refs[sc].get("labels") or [])
        if len(lab):
            rows = rows.merge(lab, on="object_id", how="left")
        f = OUT / "objects" / f"{sc}.parquet"
        rows.to_parquet(f, index=False)
        e = work / "emb" / f"{sc}.npz"
        (OUT / "emb" / f"{sc}.npz").write_bytes(e.read_bytes())
        sizes[sc] = {"objects_kb": round(f.stat().st_size / 1e3, 1), "emb_kb": round(e.stat().st_size / 1e3, 1)}
        all_rows.append(rows)
    allr = pd.concat(all_rows, ignore_index=True)
    summ = pd.DataFrame([{**p["summary"], "seconds": json.dumps(p["summary"]["seconds"]),
                          **{f"{k}_version": v["version"] for k, v in (("detection", DET), ("cutout", CUT),
                                                                       ("encoder", ENC), ("anomaly", ANOM))}}
                         for p in per.values()])
    summ.to_parquet(OUT / "summary.parquet", index=False)
    T["records_s"] = round(time.time() - t, 1)
    rep = report(allr, per, refs, sizes, T, work)
    for p in (work / "cells").glob("*.npz"):
        p.unlink()
    import shutil

    shutil.rmtree(work, ignore_errors=True)
    return rep


def report(allr, per, refs, sizes, T: dict, work: Path) -> dict:
    """report.json + report.md; PNGs of the top 50 anomalies and of all blends with a cutout."""
    from PIL import Image

    png = OUT / "png"
    png.mkdir(exist_ok=True)
    def write_pngs(oids: list[str]) -> dict:
        """One read of each cell file (a compressed npz decompresses on every access)."""
        want: dict = {}
        for oid in oids:
            want.setdefault(oid.split(":")[0], set()).add(oid)
        out = {}
        for sc, ids in want.items():
            f = work / "cells" / f"{sc}.npz"
            if not f.exists():
                continue
            z = np.load(f)
            all_ids = z["ids"].tolist()
            img = z["img"]
            for i, oid in enumerate(all_ids):
                if oid in ids:
                    p = png / (oid.replace(":", "_") + ".png")
                    if not p.exists():
                        Image.fromarray(img[i]).save(p)
                    out[oid] = str(p)
        return out

    scored = allr[allr["anomaly"].notna()].sort_values("anomaly", ascending=False)
    cols = ["object_id", "skycell", "ra", "dec", "mag_ab", "size_px", "anomaly", "matched", "ours_only", "stsci_only",
            "blend", "edge", "masked_frac"]
    extra = [c for c in ("simbad_type", "simbad_id", "gaia_class", "ned_type") if c in allr.columns]
    top = scored.head(50)[cols + extra].to_dict("records")
    blends = allr[allr["blend"] & allr["cutout"]].sort_values("anomaly", ascending=False)[cols + extra].to_dict("records")
    t = time.time()
    paths = write_pngs([r["object_id"] for r in top] + [r["object_id"] for r in blends])
    for r in top + blends:
        r["png"] = paths.get(r["object_id"])
    T["png_s"] = round(time.time() - t, 1)
    n = {"objects": int(len(allr)), "ours": int((allr["source"] == "ours").sum()), "matched": int(allr["matched"].sum()),
         "ours_only": int(allr["ours_only"].sum()), "stsci_only": int(allr["stsci_only"].sum()),
         "blend": int(allr["blend"].sum()), "cutouts": int(allr["cutout"].sum()), "edge": int(allr["edge"].sum())}
    # reference coverage by magnitude bin (our objects)
    ours = allr[allr["source"] == "ours"]
    has = ours[[c for c in ("gaia_class", "simbad_type", "ned_type") if c in ours.columns]].notna().any(axis=1) \
        if any(c in ours.columns for c in ("gaia_class", "simbad_type", "ned_type")) else ours["ra"].isna()
    bins = list(range(16, 29))
    cov = []
    for lo in bins[:-1]:
        m = (ours["mag_ab"] >= lo) & (ours["mag_ab"] < lo + 1)
        cov.append({"mag": f"{lo}-{lo + 1}", "n": int(m.sum()), "labelled": int((has & m).sum()),
                    "frac": round(float((has & m).sum() / m.sum()), 4) if m.sum() else None})
    tot = {k: sum((r.get("matched") or {}).get(k, 0) for r in refs.values()) for k in ("gaia", "simbad", "ned")}
    tsh = {k: sum((r.get("matched_shifted") or {}).get(k, 0) for r in refs.values()) for k in ("gaia", "simbad", "ned")}
    fmr = {k: (round(tsh[k] / tot[k], 4) if tot[k] else None) for k in tot}
    comp = {k: [sum((r.get("completeness") or {}).get(k, [0, 0])[0] for r in refs.values()),
                sum((r.get("completeness") or {}).get(k, [0, 0])[1] for r in refs.values())]
            for k in ("gaia_stars_g20", "simbad_galaxies")}
    known = allr[allr["simbad_type"].notna() & allr["anomaly"].notna()] if "simbad_type" in allr.columns \
        else allr.iloc[0:0]
    pct = scored["anomaly"].rank(pct=True)
    known_scores = {"n": int(len(known)),
                    "median_percentile": round(float(pct.reindex(known.index).median()) * 100, 1) if len(known) else None,
                    "by_type": {t: {"n": int(len(g)), "median_percentile": round(float(pct.reindex(g.index).median()) * 100, 1)}
                                for t, g in known.groupby("simbad_type")} if len(known) else {},
                    "top": known.sort_values("anomaly", ascending=False).head(15)[
                        ["object_id", "simbad_id", "simbad_type", "anomaly"]].to_dict("records") if len(known) else []}
    rep = {"versions": {"detection": DET, "cutout": CUT, "selection": SEL, "encoder": ENC, "anomaly": ANOM, "reference": REF},
           "cells": [p["summary"] for p in per.values()], "timing": T, "counts": n, "sizes": sizes,
           "reference": {"per_cell": {k: {kk: v.get(kk) for kk in ("n_catalogue", "matched", "matched_shifted",
                                                                   "completeness", "roman_epoch", "error", "seconds",
                                                                   "match_mags")}
                                      for k, v in refs.items()},
                         "coverage_by_mag": cov, "false_match_rate": fmr, "completeness": comp},
           "simbad_known_scores": known_scores, "top50_anomalies": top, "blends": blends,
           "hosts": {"C240": "SIMBAD Harvard TAP, Gaia archive TAP, NED TAP: 200 after the 2026-12-12 allow-list change; "
                             "cdsxmatch: no answer (CDS outage, also from the Mac)"}}
    (OUT / "report.json").write_text(json.dumps(rep, indent=1, default=str))
    return rep


def finish() -> dict:
    """Resume after the run stopped in the report step (2026-12-13: a 2 h time limit). Uses the saved
    objects, embeddings and cutouts; repeats the reference queries for all cells (their statistics were
    only in memory); repeats the detection into a scratch folder for its timing and checks that the
    catalogues are identical; then writes the report and cleans up."""
    import shutil
    import sqlite3

    import pandas as pd

    from .config import load_config
    from .gpu import run_gpu_detect

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    work = OUT / "work"
    T = {"note": "resumed: detection timing from a repeat run; cross-match/cutout times per cell in summary.parquet"}
    summ = pd.read_parquet(OUT / "summary.parquet")
    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    meta = {}
    for sc, sreg, lp in db.execute(
            "SELECT d.skycell, d.s_region, f.local_path FROM datasets d JOIN files f ON f.dataset = d.name "
            "WHERE d.program = ? AND d.optical_element = ? AND d.category = 'skycell' AND f.suffix = 'coadd'",
            [PROGRAM, FILTER]):
        meta[sc] = (sreg, lp)
    cfg = load_config()
    cfg.gpu.devices = list(A100S)
    scratch = OUT / "det-timing"
    t = time.time()
    det = run_gpu_detect(cfg, [Path(meta[sc][1]) for sc in summ["skycell"]], scratch, DET["nsigma"], DET["npixels"], DET["box"])
    T["detection"] = {**det["timing"], "wall_s": round(time.time() - t, 1)}
    same = 0
    for f in scratch.glob("*_gpucat.parquet"):
        same += int(pd.read_parquet(f).equals(pd.read_parquet(OUT / "det" / f.name)))
    T["detection"]["identical_catalogues"] = f"{same}/{len(summ)}"
    shutil.rmtree(scratch, ignore_errors=True)
    enc = json.loads((work / "timing.json").read_text())
    T["encoder"] = {k: v for k, v in enc.items() if k != "per_cell"}
    secs = [json.loads(x) for x in summ["seconds"]]
    T["per_cell_mean_s"] = {k: round(float(np.mean([s[k] for s in secs])), 2) for k in ("load", "crossmatch", "cutouts")}
    per, refs, all_rows, sizes = {}, {}, [], {}
    t = time.time()
    for _, srow in summ.iterrows():
        sc = srow["skycell"]
        rows = pd.read_parquet(OUT / "objects" / f"{sc}.parquet")
        base = [c for c in rows.columns if not c.startswith(("gaia_", "simbad_", "ned_")) and c not in ("tier", "z", "z_source")]
        rows = rows[base]
        summary = {k: srow[k] for k in summ.columns if k != "seconds"}
        poly = _polygon(meta[sc][0])
        try:
            refs[sc] = reference_cell(rows, summary, poly)
        except Exception as e:  # noqa: BLE001
            log.exception("reference %s", sc)
            refs[sc] = {"error": str(e)[:300]}
        lab = pd.DataFrame(refs[sc].get("labels") or [])
        if len(lab):
            rows = rows.merge(lab, on="object_id", how="left")
        f = OUT / "objects" / f"{sc}.parquet"
        rows.to_parquet(f, index=False)
        sizes[sc] = {"objects_kb": round(f.stat().st_size / 1e3, 1),
                     "emb_kb": round((OUT / "emb" / f"{sc}.npz").stat().st_size / 1e3, 1)}
        per[sc] = {"summary": summary}
        all_rows.append(rows)
    T["reference_wall_s"] = round(time.time() - t, 1)
    allr = pd.concat(all_rows, ignore_index=True)
    rep = report(allr, per, refs, sizes, T, work)
    shutil.rmtree(work, ignore_errors=True)
    return rep


def run_field(out_dir: Path, batch: int = 32, detector: str = "det-2", min_bytes: float = 400e6) -> dict:
    """min_bytes=0 also takes the partial edge cells (owner decision 2026-12-14). Cells already in
    out_dir/objects are skipped; the summary is merged."""
    """All F158 skycells of the program with a full coadd on /tank (owner go 2026-12-14: the whole 1060 field),
    in batches: for each batch, GPU detection with maps, CPU deblending, cross-match and cutouts, and the
    encoder (A4500); the scratch on big-dumb and here is removed after each batch. No reference step (relabel()
    later) and no anomaly ranking here: P1 ranks the whole field together on the clean set."""
    import shutil

    import pandas as pd

    from .classify_det2 import DET2, deblend_cell
    from .config import load_config
    from .gpu import run_gpu_detect

    global OUT
    OUT = out_dir
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    OUT.mkdir(parents=True, exist_ok=True)
    T = {"batches": []}
    cells = select_cells(1000, min_bytes=min_bytes)
    done = {f.stem for f in (OUT / "objects").glob("*.parquet")} if (OUT / "objects").exists() else set()
    cells = [c for c in cells if c["skycell"] not in done]
    log.info("field: %d cells to run (%d done before)", len(cells), len(done))
    version = DET2["version"] if detector.startswith("det-2") else detector
    for c in cells:
        c["detection_version"] = version
    cfg = load_config()
    cfg.gpu.devices = list(A100S)
    weights = (f"$(ls {REMOTE}/hf/hub/models--mwalmsley--zoobot-encoder-greyscale-convnext_nano/snapshots/*/pytorch_model.bin"
               " | head -1)")
    subprocess.run(["scp", "-q", str(Path(__file__).with_name("classify_encode.py")), f"{cfg.gpu.host}:{REMOTE}/classify_encode.py"],
                   check=True)
    summaries = []
    (OUT / "objects").mkdir(exist_ok=True)
    (OUT / "emb").mkdir(exist_ok=True)
    for b0 in range(0, len(cells), batch):
        chunk = cells[b0:b0 + batch]
        tb = {"cells": len(chunk)}
        t = time.time()
        det = run_gpu_detect(cfg, [Path(c["coadd"]) for c in chunk], OUT / "det", DET["nsigma"], DET["npixels"], DET["box"],
                             save_maps=True)
        tb["detection_s"] = round(time.time() - t, 1)
        tb["gpu_compute_s"] = det["timing"]["gpu_compute_s_sum"]
        t = time.time()
        with ProcessPoolExecutor(max_workers=8) as ex:
            dres = list(ex.map(deblend_cell, [Path(c["coadd"]).name.rsplit(".", 1)[0] for c in chunk],
                               [c["coadd"] for c in chunk], [c["cat"] for c in chunk], [str(OUT / "det")] * len(chunk)))
        tb["deblend_s"] = round(time.time() - t, 1)
        tb["children"] = sum(d["children"] for d in dres)
        work = OUT / "work"
        t = time.time()
        with ProcessPoolExecutor(max_workers=8) as ex:
            futs = {ex.submit(process_cell, c, str(OUT / "det" / f"{Path(c['coadd']).name.rsplit('.', 1)[0]}_gpucat.parquet"),
                              str(work)): c for c in chunk}
            per = {futs[f]["skycell"]: f.result() for f in futs}
        tb["crossmatch_cutouts_s"] = round(time.time() - t, 1)
        t = time.time()
        job = f"{REMOTE}/job-field-{time.strftime('%Y%m%d-%H%M%S')}"
        tar = subprocess.Popen(["tar", "-C", str(work), "-cf", "-", "cells"], stdout=subprocess.PIPE)
        subprocess.run(["ssh", cfg.gpu.host, f"mkdir -p {job} && tar -C {job} -xf -"], stdin=tar.stdout, check=True)
        tar.wait()
        r = subprocess.run(["ssh", cfg.gpu.host, f"CUDA_VISIBLE_DEVICES={A4500} {REMOTE}/.venv/bin/python "
                            f"{REMOTE}/classify_encode.py {job} {weights}"], capture_output=True, text=True)
        if r.returncode != 0:
            subprocess.run(["ssh", cfg.gpu.host, f"rm -rf {job}"], check=False)
            raise RuntimeError(f"encoder failed: {r.stderr[-2000:]}")
        dl = subprocess.Popen(["ssh", cfg.gpu.host, f"cd {job} && tar -cf - emb timing.json"], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-C", str(work), "-xf", "-"], stdin=dl.stdout, check=True)
        dl.wait()
        subprocess.run(["ssh", cfg.gpu.host, f"rm -rf {job}"], check=False)
        enc = json.loads((work / "timing.json").read_text())
        tb["encoder_s"] = round(time.time() - t, 1)
        tb["encoder_objects"], tb["objects_per_s"] = enc["objects"], enc["objects_per_s"]
        for sc, pc in per.items():
            rows = pc["rows"]
            rows["anomaly"] = np.nan                     # field-wide ranking is P1's (anom-2 on the clean set)
            rows["encoder_version"] = ENC["version"]
            rows.to_parquet(OUT / "objects" / f"{sc}.parquet", index=False)
            shutil.copyfile(work / "emb" / f"{sc}.npz", OUT / "emb" / f"{sc}.npz")
            summaries.append(pc["summary"])
        shutil.rmtree(work, ignore_errors=True)
        T["batches"].append(tb)
        log.info("batch %d/%d: %s", b0 // batch + 1, -(-len(cells) // batch), tb)
        (OUT / "timing.json").write_text(json.dumps(T))
    summ = pd.DataFrame([{**s_, "seconds": json.dumps(s_["seconds"]), "detection_version": version, "cutout_version": CUT["version"],
                          "encoder_version": ENC["version"]} for s_ in summaries])
    if (OUT / "summary.parquet").exists():
        old = pd.read_parquet(OUT / "summary.parquet")
        summ = pd.concat([old[~old["skycell"].isin(summ["skycell"]) if len(summ) else old], summ], ignore_index=True)
        if (OUT / "timing.json").exists() and done:
            T["earlier_runs_note"] = f"{len(done)} cells were run before; their timing is in the earlier report"
    summ.to_parquet(OUT / "summary.parquet", index=False)
    summaries = summ.to_dict("records")
    counts = {"skycells": len(summ), "ours": int(summ["n_ours"].sum()), "matched": int(summ["n_matched"].sum()),
              "ours_only": int(summ["n_ours_only"].sum()), "stsci_only": int(summ["n_stsci_only"].sum()),
              "blend": int(summ["n_blend"].sum()), "cutouts": int(summ["n_cutouts"].sum())}
    T["total"] = {k: round(sum(b_[k] for b_ in T["batches"]), 1) for k in ("detection_s", "deblend_s", "crossmatch_cutouts_s",
                                                                         "encoder_s")}
    if (OUT / "report.json").exists():
        prev = json.loads((OUT / "report.json").read_text()).get("timing", {})
        T["earlier"] = prev
    rep = {"versions": {"detection": {**DET, "version": version}, "cutout": CUT, "encoder": ENC, "anomaly": ANOM, "reference": REF},
           "cells": summaries, "timing": T, "counts": counts, "reference": {"per_cell": {}, "false_match_rate": {}},
           "top50_anomalies": [], "blends": [], "note": "field run: no reference step yet (relabel), no ranking (P1)"}
    (OUT / "report.json").write_text(json.dumps(rep, indent=1, default=str))
    return rep


def relabel(out_dir: Path, workers: int = 4, force: bool = False) -> dict:
    """Redo only the reference step of a finished run (det-2.1 on 2026-12-14: the Gaia archive was in
    maintenance and NED down): reference_cell for each skycell, the labels merged into the object rows again,
    and the reference part of report.json (with the match magnitudes for gate-2) replaced."""
    import sqlite3

    import pandas as pd

    summ = pd.read_parquet(out_dir / "summary.parquet")
    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    sreg = dict(db.execute("SELECT skycell, s_region FROM datasets WHERE program = ? AND optical_element = ? AND "
                           "category = 'skycell'", [PROGRAM, FILTER]).fetchall())
    # Resumable and tolerant (2026-12-14: the Gaia archive was slow after its maintenance, SIMBAD gave a 503):
    # each finished cell goes to relabel_progress.json; a cell is tried 3 times, then recorded as an error and
    # skipped; 4 cells at a time (a modest load on the public services).
    from concurrent.futures import ThreadPoolExecutor

    prog_f = out_dir / "relabel_progress.json"
    refs = json.loads(prog_f.read_text()) if (prog_f.exists() and not force) else {}
    refs = {k: v for k, v in refs.items() if not v.get("error")}
    t = time.time()
    lock = __import__("threading").Lock()

    def one(srow):
        sc = srow["skycell"]
        f = out_dir / "objects" / f"{sc}.parquet"
        rows = pd.read_parquet(f)
        rows = rows[[c for c in rows.columns if not c.startswith(("gaia_", "simbad_", "ned_"))
                     and c not in ("tier", "z", "z_source")]]
        last = None
        for k in range(3):
            try:
                ref = reference_cell(rows, {kk: srow[kk] for kk in summ.columns if kk != "seconds"}, _polygon(sreg[sc]))
                break
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(60 * (k + 1))
        else:
            with lock:
                refs[sc] = {"error": f"{type(last).__name__}: {str(last)[:200]}"}
            return
        lab = pd.DataFrame(ref.get("labels") or [])
        if len(lab):
            rows = rows.merge(lab, on="object_id", how="left")
        rows.to_parquet(f, index=False)
        with lock:
            refs[sc] = {k: v for k, v in ref.items() if k != "labels"}
            prog_f.write_text(json.dumps(refs))
            log.info("relabel %s done (%d of %d)", sc, len(refs), len(summ))

    todo = [r for _, r in summ.iterrows() if r["skycell"] not in refs]
    with ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(one, todo))
    prog_f.write_text(json.dumps(refs))
    rep = json.loads((out_dir / "report.json").read_text())
    rep["reference"]["per_cell"] = {k: {kk: v.get(kk) for kk in ("n_catalogue", "matched", "matched_shifted", "completeness",
                                                                "roman_epoch", "error", "seconds", "match_mags",
                                                                "ned_available")}
                                    for k, v in refs.items()}
    good = [v for v in refs.values() if not v.get("error")]
    tot = {k: sum(v["matched"][k] for v in good) for k in ("gaia", "simbad", "ned")}
    tsh = {k: sum(v["matched_shifted"][k] for v in good) for k in ("gaia", "simbad", "ned")}
    rep["reference"]["false_match_rate"] = {k: (round(tsh[k] / tot[k], 4) if tot[k] else None) for k in tot}
    rep["timing"]["reference_wall_s"] = round(time.time() - t, 1)
    rep["timing"]["note"] = "reference step redone with relabel() (catalogue outage during the first run)"
    (out_dir / "report.json").write_text(json.dumps(rep, indent=1, default=str))
    return rep


if __name__ == "__main__":
    if "--field" in sys.argv:
        out = run_field(Path(sys.argv[sys.argv.index("--field") + 1]),
                        min_bytes=0 if "--all-cells" in sys.argv else 400e6)
        print(json.dumps({"timing": out["timing"]["total"], "counts": out["counts"]}))
        sys.exit(0)
    if "--relabel" in sys.argv:
        out = relabel(Path(sys.argv[sys.argv.index("--relabel") + 1]))
    elif "--finish" in sys.argv:
        out = finish()
    else:
        n = int(sys.argv[sys.argv.index("--cells") + 1]) if "--cells" in sys.argv else 30
        out = run(n)
    print(json.dumps({"timing": out["timing"], "counts": out["counts"],
                      "false_match_rate": out["reference"]["false_match_rate"]}, default=str))
