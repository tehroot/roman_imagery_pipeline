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

# det-2.1 (owner decision 2026-12-14, from the contrast sweep): contrast 0.02 (det-2 was 0.005: 1:1 STScI share
# 85.7 -> 84.6 %, fragments inside large parents -58 %).
DET2 = {"version": "det-2.1", "base": "det-1 GPU detection (1.5 sigma, 5 px, box 128) with its segment map",
        "deblend": "photutils deblend_sources on the GPU matched-filter image, segments >= 200 px, 32 levels, "
                   "contrast 0.02, exponential", "min_area_px": 200, "n_levels": 32, "contrast": 0.02,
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
    if len(large) == 0:                     # nothing to deblend (small edge cells): the segment map as it is
        deb = segm.copy()
    else:
        deb = deblend_sources(conv, segm, 5, labels=large,                # parts >= 5 px, as detection n_levels=DET2["n_levels"],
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


SWEEP = {"contrasts": [0.005, 0.01, 0.02, 0.05], "large_parent_px": 2000, "match_arcsec": 0.2,
         "one_to_one": "STScI sources whose nearest leaf object (child or unsplit segment) is within 0.2\" and has "
                       "that STScI source as its own nearest (mutual nearest neighbours), / all STScI sources",
         "fragments": "children inside parents of >= 2000 px; unmatched = no STScI source within 0.2\""}


def sweep_cell(name: str, coadd: str, stsci_cat: str, maps_dir: str, n_processes: int = 2) -> dict:
    """Deblend one cell at each contrast of SWEEP (report only; det-2 is not changed)."""
    import astropy.units as u
    import pyarrow.parquet as pq
    from astropy.coordinates import SkyCoord
    from photutils.segmentation import SegmentationImage, SourceCatalog, deblend_sources
    from scipy import ndimage as ndi

    from .imaging import load_frame

    md = Path(maps_dir)
    mp = np.load(md / f"{name}_maps.npz")
    seg, conv, bkg = mp["seg"], mp["conv"], mp["bkg"]
    det1 = __import__("pandas").read_parquet(md / f"{name}_gpucat.parquet")
    frame = load_frame(coadd)
    nan = ~np.isfinite(frame.data)
    sub = np.where(nan, 0.0, frame.data - bkg).astype(np.float32)
    segm = SegmentationImage(seg)
    areas = segm.areas
    large = segm.labels[areas >= DET2["min_area_px"]]
    big = set(segm.labels[areas >= SWEEP["large_parent_px"]].tolist())
    st = pq.read_table(stsci_cat, columns=["ra", "dec"]).to_pandas()
    st = st[np.isfinite(st["ra"]) & np.isfinite(st["dec"])]
    S = SkyCoord(st["ra"].to_numpy() * u.deg, st["dec"].to_numpy() * u.deg)
    out = {}
    for c in SWEEP["contrasts"]:
        t = time.time()
        deb = deblend_sources(conv, segm, 5, labels=large, n_levels=DET2["n_levels"], contrast=c, mode="exponential",
                              relabel=True, n_processes=n_processes, progress_bar=False)
        dl = deb.labels
        parent_of = ndi.maximum(seg, labels=deb.data, index=dl).astype(np.int64)
        n_ch = np.bincount(parent_of, minlength=int(seg.max()) + 1)
        split = set(np.flatnonzero(n_ch >= 2).tolist())
        child_mask = np.isin(parent_of, list(split))
        cat = SourceCatalog(sub, deb, mask=nan)
        sel = np.isin(cat.labels, dl[child_mask])
        cx, cy = np.asarray(cat.x_centroid, float)[sel], np.asarray(cat.y_centroid, float)[sel]
        cpar = parent_of[np.searchsorted(dl, np.asarray(cat.labels)[sel])]
        okc = np.isfinite(cx) & np.isfinite(cy)
        cra, cdec = frame.wcs(cx[okc], cy[okc])
        single = ~np.isin(np.arange(1, len(det1) + 1), list(split))
        lra = np.concatenate([det1["ra"].to_numpy()[single], np.asarray(cra)])
        ldec = np.concatenate([det1["dec"].to_numpy()[single], np.asarray(cdec)])
        L = SkyCoord(lra * u.deg, ldec * u.deg)
        i_sl, d_sl, _ = S.match_to_catalog_sky(L)
        i_ls, d_ls, _ = L.match_to_catalog_sky(S)
        mutual = (d_sl.arcsec < SWEEP["match_arcsec"]) & (i_ls[i_sl] == np.arange(len(S)))
        n_single = int(single.sum())
        in_big = np.isin(cpar[okc], list(big))
        ch_match = d_ls.arcsec[n_single:] < SWEEP["match_arcsec"]
        out[str(c)] = {"one_to_one": int(mutual.sum()), "stsci": int(len(S)), "split_parents": len(split),
                       "children": int(child_mask.sum()), "children_in_large": int(in_big.sum()),
                       "children_in_large_unmatched": int((in_big & ~ch_match).sum()),
                       "large_parents": len(big), "seconds": round(time.time() - t, 1)}
    return {"name": name, "results": out}
