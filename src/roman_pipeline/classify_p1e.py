"""Classifier P1-E: the encoder input test (owner go 2026-12-13). A report only: enc-1 and anom-2 do not
change without the owner's go.

    python -m roman_pipeline.classify_p1e

Sample (about 1,000 clean objects of the P1 pilot): up to 250 Gaia DR4 stars, up to 250 catalogue
galaxies (NED/SIMBAD galaxy types or Gaia galaxy candidates), the P1 top 50, and the rest stratified by
magnitude. Three input variants of the same cutout (cut-1 geometry):
  unit      - production: the fixed asinh (cut-1) as uint8 / 255, in [0, 1]
  imagenet  - the same, then (y - 0.449) / 0.226 (timm's ImageNet mean/std, averaged over the 3 channels)
  gz_like   - a per-image stretch like the Galaxy Zoo DECaLS images: asinh((I - sky) / (3 sigma_box)),
              white at the box's 99.5th percentile, 8-bit; sigma_box = 1.4826 MAD of the box
Measures: the 10-nearest-neighbour lists (cosine, inside the sample) and their overlap (Jaccard) between
variants; the anomaly score (anom-1 method inside the sample) - Spearman correlation and top-50 overlap;
the star/galaxy purity of the 10 nearest neighbours (leave-one-out majority vote), the one external check.

Output: /tank/roman/products/classify/p1e/report.json.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import numpy as np

from .classify_p0 import A4500, CUT, FILTER, PROGRAM, REMOTE, _stretch
from .classify_p1 import _box, _side

P0 = Path("/tank/roman/products/classify/p0")
P1 = Path("/tank/roman/products/classify/p1")
OUT = Path("/tank/roman/products/classify/p1e")
GAL_NED = {"G", "GPair", "GTrpl", "GGroup", "GClstr", "QSO"}
GAL_SIMBAD = {"G", "IG", "PaG", "GrG", "CGG", "ClG", "LSB", "bCG", "AGN", "Sy1", "Sy2", "QSO", "EmG", "SBG", "BiC",
              "GiC", "GiG", "LIN", "rG", "H2G"}


def sample(seed: int = 0):
    import pandas as pd

    rng = np.random.default_rng(seed)
    sc = pd.read_parquet(P1 / "scores.parquet")
    clean = sc[~sc["artefact"] & ~sc["duplicate"]]
    labs = pd.concat([pd.read_parquet(f, columns=[c for c in ("object_id", "gaia_class", "simbad_type", "ned_type")
                                                  if c in pd.read_parquet(f).columns])
                      for f in sorted((P0 / "objects").glob("*.parquet"))], ignore_index=True)
    clean = clean.merge(labs, on="object_id", how="left")
    star = clean["gaia_class"].eq("star")
    gal = clean["gaia_class"].eq("galaxy_cand") | clean.get("ned_type", pd.Series(index=clean.index)).isin(GAL_NED) | \
        clean.get("simbad_type", pd.Series(index=clean.index)).isin(GAL_SIMBAD)
    gal &= ~star
    top = set(json.loads((P1 / "report.json").read_text())["top50"][i]["object_id"] for i in range(50))
    pick = set(clean[star].sample(min(250, int(star.sum())), random_state=seed)["object_id"])
    pick |= set(clean[gal].sample(min(250, int(gal.sum())), random_state=seed)["object_id"])
    pick |= top
    rest = clean[~clean["object_id"].isin(pick)]
    need = 1000 - len(pick)
    per = need // rest["mag_bin"].nunique()
    for _b, g in rest.groupby("mag_bin"):
        pick |= set(g.sample(min(per, len(g)), random_state=seed)["object_id"])
    s = clean[clean["object_id"].isin(pick)].copy()
    s["label"] = np.where(star.loc[s.index], "star", np.where(gal.loc[s.index], "galaxy", ""))
    s["p1_top50"] = s["object_id"].isin(top)
    _ = rng
    return s.reset_index(drop=True)


def cutouts(s) -> dict:
    """Three variants of each cutout (float16, 224 x 224)."""
    import sqlite3

    import pandas as pd
    import roman_datamodels as rdm
    from skimage.transform import resize

    summ = pd.read_parquet(P0 / "summary.parquet").set_index("skycell")
    db = sqlite3.connect("file:/tank/roman/state/manifest.sqlite?mode=ro", uri=True)
    path = dict(db.execute("SELECT d.skycell, f.local_path FROM datasets d JOIN files f ON f.dataset = d.name WHERE "
                           "d.program = ? AND d.optical_element = ? AND d.category = 'skycell' AND f.suffix = 'coadd'",
                           [PROGRAM, FILTER]).fetchall())
    out = {k: np.zeros((len(s), 224, 224), np.float16) for k in ("unit", "imagenet", "gz_like")}
    for sc, grp in s.groupby("skycell"):
        sky = float(summ.loc[sc, "sky_mjy_sr"])
        with rdm.open(path[sc]) as m:
            data = np.array(m.data, dtype=np.float32)
            weight = np.array(m.weight, dtype=np.float32)
        data[~np.isfinite(data) | (weight <= 0)] = np.nan
        for k, r in grp.iterrows():
            box = _box(data, r["x"], r["y"], _side(r["size_px"]))
            nanm = ~np.isfinite(box)
            aa = box.shape[0] > 224
            # unit / imagenet: cut-1, through uint8 exactly as in production
            y = _stretch(np.where(nanm, sky, box), sky)
            y[nanm] = 0.0
            u8 = np.clip(np.round(resize(y[::-1], (224, 224), anti_aliasing=aa, preserve_range=True) * 255), 0, 255)
            unit = u8 / 255.0
            out["unit"][k] = unit
            out["imagenet"][k] = (unit - 0.449) / 0.226
            # gz_like: a per-image asinh with its own noise scale and white point, 8-bit
            d = np.where(nanm, np.nan, box - sky)
            v = d[np.isfinite(d)]
            sig = 1.4826 * float(np.median(np.abs(v - np.median(v)))) if v.size else 1.0
            sig = sig if sig > 0 else 1e-4
            z = np.arcsinh(np.nan_to_num(d, nan=0.0) / (3 * sig))
            white = float(np.percentile(z, 99.5)) or 1.0
            g = np.clip(z / white, 0, 1)
            g8 = np.clip(np.round(resize(g[::-1], (224, 224), anti_aliasing=aa, preserve_range=True) * 255), 0, 255)
            out["gz_like"][k] = g8 / 255.0
    return out


def _knn(emb: np.ndarray, k: int = 10) -> np.ndarray:
    e = emb / (np.linalg.norm(emb, axis=1, keepdims=True) + 1e-9)
    sim = e @ e.T
    np.fill_diagonal(sim, -np.inf)
    return np.argsort(-sim, axis=1)[:, :k]


def _anomaly(emb: np.ndarray, k: int = 10, pcs: int = 32) -> np.ndarray:
    from .classify_p1 import _knn_score

    return _knn_score(emb.astype(np.float32), k=k, pcs=pcs)


def run() -> dict:
    from scipy.stats import spearmanr

    OUT.mkdir(parents=True, exist_ok=True)
    T = {}
    t = time.time()
    s = sample()
    T["sample_s"] = round(time.time() - t, 1)
    t = time.time()
    x = cutouts(s)
    T["cutouts_s"] = round(time.time() - t, 1)
    work = OUT / "work" / "cells"
    work.mkdir(parents=True, exist_ok=True)
    ids = s["object_id"].to_numpy().astype(str)        # plain strings: npz loads without pickle
    for k, v in x.items():
        np.savez(work / f"{k}.npz", x=v, ids=ids)
    t = time.time()
    host = "big-dumb"
    job = f"{REMOTE}/job-p1e-{time.strftime('%Y%m%d-%H%M%S')}"
    subprocess.run(["scp", "-q", str(Path(__file__).with_name("classify_encode.py")), f"{host}:{REMOTE}/classify_encode.py"],
                   check=True)
    tar = subprocess.Popen(["tar", "-C", str(OUT / "work"), "-cf", "-", "cells"], stdout=subprocess.PIPE)
    subprocess.run(["ssh", host, f"mkdir -p {job} && tar -C {job} -xf -"], stdin=tar.stdout, check=True)
    tar.wait()
    weights = (f"$(ls {REMOTE}/hf/hub/models--mwalmsley--zoobot-encoder-greyscale-convnext_nano/snapshots/*/pytorch_model.bin"
               " | head -1)")
    r = subprocess.run(["ssh", host, f"CUDA_VISIBLE_DEVICES={A4500} {REMOTE}/.venv/bin/python {REMOTE}/classify_encode.py "
                        f"{job} {weights}"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-2000:])
    dl = subprocess.Popen(["ssh", host, f"cd {job} && tar -cf - emb"], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-C", str(OUT / "work"), "-xf", "-"], stdin=dl.stdout, check=True)
    dl.wait()
    subprocess.run(["ssh", host, f"rm -rf {job}"], check=False)
    T["encode_s"] = round(time.time() - t, 1)
    emb = {k: np.load(OUT / "work" / "emb" / f"{k}.npz")["emb"].astype(np.float32) for k in x}
    nn = {k: _knn(v) for k, v in emb.items()}
    an = {k: _anomaly(v) for k, v in emb.items()}
    lab = s["label"].to_numpy()
    has = lab != ""
    res = {"n": int(len(s)), "labelled": {"star": int((lab == "star").sum()), "galaxy": int((lab == "galaxy").sum())},
           "variants": {}, "pairs": {}}
    for k in emb:
        # star/galaxy purity of the neighbours (leave-one-out majority among labelled neighbours)
        correct = tot = 0
        for i in np.flatnonzero(has):
            nl = [lab[j] for j in nn[k][i] if lab[j]]
            if not nl:
                continue
            vote = max(set(nl), key=nl.count)
            correct += vote == lab[i]
            tot += 1
        top = set(np.argsort(-an[k])[:50])
        res["variants"][k] = {"star_galaxy_knn_accuracy": round(correct / tot, 3) if tot else None, "voters": tot,
                              "top50_p1_overlap": int(sum(1 for i in top if s["p1_top50"].iat[i])),
                              "top50_by_mag": {str(b): int(c) for b, c in
                                               s.iloc[sorted(top)]["mag_bin"].value_counts().sort_index().items()}}
    keys = list(emb)
    for a in range(len(keys)):
        for b in range(a + 1, len(keys)):
            ka, kb = keys[a], keys[b]
            jac = np.mean([len(set(nn[ka][i]) & set(nn[kb][i])) / len(set(nn[ka][i]) | set(nn[kb][i]))
                           for i in range(len(s))])
            ta, tb = set(np.argsort(-an[ka])[:50]), set(np.argsort(-an[kb])[:50])
            res["pairs"][f"{ka}~{kb}"] = {"knn10_jaccard_mean": round(float(jac), 3),
                                         "anomaly_spearman": round(float(spearmanr(an[ka], an[kb]).statistic), 3),
                                         "top50_overlap": len(ta & tb)}
    res["timing"] = T
    res["versions"] = {"cutout": CUT["version"], "encoder": "enc-1 (weights unchanged)", "anomaly": "anom-1 inside the sample"}
    (OUT / "report.json").write_text(json.dumps(res, indent=1))
    import shutil

    shutil.rmtree(OUT / "work", ignore_errors=True)
    return res


if __name__ == "__main__":
    print(json.dumps(run(), indent=1))
