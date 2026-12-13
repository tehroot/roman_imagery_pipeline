"""Classifier pilot P0, the GPU part on big-dumb (docs/classifier-design.md 7, 11).

Runs in its own environment (/srv_big/roman-classify/.venv: torch, timm) on the RTX A4500 only:

    CUDA_VISIBLE_DEVICES=<A4500 UUID> python classify_encode.py <job_dir> <pytorch_model.bin>

Input:  <job_dir>/cells/<name>.npz with "img" (N, 224, 224) uint8 cutouts and "ids" (production), or "x"
        (N, 224, 224) float16 already normalised (the input test of P1-E).
Output: <job_dir>/emb/<skycell>.npz ("ids", "emb" (N, 640) float16), <job_dir>/anomaly.npz
        ("cell", "ids", "score") over all objects of the job, <job_dir>/timing.json.

Encoder: mwalmsley/zoobot-encoder-greyscale-convnext_nano (Apache-2.0 weights), built with timm as
convnext_nano, in_chans=1, num_classes=0 (640-d pooled features). The Zoobot package (GPL-3.0) is not
imported. Input: the cutout as float in [0, 1]; no ImageNet mean/std (the repo's config values are
timm's 3-channel defaults, like its wrong input_size).

Anomaly score v1: standardise the embeddings of all objects of the job, keep 32 principal components
(whitened), score = mean Euclidean distance to the 10 nearest neighbours. Higher = more unusual.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np


def main(job: Path, weights: Path, batch: int = 512, k: int = 10, pcs: int = 32) -> None:
    import timm
    import torch

    t0 = time.time()
    m = timm.create_model("convnext_nano", in_chans=1, num_classes=0, pretrained=False)
    m.load_state_dict(torch.load(weights, map_location="cpu", weights_only=True), strict=True)
    m = m.cuda().eval().half()
    with torch.no_grad():                                    # warm-up (kernel selection)
        m(torch.zeros(8, 1, 224, 224, device="cuda", dtype=torch.half))
    torch.cuda.synchronize()
    t_load = time.time() - t0
    (job / "emb").mkdir(exist_ok=True)
    t_inf, n_tot, per_cell = 0.0, 0, {}
    all_cells, all_ids, all_emb = [], [], []
    for f in sorted((job / "cells").glob("*.npz")):
        z = np.load(f)
        raw = "x" in z.files              # test input (P1-E): already normalised float, used as given
        img, ids = (z["x"] if raw else z["img"]), z["ids"]
        t1 = time.time()
        out = []
        with torch.no_grad():
            for i in range(0, len(img), batch):
                x = torch.from_numpy(img[i:i + batch]).cuda(non_blocking=True).half()
                x = (x if raw else x.div_(255.0)).unsqueeze(1)
                out.append(m(x).float().cpu())
        torch.cuda.synchronize()
        dt = time.time() - t1
        emb = torch.cat(out).numpy() if out else np.zeros((0, 640), np.float32)
        np.savez(job / "emb" / f.name, ids=ids, emb=emb.astype(np.float16))
        t_inf += dt
        n_tot += len(ids)
        per_cell[f.stem] = {"n": int(len(ids)), "s": round(dt, 3)}
        all_cells += [f.stem] * len(ids)
        all_ids.append(ids)
        all_emb.append(emb)
    t2 = time.time()
    E = torch.from_numpy(np.concatenate(all_emb)).cuda()
    E = (E - E.mean(0)) / (E.std(0) + 1e-6)
    U, S, V = torch.pca_lowrank(E, q=pcs, center=False)
    X = (E @ V[:, :pcs]) / (S[:pcs] / (len(E) - 1) ** 0.5)     # whitened components
    score = torch.empty(len(X), device="cuda")
    for i in range(0, len(X), 4096):
        d = torch.cdist(X[i:i + 4096], X)
        score[i:i + 4096] = d.topk(k + 1, largest=False).values[:, 1:].mean(1)   # skip self (0)
    np.savez(job / "anomaly.npz", cell=np.array(all_cells), ids=np.concatenate(all_ids), score=score.cpu().numpy())
    t_anom = time.time() - t2
    (job / "timing.json").write_text(json.dumps({
        "device": torch.cuda.get_device_name(0), "model_load_s": round(t_load, 2), "inference_s": round(t_inf, 2),
        "objects": n_tot, "objects_per_s": round(n_tot / t_inf, 1) if t_inf else None, "anomaly_s": round(t_anom, 2),
        "peak_gpu_mb": round(torch.cuda.max_memory_allocated() / 1e6), "batch": batch, "per_cell": per_cell,
        "versions": {"torch": torch.__version__, "timm": timm.__version__}}))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
