"""Build the data files for the JWST + Roman sky map.

Run from the project root:

    uv run --with mocpy --with shapely python -I skymap/build_footprints.py

Outputs (skymap/app/public/data/):
    roman_visits.json   one entry per Roman visit, with its hull outline (convex hull of all detectors)
    roman_rings.json    the detector outlines of each Roman visit, by visit id (the app loads it on a deep zoom)
    jwst_visits.json    JWST visit footprints: all since 2026-09-01, plus all-time
                        visits near Roman fields
    overlaps.json       Roman x JWST visit pairs that intersect, with area
    schedule.json       JWST weekly schedule with resolved coordinates
    roman_moc.json, jwst_moc.json, overlap_moc.json   HEALPix coverage (MOC)
    depth_moc.json      revisit depth: one MOC per visit-count band, Roman and JWST
    jwst_groups.json    JWST visits grouped by program and area (one union outline per group),
                        for all visits and for the visits since 2026-09-01
    meta.json           build time, counts, sources, latest exposures
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import warnings
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

warnings.filterwarnings("ignore")

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import jwst_schedule

OUT = HERE / "app" / "public" / "data"
CACHE = HERE / ".cache"
JWST_RECENT_START = "2026-09-01"
ROMAN_SKY_TYPES = {"WFI_IMAGE", "WFI_SPECTRAL"}
MOC_DEPTH = 12  # HEALPix order 12: cell size about 0.86 arcmin
# Revisit depth: visits per cell, in fixed bands (inclusive; None: no upper end). Roman cells of order 11
# (about 1.7 arcmin) keep the file small over 235 deg2; JWST detectors are smaller than that, so order 12.
DEPTH_BANDS = [(1, 1), (2, 5), (6, 20), (21, 100), (101, None)]
DEPTH_ORDER = {"roman": 11, "jwst": 12}
GROUP_LINK_DEG = 1.0  # visits of one program join a group when their centres are within this distance (single link)
GROUP_SIMPLIFY_DEG = 0.5 / 3600

ROMAN_COLS = ["fileSetName", "program", "program_title", "exposure_type", "optical_element",
              "exposure_start_time", "exposure_time", "s_region", "visit_id"]
JWST_COLS = ["fileSetName", "program", "observtn", "visit", "targprop", "instrume",
             "opticalElements", "exp_type", "date_obs", "effexptm", "s_region", "title", "access"]


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ---------------------------------------------------------------- geometry

def parse_sregion(s: str) -> list[list[tuple[float, float]]]:
    """Parse an STC-S region string into a list of polygons [(ra, dec), ...]."""
    polys = []
    s = str(s)
    for m in re.finditer(r"POLYGON\s+(?:[A-Z]+\s+)?([-\d.\se+]+)", s, re.IGNORECASE):
        v = [float(x) for x in m.group(1).split()]
        pts = list(zip(v[0::2], v[1::2]))
        if len(pts) >= 3:
            polys.append(pts)
    for m in re.finditer(r"CIRCLE\s+(?:[A-Z]+\s+)?([-\d.e+]+)\s+([-\d.e+]+)\s+([-\d.e+]+)", s, re.IGNORECASE):
        ra, dec, r = map(float, m.groups())
        pts = []
        for k in range(16):
            a = 2 * math.pi * k / 16
            pts.append((ra + r * math.sin(a) / max(math.cos(math.radians(dec)), 1e-6), dec + r * math.cos(a)))
        polys.append(pts)
    return polys


def unit(ra, dec):
    ra, dec = np.radians(ra), np.radians(dec)
    return np.stack([np.cos(dec) * np.cos(ra), np.cos(dec) * np.sin(ra), np.sin(dec)], -1)


def mean_center(points: list[tuple[float, float]]) -> tuple[float, float]:
    p = np.array(points)
    v = unit(p[:, 0], p[:, 1]).mean(0)
    v /= np.linalg.norm(v)
    return math.degrees(math.atan2(v[1], v[0])) % 360, math.degrees(math.asin(v[2]))


class Tan:
    """Gnomonic projection about (ra0, dec0); x, y in degrees."""

    def __init__(self, ra0, dec0):
        self.ra0, self.dec0 = math.radians(ra0), math.radians(dec0)

    def fwd(self, pts):
        p = np.radians(np.asarray(pts, float))
        ra, dec = p[:, 0], p[:, 1]
        cosc = math.sin(self.dec0) * np.sin(dec) + math.cos(self.dec0) * np.cos(dec) * np.cos(ra - self.ra0)
        x = np.cos(dec) * np.sin(ra - self.ra0) / cosc
        y = (math.cos(self.dec0) * np.sin(dec) - math.sin(self.dec0) * np.cos(dec) * np.cos(ra - self.ra0)) / cosc
        return np.degrees(np.stack([x, y], -1))

    def inv(self, xy):
        xy = np.radians(np.asarray(xy, float))
        x, y = xy[:, 0], xy[:, 1]
        rho = np.hypot(x, y)
        c = np.arctan(rho)
        with np.errstate(invalid="ignore", divide="ignore"):
            dec = np.arcsin(np.cos(c) * math.sin(self.dec0) + np.where(rho > 0, y * np.sin(c) * math.cos(self.dec0) / rho, 0))
            ra = self.ra0 + np.arctan2(x * np.sin(c), rho * math.cos(self.dec0) * np.cos(c) - y * math.sin(self.dec0) * np.sin(c))
        return np.stack([np.degrees(ra) % 360, np.degrees(dec)], -1)


def union_footprint(polys, simplify_deg=2.0 / 3600):
    """Union of sky polygons. Returns (center, rings[[ra,dec]...], area_deg2, shapely geom, Tan)."""
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    allpts = [p for poly in polys for p in poly]
    c = mean_center(allpts)
    tan = Tan(*c)
    shapes = []
    for poly in polys:
        xy = tan.fwd(poly)
        g = Polygon(xy)
        if not g.is_valid:
            g = g.buffer(0)
        if g.area > 0:
            shapes.append(g)
    if not shapes:
        return None
    u = unary_union(shapes).simplify(simplify_deg, preserve_topology=True)
    geoms = [u] if u.geom_type == "Polygon" else [g for g in getattr(u, "geoms", []) if g.geom_type == "Polygon"]
    rings = []
    for g in geoms:
        sky = tan.inv(np.array(g.exterior.coords)[:-1])
        rings.append([[round(float(a), 5), round(float(b), 5)] for a, b in sky])
    return c, rings, u.area, u, tan


def sep_deg(a, b):
    va, vb = unit(*a), unit(*b)
    return math.degrees(math.acos(max(-1.0, min(1.0, float(np.dot(va, vb))))))


# ---------------------------------------------------------------- Roman

def roman_query_detector(det: str, since: str | None) -> list[dict]:
    from astroquery.mast import MastMissions

    m = MastMissions(mission="roman")
    crit = {"dataset_category": "detector", "detector": det}
    if since:
        crit["exposure_start_time"] = f">{since}"
    for attempt in range(3):
        try:
            t = m.query_criteria(select_cols=ROMAN_COLS, limit=200000, **crit)
            break
        except Exception as e:  # noqa: BLE001  any MAST or network failure: log and retry
            log(f"roman {det} attempt {attempt + 1} failed: {e!r:.120}")
            time.sleep(10)
    else:
        raise RuntimeError(f"roman query {det} failed")
    rows = []
    for r in t:
        rows.append({k: (r[k].item() if hasattr(r[k], "item") else str(r[k])) for k in t.colnames if k in ROMAN_COLS})
    return rows


def roman_rows(refresh: bool) -> list[dict]:
    """All Roman detector-level rows; cached per detector, incremental by start time."""
    CACHE.mkdir(parents=True, exist_ok=True)
    dets = [f"WFI{i:02d}" for i in range(1, 19)]

    def one(det):
        f = CACHE / f"roman_{det}.json"
        old = json.loads(f.read_text()) if f.exists() else []
        since = None
        if old and not refresh:
            since = max(r["exposure_start_time"] for r in old)
        new = roman_query_detector(det, since)
        seen = {r["fileSetName"] for r in old}
        merged = old + [r for r in new if r["fileSetName"] not in seen]
        f.write_text(json.dumps(merged))
        log(f"roman {det}: {len(old)} cached + {len(merged) - len(old)} new")
        return merged

    with ThreadPoolExecutor(6) as ex:
        out = [r for rows in ex.map(one, dets) for r in rows]
    return out


def roman_visits(rows: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for r in rows:
        if r["exposure_type"] not in ROMAN_SKY_TYPES:
            continue
        vid = r.get("visit_id") or r["fileSetName"][:20]
        groups[str(vid)].append(r)
    visits = []
    for vid, rs in groups.items():
        polys = [p for r in rs for p in parse_sregion(r["s_region"])]
        if not polys:
            continue
        u = union_footprint(polys, simplify_deg=3.0 / 3600)
        if u is None:
            continue
        c, rings, area, _, _ = u
        times = sorted(str(r["exposure_start_time"]) for r in rs)
        exps = {r["fileSetName"][:25] for r in rs}
        visits.append({
            "id": vid if vid.startswith("r") else f"r{vid}",
            "program": int(rs[0]["program"]),
            "title": str(rs[0]["program_title"]).encode("latin-1", "ignore").decode("utf-8", "ignore").strip(),
            "filters": sorted({str(r["optical_element"]) for r in rs}),
            "types": sorted({str(r["exposure_type"]) for r in rs}),
            "t0": times[0][:19] + "Z", "t1": times[-1][:19] + "Z",
            "n_exp": len(exps), "n_det": len(rs),
            "area_deg2": round(area, 4),
            "ra": round(c[0], 5), "dec": round(c[1], 5),
            "rings": rings,
            "_polys": polys,
        })
    visits.sort(key=lambda v: v["t0"])
    return visits


# ---------------------------------------------------------------- JWST

def jwst_rows_recent() -> list[dict]:
    from astroquery.mast import MastMissions

    m = MastMissions(mission="jwst")
    t = m.query_criteria(date_obs=f">={JWST_RECENT_START}", select_cols=JWST_COLS, limit=200000)
    return [{k: (r[k].item() if hasattr(r[k], "item") else str(r[k])) for k in t.colnames} for r in t]


def jwst_rows_near(points: list[tuple[float, float]]) -> list[dict]:
    """All-time JWST exposures within 30 arcmin of each point (the API maximum)."""
    import astropy.units as u
    from astropy.coordinates import SkyCoord
    from astroquery.mast import MastMissions

    def one(pt):
        m = MastMissions(mission="jwst")
        for attempt in range(3):
            try:
                t = m.query_region(SkyCoord(pt[0], pt[1], unit="deg"), radius=30 * u.arcmin,
                                   select_cols=JWST_COLS, limit=100000)
                return [{k: (r[k].item() if hasattr(r[k], "item") else str(r[k])) for k in t.colnames} for r in t]
            except Exception as e:  # noqa: BLE001  astroquery raises plain exceptions for "no results"
                if "no results" in repr(e).lower():
                    return []
                time.sleep(5)
        log(f"jwst near {pt} failed")
        return []

    rows = []
    with ThreadPoolExecutor(6) as ex:
        for i, rs in enumerate(ex.map(one, points)):
            rows.extend(rs)
    return rows


def jwst_visits(rows: list[dict], recent_ids: set[str]) -> list[dict]:
    groups = defaultdict(list)
    seen = set()
    for r in rows:
        if r["fileSetName"] in seen:
            continue
        seen.add(r["fileSetName"])
        if not r.get("s_region") or str(r["s_region"]).strip() in ("", "--", "None"):
            continue
        vid = f"jw{int(r['program']):05d}{int(r['observtn']):03d}{int(r['visit']):03d}"
        groups[vid].append(r)
    visits = []
    for vid, rs in groups.items():
        polys = [p for r in rs for p in parse_sregion(r["s_region"])]
        if not polys:
            continue
        # A visit can hold widely separated parallel fields; union per 1-degree cluster.
        u = union_footprint(polys, simplify_deg=1.0 / 3600)
        if u is None:
            continue
        c, rings, area, _, _ = u
        times = sorted(str(r["date_obs"]) for r in rs)
        visits.append({
            "id": vid, "program": int(rs[0]["program"]),
            "observation": int(rs[0]["observtn"]), "visit": int(rs[0]["visit"]),
            "target": str(rs[0]["targprop"]),
            "title": str(rs[0].get("title", "")),
            "instruments": sorted({str(r["instrume"]) for r in rs}),
            "filters": sorted({str(r["opticalElements"]) for r in rs if r.get("opticalElements")})[:12],
            "t0": times[0][:19] + "Z", "t1": times[-1][:19] + "Z",
            "n_exp": len(rs), "area_deg2": round(area, 5),
            "ra": round(c[0], 5), "dec": round(c[1], 5),
            "recent": vid in recent_ids,
            "rings": rings, "_polys": polys,
        })
    visits.sort(key=lambda v: v["t0"])
    return visits


# ---------------------------------------------------------------- overlap

def overlaps(roman: list[dict], jwst: list[dict]) -> tuple[list[dict], dict]:
    """Roman x JWST visit intersections.

    Roman visits are grouped into 1-degree field clusters. Each cluster uses one
    tangent plane; each nearby JWST visit is projected and merged one time per
    cluster; an STRtree selects the candidate pairs.

    Returns (regions, stats). A region is the part of one JWST visit that any
    Roman visit of one cluster covers, with the Roman visits that cover it.
    Many Roman visits repeat the same fields, so one region can stand for
    hundreds of visit pairs.
    """
    from shapely import STRtree
    from shapely.geometry import Polygon
    from shapely.ops import unary_union

    stats = {"pairs": 0, "roman_visits": set(), "jwst_visits": set(),
             "groups": defaultdict(lambda: {"pairs": 0, "roman": set(), "jwst": set(), "targets": set(),
                                            "t_roman": [], "t_jwst": []})}
    regions: list[dict] = []
    if not jwst:
        return regions, stats
    jc = np.array([unit(v["ra"], v["dec"]) for v in jwst])
    clusters = defaultdict(list)
    for rv in roman:
        key = (round(rv["dec"]), round(rv["ra"] * math.cos(math.radians(rv["dec"]))))
        clusters[key].append(rv)
    for members in clusters.values():
        cen = mean_center([(v["ra"], v["dec"]) for v in members])
        rad = max(sep_deg(cen, (v["ra"], v["dec"])) for v in members)
        d = np.degrees(np.arccos(np.clip(jc @ unit(*cen), -1, 1)))
        cand = np.nonzero(d < rad + 1.5)[0]
        if not len(cand):
            continue
        tan = Tan(*cen)

        def geom(polys, tan=tan):  # bind this cluster's projection explicitly
            gs = [Polygon(tan.fwd(p)).buffer(0) for p in polys]
            gs = [g for g in gs if not g.is_empty]
            return unary_union(gs) if gs else None

        jgeoms, jidx = [], []
        for j in cand:
            g = geom(jwst[j]["_polys"])
            if g is not None:
                jgeoms.append(g)
                jidx.append(j)
        if not jgeoms:
            continue
        tree = STRtree(jgeoms)
        hits = defaultdict(lambda: {"geoms": [], "roman": []})
        for rv in members:
            rg = geom(rv["_polys"])
            if rg is None:
                continue
            for k in tree.query(rg, predicate="intersects"):
                inter = rg.intersection(jgeoms[k])
                if inter.is_empty or inter.area <= 0:
                    continue
                jv = jwst[jidx[k]]
                h = hits[k]
                h["geoms"].append(inter)
                h["roman"].append(rv)
                stats["pairs"] += 1
                stats["roman_visits"].add(rv["id"])
                stats["jwst_visits"].add(jv["id"])
                gk = (rv["program"], jv["program"])
                gr = stats["groups"][gk]
                gr["pairs"] += 1
                gr["roman"].add(rv["id"])
                gr["jwst"].add(jv["id"])
                gr["targets"].add(jv["target"])
                gr["t_roman"].append(rv["t0"])
                gr["t_jwst"].append(jv["t0"])
        for k, h in hits.items():
            jv = jwst[jidx[k]]
            u = unary_union(h["geoms"]).simplify(1.0 / 3600, preserve_topology=True)
            geoms = [u] if u.geom_type == "Polygon" else [g for g in getattr(u, "geoms", []) if g.geom_type == "Polygon"]
            rings = []
            for g in geoms:
                sky = tan.inv(np.array(g.exterior.coords)[:-1])
                rings.append([[round(float(a), 5), round(float(b), 5)] for a, b in sky])
            c = tan.inv(np.array([[u.centroid.x, u.centroid.y]]))[0]
            rts = sorted(r["t0"] for r in h["roman"])
            regions.append({
                "id": f"{jv['id']}@{round(cen[0], 1)}{round(cen[1], 1):+}",
                "jwst": jv["id"], "jwst_program": jv["program"], "jwst_target": jv["target"],
                "jwst_instruments": jv["instruments"], "jwst_t0": jv["t0"],
                "roman_programs": sorted({r["program"] for r in h["roman"]}),
                "roman_visits": len({r["id"] for r in h["roman"]}),
                "roman_example": max(h["roman"], key=lambda r: r["t0"])["id"],
                "roman_filters": sorted({f for r in h["roman"] for f in r["filters"]}),
                "roman_t0": rts[0], "roman_t1": rts[-1],
                "area_arcmin2": round(u.area * 3600, 3),
                "ra": round(float(c[0]), 5), "dec": round(float(c[1]), 5),
                "rings": rings,
            })
    regions.sort(key=lambda r: -r["area_arcmin2"])
    return regions, stats


def moc_json(polys_list: list[list[tuple[float, float]]]):
    from astropy.coordinates import SkyCoord
    from mocpy import MOC

    mocs = []
    for poly in polys_list:
        p = np.array(poly)
        try:
            mocs.append(MOC.from_polygon_skycoord(SkyCoord(p[:, 0], p[:, 1], unit="deg"), max_depth=MOC_DEPTH))
        except Exception:  # noqa: BLE001, S112  a degenerate polygon (self-crossing, too small): skip it
            continue
    if not mocs:
        return None, 0.0
    moc = mocs[0]
    # union in batches to keep it fast
    while len(mocs) > 1:
        nxt = []
        for i in range(0, len(mocs), 64):
            m0 = mocs[i]
            if len(mocs[i + 1:i + 64]):
                m0 = m0.union(*mocs[i + 1:i + 64])
            nxt.append(m0)
        mocs = nxt
    moc = mocs[0]
    return moc, moc.sky_fraction * 41252.96


def moc_to_aladin_json(moc) -> dict:
    s = moc.serialize(format="json")
    return s if isinstance(s, dict) else json.loads(s)


def depth_mocs(visits: list[dict], order: int) -> dict:
    """Visits per HEALPix cell (each visit counts once per cell, over the union of its rings), as one MOC per band."""
    from astropy.coordinates import SkyCoord
    from mocpy import MOC

    cells = []
    for v in visits:
        mine = []
        for ring in v["rings"]:
            p = np.array(ring)
            try:
                mine.append(MOC.from_polygon_skycoord(SkyCoord(p[:, 0], p[:, 1], unit="deg"), max_depth=order).flatten())
            except Exception:  # noqa: BLE001, S112  a degenerate polygon: skip it, as moc_json does
                continue
        if mine:
            cells.append(np.unique(np.concatenate(mine)))
    if not cells:
        return {"order": order, "cells": 0, "max": 0, "bands": []}
    ipix, count = np.unique(np.concatenate(cells), return_counts=True)
    bands = []
    for lo, hi in DEPTH_BANDS:
        sel = ipix[(count >= lo) & (count <= (hi if hi is not None else count.max()))]
        moc = MOC.from_healpix_cells(sel.astype(np.uint64), np.full(len(sel), order, dtype=np.uint8), max_depth=order) if len(sel) else None
        bands.append({"min": lo, "max": hi, "cells": int(len(sel)), "moc": moc_to_aladin_json(moc) if moc is not None else {}})
    return {"order": order, "cells": int(len(ipix)), "max": int(count.max()), "bands": bands}


def write_depth(rv: list[dict], jv: list[dict]) -> dict:
    out = {"generated": datetime.now(UTC).isoformat()[:19] + "Z", "rule": "visits whose outline covers the cell"}
    for name, vs in (("roman", rv), ("jwst", jv)):
        t = time.time()
        out[name] = depth_mocs(vs, DEPTH_ORDER[name])
        log(f"depth {name}: {out[name]['cells']} cells, max {out[name]['max']} visits, {time.time() - t:.1f} s")
    (OUT / "depth_moc.json").write_text(json.dumps(out, separators=(",", ":")))
    return out


def jwst_groups(visits: list[dict]) -> list[dict]:
    """One group per program and area: the visits of a program whose centres link within GROUP_LINK_DEG.
    Each group has the union of its visit rings (holes dropped), the time span, and its visit ids, newest first."""
    by_prog = defaultdict(list)
    for v in visits:
        by_prog[v["program"]].append(v)
    out = []
    for prog, vs in sorted(by_prog.items()):
        parent = list(range(len(vs)))

        def find(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        xyz = unit(np.array([v["ra"] for v in vs]), np.array([v["dec"] for v in vs]))
        cos_link = math.cos(math.radians(GROUP_LINK_DEG))
        for i in range(len(vs)):
            for j in np.nonzero(xyz[i + 1:] @ xyz[i] >= cos_link)[0]:
                parent[find(i)] = find(i + 1 + int(j))
        clusters = defaultdict(list)
        for i, v in enumerate(vs):
            clusters[find(i)].append(v)
        for k, members in enumerate(sorted(clusters.values(), key=lambda m: min(v["t0"] for v in m))):
            u = union_footprint([ring for v in members for ring in v["rings"]], simplify_deg=GROUP_SIMPLIFY_DEG)
            if u is None:
                continue
            (ra, dec), rings, *_ = u
            members.sort(key=lambda v: v["t1"], reverse=True)
            t1 = members[0]["t1"]
            out.append({
                "id": f"{prog}-{k + 1}",
                "program": prog,
                "title": members[0]["title"],
                "n": len(members),
                "t0": min(v["t0"] for v in members),
                "t1": t1,
                "year": int(t1[:4]),
                "recent": any(v["recent"] for v in members),
                "instruments": sorted({i for v in members for i in v["instruments"]}),
                "targets": [t for t, _ in Counter(v["target"] for v in members).most_common(3)],
                "ra": round(ra, 5),
                "dec": round(dec, 5),
                "visits": [v["id"] for v in members],
                "rings": rings,
            })
    out.sort(key=lambda g: g["t1"])  # oldest first: the draw order puts the newest on top
    return out


def visit_hull(v: dict) -> list[list[float]]:
    """Convex hull of all detector outlines of a visit, in the tangent plane at the visit centre."""
    from shapely.geometry import MultiPoint

    tan = Tan(v["ra"], v["dec"])
    pts = tan.fwd([p for r in v["rings"] for p in r])
    h = MultiPoint([tuple(p) for p in pts]).convex_hull
    if h.geom_type != "Polygon":
        return v["rings"][0]
    sky = tan.inv(np.array(h.exterior.coords)[:-1])
    return [[round(float(a), 5), round(float(b), 5)] for a, b in sky]


def write_roman(rv: list[dict]) -> None:
    """roman_visits.json without the detector outlines (a hull each), and roman_rings.json with them. The first file
    is about 0.5 MB gzip instead of 2.9 MB; the app needs the detector outlines only below 1.5 degrees."""
    light = [{**{k: x for k, x in v.items() if k != "rings"}, "hull": visit_hull(v)} for v in strip(rv)]
    (OUT / "roman_visits.json").write_text(json.dumps(light, separators=(",", ":")))
    (OUT / "roman_rings.json").write_text(json.dumps({v["id"]: v["rings"] for v in rv}, separators=(",", ":")))
    log(f"roman: {len(light)} visits; roman_visits.json {(OUT / 'roman_visits.json').stat().st_size / 1e6:.1f} MB, "
        f"roman_rings.json {(OUT / 'roman_rings.json').stat().st_size / 1e6:.1f} MB")


def read_roman() -> list[dict]:
    """The Roman visits with their detector outlines, from the output files (the split or the older single file)."""
    rv = json.loads((OUT / "roman_visits.json").read_text())
    rings_file = OUT / "roman_rings.json"
    if rv and "rings" not in rv[0] and rings_file.exists():
        rings = json.loads(rings_file.read_text())
        rv = [{**v, "rings": rings[v["id"]]} for v in rv if v["id"] in rings]
    return rv


def write_jwst_groups(jv: list[dict]) -> dict:
    t = time.time()
    out = {"generated": datetime.now(UTC).isoformat()[:19] + "Z", "link_deg": GROUP_LINK_DEG,
           "all": jwst_groups(jv), "recent": jwst_groups([v for v in jv if v["recent"]])}
    (OUT / "jwst_groups.json").write_text(json.dumps(out, separators=(",", ":")))
    nr = sum(len(g["rings"]) for g in out["all"])
    log(f"jwst groups: {len(out['all'])} all ({nr} rings), {len(out['recent'])} recent, {time.time() - t:.1f} s")
    return out


# ---------------------------------------------------------------- main

def strip(vs):
    return [{k: v for k, v in x.items() if not k.startswith("_")} for x in vs]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="re-query all Roman rows, not only new ones")
    ap.add_argument("--no-horizons", action="store_true")
    ap.add_argument("--reuse-jwst", action="store_true", help="reuse the cached all-time JWST rows near Roman fields")
    ap.add_argument("--depth-only", action="store_true", help="only depth_moc.json, from the visit files already in the output")
    ap.add_argument("--groups-only", action="store_true", help="only jwst_groups.json, from the visit file already in the output")
    ap.add_argument("--roman-split-only", action="store_true",
                    help="only roman_visits.json (hulls) and roman_rings.json, from the Roman files already in the output")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if args.depth_only:
        write_depth(read_roman(), json.loads((OUT / "jwst_visits.json").read_text()))
        return
    if args.roman_split_only:
        write_roman(read_roman())
        return
    if args.groups_only:
        write_jwst_groups(json.loads((OUT / "jwst_visits.json").read_text()))
        return

    log("JWST schedule")
    sched = jwst_schedule.build_schedule(CACHE, n_weeks=2, use_horizons=not args.no_horizons)
    (OUT / "schedule.json").write_text(json.dumps(sched))

    log("Roman rows")
    rrows = roman_rows(args.refresh)
    log(f"Roman rows: {len(rrows)}")
    rv = roman_visits(rrows)
    log(f"Roman sky visits: {len(rv)}")
    latest = max(rrows, key=lambda r: str(r["exposure_start_time"]))

    log("JWST recent rows")
    jr = jwst_rows_recent()
    (CACHE / "jwst_recent.json").write_text(json.dumps(jr))
    log(f"JWST rows since {JWST_RECENT_START}: {len(jr)}")
    recent_ids = {f"jw{int(r['program']):05d}{int(r['observtn']):03d}{int(r['visit']):03d}" for r in jr}

    # query points: Roman visit centers, de-duplicated on a 0.4 deg grid
    pts = {}
    for v in rv:
        key = (round(v["dec"] / 0.4), round(v["ra"] * math.cos(math.radians(v["dec"])) / 0.4))
        pts.setdefault(key, (v["ra"], v["dec"]))
    log(f"JWST near-Roman queries: {len(pts)}")
    near_cache = CACHE / "jwst_near.json"
    if args.reuse_jwst and near_cache.exists():
        jn = json.loads(near_cache.read_text())
    else:
        jn = jwst_rows_near(list(pts.values()))
        near_cache.write_text(json.dumps(jn))
    log(f"JWST rows near Roman fields (all time): {len(jn)}")
    jv = jwst_visits(jr + jn, recent_ids)
    log(f"JWST visits: {len(jv)}")

    log("overlaps")
    ov, st = overlaps(rv, jv)
    log(f"overlapping visit pairs: {st['pairs']}; regions: {len(ov)}")

    log("MOCs")
    rmoc, rarea = moc_json([r for v in rv for r in v["rings"]])
    jmoc, jarea = moc_json([r for v in jv for r in v["rings"]])
    omoc = rmoc.intersection(jmoc) if (rmoc is not None and jmoc is not None) else None
    oarea = omoc.sky_fraction * 41252.96 if omoc is not None else 0.0
    for name, moc in (("roman_moc", rmoc), ("jwst_moc", jmoc), ("overlap_moc", omoc)):
        (OUT / f"{name}.json").write_text(json.dumps(moc_to_aladin_json(moc) if moc is not None else {}))
    write_depth(rv, jv)
    write_jwst_groups(jv)

    write_roman(rv)
    (OUT / "jwst_visits.json").write_text(json.dumps(strip(jv)))
    (OUT / "overlaps.json").write_text(json.dumps(ov))

    groups = []
    titles = {v["program"]: v["title"] for v in rv}
    for (rp, jp), g in st["groups"].items():
        groups.append({"roman_program": rp, "roman_title": titles.get(rp, ""), "jwst_program": jp,
                       "jwst_targets": sorted(g["targets"])[:12], "pairs": g["pairs"],
                       "roman_visits": len(g["roman"]), "jwst_visits": len(g["jwst"]),
                       "roman_dates": [min(g["t_roman"]), max(g["t_roman"])],
                       "jwst_dates": [min(g["t_jwst"]), max(g["t_jwst"])]})
    groups.sort(key=lambda g: (-g["roman_visits"], -g["jwst_visits"]))
    (OUT / "overlap_groups.json").write_text(json.dumps(groups))
    bad_sregion = sum(1 for r in jr + jn if not parse_sregion(r.get("s_region", "")))
    meta = {
        "generated": datetime.now(UTC).isoformat()[:19] + "Z",
        "roman": {"detector_rows": len(rrows), "sky_visits": len(rv),
                  "programs": len({v["program"] for v in rv}),
                  "latest_exposure": {k: latest[k] for k in ("fileSetName", "program", "program_title", "exposure_type", "optical_element", "exposure_start_time")},
                  "latest_sky_visit": strip([rv[-1]])[0] if rv else None,
                  "moc_area_deg2": round(rarea, 3)},
        "jwst": {"rows_recent": len(jr), "rows_near_roman": len(jn), "visits": len(jv),
                 "visits_recent": sum(v["recent"] for v in jv),
                 "latest_exposure": max((str(r["date_obs"]) for r in jr), default=None),
                 "moc_area_deg2": round(jarea, 3)},
        "overlap": {"pairs": st["pairs"], "roman_visits": len(st["roman_visits"]),
                    "jwst_visits": len(st["jwst_visits"]), "regions": len(ov),
                    "program_pairs": len(groups),
                    "roman_programs": sorted({g["roman_program"] for g in groups}),
                    "jwst_programs": sorted({g["jwst_program"] for g in groups}),
                    "moc_area_deg2": round(oarea, 4)},
        "jwst_rows_without_footprint": bad_sregion,
        "sources": {
            "roman": "MAST Roman mission search (astroquery MastMissions, mission=roman), dataset_category=detector",
            "jwst": "MAST JWST mission search (astroquery MastMissions, mission=jwst)",
            "schedule": sched["source_files"],
            "coordinates": "STScI public APT files (phase2-public) and JPL Horizons (observer JWST, id -170)",
        },
        "moc_depth": MOC_DEPTH,
    }
    (OUT / "meta.json").write_text(json.dumps(meta, indent=1))
    log(json.dumps(meta["overlap"], indent=1)[:3000])
    log("top program pairs:")
    for g in groups[:15]:
        log(json.dumps({k: g[k] for k in ("roman_program", "jwst_program", "jwst_targets", "roman_visits", "jwst_visits", "pairs")}))


if __name__ == "__main__":
    main()
