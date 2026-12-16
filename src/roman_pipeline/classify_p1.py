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
ART = {"version": "art-4", "masked_frac_max": 0.2, "weight_ratio_min": 0.5, "trail_len_frac": 0.5,
       "trail_axis_ratio": 8.0, "trail_nsigma": 3.0, "trail_min_px": 30,
       # P1-A (owner go 2026-12-13): a bright compact object with masked pixels near its centre
       "sat_radius_px": 3, "sat_mag_max": 21.0, "sat_size_max_px": 15.0,
       # P1-B: trails found once per skycell on an 8 x 8 binned image (fragments joined by a Hough transform)
       "sky_trail_bin": 8, "sky_trail_nsigma": 2.5, "sky_trail_frag_ratio": 4.0, "sky_trail_frag_len": 10,
       "sky_trail_min_len": 60, "sky_trail_gap": 10,
       # art-3 (owner decision 2026-12-15, from the cand-r2 review: ranks 24/44/45/46 sat on missed trails):
       # (A) Hough pieces of one trail (angle within 2 deg, offset within 3 binned px) are joined into one line
       #     from the first to the last piece, plus a margin of 10 binned px at each end;
       # (B) a thin straight component alone counts as a trail: >= 24 binned px (10.6") long, axis ratio >= 10,
       #     and not peaked in the middle like a galaxy (the median of the 2 inner quarters <= 2 x the median
       #     of the 2 outer quarters; a trail can fade towards one end, see cand-r2 rank 44)
       "sky_trail_join_deg": 2.0, "sky_trail_join_off": 3.0, "sky_trail_margin": 10,
       "sky_trail_comp_len": 24, "sky_trail_comp_ratio": 10.0, "sky_trail_comp_peak": 2.0,
       # (A2) each joined line is followed outwards in steps of 4 binned px while the median contrast over the
       #      next 8 binned px stays above 1.5 sigma: the brightest of 3 px across the line minus the median of
       #      the pixels 4-6 binned px to both sides (so a smooth halo, e.g. NGC 1316, does not carry it on)
       "sky_trail_follow_step": 4, "sky_trail_follow_win": 8, "sky_trail_follow_nsigma": 1.5,
       # art-4 (owner decision 2026-12-16, cand-r2 rank 26): detector persistence. A Gaia star brighter than
       # G 14 on a detector in an earlier exposure (any filter, <= 30 min before) leaves an after-image at the
       # same detector pixel; in a later F158 exposure at another pointing that pixel looks at
       # star + (centre_k - centre_j). Disc radius 2.8" at G 11.1 (rank 26, measured), scaled by
       # 10^(0.2 (11.1 - G)), clipped to 1-6". An object closer than the radius + 1" is flagged only when it is
       # flat like an after-image: mean inside 0.3 R / mean inside R < 1.6 on the coadd (rank 26: 0.90; visible
       # discs 1.16-1.42; galaxies near a predicted disc 2.2-8.1, field sample 2026-12-16).
       "pers_g_max": 14.0, "pers_window_s": 1800, "pers_r_ref": 2.8, "pers_g_ref": 11.1, "pers_r_min": 1.0,
       "pers_r_max": 6.0, "pers_pad": 1.0, "pers_same_pointing_arcsec": 2.0, "pers_conc_max": 1.6,
       # owner decision 2026-12-13: a soft mark, shown in the list, never removed (P1 #7 stays)
       "shallow_max": 0.75,
       # owner decision 2026-12-13: known stars stay in the table but not in the anomaly list
       "star_mag_max": 22.0}
DUP = {"version": "dup-2", "radius_arcsec": 0.3,
       "primary": "the copy with the higher exposure weight at the object (box median weight); within 10 %: the skycell "
                  "whose centre is nearest (owner decision 2026-12-14: partial edge cells must not win over deep cells)",
       "weight_tie": 0.10}
ANOM2 = {"version": "anom-2", "knn": "the P0 method (32 whitened PCs, mean distance to 10 nearest) on the clean set",
         "rank": "top list: equal numbers per 1-mag bin (<= 17 together .. 24), by percentile inside the bin",
         "z_column": "robust z inside (1-mag bin, size quartile); bins < 100 objects: magnitude bin only (kept as a "
                     "column; not used for the list)", "min_bin": 100}


def stsci_inside_ours(obj) -> set:
    """STScI-only objects that lie inside one of our parents or singles: closer to its centre than its
    equal-area radius, and that object at least 2 x larger."""
    import pandas as pd
    from scipy.spatial import cKDTree

    out = set()
    st = obj[obj["stsci_only"]]
    for sc, g in st.groupby("skycell"):
        o = pd.read_parquet(P0 / "objects" / f"{sc}.parquet", columns=["source", "x", "y", "size_px", "level"])
        o = o[(o["source"] == "ours") & o["level"].isin(["parent", "single"]) & (o["size_px"] > 0)]
        if not len(o):
            continue
        tree = cKDTree(o[["x", "y"]].to_numpy())
        rmax = float(o["size_px"].max())
        for oid, x, y, r in zip(g["object_id"], g["x"], g["y"], g["size_px"]):
            for k in tree.query_ball_point([x, y], rmax):
                ro = float(o["size_px"].iat[k])
                if np.hypot(o["x"].iat[k] - x, o["y"].iat[k] - y) < ro and ro >= 2 * max(float(r), 0.5):
                    out.add(oid)
                    break
    return out


def family_ids(object_ids, parent_id) -> list[str]:
    """One family per det-2 parent: a child's family is its parent's id; a parent, a single or an STScI-only
    object is its own family. (Bug until 2026-12-15: parent_id is NaN for non-children and NaN is truthy, so
    "pid or o" gave NaN and every non-child fell into ONE family; cand-r1 was chosen almost only from children.)"""
    out = []
    for o in object_ids:
        p = parent_id.get(o)
        out.append(p if isinstance(p, str) and p else o)
    return out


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


def skycell_trails(data: np.ndarray, sky: float, tagged: bool = False) -> list:
    """Trails of one skycell, as line segments in full-resolution pixels (x0, y0, x1, y1). The image is
    binned 8 x 8 (noise / 8), thresholded at 2.5 sigma; thin fragments (axis ratio >= 4, >= 10 binned
    px) are kept and joined by a probabilistic Hough transform; a line counts when it is >= 60 binned
    px (480 px, 26") long."""
    from scipy import ndimage as ndi
    from skimage.transform import probabilistic_hough_line

    b = ART["sky_trail_bin"]
    H, W = data.shape
    d = data[: H // b * b, : W // b * b] - sky
    with np.errstate(invalid="ignore"):
        binned = np.nanmean(d.reshape(H // b, b, W // b, b), axis=(1, 3))
    v = binned[np.isfinite(binned)]
    if v.size < 100:
        return []
    sig = 1.4826 * float(np.median(np.abs(v - np.median(v))))
    mask = np.nan_to_num(binned, nan=0.0) > ART["sky_trail_nsigma"] * sig
    lab, n = ndi.label(mask, structure=np.ones((3, 3), bool))
    keep = np.zeros_like(mask)
    comp_lines = []
    for k, sl in enumerate(ndi.find_objects(lab), start=1):
        if sl is None:
            continue
        yy, xx = np.nonzero(lab[sl] == k)
        if len(xx) < 5:
            continue
        ev = np.sort(np.linalg.eigvalsh(np.cov(np.vstack([xx, yy]))))[::-1]
        if ev[0] <= 0:
            continue
        if 4 * np.sqrt(ev[0]) >= ART["sky_trail_frag_len"] and np.sqrt(ev[0] / max(ev[1], 1e-6)) >= ART["sky_trail_frag_ratio"]:
            keep[sl] |= lab[sl] == k
        # (B) a long, thin component that is not peaked in the middle is a trail by itself
        L, ratio = 4 * np.sqrt(ev[0]), np.sqrt(ev[0] / max(ev[1], 1e-6))
        if L >= ART["sky_trail_comp_len"] and ratio >= ART["sky_trail_comp_ratio"]:
            vals = binned[sl][lab[sl] == k]
            ax = np.linalg.eigh(np.cov(np.vstack([xx, yy])))[1][:, -1]
            t = (xx - xx.mean()) * ax[0] + (yy - yy.mean()) * ax[1]
            q = np.digitize(t, np.quantile(t, [0.25, 0.5, 0.75]))
            med = [float(np.median(vals[q == i])) for i in range(4) if (q == i).any()]
            if len(med) == 4 and min(med) > 0 and (med[1] + med[2]) <= ART["sky_trail_comp_peak"] * (med[0] + med[3]):
                cx, cy = xx.mean() + sl[1].start, yy.mean() + sl[0].start
                comp_lines.append(((cx - ax[0] * L / 2, cy - ax[1] * L / 2), (cx + ax[0] * L / 2, cy + ax[1] * L / 2)))
    lines = [(ln, "component") for ln in comp_lines]
    if keep.any():
        lines += [(ln, "hough") for ln in probabilistic_hough_line(keep, threshold=20, line_length=ART["sky_trail_min_len"],
                                                                   line_gap=ART["sky_trail_gap"], rng=0)]
    out = []
    for ln, src in _join_lines(lines):
        f = _follow(binned, sig, ln)
        out.append(((f[0][0] * b + b / 2, f[0][1] * b + b / 2, f[1][0] * b + b / 2, f[1][1] * b + b / 2), src))
    return [seg for seg, _ in out] if not tagged else out


def _follow(binned: np.ndarray, sig: float, line) -> tuple:
    """art-3 (A2): extend a line at both ends while the trail continues on the binned image."""
    H, W = binned.shape
    p0, p1 = np.asarray(line[0], float), np.asarray(line[1], float)
    d = (p1 - p0) / max(np.hypot(*(p1 - p0)), 1e-9)
    n = np.array([-d[1], d[0]])
    img = np.nan_to_num(binned, nan=0.0)
    step, win, thr = ART["sky_trail_follow_step"], ART["sky_trail_follow_win"], ART["sky_trail_follow_nsigma"] * sig

    def on_line(q, dv):
        v = []
        for k in range(win):
            c = q + dv * k
            best = -np.inf
            for o in (-1, 0, 1):
                x, y = int(round(c[0] + n[0] * o)), int(round(c[1] + n[1] * o))
                if 0 <= x < W and 0 <= y < H:
                    best = max(best, img[y, x])
            side = []
            for o in (-6, -5, -4, 4, 5, 6):
                x, y = int(round(c[0] + n[0] * o)), int(round(c[1] + n[1] * o))
                if 0 <= x < W and 0 <= y < H:
                    side.append(img[y, x])
            if np.isfinite(best) and side:
                v.append(best - float(np.median(side)))
        return float(np.median(v)) if len(v) >= win // 2 else -np.inf

    ends = []
    for start, sgn in ((p1, 1.0), (p0, -1.0)):
        q = start.copy()
        dd = d * sgn
        for _ in range(int(np.hypot(H, W) / step)):
            nxt = q + dd * step
            if on_line(nxt, dd) <= thr:
                break
            q = nxt
        ends.append(q)
    return tuple(ends[1]), tuple(ends[0])


def _join_lines(lines: list) -> list:
    """art-3 (A): join pieces of one trail (same angle within sky_trail_join_deg, offset of the lines within
    sky_trail_join_off) into one segment from the first to the last piece, extended by sky_trail_margin."""
    tags = [ln[1] if len(ln) == 2 and isinstance(ln[1], str) else "" for ln in lines]
    lines = [ln[0] if len(ln) == 2 and isinstance(ln[1], str) else ln for ln in lines]
    keep_i = [i for i, (p0, p1) in enumerate(lines) if np.hypot(*np.subtract(p1, p0)) > 0]
    segs = [(np.asarray(lines[i][0], float), np.asarray(lines[i][1], float)) for i in keep_i]
    tags = [tags[i] for i in keep_i]
    used = [False] * len(segs)
    out = []
    for i, (a0, a1) in enumerate(segs):
        if used[i]:
            continue
        used[i] = True
        d = (a1 - a0) / np.hypot(*(a1 - a0))
        n = np.array([-d[1], d[0]])
        group = [a0, a1]
        src = {tags[i]}
        changed = True
        while changed:
            changed = False
            for j, (b0, b1) in enumerate(segs):
                if used[j]:
                    continue
                e = (b1 - b0) / np.hypot(*(b1 - b0))
                ang = np.degrees(np.arccos(min(1.0, abs(float(d @ e)))))
                off = max(abs(float((b0 - a0) @ n)), abs(float((b1 - a0) @ n)))
                if ang <= ART["sky_trail_join_deg"] and off <= ART["sky_trail_join_off"]:
                    used[j] = True
                    group += [b0, b1]
                    src.add(tags[j])
                    changed = True
        t = [float((g - a0) @ d) for g in group]
        m = ART["sky_trail_margin"]
        seg = (tuple(a0 + d * (min(t) - m)), tuple(a0 + d * (max(t) + m)))
        src.discard("")
        out.append((seg, "+".join(sorted(src))) if src else seg)
    return out


def _seg_box(seg, x, y, side) -> bool:
    """True when the segment crosses the square box of the given side around (x, y)."""
    from .cloud.skygeom import segments_intersect

    h = side / 2
    x0, y0, x1, y1 = seg
    xa, xb, ya, yb = x - h, x + h, y - h, y + h
    if xa <= x0 <= xb and ya <= y0 <= yb:
        return True
    corners = [(xa, ya), (xb, ya), (xb, yb), (xa, yb)]
    return any(segments_intersect((x0, y0), (x1, y1), corners[i], corners[(i + 1) % 4]) for i in range(4))


def cell_stats(skycell: str, coadd: str, sky: float, rms: float, med_weight: float) -> "object":
    import pandas as pd
    import roman_datamodels as rdm

    rows = pd.read_parquet(P0 / "objects" / f"{skycell}.parquet",
                           columns=["object_id", "x", "y", "size_px", "mag_ab", "cutout", "edge", "masked_frac"])
    rows = rows[rows["cutout"]].reset_index(drop=True)
    with rdm.open(coadd) as m:
        data = np.array(m.data, dtype=np.float32)
        weight = np.array(m.weight, dtype=np.float32)
    data[~np.isfinite(data) | (weight <= 0)] = np.nan
    trails = skycell_trails(data, sky)
    H, W = data.shape
    yy, xx = np.mgrid[-ART["sat_radius_px"]:ART["sat_radius_px"] + 1, -ART["sat_radius_px"]:ART["sat_radius_px"] + 1]
    disk = (xx ** 2 + yy ** 2) <= ART["sat_radius_px"] ** 2
    sat_px, sky_trail = [], []
    for x, y, s in zip(rows["x"], rows["y"], rows["size_px"]):
        cx, cy = int(round(x)), int(round(y))
        r = ART["sat_radius_px"]
        if r <= cx < W - r and r <= cy < H - r:
            sat_px.append(int((~np.isfinite(data[cy - r:cy + r + 1, cx - r:cx + r + 1]) & disk).sum()))
        else:
            sat_px.append(0)
        sky_trail.append(any(_seg_box(t, x, y, _side(s)) for t in trails))
    rows["sat_px"] = sat_px
    rows["saturated"] = (rows["sat_px"] > 0) & (rows["mag_ab"] <= ART["sat_mag_max"]) & \
        (rows["size_px"] <= ART["sat_size_max_px"])
    rows["sky_trail"] = sky_trail
    rows["n_trails_skycell"] = len(trails)
    wr, tr, tl, ws = [], [], [], []
    for x, y, s in zip(rows["x"], rows["y"], rows["size_px"]):
        side = _side(s)
        wb = _box(weight, x, y, side, fill=0.0)
        good = wb > 0
        wr.append(float(np.median(wb[good]) / med_weight) if good.any() and med_weight > 0 else 0.0)
        p10, p90 = (np.percentile(wb[good], [10, 90]) if good.any() else (1.0, 1.0))
        ws.append(float(p90 / p10) if p10 > 0 else np.inf)
        t, length = _trail(_box(data, x, y, side), sky, rms)
        tr.append(t)
        tl.append(length)
    rows["weight_ratio"], rows["trail"], rows["trail_len_frac"] = wr, tr, tl
    rows["weight_step"] = ws        # p90 / p10 of the weight in the box: a depth step (information only)
    rows["masked"] = rows["masked_frac"] > ART["masked_frac_max"]
    rows["low_weight"] = rows["weight_ratio"] < ART["weight_ratio_min"]
    rows["shallow"] = (rows["weight_ratio"] >= ART["weight_ratio_min"]) & (rows["weight_ratio"] < ART["shallow_max"])
    return rows[["object_id", "edge", "masked", "masked_frac", "low_weight", "weight_ratio", "trail", "trail_len_frac",
                 "saturated", "sat_px", "sky_trail", "n_trails_skycell", "weight_step", "shallow"]]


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
    def _read(sc):
        cols = ["object_id", "skycell", "ra", "dec", "x", "y", "mag_ab", "size_px", "cutout", "blend", "matched",
                "ours_only", "stsci_only", "anomaly"]
        f = P0 / "objects" / f"{sc}.parquet"
        have = set(pd.read_parquet(f, columns=None).columns)
        return pd.read_parquet(f, columns=cols + [c for c in ("level", "parent_id", "n_children", "gaia_class", "stsci_id")
                                                  if c in have])

    obj = pd.concat([_read(sc) for sc in summ["skycell"]], ignore_index=True)
    obj = obj[obj["cutout"]].merge(stats, on="object_id", how="left").reset_index(drop=True)
    # known stars (owner decision 2026-12-13): Gaia DR4 stars, and STScI point-like objects down to AB 22
    import pyarrow.parquet as pq

    catpath = dict(db.execute("SELECT d.skycell, f.local_path FROM datasets d JOIN files f ON f.dataset = d.name WHERE "
                              "d.program = ? AND d.optical_element = ? AND d.category = 'skycell' AND f.suffix = 'cat'",
                              [PROGRAM, FILTER]).fetchall())
    point = np.zeros(len(obj), bool)
    for sc, idx in obj.groupby("skycell").groups.items():
        st = pq.read_table(catpath[sc], columns=["label", "is_extended"]).to_pandas().set_index("label")["is_extended"]
        sub = obj.loc[idx]
        pe = sub["stsci_id"].map(st)
        point[np.asarray(idx)] = (sub["matched"] & pe.eq(False) & (sub["mag_ab"] <= ART["star_mag_max"])).to_numpy()
    gaia_star = obj["gaia_class"].eq("star").to_numpy() if "gaia_class" in obj.columns else np.zeros(len(obj), bool)
    # star-2: centred on a Gaia star (within r(G)) = a star; a Gaia star nearby = the soft near_star mark
    from .classify_p0 import _decimal_year, _polygon

    sreg = dict(db.execute("SELECT skycell, s_region FROM datasets WHERE program = ? AND optical_element = ? AND "
                           "category = 'skycell'", [PROGRAM, FILTER]).fetchall())
    centred = np.zeros(len(obj), bool)
    near = np.zeros(len(obj), bool)
    sdist = np.full(len(obj), np.nan)
    sg_g = np.full(len(obj), np.nan)
    for sc, idx in obj.groupby("skycell").groups.items():
        tf = summ.set_index("skycell").loc[sc, "time_first"]
        stars = gaia_stars(_polygon(sreg[sc]), _decimal_year(tf) if tf else 2026.5)
        if not stars:
            continue
        S = SkyCoord(np.array([s_[0] for s_ in stars]) * u.deg, np.array([s_[1] for s_ in stars]) * u.deg)
        G = np.array([s_[2] for s_ in stars])
        sub = obj.loc[idx]
        A = SkyCoord(sub["ra"].to_numpy() * u.deg, sub["dec"].to_numpy() * u.deg)
        ia, ib, d2, _ = A.search_around_sky(S, 20 * u.arcsec)    # ia: stars, ib: objects
        d = d2.arcsec
        is_c = d <= np.array([_r_star(g) for g in G[ia]])
        is_n = (G[ia] < STAR["near_g_max"]) & (d <= np.array([_r_near(g) for g in G[ia]]))
        ii = np.asarray(idx)
        np.logical_or.at(centred, ii[ib[is_c]], True)
        np.logical_or.at(near, ii[ib[is_n]], True)
        for k, j in zip(ib, range(len(ib))):
            pos = ii[k]
            if np.isnan(sdist[pos]) or d[j] < sdist[pos]:
                sdist[pos], sg_g[pos] = d[j], G[ia[j]]
    obj["star_centred"] = centred
    obj["near_star"] = near & ~centred
    obj["nearest_star_arcsec"], obj["nearest_star_g"] = sdist, sg_g
    obj["known_star"] = gaia_star | point | centred
    # 1b. duplicates across skycell overlaps: the primary is in the skycell with the nearest centre
    t = time.time()
    C = SkyCoord(obj["ra"].to_numpy() * u.deg, obj["dec"].to_numpy() * u.deg)
    i, j, _d2, _ = C.search_around_sky(C, DUP["radius_arcsec"] * u.arcsec)
    cross = (i < j) & (obj["skycell"].to_numpy()[i] != obj["skycell"].to_numpy()[j])
    cell_ra = obj["skycell"].map(lambda s: meta[s][1]).to_numpy()
    cell_dec = obj["skycell"].map(lambda s: meta[s][2]).to_numpy()
    dist = SkyCoord(cell_ra * u.deg, cell_dec * u.deg).separation(C).deg
    medw = summ.set_index("skycell")["median_weight"]
    w_abs = (obj["weight_ratio"] * obj["skycell"].map(medw)).to_numpy()
    dup = np.zeros(len(obj), bool)
    dup_of = np.full(len(obj), None, object)
    for a, b in zip(i[cross], j[cross]):
        wa, wb = w_abs[a], w_abs[b]
        if np.isfinite(wa) and np.isfinite(wb) and max(wa, wb) > (1 + DUP["weight_tie"]) * max(min(wa, wb), 1e-12):
            lose, keep = (a, b) if wa < wb else (b, a)          # the deeper copy wins
        else:
            lose, keep = (a, b) if dist[a] > dist[b] else (b, a)
        dup[lose] = True
        dup_of[lose] = obj["object_id"].iat[keep]
    obj["duplicate"], obj["duplicate_of"] = dup, dup_of
    T["duplicates_s"] = round(time.time() - t, 1)
    t = time.time()
    pred = persistence_predictions()
    pred.to_parquet(OUT / "persistence_predictions.parquet", index=False)
    near = persistence_flags(obj, pred)
    obj["persistence_conc"] = np.nan
    obj.loc[near, "persistence_conc"] = concentration(obj[near])
    obj["persistence"] = near & (obj["persistence_conc"] < ART["pers_conc_max"]).to_numpy()
    T["persistence_s"] = round(time.time() - t, 1)
    obj["artefact"] = (obj["edge"] | obj["masked"] | obj["low_weight"] | obj["trail"] | obj["saturated"] | obj["sky_trail"]
                       | obj["persistence"])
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
    cl = cl[~cl["known_star"]]                                   # the list leaves known stars out
    # owner decision 2026-12-15 (cand-r2 review): an STScI-only object inside one of our larger objects (e.g. the
    # core of a big elliptical) is left out of the list; its small cutout shows only a flat core
    inside = stsci_inside_ours(obj)
    obj["stsci_inside_ours"] = obj["object_id"].isin(inside)
    cl = cl[~cl["object_id"].isin(inside)]
    obj["anomaly_pct_bin"] = np.nan
    obj.loc[ci, "anomaly_pct_bin"] = cl["anomaly_pct_bin"]
    obj.to_parquet(OUT / "scores.parquet", index=False)
    bins = sorted(cl["mag_bin"].unique())
    per = -(-50 // len(bins))                                    # ceil
    # det-2: a parent and its dominant part look alike; the list keeps one object per family
    if "parent_id" in obj.columns:
        pid = obj.set_index("object_id")["parent_id"]
        cl["family"] = family_ids(cl["object_id"], pid)
    else:
        cl["family"] = cl["object_id"]
    top = (cl.sort_values("anomaly_pct_bin", ascending=False).drop_duplicates("family").groupby("mag_bin").head(per)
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
            "blend", "matched", "ours_only", "stsci_only", "weight_ratio", "trail_len_frac", "shallow", "near_star",
            "nearest_star_arcsec", "nearest_star_g"]
    top_list = top[cols].to_dict("records")
    for t_ in top_list:
        t_["png"] = paths.get(t_["object_id"])
        t_["in_p0_top50"] = t_["object_id"] in p0top
    n = len(obj)
    rep = {"versions": {"artefact": ART, "duplicate": DUP, "anomaly": ANOM2, "star": STAR, "cutout": CUT["version"]},
           "timing": T,
           "counts": {"classified": n, "edge": int(obj["edge"].sum()), "masked": int(obj["masked"].sum()),
                      "low_weight": int(obj["low_weight"].sum()), "trail": int(obj["trail"].sum()),
                      "saturated": int(obj["saturated"].sum()), "sky_trail": int(obj["sky_trail"].sum()),
                      "persistence": int(obj["persistence"].sum()), "persistence_predictions": int(len(pred)),
                      "persistence_near_not_flat": int((near & ~obj["persistence"].to_numpy()).sum()),
                      "skycells_with_trails": int(obj.groupby("skycell")["n_trails_skycell"].first().gt(0).sum()),
                      "weight_step_gt3_info_only": int((obj["weight_step"] > 3).sum()),
                      "shallow_mark": int(obj["shallow"].sum()), "known_star": int(obj["known_star"].sum()),
                      "known_star_clean": int((obj["known_star"] & clean).sum()),
                      "star_centred": int(obj["star_centred"].sum()), "near_star": int(obj["near_star"].sum()),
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
        d.text((x + 2, y), "%d m%.1f r%.0f p%.4f%s%s%s" % (k + 1, t_["mag_ab"], t_["size_px"], t_["anomaly_pct_bin"],
                                                           " B" if t_["blend"] else "", " S" if t_["shallow"] else "",
                                                           " *" if t_["near_star"] else ""), fill=0)
    sheet.save(OUT / "top50_sheet.png")
    return rep


if __name__ == "__main__":
    out = run()
    print(json.dumps({k: out[k] for k in ("timing", "counts", "p0_top50_now", "top50_by_mag_bin", "top50_by_size_bin")}))
    sys.exit(0)


# --- P1-D: the catalogue label gate (owner go 2026-12-13) -----------------------------------------------

GATE = {"version": "gate-1", "max_shift_rate": 0.05,
        "rule": "per skycell and catalogue: labels kept only where (matches at a 1' shift) / (matches) < 5 %; a "
                "point-like type (stars, globular clusters, planetary nebulae, ...) is never kept on an extended "
                "object (FWHM > 5 px, about 2 x the F158 PSF); a person reviews only the kept labels",
        "extended_fwhm_px": 5.0,
        "extended": "STScI is_extended for objects matched to STScI (moment FWHM of bright stars includes the PSF "
                    "wings); FWHM > 5 px otherwise"}
POINT_SIMBAD = {"GlC", "Gl?", "Cl*", "Cl?", "OpC", "As*", "PN", "PN?", "*", "**", "EB*", "dS*", "Pe*", "RR*", "V*", "LP*", "WD*", "BD*", "Y*O",
                "HB*", "RG*", "AB*", "C*", "S*", "Ce*", "Mi*", "sg*", "s*b", "s*r", "s*y", "HS*", "PM*", "HV*", "No*",
                "CV*", "XB*", "LXB", "HXB", "ULX", "SN*"}
# Stellar and star-cluster types in NED's spelling ("*Cl" star cluster, "*Ass" stellar association). cand-r1 kept a
# NED "*Cl" on a 4" galaxy because "*Cl" was missing here (fixed 2026-12-14, for cand-r2).
POINT_NED = {"*", "**", "PN", "GlC", "WD*", "V*", "Nova", "SN", "*Cl", "*Ass", "OpC", "Cl*", "C*", "!*", "!**", "!V*",
             "!PN", "!Nova", "!WD*"}


def label_gate(p0_dir: Path, out_dir: Path) -> dict:
    import pandas as pd

    rep = json.loads((p0_dir / "report.json").read_text())["reference"]["per_cell"]
    rate = {}
    for sc, v in rep.items():
        m, s = v.get("matched") or {}, v.get("matched_shifted") or {}
        rate[sc] = {k: (s.get(k, 0) / m[k]) if m.get(k) else None for k in ("gaia", "simbad", "ned")}
    out, stats = [], {k: {"labels": 0, "kept": 0, "dropped_rate": 0, "dropped_point_on_extended": 0}
                      for k in ("gaia", "simbad", "ned")}
    import pyarrow.parquet as pq

    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    catpath = dict(db.execute("SELECT d.skycell, f.local_path FROM datasets d JOIN files f ON f.dataset = d.name WHERE "
                              "d.program = ? AND d.optical_element = ? AND d.category = 'skycell' AND f.suffix = 'cat'",
                              [PROGRAM, FILTER]).fetchall())
    for f in sorted((p0_dir / "objects").glob("*.parquet")):
        o = pd.read_parquet(f)
        sc = f.stem
        st = pq.read_table(catpath[sc], columns=["label", "is_extended"]).to_pandas().set_index("label")["is_extended"]
        st_ext = o["stsci_id"].map(st)
        ext = np.where(o["matched"] & st_ext.notna(), st_ext.fillna(False).astype(bool),
                       o["fwhm_px"].to_numpy() > GATE["extended_fwhm_px"])
        g = pd.DataFrame({"object_id": o["object_id"]})
        for cat, col, pts in (("gaia", "gaia_class", {"star"}), ("simbad", "simbad_type", POINT_SIMBAD),
                              ("ned", "ned_type", POINT_NED)):
            if col not in o.columns:
                g[col + "_gated"] = None
                continue
            has = o[col].notna().to_numpy()
            r = rate[sc][cat]
            ok_rate = r is not None and r < GATE["max_shift_rate"]
            point = o[col].isin(pts).to_numpy()
            keep = has & ok_rate & ~(point & ext)
            g[col + "_gated"] = np.where(keep, o[col], None)
            stats[cat]["labels"] += int(has.sum())
            stats[cat]["kept"] += int(keep.sum())
            stats[cat]["dropped_rate"] += int((has & ~ok_rate).sum())
            stats[cat]["dropped_point_on_extended"] += int((has & ok_rate & point & ext).sum())
        out.append(g)
    lab = pd.concat(out, ignore_index=True)
    lab["gate_version"] = GATE["version"]
    out_dir.mkdir(parents=True, exist_ok=True)
    lab.to_parquet(out_dir / "labels_gated.parquet", index=False)
    cells_pass = {k: sum(1 for v in rate.values() if v[k] is not None and v[k] < GATE["max_shift_rate"]) for k in
                  ("gaia", "simbad", "ned")}
    res = {"version": GATE, "per_catalogue": stats, "skycells_passing": cells_pass, "skycells": len(rate),
           "rates": {sc: {k: (round(v, 4) if v is not None else None) for k, v in r.items()} for sc, r in rate.items()}}
    (out_dir / "label_gate.json").write_text(json.dumps(res, indent=1))
    return res


GATE_BINS = {"version": "gate-2", "rule": "per catalogue and 1-mag bin (our magnitude), pooled over the skycells: labels "
                                          "kept only where (shifted matches) / (matches) < 5 %; the point-like rule of "
                                          "gate-1 stays", "max_shift_rate": 0.05}


def label_gate_bins(p0_dir: Path, out_dir: Path, mags: dict) -> dict:
    """gate-2 (owner decision 2026-12-13): the 5 % shift test per 1-mag bin, so that bright objects of a
    crowded skycell keep their labels. mags: {skycell: {"true": {cat: [mag]}, "shift": {cat: [mag]}}} from
    reference_cell(...)["match_mags"]."""
    import pandas as pd
    import pyarrow.parquet as pq

    def b(m):
        return int(np.clip(np.floor(m), 15, 24))

    tot = {}
    for sc, mm in mags.items():
        for kind in ("true", "shift"):
            for cat, lst in mm[kind].items():
                for m in lst:
                    if np.isfinite(m):
                        tot.setdefault((cat, b(m)), [0, 0])[0 if kind == "true" else 1] += 1
    rate = {k: (v[1] / v[0] if v[0] else None) for k, v in tot.items()}
    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    catpath = dict(db.execute("SELECT d.skycell, f.local_path FROM datasets d JOIN files f ON f.dataset = d.name WHERE "
                              "d.program = ? AND d.optical_element = ? AND d.category = 'skycell' AND f.suffix = 'cat'",
                              [PROGRAM, FILTER]).fetchall())
    stats = {}
    out = []
    for f in sorted((p0_dir / "objects").glob("*.parquet")):
        o = pd.read_parquet(f)
        st = pq.read_table(catpath[f.stem], columns=["label", "is_extended"]).to_pandas().set_index("label")["is_extended"]
        st_ext = o["stsci_id"].map(st)
        ext = np.where(o["matched"] & st_ext.notna(), st_ext.fillna(False).astype(bool),
                       o["fwhm_px"].to_numpy() > GATE["extended_fwhm_px"])
        g = pd.DataFrame({"object_id": o["object_id"]})
        mb = np.array([b(m) if np.isfinite(m) else -1 for m in o["mag_ab"]])
        for cat, col, pts in (("gaia", "gaia_class", {"star"}), ("simbad", "simbad_type", POINT_SIMBAD),
                              ("ned", "ned_type", POINT_NED)):
            if col not in o.columns:
                g[col + "_gated2"] = None
                continue
            has = o[col].notna().to_numpy()
            ok = np.array([(rate.get((cat, x)) is not None and rate[(cat, x)] < GATE_BINS["max_shift_rate"]) for x in mb])
            point = o[col].isin(pts).to_numpy()
            keep = has & ok & ~(point & ext)
            g[col + "_gated2"] = np.where(keep, o[col], None)
            for x in np.unique(mb[has]):
                s_ = stats.setdefault(cat, {}).setdefault(str(x), {"labels": 0, "kept": 0})
                s_["labels"] += int((has & (mb == x)).sum())
                s_["kept"] += int((keep & (mb == x)).sum())
        out.append(g)
    lab = pd.concat(out, ignore_index=True)
    lab["gate_version"] = GATE_BINS["version"]
    lab.to_parquet(out_dir / "labels_gated_bins.parquet", index=False)
    res = {"version": GATE_BINS, "rates": {f"{c}:{x}": (round(r, 4) if r is not None else None) for (c, x), r in sorted(rate.items())},
           "counts": {f"{c}:{x}": v for (c, x), v in sorted(tot.items())},
           "kept_by_bin": stats,
           "kept_total": {c: sum(v["kept"] for v in d.values()) for c, d in stats.items()},
           "labels_total": {c: sum(v["labels"] for v in d.values()) for c, d in stats.items()}}
    (out_dir / "label_gate_bins.json").write_text(json.dumps(res, indent=1))
    return res


# --- star rule star-2 (owner decision 2026-12-14) -----------------------------------------------------------

STAR = {"version": "star-2",
        "radius": "r(G) = clip(0.5\" x 10^(0.2 (17 - G)), 0.5\", 8\")  (5\" at G = 12)",
        "known_star": "a Gaia DR4 star (parallax or proper motion > 5 sigma, or G < 16) within r(G) of the object",
        "near_star": "a Gaia star with G < 20 within r_near(G) = clip(8\" x 10^(0.2 (18 - G)), 5\", 20\"), and not "
                     "centred on it: a soft mark, shown, never removed (owner decision 2026-12-14: #4, #5, #15, #21, #33 "
                     "of the det-2 list are galaxies next to a star)",
        "gaia_g_bright": 16.0, "near_g_max": 20.0}


def _r_near(g: float) -> float:
    return float(np.clip(8.0 * 10 ** (0.2 * (18.0 - g)), 5.0, 20.0))


def _r_star(g: float) -> float:
    return float(np.clip(0.5 * 10 ** (0.2 * (17.0 - g)), 0.5, 8.0))


def _exposures() -> "object":
    """All detector exposures of the program (every filter): name, filter, detector, centre, time, polygon."""
    import sqlite3

    import pandas as pd

    from .classify_p0 import _polygon

    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    rows = db.execute("SELECT name, optical_element, detector, ra, dec, start_time, s_region FROM datasets WHERE "
                      "program = ? AND category = 'detector' AND start_time IS NOT NULL", [PROGRAM]).fetchall()
    df = pd.DataFrame(rows, columns=["name", "filter", "detector", "ra", "dec", "start", "s_region"])
    df["t"] = pd.to_datetime(df["start"]).astype("int64") / 1e9
    df["poly"] = [_polygon(r) for r in df["s_region"]]
    return df.sort_values("t").reset_index(drop=True)


def persistence_predictions(exp=None, stars=None) -> "object":
    """art-4: predicted persistence discs in the F158 exposures (ra, dec, r_arcsec, g, from, to).
    exp/stars can be given (tests); otherwise from the manifest and one Gaia query (G < pers_g_max)."""
    import pandas as pd

    from .classify_p0 import _in_poly

    exp = _exposures() if exp is None else exp
    if stars is None:
        stars = _bright_stars(exp)
    out = []
    for det, g in exp.groupby("detector"):
        g = g.sort_values("t")
        for _, k in g[g["filter"] == FILTER].iterrows():
            prev = g[(g["t"] < k["t"]) & (g["t"] >= k["t"] - ART["pers_window_s"])]
            for _, j in prev.iterrows():
                dra = (k["ra"] - j["ra"]) * np.cos(np.radians(k["dec"]))
                ddec = k["dec"] - j["dec"]
                if np.hypot(dra, ddec) * 3600 < ART["pers_same_pointing_arcsec"]:
                    continue                    # same pointing: the after-image lies under the star itself
                on = _in_poly([{"ra": a, "dec": b, "g": m} for a, b, m in stars], j["poly"])
                for st in on:
                    pra = st["ra"] + (k["ra"] - j["ra"])
                    pdec = st["dec"] + ddec
                    if not _in_poly([{"ra": pra, "dec": pdec}], k["poly"]):
                        continue
                    r = float(np.clip(ART["pers_r_ref"] * 10 ** (0.2 * (ART["pers_g_ref"] - st["g"])),
                                      ART["pers_r_min"], ART["pers_r_max"]))
                    out.append({"ra": pra, "dec": pdec, "r_arcsec": r, "g": st["g"], "star_ra": st["ra"],
                                "star_dec": st["dec"], "from": j["name"], "to": k["name"], "dt_s": k["t"] - j["t"]})
    return pd.DataFrame(out, columns=["ra", "dec", "r_arcsec", "g", "star_ra", "star_dec", "from", "to", "dt_s"])


def _bright_stars(exp) -> list[tuple[float, float, float]]:
    from .classify_p0 import _f, _tap

    ra0 = float(np.degrees(np.arctan2(np.sin(np.radians(exp["ra"])).mean(), np.cos(np.radians(exp["ra"])).mean())))
    dec0 = float(exp["dec"].mean())
    rad = float(np.max(np.hypot((exp["ra"] - ra0) * np.cos(np.radians(dec0)), exp["dec"] - dec0))) + 0.15
    rows = _tap("https://gea.esac.esa.int/tap-server/tap/sync",
                "SELECT ra, dec, phot_g_mean_mag FROM gaiadr4.gaia_source WHERE phot_g_mean_mag < "
                f"{ART['pers_g_max']} AND 1 = CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', {ra0}, {dec0}, {rad}))")
    return [(_f(r["ra"]), _f(r["dec"]), _f(r["phot_g_mean_mag"])) for r in rows if _f(r["ra"]) is not None]


def concentration(rows) -> np.ndarray:
    """Mean surface brightness inside 0.3 R over the mean inside R (R = the object's equal-area radius, >= 3 px),
    on the coadd minus the cell's sky. About 1 for a flat after-image; a galaxy is centrally peaked."""
    import sqlite3

    import pandas as pd
    import roman_datamodels as rdm

    out = pd.Series(np.nan, index=rows.index)
    if not len(rows):
        return out.to_numpy()
    summ = pd.read_parquet(P0 / "summary.parquet").set_index("skycell")
    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    for sc, g in rows.groupby("skycell"):
        path = db.execute("SELECT f.local_path FROM datasets d JOIN files f ON f.dataset = d.name WHERE d.skycell = ? AND "
                          "d.program = ? AND d.optical_element = ? AND f.suffix = 'coadd'", [sc, PROGRAM, FILTER]).fetchone()[0]
        with rdm.open(path) as m:
            data = np.array(m.data, dtype=np.float32)
        sky = float(summ.loc[sc, "sky_mjy_sr"])
        for k, r in g.iterrows():
            R = max(float(r["size_px"]), 3.0)
            box = _box(data, float(r["x"]), float(r["y"]), int(6 * R) // 2 * 2 + 2) - sky
            h = box.shape[0] / 2
            yy, xx = np.mgrid[:box.shape[0], :box.shape[1]]
            d = np.hypot(xx - h + 0.5, yy - h + 0.5)
            with np.errstate(invalid="ignore"):
                inner, whole = np.nanmean(box[d < 0.3 * R]), np.nanmean(box[d < R])
            out[k] = inner / whole if whole > 0 else np.nan
    return out.to_numpy()


def persistence_flags(obj, pred) -> np.ndarray:
    """An object whose centre is closer than r_arcsec + pers_pad to a predicted disc (the position test only;
    run() adds the flatness test)."""
    from scipy.spatial import cKDTree

    flag = np.zeros(len(obj), bool)
    if not len(pred) or not len(obj):
        return flag

    def xyz(ra, dec):
        ra, dec = np.radians(np.asarray(ra, float)), np.radians(np.asarray(dec, float))
        return np.column_stack([np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)])

    tree = cKDTree(xyz(obj["ra"], obj["dec"]))
    for v, rr in zip(xyz(pred["ra"], pred["dec"]), pred["r_arcsec"]):
        for i in tree.query_ball_point(v, np.radians((rr + ART["pers_pad"]) / 3600)):
            flag[i] = True
    return flag


def gaia_stars(poly, year: float) -> list[tuple[float, float, float]]:
    """Gaia DR4 stars in a skycell (ra, dec at the Roman epoch, G): parallax or proper motion > 5 sigma, or
    G < 16 (bright sources are nearly all stars)."""
    from .classify_p0 import _adql_circle, _f, _in_poly, _tap

    rows = _in_poly(_tap("https://gea.esac.esa.int/tap-server/tap/sync",
                         "SELECT ra, dec, ref_epoch, pmra, pmdec, pmra_error, pmdec_error, parallax, parallax_error, "
                         "phot_g_mean_mag FROM gaiadr4.gaia_source WHERE 1 = CONTAINS(POINT('ICRS', ra, dec), "
                         f"{_adql_circle(poly)})"), poly)
    out = []
    for r in rows:
        ra, dec, g = _f(r["ra"]), _f(r["dec"]), _f(r["phot_g_mean_mag"])
        if ra is None or g is None:
            continue
        pmra, pmdec = _f(r["pmra"]) or 0.0, _f(r["pmdec"]) or 0.0
        plx, eplx = _f(r["parallax"]), _f(r["parallax_error"])
        pms = np.hypot(pmra / (_f(r["pmra_error"]) or 1e9), pmdec / (_f(r["pmdec_error"]) or 1e9))
        if not ((plx is not None and eplx and plx / eplx > 5) or pms > 5 or g < STAR["gaia_g_bright"]):
            continue
        dt = year - (_f(r["ref_epoch"]) or 2017.5)
        out.append((ra + pmra * dt / 3.6e6 / np.cos(np.radians(dec)), dec + pmdec * dt / 3.6e6, g))
    return out
