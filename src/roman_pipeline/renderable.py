"""Where a skybox render can work: L3 skycells per (program, skycell), per filter.

Status per filter, best first:
  local       a _coadd file is on tank (status done): renders at once
  registered  the dataset is in the manifest, the _coadd is not downloaded
  mast        known only from the MAST inventory (table `inventory`, `rp inventory`)
A skybox request with fetch=true downloads "registered" and "mast" skycells
(limit per request: 60 files, 25 GB).
"""

from __future__ import annotations

import json

import math
import time
from datetime import datetime, timezone

from .manifest import Manifest
from .skybox import parse_s_region

RANK = {"local": 3, "registered": 2, "mast": 1}


def _in_cone(ra, dec, c_ra, c_dec, radius_deg) -> bool:
    d = math.degrees(math.acos(max(-1.0, min(1.0,
        math.sin(math.radians(dec)) * math.sin(math.radians(c_dec))
        + math.cos(math.radians(dec)) * math.cos(math.radians(c_dec)) * math.cos(math.radians(ra - c_ra))))))
    return d <= radius_deg


def renderable(man: Manifest, filters: list[str] | None = None, cone: tuple[float, float, float] | None = None,
               include_mast: bool = True) -> dict:
    t0 = time.time()
    where, params = "", []
    if cone:
        ra, dec, r = cone
        where = " AND d.dec BETWEEN ? AND ?"
        params = [dec - r - 0.1, dec + r + 0.1]
    rows = man.db.execute(
        "SELECT d.name, d.program, d.skycell, upper(d.optical_element) f, d.ra, d.dec, d.s_region, d.exposure_time, "
        "max(CASE WHEN fl.status='done' THEN 1 ELSE 0 END) local "
        "FROM datasets d LEFT JOIN files fl ON fl.dataset=d.name AND fl.suffix='coadd' "
        "WHERE d.category='skycell' AND d.skycell IS NOT NULL" + where + " GROUP BY d.name", params).fetchall()
    src = [(r["program"], r["skycell"], r["f"], r["ra"], r["dec"], r["s_region"], r["exposure_time"],
            "local" if r["local"] else "registered") for r in rows]
    inv_time = None
    if include_mast:
        irows = man.db.execute(
            "SELECT program, skycell, upper(optical_element) f, ra, dec, s_region, exposure_time FROM inventory d "
            "WHERE skycell IS NOT NULL" + where, params).fetchall()
        src += [(r["program"], r["skycell"], r["f"], r["ra"], r["dec"], r["s_region"], r["exposure_time"], "mast")
                for r in irows]
        t = man.db.execute("SELECT min(refreshed_at), max(refreshed_at) FROM inventory_runs").fetchone()
        inv_time = [datetime.fromtimestamp(x, timezone.utc).isoformat() if x else None for x in t]
    cells: dict[tuple, dict] = {}
    for prog, sky, f, ra, dec, sreg, et, status in src:
        if ra is None or dec is None:
            continue
        if cone and not _in_cone(ra, dec, *cone):
            continue
        e = cells.setdefault((prog, sky), {"skycell": sky, "program": prog, "ra": ra, "dec": dec, "s_region": sreg,
                                           "filters": {}, "exptime": {}, "_depth": -1.0})
        old = e["filters"].get(f)
        if old is None or RANK[status] > RANK[old]:
            e["filters"][f] = status
        e["exptime"][f] = max(e["exptime"].get(f, 0.0), et or 0.0)
        if (et or 0.0) > e["_depth"]:  # footprint and centre from the deepest dataset
            e["_depth"], e["ra"], e["dec"], e["s_region"] = et or 0.0, ra, dec, sreg
    req = [f.upper() for f in filters] if filters else None
    out = []
    for e in cells.values():
        poly = parse_s_region(e.pop("s_region"))
        e.pop("_depth")
        e["s_region"] = poly.round(6).tolist() if poly is not None else None
        if req:
            st = [e["filters"].get(f) for f in req]
            e["ready"] = all(s == "local" for s in st)          # renders now, no download
            e["renderable"] = all(s is not None for s in st)    # renders with fetch=true
        out.append(e)
    from .objects import top_objects

    tops = top_objects(man, sorted({e["skycell"] for e in out}))
    for e in out:
        e["objects"] = tops.get(e["skycell"], [])
    out.sort(key=lambda e: (e["program"], e["skycell"]))
    return {"generated": datetime.now(timezone.utc).isoformat(), "inventory_refreshed": inv_time,
            "filters_requested": req, "cone": list(cone) if cone else None, "count": len(out),
            "seconds": round(time.time() - t0, 3), "skycells": out}


def data_version(man: Manifest) -> str:
    """Fingerprint of everything renderable() reads: local coadds, skycell datasets, inventory runs and
    the object index. Equal fingerprints give equal results (the server cache and the published
    catalog use it)."""
    q = man.db.execute
    parts = [
        q("SELECT count(*), max(fetched_at) FROM files WHERE suffix='coadd' AND status='done'").fetchone(),
        q("SELECT count(*) FROM datasets WHERE category='skycell'").fetchone(),
        q("SELECT count(*), max(refreshed_at) FROM inventory_runs").fetchone(),
    ]
    try:
        parts.append(q("SELECT value FROM objects_meta WHERE key='associated_at'").fetchone())
    except Exception:  # noqa: BLE001 - objects not built yet
        parts.append(None)
    return json.dumps([tuple(p) if p else None for p in parts])
