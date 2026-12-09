"""MAST search and product registration for Roman WFI.

The search uses astroquery MastMissions(mission="roman"). Results go into the
manifest. The download (fetch.py) reads the manifest; it does not search.

MAST facts (checked 2026-12-08):
- query_criteria returns at most `limit` rows (max 5000); page with `offset`.
- Commissioning programs (e.g. 1059, 1060, 1061) are excluded by default.
  Give the program IDs, or set program_category="COM".
- retrieve_product answers 302 to a presigned S3 URL that expires in 300 s.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import quote

import numpy as np
from astropy.table import Table

from .manifest import Manifest

log = logging.getLogger(__name__)

DOWNLOAD_URL = "https://mast.stsci.edu/search/roman/api/v0.1/retrieve_product?product_name="
PAGE = 5000

# Product suffixes that the pipeline uses. Other suffixes (previews, guide
# windows, reference files) can be added with `suffixes=` in register().
DEFAULT_SUFFIXES = {
    "detector": ("uncal", "cal", "cat", "segm", "wcs"),
    "skycell": ("coadd", "asn", "cat", "segm"),
}

_SKYCELL_RE = re.compile(r"_(\d{3}[mp]\d+x\d+y\d+)_")
_EXPOSURE_RE = re.compile(r"^r(\d{19})_(\d{4})_wfi(\d{2})_")


def product_url(uri: str) -> str:
    return DOWNLOAD_URL + quote(uri, safe="")


def _missions():
    from astroquery.mast import MastMissions

    return MastMissions(mission="roman")


def search(**criteria) -> Table:
    """Run a MAST search and page through all results."""
    m = _missions()
    n = int(m.query_criteria(count_only=True, **criteria))
    log.info("MAST search %s: %d datasets", criteria, n)
    pages = []
    for offset in range(0, n, PAGE):
        pages.append(m.query_criteria(limit=PAGE, offset=offset, **criteria))
    if not pages:
        return Table()
    from astropy.table import vstack

    return vstack(pages, metadata_conflicts="silent")


def _val(row, col):
    if col not in row.colnames:
        return None
    v = row[col]
    if np.ma.is_masked(v):
        return None
    if isinstance(v, (np.floating, float)):
        return float(v)
    if isinstance(v, (np.integer, int)):
        return int(v)
    return str(v)


def dataset_row(row) -> dict:
    name = str(row["fileSetName"])
    cat = _val(row, "dataset_category")
    sky = _SKYCELL_RE.search(name + "_")
    exp = _EXPOSURE_RE.match(name)
    meta = {c: _val(row, c) for c in row.colnames}
    return {
        "name": name,
        "category": cat,
        "program": _val(row, "program") and int(_val(row, "program")),
        "optical_element": _val(row, "optical_element"),
        "detector": _val(row, "detector") if cat == "detector" else None,
        "skycell": sky.group(1) if (cat == "skycell" and sky) else None,
        "visit_id": exp.group(1) if exp else None,
        "exposure": exp.group(2) if exp else None,
        "ra": _val(row, "ra"),
        "dec": _val(row, "dec"),
        "exposure_time": _val(row, "exposure_time"),
        "start_time": _val(row, "exposure_start_time") or _val(row, "visit_start_time"),
        "s_region": _val(row, "s_region"),
        "meta_json": json.dumps(meta, default=str),
    }


def _suffix(filename: str) -> str:
    stem = filename.rsplit(".", 1)[0]
    return stem.rsplit("_", 1)[-1]


def register(man: Manifest, datasets: Table, suffixes: dict | None = None,
             batch_size: int = 500) -> dict:
    """Write datasets and their wanted product files into the manifest."""
    suffixes = suffixes or DEFAULT_SUFFIXES
    m = _missions()
    counts = {"datasets": 0, "files": 0}
    with man.tx():
        for row in datasets:
            man.upsert_dataset(dataset_row(row))
            counts["datasets"] += 1
    for start in range(0, len(datasets), batch_size):
        chunk = datasets[start:start + batch_size]
        cats = {str(r["fileSetName"]): str(r["dataset_category"]) for r in chunk}
        prods = m.get_product_list(chunk)
        with man.tx():
            for p in prods:
                ds = str(p["dataset"])
                fn = str(p["filename"])
                sfx = _suffix(fn)
                if p["category"] == "REFERENCE" or sfx not in suffixes.get(cats.get(ds, ""), ()):
                    continue
                man.upsert_file({
                    "filename": fn, "dataset": ds, "uri": str(p["uri"]), "suffix": sfx,
                    "category": str(p["category"]), "size": int(p["size"]),
                })
                counts["files"] += 1
        log.info("registered products for %d/%d datasets", min(start + batch_size, len(datasets)),
                 len(datasets))
    return counts
