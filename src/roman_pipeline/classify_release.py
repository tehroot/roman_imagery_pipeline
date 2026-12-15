"""Public candidate list, release builder (docs/classifier-design.md 9.2, owner decision C6, 2026-12-14).

    python -m roman_pipeline.classify_release build cand-r1 <p0_dir> <p1_dir>    # folder on the C240, for review
    python -m roman_pipeline.classify_release publish cand-r1                    # only after the owner's go

A release is one fixed folder made once from one finished run (the stratified top 50 of P1): index.json,
candidates.csv, img/ (the encoder cutout and a full-resolution crop for each candidate), and releases.json
one level up. publish() uploads it to S3 data/catalog/candidates/<release>/ (the existing /data/catalog/*
route) and refuses when anything is already there: a release never changes. releases.json is the only file
that is rewritten (status current / superseded / withdrawn, with a reason).

Every view says: "Automatic ranking, not reviewed, not a classification." Labels are the gate-2 labels only,
each with its source, type, tier and separation. The licence is recorded per part: our list (CC BY 4.0,
targets-design D2) and each label source with its own terms (see LABEL_TERMS: checked 2026-12-14; open
points are marked).
"""

from __future__ import annotations

import csv
import io
import json
import shutil
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path("/tank/roman/products/classify/releases")
S3_PREFIX = "data/catalog/candidates/"
NOTICE = "Automatic ranking, not reviewed, not a classification."
PIX_ARCSEC = 0.055
CROP = {"side": "6 x r, clipped to 160-1200 native px", "stretch": "asinh per crop: softening 2 x the skycell pixel RMS, "
        "white at the crop's 99.9th percentile", "orientation": "north up, east left"}
CREDITS = [
    {"source": "Roman data", "text": "Based on data from the Nancy Grace Roman Space Telescope, obtained from the "
                                     "Mikulski Archive for Space Telescopes (MAST) at the Space Telescope Science Institute."},
    {"source": "Gaia DR4", "text": "This work has made use of data from the European Space Agency (ESA) mission Gaia "
                                   "(https://www.cosmos.esa.int/gaia), processed by the Gaia Data Processing and Analysis "
                                   "Consortium (DPAC)."},
    {"source": "NED", "text": "This research has made use of the NASA/IPAC Extragalactic Database, which is funded by the "
                              "National Aeronautics and Space Administration and operated by the California Institute "
                              "of Technology."},
    {"source": "SIMBAD", "text": "This research has made use of the SIMBAD database (CDS/SIMBAD), operated at CDS, "
                                 "Strasbourg, France; queried through the Harvard mirror."},
]
# Checked 2026-12-14 (pipeline session). Owner decisions 2026-12-14: a licence for each part (Gaia-derived fields
# "ESA/Gaia/DPAC, CC BY-NC 3.0 IGO"); gated SIMBAD labels included with "CDS/SIMBAD" while the dataset terms are
# not confirmed (the open point stays until the CDS pages are back).
LABEL_TERMS = {
    "gaia": {"attribution": "ESA/Gaia/DPAC", "licence": "CC BY-NC 3.0 IGO", "url": "https://www.cosmos.esa.int/web/gaia-users/license",
             "open": "non-commercial: conflicts with CC BY 4.0 for Gaia-derived labels; the DR4 acknowledgement page and "
                     "the ESA archive terms could not be read (archive maintenance)"},
    "ned": {"attribution": "NASA/IPAC NED", "licence": "public domain (NED acknowledgements page)",
            "url": "https://ned.ipac.caltech.edu/Documents/Overview/Acknowledgments", "open": None},
    "simbad": {"attribution": "CDS/SIMBAD", "licence": "CDS terms: cite CDS/SIMBAD; open licence, ODbL or CC-BY by dataset",
               "url": "https://cds.unistra.fr/legals/",
               "open": "the SIMBAD dataset licence is not confirmed (CDS incident; acknowledgement page 404); ODbL would "
                       "add share-alike"},
}
OUR_LICENCE = {"licence": "CC-BY-4.0", "url": "https://creativecommons.org/licenses/by/4.0/",
               "scope": "the list, ranks, marks and images made by this pipeline; catalogue labels keep their own terms "
                        "(label_terms)"}


def _crop_png(data: np.ndarray, x: float, y: float, r: float, rms: float, path: Path) -> int:
    from PIL import Image

    side = int(np.clip(6 * r, 160, 1200)) // 2 * 2
    H, W = data.shape
    x0, y0 = int(round(x)) - side // 2, int(round(y)) - side // 2
    box = np.full((side, side), np.nan, np.float32)
    sx0, sy0, sx1, sy1 = max(x0, 0), max(y0, 0), min(x0 + side, W), min(y0 + side, H)
    if sx1 > sx0 and sy1 > sy0:
        box[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = data[sy0:sy1, sx0:sx1]
    v = box[np.isfinite(box)]
    sky = float(np.median(v)) if v.size else 0.0
    soft = 2.0 * max(rms, 1e-6)
    z = np.arcsinh((np.nan_to_num(box, nan=sky) - sky) / soft)
    top = float(np.percentile(z, 99.9)) if z.size else 1.0
    img = np.clip(z / (top if top > 0 else 1.0), 0, 1)
    Image.fromarray((img[::-1] * 255).astype(np.uint8)).save(path, optimize=True)     # row 0 = north
    return side


def _labels(o) -> list[dict]:
    out = []
    for src, col, idc, sepc in (("gaia", "gaia_class_gated2", "gaia_source_id", "gaia_sep_arcsec"),
                                ("simbad", "simbad_type_gated2", "simbad_id", "simbad_sep_arcsec"),
                                ("ned", "ned_type_gated2", "ned_name", "ned_sep_arcsec")):
        t = o.get(col)
        if t is None or (isinstance(t, float) and np.isnan(t)) or not str(t).strip():
            continue                                   # no type (e.g. a NED object without a physical type)
        tier = "confirmed" if (src == "gaia" and t == "star") else "catalogue"
        sep = o.get(sepc)
        out.append({"source": src, "type": str(t), "tier": tier,
                    "sep_arcsec": round(float(sep), 3) if sep is not None and np.isfinite(sep) else None,
                    "id": None if o.get(idc) is None else str(o.get(idc))})
    return out


def build(release: str, p0_dir: Path, p1_dir: Path, root: Path = ROOT, notes: list[str] | None = None) -> dict:
    """notes: the release notes (known limits) shown by the view."""
    import sqlite3

    import pandas as pd
    import roman_datamodels as rdm

    from .classify_p0 import FILTER, PROGRAM

    out = root / release
    if out.exists():
        raise SystemExit(f"{out} exists: a release is built once (remove the folder by hand to rebuild a draft)")
    (out / "img").mkdir(parents=True)
    p1 = json.loads((p1_dir / "report.json").read_text())
    p0 = json.loads((p0_dir / "report.json").read_text())
    top = p1["top50"]
    # near_star exists only with the star rule star-2: without it the field is null ("not computed"), never false
    star2 = (p1["versions"].get("star") or {}).get("version") == "star-2"
    gated = pd.read_parquet(p1_dir / "labels_gated_bins.parquet").set_index("object_id")
    gate = json.loads((p1_dir / "label_gate_bins.json").read_text())["version"]
    summ = pd.read_parquet(p0_dir / "summary.parquet").set_index("skycell")
    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    coadd = dict(db.execute("SELECT d.skycell, f.local_path FROM datasets d JOIN files f ON f.dataset = d.name WHERE "
                            "d.program = ? AND d.optical_element = ? AND d.category = 'skycell' AND f.suffix = 'coadd'",
                            [PROGRAM, FILTER]).fetchall())
    objs = {}
    for sc in {t["skycell"] for t in top}:
        objs[sc] = pd.read_parquet(p0_dir / "objects" / f"{sc}.parquet").set_index("object_id")
    rows = []
    by_cell: dict = {}
    for rank, t in enumerate(top, start=1):
        by_cell.setdefault(t["skycell"], []).append((rank, t))
    for sc, items in by_cell.items():
        with rdm.open(coadd[sc]) as m:
            data = np.array(m.data, dtype=np.float32)
            weight = np.array(m.weight, dtype=np.float32)
        data[~np.isfinite(data) | (weight <= 0)] = np.nan
        rms = float(summ.loc[sc, "pixel_rms_mjy_sr"])
        for rank, t in items:
            o = objs[sc].loc[t["object_id"]]
            g = gated.loc[t["object_id"]] if t["object_id"] in gated.index else {}
            merged = {**{k: o.get(k) for k in ("gaia_source_id", "gaia_sep_arcsec", "simbad_id", "simbad_sep_arcsec",
                                               "ned_name", "ned_sep_arcsec")},
                      **{k: (g.get(k) if hasattr(g, "get") else None) for k in ("gaia_class_gated2", "simbad_type_gated2",
                                                                                "ned_type_gated2")}}
            n = f"{rank:03d}"
            shutil.copyfile(t["png"], out / "img" / f"{n}_cutout.png")
            side = _crop_png(data, float(o["x"]), float(o["y"]), float(t["size_px"]), rms, out / "img" / f"{n}_crop.png")
            level = o.get("level") if "level" in o.index else None
            rows.append({
                "rank": rank, "mag_bin": int(t["mag_bin"]), "pct_in_bin": round(float(t["anomaly_pct_bin"]), 5),
                "ra": round(float(t["ra"]), 7), "dec": round(float(t["dec"]), 7), "skycell": sc,
                "mast_file": str(o["mast_file"]), "mag_ab": round(float(t["mag_ab"]), 3),
                "radius_px": round(float(t["size_px"]), 2), "radius_arcsec": round(float(t["size_px"]) * PIX_ARCSEC, 3),
                "marks": {"blend": bool(t["blend"]), "shallow": bool(t.get("shallow")),
                          "near_star": bool(t.get("near_star")) if star2 else None,
                          "ours_only": bool(t["ours_only"]), "stsci_only": bool(t["stsci_only"]),
                          "level": level if isinstance(level, str) else "single",
                          "nearest_star_arcsec": (round(float(t["nearest_star_arcsec"]), 2)
                                                  if star2 and t.get("nearest_star_arcsec") is not None
                                                  and np.isfinite(t["nearest_star_arcsec"]) else None)},
                "labels": _labels(merged),
                "images": {"cutout": f"img/{n}_cutout.png", "crop": f"img/{n}_crop.png", "crop_side_px": side},
                "version_detail": {"object_id": t["object_id"], "detection_version": str(o["detection_version"])}})
    rows.sort(key=lambda r: r["rank"])
    v1 = p1["versions"]
    versions = {"detection": rows[0]["version_detail"]["detection_version"] if rows else None, "cutout": v1.get("cutout"),
                "encoder": p0["versions"]["encoder"]["version"], "anomaly": v1["anomaly"]["version"],
                "artefact": v1["artefact"]["version"], "duplicate": v1["duplicate"]["version"],
                "star": (v1.get("star") or {}).get("version") or "star-1 (Gaia DR4 stars and STScI point-like objects "
                                                                    "to AB 22 left out of the list)",
                "label_gate": gate["version"]}
    index = {"release": release, "date": time.strftime("%Y-%m-%d", time.gmtime()), "notice": NOTICE,
             "versions": versions, "skycells": sorted(summ.index.tolist()), "program": PROGRAM, "filter": FILTER,
             "selection": "the 50 most unusual objects: 7 per 1-mag bin (<= 17 .. 24), by percentile inside the bin; "
                          "artefact candidates, duplicates and known stars left out; one object per parent family",
             "coverage": {"skycells": sorted(summ.index.tolist()), "count": int(len(summ)),
                          "of_program": int(db.execute("SELECT COUNT(DISTINCT skycell) FROM datasets WHERE program = ? AND "
                                                       "optical_element = ? AND category = 'skycell'",
                                                       [PROGRAM, FILTER]).fetchone()[0]),
                          "rule": "of_program = the program's skycells with the release filter; polygons from "
                                  "/data/catalog/renderable.json by name"},
             "near_star": "computed (star-2)" if star2 else "not computed in this release",
             "release_notes": notes or [],
             "crop": CROP, "credits": CREDITS, "licence": OUR_LICENCE, "label_terms": LABEL_TERMS,
             "count": len(rows), "candidates": rows}
    (out / "index.json").write_text(json.dumps(index, indent=1))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    buf.write(f"# {release} | {NOTICE} | versions {json.dumps(versions)} | licence CC BY 4.0 for the list; labels keep "
              "their source terms (index.json label_terms)\n")
    w.writerow(["rank", "mag_bin", "pct_in_bin", "ra", "dec", "skycell", "mast_file", "mag_ab", "radius_px",
                "radius_arcsec", "blend", "shallow", "near_star", "ours_only", "stsci_only", "level", "labels",
                "cutout", "crop", "object_id", "detection_version"])
    for r in rows:
        m = r["marks"]
        w.writerow([r["rank"], r["mag_bin"], r["pct_in_bin"], r["ra"], r["dec"], r["skycell"], r["mast_file"], r["mag_ab"],
                    r["radius_px"], r["radius_arcsec"], m["blend"], m["shallow"],
                    "not computed" if m["near_star"] is None else m["near_star"], m["ours_only"],
                    m["stsci_only"], m["level"],
                    "; ".join(f"{x['source']}:{x['type']} ({x['tier']}, {x['sep_arcsec']}\")" for x in r["labels"]),
                    r["images"]["cutout"], r["images"]["crop"], r["version_detail"]["object_id"],
                    r["version_detail"]["detection_version"]])
    (out / "candidates.csv").write_text(buf.getvalue())
    # releases.json (one level up): the planned state after publication
    rel_f = root / "releases.json"
    rels = json.loads(rel_f.read_text())["releases"] if rel_f.exists() else []
    rels = [r for r in rels if r["name"] != release]
    rels.append({"name": release, "date": index["date"], "status": "draft", "reason": None})
    rel_f.write_text(json.dumps({"releases": rels}, indent=1))
    return {"folder": str(out), "count": len(rows), "bytes": sum(f.stat().st_size for f in out.rglob("*") if f.is_file()),
            "versions": versions}


def set_status(name: str, status: str, reason: str | None = None, root: Path = ROOT) -> list:
    """current / superseded / withdrawn (reason required). At most one release is current."""
    if status not in ("current", "superseded", "withdrawn", "draft"):
        raise SystemExit("status: current, superseded, withdrawn or draft")
    if status == "withdrawn" and not reason:
        raise SystemExit("withdrawn needs a reason")
    f = root / "releases.json"
    rels = json.loads(f.read_text())["releases"]
    for r in rels:
        if status == "current" and r["status"] == "current" and r["name"] != name:
            r["status"] = "superseded"
        if r["name"] == name:
            r["status"], r["reason"] = status, reason
    f.write_text(json.dumps({"releases": rels}, indent=1))
    return rels


def publish(release: str, bucket: str, root: Path = ROOT) -> dict:
    """Upload a built release (only after the owner's go for it). Refuses when the prefix already holds files."""
    import boto3

    s3 = boto3.client("s3")
    prefix = f"{S3_PREFIX}{release}/"
    if s3.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1).get("KeyCount", 0):
        raise SystemExit(f"{prefix} already has files: a release is immutable")
    out = root / release
    n = 0
    for f in sorted(p for p in out.rglob("*") if p.is_file()):
        ctype = {".json": "application/json", ".csv": "text/csv; charset=utf-8", ".png": "image/png"}[f.suffix]
        s3.upload_file(str(f), bucket, prefix + f.relative_to(out).as_posix(),
                       ExtraArgs={"ContentType": ctype, "CacheControl": "public, max-age=31536000, immutable"})
        n += 1
    set_status(release, "current", root=root)
    s3.upload_file(str(root / "releases.json"), bucket, S3_PREFIX + "releases.json",
                   ExtraArgs={"ContentType": "application/json", "CacheControl": "public, max-age=60"})
    return {"uploaded": n, "prefix": prefix}


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "build":
        notes = json.loads(Path(sys.argv[5]).read_text()) if len(sys.argv) > 5 else None
        print(json.dumps(build(sys.argv[2], Path(sys.argv[3]), Path(sys.argv[4]), notes=notes), indent=1))
    elif cmd == "publish":
        import os

        print(json.dumps(publish(sys.argv[2], os.environ["ROMAN_BUCKET"])))
    elif cmd == "status":
        print(json.dumps(set_status(sys.argv[2], sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None), indent=1))
