"""Detection version det-2 for the classifier (P1-C, owner go 2026-12-13): the GPU detection of det-1
with its real segment map, then deblending of large segments on the CPU (photutils style). K2 stays:
our detection plus a cross-match; the STScI _segm maps are not used.

For each skycell (out_dir holds <name>_gpucat.parquet and <name>_maps.npz from
run_gpu_detect(..., save_maps=True)):
- segments of at least 200 px are deblended (photutils deblend_sources on the GPU's matched-filter
  image: 32 levels, contrast 0.005, exponential);
- a segment that splits keeps its row (level "parent", n_children >= 2); each part is a new row (level
  "child", parent_row = the parent's row); a segment that does not split stays one row ("single");
- children are measured on the data minus the GPU background (centroid, area, flux, peak, FWHM,
  ellipticity), with RA/Dec from the coadd WCS;
- n_stsci_seg: STScI sources whose pixel position falls in the segment (parents and singles: the
  segment map; children: the deblended map). A blend is n_stsci_seg >= 2.
Output: <name>_gpucat.parquet replaced by the det-2 catalogue (the det-1 one is kept as
<name>_gpucat_det1.parquet), <name>_segm.npz (seg, deblended), and the maps file is removed.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np

DET2 = {"version": "det-2", "base": "det-1 GPU detection (1.5 sigma, 5 px, box 128) with its segment map",
        "deblend": "photutils deblend_sources on the GPU matched-filter image, segments >= 200 px, 32 levels, "
                   "contrast 0.005, exponential", "min_area_px": 200, "n_levels": 32, "contrast": 0.005,
        "rows": "parent (split, kept) + child (linked by parent_row) + single", "blend": "n_stsci_seg >= 2 (real segment)"}


def deblend_cell(name: str, coadd: str, stsci_cat: str, out_dir: str, n_processes: int = 4) -> dict:
    import pandas as pd
    import pyarrow.parquet as pq
    from photutils.segmentation import SegmentationImage, SourceCatalog, deblend_sources
    from scipy import ndimage as ndi

    from .analysis import ab_mag, pixel_area_sr
    from .imaging import load_frame

    t0 = time.time()
    od = Path(out_dir)
    gpucat = od / f"{name}_gpucat.parquet"
    det1 = pd.read_parquet(gpucat)
    mp = np.load(od / f"{name}_maps.npz")
    seg, conv, bkg = mp["seg"], mp["conv"], mp["bkg"]
    frame = load_frame(coadd)
    data = frame.data
    nan = ~np.isfinite(data)
    sub = np.where(nan, 0.0, data - bkg).astype(np.float32)
    segm = SegmentationImage(seg)
    areas = segm.areas
    large = segm.labels[areas >= DET2["min_area_px"]]
    t1 = time.time()
    deb = deblend_sources(conv, segm, 5, labels=large,                    # parts >= 5 px, as detection n_levels=DET2["n_levels"],
                          contrast=DET2["contrast"], mode="exponential", relabel=True, n_processes=n_processes,
                          progress_bar=False)
    t_deb = time.time() - t1
    dl = deb.labels
    parent_of = ndi.maximum(seg, labels=deb.data, index=dl).astype(np.int64)     # parent segment of each part
    n_children = np.bincount(parent_of, minlength=int(seg.max()) + 1)
    split_parents = np.flatnonzero(n_children >= 2)
    child_labels = dl[np.isin(parent_of, split_parents)]
    rows = det1.copy()
    rows["level"] = np.where(n_children[np.arange(1, len(det1) + 1)] >= 2, "parent", "single")
    rows["n_children"] = np.where(rows["level"] == "parent", n_children[np.arange(1, len(det1) + 1)], 0)
    rows["parent_row"] = -1
    rows["seg_label"] = np.arange(1, len(det1) + 1)
    rows["deb_label"] = 0
    if len(child_labels):
        cat = SourceCatalog(sub, deb, convolved_data=conv, mask=nan)
        sel = np.isin(cat.labels, child_labels)
        c = cat[sel]
        x = np.asarray(c.x_centroid, float)
        y = np.asarray(c.y_centroid, float)
        ok = np.isfinite(x) & np.isfinite(y)
        ra, dec = frame.wcs(x[ok], y[ok])
        flux = np.asarray(c.segment_flux, float)[ok]
        lab = np.asarray(c.labels)[ok]
        par = parent_of[np.searchsorted(dl, lab)]
        ch = pd.DataFrame({"x": x[ok], "y": y[ok], "ra": np.asarray(ra), "dec": np.asarray(dec), "flux_mjy_sr_sum": flux,
                           "area": np.asarray(c.area.value if hasattr(c.area, "value") else c.area, float)[ok],
                           "peak": np.asarray(c.max_value, float)[ok],
                           "fwhm_px": np.asarray(c.fwhm.value if hasattr(c.fwhm, "value") else c.fwhm, float)[ok],
                           "ellipticity": np.asarray(c.ellipticity.value if hasattr(c.ellipticity, "value") else c.ellipticity,
                                                     float)[ok]})
        ch["mag_segment_ab"] = ab_mag(ch["flux_mjy_sr_sum"], pixel_area_sr(frame))
        ch["level"], ch["n_children"], ch["parent_row"] = "child", 0, par - 1
        ch["seg_label"], ch["deb_label"] = par, lab
        rows = pd.concat([rows, ch], ignore_index=True)
    # STScI sources per segment (real segment map)
    st = pq.read_table(stsci_cat, columns=["x_centroid", "y_centroid"]).to_pandas()
    xs, ys = np.round(st["x_centroid"].to_numpy()), np.round(st["y_centroid"].to_numpy())
    H, W = seg.shape
    inb = np.isfinite(xs) & np.isfinite(ys) & (xs >= 0) & (ys >= 0) & (xs < W) & (ys < H)
    xi, yi = xs[inb].astype(int), ys[inb].astype(int)
    per_seg = np.bincount(seg[yi, xi], minlength=int(seg.max()) + 1)
    per_deb = np.bincount(deb.data[yi, xi], minlength=int(deb.max_label) + 1)
    rows["n_stsci_seg"] = np.where(rows["level"] == "child", per_deb[rows["deb_label"].to_numpy()],
                                   per_seg[rows["seg_label"].to_numpy()])
    rows.loc[rows["seg_label"] == 0, "n_stsci_seg"] = 0
    det1.to_parquet(od / f"{name}_gpucat_det1.parquet")
    rows.to_parquet(gpucat)
    np.savez_compressed(od / f"{name}_segm.npz", seg=seg, deblended=deb.data.astype(np.int32))
    (od / f"{name}_maps.npz").unlink()
    return {"name": name, "segments": int(len(det1)), "large": int(len(large)), "split_parents": int(len(split_parents)),
            "children": int((rows["level"] == "child").sum()), "deblend_s": round(t_deb, 1),
            "total_s": round(time.time() - t0, 1)}
