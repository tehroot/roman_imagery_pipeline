"""Classifier P1 items 1 and 2 on the P0 pilot outputs (docs/classifier-design.md 7; owner go 2026-12-13).
Private; no new detection or encoding; no archive deletes.

    python -m roman_pipeline.classify_p1

1. Artefact filter (art-1), before any ranking. A classified object is an artefact candidate when:
   - edge: its cutout box crosses the image border (P0 flag);
   - masked: more than 20 % of the box is masked (NaN or weight <= 0);
   - low_weight: the median weight in the box is below half of the skycell's median weight (few
     exposures: the grainy backgrounds of the P0 top 50);
   - trail: a connected structure above sky + 3 sigma in the box is long (>= half the box side) and thin
     (axis ratio >= 8).
   Duplicates (dup-1): objects of different skycells within 0.3" are one object; the primary is the one in
   the skycell whose centre is nearest (the overlap of skycells gave the same galaxy twice in P0).
2. Ranking (anom-2): the P0 kNN score is computed again on the clean set (no artefacts, no duplicates).
   The top list is STRATIFIED: the same number of objects from each 1-mag bin (all <= 17 together; 17-24),
   the most unusual by their percentile inside the bin. A first try (robust z inside magnitude x size bins)
   filled the list with faint blobs: the narrow score spread of faint bins inflates z. The z-score and the
   (magnitude, size) bin stay in the table as columns.

Output: /tank/roman/products/classify/p1/ (scores.parquet, report.json, report.md, png/, top50_sheet.png).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

from .classify_p0 import CUT, FILTER, PROGRAM, _stretch

log = logging.getLogger("roman_pipeline.classify_p1")
P0 = Path("/tank/roman/products/classify/p0")
OUT = Path("/tank/roman/products/classify/p1")
ART = {"version": "art-1", "masked_frac_max": 0.2, "weight_ratio_min": 0.5, "trail_len_frac": 0.5,
       "trail_axis_ratio": 8.0, "trail_nsigma": 3.0, "trail_min_px": 30}
DUP = {"version": "dup-1", "radius_arcsec": 0.3, "primary": "the skycell whose centre is nearest"}
ANOM2 = {"version": "anom-2", "knn": "the P0 method (32 whitened PCs, mean distance to 10 nearest) on the clean set",
         "rank": "top list: equal numbers per 1-mag bin (<= 17 together .. 24), by percentile inside the bin",
         "z_column": "robust z inside (1-mag bin, size quartile); bins < 100 objects: magnitude bin only (kept as a "
                     "column; not used for the list)", "min_bin": 100}


def _box(arr: np.ndarray, x: float, y: float, side: int, fill=np.nan) -> np.ndarray:
    H, W = arr.shape
    x0, y0 = int(round(x)) - side // 2, int(round(y)) - side // 2
    box = np.full((side, side), fill, np.float32)
    sx0, sy0, sx1, sy1 = max(x0, 0), max(y0, 0), min(x0 + side, W), min(y0 + side, H)
    if sx1 > sx0 and sy1 > sy0:
        box[sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = arr[sy0:sy1, sx0:sx1]
    return box


def _side(size_px: float) -> int:
    return int(np.clip(8 * size_px, 32, 384)) // 2 * 2


def _trail(box: np.ndarray, sky: float, rms: float) -> tuple[bool, float]:
    """(trail?, length of the longest thin structure / side)."""
    from scipy import ndimage as ndi

    side = box.shape[0]
    m = np.nan_to_num(box, nan=sky) > sky + ART["trail_nsigma"] * rms
    lab, n = ndi.label(m, structure=np.ones((3, 3), bool))
    if n == 0:
        return False, 0.0
    sizes = np.bincount(lab.ravel())
    best, found = 0.0, False
    for k in np.flatnonzero(sizes >= ART["trail_min_px"]):
        if k == 0:
            continue
        yy, xx = np.nonzero(lab == k)
        c = np.cov(np.vstack([xx, yy]))
        ev = np.sort(np.linalg.eigvalsh(c))[::-1]
        if ev[0] <= 0:
            continue
        length = 4.0 * np.sqrt(ev[0]) / side                 # ~ full length of a uniform bar
        ratio = np.sqrt(ev[0] / max(ev[1], 1e-6))
        best = max(best, length)
        if length >= ART["trail_len_frac"] and ratio >= ART["trail_axis_ratio"]:
            found = True
    return found, float(best)


def cell_stats(skycell: str, coadd: str, sky: float, rms: float, med_weight: float) -> "object":
    import pandas as pd
    import roman_datamodels as rdm

    rows = pd.read_parquet(P0 / "objects" / f"{skycell}.parquet",
                           columns=["object_id", "x", "y", "size_px", "cutout", "edge", "masked_frac"])
    rows = rows[rows["cutout"]].reset_index(drop=True)
    with rdm.open(coadd) as m:
        data = np.array(m.data, dtype=np.float32)
        weight = np.array(m.weight, dtype=np.float32)
    data[~np.isfinite(data) | (weight <= 0)] = np.nan
    wr, tr, tl = [], [], []
    for x, y, s in zip(rows["x"], rows["y"], rows["size_px"]):
        side = _side(s)
        wb = _box(weight, x, y, side, fill=0.0)
        good = wb > 0
        wr.append(float(np.median(wb[good]) / med_weight) if good.any() and med_weight > 0 else 0.0)
        t, length = _trail(_box(data, x, y, side), sky, rms)
        tr.append(t)
        tl.append(length)
    rows["weight_ratio"], rows["trail"], rows["trail_len_frac"] = wr, tr, tl
    rows["masked"] = rows["masked_frac"] > ART["masked_frac_max"]
    rows["low_weight"] = rows["weight_ratio"] < ART["weight_ratio_min"]
    return rows[["object_id", "edge", "masked", "masked_frac", "low_weight", "weight_ratio", "trail", "trail_len_frac"]]


def _knn_score(E: np.ndarray, k: int = 10, pcs: int = 32) -> np.ndarray:
    """The P0 anomaly method on the CPU: standardise, 32 whitened PCs, mean distance to 10 nearest."""
    E = (E - E.mean(0)) / (E.std(0) + 1e-6)
    U, S, Vt = np.linalg.svd(E, full_matrices=False)
    X = (U[:, :pcs] * np.sqrt(len(E) - 1)).astype(np.float32)          # whitened components
    sq = (X * X).sum(1)
    out = np.empty(len(X), np.float32)
    for i in range(0, len(X), 2048):
        d2 = sq[i:i + 2048, None] + sq[None, :] - 2.0 * X[i:i + 2048] @ X.T
        np.maximum(d2, 0, out=d2)
        part = np.partition(d2, k, axis=1)[:, :k + 1]
        part.sort(axis=1)
        out[i:i + 2048] = np.sqrt(part[:, 1:]).mean(1)                    # skip self
    return out


def _robust_z(s, groups) -> np.ndarray:
    import pandas as pd

    df = pd.DataFrame({"s": s, "g": groups})
    med = df.groupby("g")["s"].transform("median")
    mad = df.groupby("g")["s"].transform(lambda v: np.median(np.abs(v - np.median(v)))) * 1.4826
    return ((df["s"] - med) / mad.replace(0, np.nan)).to_numpy()


def run() -> dict:
    import astropy.units as u
    import pandas as pd
    from astropy.coordinates import SkyCoord
    from PIL import Image

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    T = {}
    OUT.mkdir(parents=True, exist_ok=True)
    summ = pd.read_parquet(P0 / "summary.parquet")
    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    meta = {sc: (lp, ra, dec) for sc, lp, ra, dec in db.execute(
        "SELECT d.skycell, f.local_path, d.ra, d.dec FROM datasets d JOIN files f ON f.dataset = d.name "
        "WHERE d.program = ? AND d.optical_element = ? AND d.category = 'skycell' AND f.suffix = 'coadd'",
        [PROGRAM, FILTER])}
    # 1a. artefact stats (re-reads the coadds; no detection, no encoding)
    t = time.time()
    with ProcessPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(cell_stats, r.skycell, meta[r.skycell][0], r.sky_mjy_sr, r.pixel_rms_mjy_sr, r.median_weight)
                for r in summ.itertuples()]
        stats = pd.concat([f.result() for f in futs], ignore_index=True)
    T["artefact_stats_s"] = round(time.time() - t, 1)
    obj = pd.concat([pd.read_parquet(P0 / "objects" / f"{sc}.parquet",
                                     columns=["object_id", "skycell", "ra", "dec", "x", "y", "mag_ab", "size_px", "cutout",
                                              "blend", "matched", "ours_only", "stsci_only", "anomaly"])
                     for sc in summ["skycell"]], ignore_index=True)
    obj = obj[obj["cutout"]].merge(stats, on="object_id", how="left").reset_index(drop=True)
    # 1b. duplicates across skycell overlaps: the primary is in the skycell with the nearest centre
    t = time.time()
    C = SkyCoord(obj["ra"].to_numpy() * u.deg, obj["dec"].to_numpy() * u.deg)
    i, j, _d2, _ = C.search_around_sky(C, DUP["radius_arcsec"] * u.arcsec)
    cross = (i < j) & (obj["skycell"].to_numpy()[i] != obj["skycell"].to_numpy()[j])
    cell_ra = obj["skycell"].map(lambda s: meta[s][1]).to_numpy()
    cell_dec = obj["skycell"].map(lambda s: meta[s][2]).to_numpy()
    dist = SkyCoord(cell_ra * u.deg, cell_dec * u.deg).separation(C).deg
    dup = np.zeros(len(obj), bool)
    dup_of = np.full(len(obj), None, object)
    for a, b in zip(i[cross], j[cross]):
        lose, keep = (a, b) if dist[a] > dist[b] else (b, a)
        dup[lose] = True
        dup_of[lose] = obj["object_id"].iat[keep]
    obj["duplicate"], obj["duplicate_of"] = dup, dup_of
    T["duplicates_s"] = round(time.time() - t, 1)
    obj["artefact"] = obj["edge"] | obj["masked"] | obj["low_weight"] | obj["trail"]
    clean = ~obj["artefact"] & ~obj["duplicate"]
    # 2. kNN score on the clean set, then the binned robust z
    t = time.time()
    emb = {}
    for sc in summ["skycell"]:
        z = np.load(P0 / "emb" / f"{sc}.npz")
        emb.update(zip(z["ids"].tolist(), z["emb"].astype(np.float32)))
    ci = np.flatnonzero(clean.to_numpy())
    E = np.stack([emb[obj["object_id"].iat[k]] for k in ci])
    obj["anomaly_clean"] = np.nan
    obj.loc[ci, "anomaly_clean"] = _knn_score(E)
    cl = obj.loc[ci]
    q = np.quantile(cl["size_px"], [0.25, 0.5, 0.75])
    obj["mag_bin"] = np.clip(np.floor(obj["mag_ab"]), 17, 24).astype(int)
    obj["size_bin"] = np.searchsorted(q, obj["size_px"])
    g = obj["mag_bin"].astype(str) + "/" + obj["size_bin"].astype(str)
    counts = g[clean].value_counts()
    small = g.map(counts).fillna(0) < ANOM2["min_bin"]
    g = g.where(~small, obj["mag_bin"].astype(str) + "/all")
    obj["bin"] = g
    obj["anomaly_z"] = np.nan
    obj.loc[ci, "anomaly_z"] = _robust_z(obj.loc[ci, "anomaly_clean"].to_numpy(), g.iloc[ci].to_numpy())
    T["ranking_s"] = round(time.time() - t, 1)
    obj["artefact_version"], obj["duplicate_version"], obj["anomaly2_version"] = ART["version"], DUP["version"], ANOM2["version"]
    obj.to_parquet(OUT / "scores.parquet", index=False)
    # top 50 with PNGs (cut again from the coadds; the same spec as P0)
    cl = obj.loc[ci].copy()
    cl["anomaly_pct_bin"] = cl.groupby("mag_bin")["anomaly_clean"].rank(pct=True)
    obj["anomaly_pct_bin"] = np.nan
    obj.loc[ci, "anomaly_pct_bin"] = cl["anomaly_pct_bin"]
    obj.to_parquet(OUT / "scores.parquet", index=False)
    bins = sorted(cl["mag_bin"].unique())
    per = -(-50 // len(bins))                                    # ceil
    top = (cl.sort_values("anomaly_pct_bin", ascending=False).groupby("mag_bin").head(per)
           .sort_values(["mag_bin", "anomaly_pct_bin"], ascending=[True, False]).head(50))
    png = OUT / "png"
    png.mkdir(exist_ok=True)
    from skimage.transform import resize
    import roman_datamodels as rdm

    paths = {}
    for sc, grp in top.groupby("skycell"):
        r = summ[summ["skycell"] == sc].iloc[0]
        with rdm.open(meta[sc][0]) as m:
            data = np.array(m.data, dtype=np.float32)
            weight = np.array(m.weight, dtype=np.float32)
        data[~np.isfinite(data) | (weight <= 0)] = np.nan
        for row in grp.itertuples():
            box = _box(data, row.x, row.y, _side(row.size_px))
            nanm = ~np.isfinite(box)
            y = _stretch(np.where(nanm, r.sky_mjy_sr, box), r.sky_mjy_sr)
            y[nanm] = 0.0
            y = resize(y[::-1], (224, 224), anti_aliasing=box.shape[0] > 224, preserve_range=True)
            p = png / (row.object_id.replace(":", "_") + ".png")
            Image.fromarray(np.clip(np.round(y * 255), 0, 255).astype(np.uint8)).save(p)
            paths[row.object_id] = str(p)
    p0top = {t["object_id"] for t in json.loads((P0 / "report.json").read_text())["top50_anomalies"]}
    cols = ["object_id", "skycell", "ra", "dec", "mag_ab", "size_px", "mag_bin", "anomaly_pct_bin", "anomaly_z",
            "anomaly_clean", "anomaly",
            "blend", "matched", "ours_only", "stsci_only", "weight_ratio", "trail_len_frac"]
    top_list = top[cols].to_dict("records")
    for t_ in top_list:
        t_["png"] = paths.get(t_["object_id"])
        t_["in_p0_top50"] = t_["object_id"] in p0top
    n = len(obj)
    rep = {"versions": {"artefact": ART, "duplicate": DUP, "anomaly": ANOM2, "cutout": CUT["version"]}, "timing": T,
           "counts": {"classified": n, "edge": int(obj["edge"].sum()), "masked": int(obj["masked"].sum()),
                      "low_weight": int(obj["low_weight"].sum()), "trail": int(obj["trail"].sum()),
                      "artefact_any": int(obj["artefact"].sum()), "duplicate": int(obj["duplicate"].sum()),
                      "clean": int(clean.sum())},
           "p0_top50_now": {"artefact": int(obj[obj["object_id"].isin(p0top)]["artefact"].sum()),
                            "duplicate": int(obj[obj["object_id"].isin(p0top)]["duplicate"].sum()),
                            "still_in_top50": sum(1 for t_ in top_list if t_["in_p0_top50"])},
           "bins": {k: int(v) for k, v in obj.loc[ci, "bin"].value_counts().sort_index().items()},
           "top50_by_mag_bin": {str(k): int(v) for k, v in top["mag_bin"].value_counts().sort_index().items()},
           "top50_by_size_bin": {str(k): int(v) for k, v in top["size_bin"].value_counts().sort_index().items()},
           "top50": top_list}
    (OUT / "report.json").write_text(json.dumps(rep, indent=1, default=str))
    # contact sheet
    from PIL import ImageDraw

    s = 160
    sheet = Image.new("L", (10 * s, 5 * (s + 14)), 255)
    d = ImageDraw.Draw(sheet)
    for k, t_ in enumerate(top_list):
        if not t_["png"]:
            continue
        x, y = (k % 10) * s, (k // 10) * (s + 14)
        sheet.paste(Image.open(t_["png"]).resize((s, s)), (x, y + 14))
        d.text((x + 2, y), "%d m%.1f r%.0f p%.4f%s" % (k + 1, t_["mag_ab"], t_["size_px"], t_["anomaly_pct_bin"],
                                                       " B" if t_["blend"] else ""), fill=0)
    sheet.save(OUT / "top50_sheet.png")
    return rep


if __name__ == "__main__":
    out = run()
    print(json.dumps({k: out[k] for k in ("timing", "counts", "p0_top50_now", "top50_by_mag_bin", "top50_by_size_bin")}))
    sys.exit(0)
