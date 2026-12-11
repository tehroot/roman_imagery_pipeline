"""Major celestial objects per skycell (ICRS).

Catalogs (in <root>/catalogs, see SOURCES.txt there):
  OpenNGC (NGC, IC, Messier, addendum): galaxies, clusters, nebulae, sizes, common names
  Yale Bright Star Catalog (V/50): stars to V ~6.5
  Harris 2010 (VII/202): Milky Way globular clusters (merged into the OpenNGC entry of
  the same cluster when one lies within 1 arcmin; else added)

Tables: `objects` (one row per object) and `skycell_objects` (skycell name -> object).
A skycell name is one patch of sky in the Roman skycell tessellation, the same in
every program, so the match is per skycell name. An object belongs to a skycell when
its centre is inside the skycell polygon (s_region), or when its extent (a circle of
half the major axis) overlaps the polygon. The extent is the catalogue ellipse, not
the real outline.
"""

from __future__ import annotations

import csv
import json
import math
import re
import time
from pathlib import Path

import numpy as np

from .manifest import Manifest
from .skybox import parse_s_region, tan_project

SCHEMA = """
CREATE TABLE IF NOT EXISTS objects (
    id           TEXT PRIMARY KEY,     -- catalog:key, e.g. openngc:NGC1316
    catalog      TEXT,
    name         TEXT,                 -- display name, e.g. "NGC 1316"
    aliases      TEXT,                 -- JSON list of other names
    type         TEXT,                 -- normalised type (see TYPES)
    ra           REAL,
    dec          REAL,
    major_arcmin REAL,
    minor_arcmin REAL,
    pa_deg       REAL,
    mag          REAL,
    mag_band     TEXT,
    score        REAL,                 -- ranking: type, size, brightness
    info         TEXT                  -- JSON: catalogue extras
);
CREATE TABLE IF NOT EXISTS object_names (norm TEXT, object_id TEXT);
CREATE INDEX IF NOT EXISTS object_names_norm ON object_names(norm);
CREATE TABLE IF NOT EXISTS skycell_objects (
    skycell   TEXT,
    object_id TEXT,
    inside    INTEGER,                 -- 1: centre inside the skycell; 0: extent overlaps only
    PRIMARY KEY (skycell, object_id)
);
CREATE INDEX IF NOT EXISTS skycell_objects_obj ON skycell_objects(object_id);
CREATE TABLE IF NOT EXISTS objects_meta (key TEXT PRIMARY KEY, value TEXT);
"""

# OpenNGC type codes -> normalised type
_NGC_TYPES = {
    "G": "galaxy", "GPair": "galaxy_pair", "GTrpl": "galaxy_group", "GGroup": "galaxy_group",
    "GCl": "globular_cluster", "OCl": "open_cluster", "Cl+N": "cluster_nebula", "*Ass": "stellar_association",
    "PN": "planetary_nebula", "HII": "hii_region", "EmN": "emission_nebula", "RfN": "reflection_nebula",
    "Neb": "nebula", "DrkN": "dark_nebula", "SNR": "supernova_remnant", "Nova": "nova",
    "*": "star", "**": "double_star", "Other": "other",
}
_TYPE_WEIGHT = {
    "galaxy": 3.0, "galaxy_pair": 3.0, "galaxy_group": 3.0, "globular_cluster": 3.0, "supernova_remnant": 2.5,
    "planetary_nebula": 2.5, "hii_region": 2.5, "emission_nebula": 2.5, "reflection_nebula": 2.0,
    "nebula": 2.0, "cluster_nebula": 2.5, "open_cluster": 2.0, "dark_nebula": 1.5, "stellar_association": 1.5,
    "nova": 1.5, "star": 1.0, "double_star": 0.5, "other": 0.5,
}


def norm_name(s: str) -> str:
    """'NGC 0224', 'ngc224', 'M 042' -> 'NGC224', 'M42'. Letters + digits, no leading zeros."""
    s = re.sub(r"[\s_\-]+", "", s.upper())
    return re.sub(r"(?<=[A-Z])0+(?=\d)", "", s)


def _display(name: str) -> str:
    m = re.match(r"^(NGC|IC)0*(\d+)(.*)$", name)
    if m:
        return f"{m.group(1)} {m.group(2)}{m.group(3)}"
    return name


def _sexa(s: str, hours: bool) -> float | None:
    s = s.strip()
    if not s:
        return None
    sign = -1.0 if s.startswith("-") else 1.0
    parts = [float(x) for x in re.split(r"[:\s]+", s.lstrip("+-")) if x]
    v = parts[0] + (parts[1] if len(parts) > 1 else 0) / 60 + (parts[2] if len(parts) > 2 else 0) / 3600
    return sign * v * (15.0 if hours else 1.0)


def _f(x: str) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _score(typ: str, major: float | None, mag: float | None) -> float:
    w = _TYPE_WEIGHT.get(typ, 0.5)
    size = math.log10(1 + 10 * (major or 0.0))
    bright = -(mag if mag is not None else 15.0) * 0.2
    return round(10 * w + 5 * size + bright, 3)


def load_openngc(path: Path) -> list[dict]:
    out = []
    with open(path, newline="", encoding="utf-8") as fh:
        for r in csv.DictReader(fh, delimiter=";"):
            t = r.get("Type", "")
            if t in ("NonEx", "Dup") or not r.get("RA"):
                continue
            ra, dec = _sexa(r["RA"], True), _sexa(r["Dec"], False)
            if ra is None or dec is None:
                continue
            key = r["Name"].strip()
            aliases = []
            if r.get("M"):
                aliases.append(f"M {int(r['M'])}")
            for col in ("NGC", "IC"):
                for v in filter(None, (r.get(col) or "").split(",")):
                    aliases.append(f"{col} {v.strip().lstrip('0')}")
            aliases += [x.strip() for x in (r.get("Common names") or "").split(",") if x.strip()]
            aliases += [x.strip() for x in (r.get("Identifiers") or "").split(",") if x.strip()]
            typ = _NGC_TYPES.get(t, "other")
            mag = _f(r.get("V-Mag")) or _f(r.get("B-Mag"))
            band = "V" if _f(r.get("V-Mag")) else ("B" if _f(r.get("B-Mag")) else None)
            major, minor = _f(r.get("MajAx")), _f(r.get("MinAx"))
            name = _display(key)
            if r.get("M"):  # Messier objects: the Messier name first
                name = f"M {int(r['M'])} ({name})"
            out.append({"id": f"openngc:{key}", "catalog": "openngc", "name": name, "aliases": aliases,
                        "type": typ, "ra": ra, "dec": dec, "major_arcmin": major, "minor_arcmin": minor,
                        "pa_deg": _f(r.get("PosAng")), "mag": mag, "mag_band": band,
                        "info": {k: r[k] for k in ("Hubble", "Redshift", "RadVel", "Const") if r.get(k)}})
    return out


def _read_vizier_tsv(path: Path) -> list[dict]:
    lines = [ln for ln in Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
             if ln and not ln.startswith("#")]
    head = lines[0].split("\t")
    rows = []
    for ln in lines[3:]:  # skip the header, units and dashes lines
        v = ln.split("\t")
        if len(v) == len(head):
            rows.append(dict(zip(head, (x.strip() for x in v))))
    return rows


def load_bsc(path: Path) -> list[dict]:
    out = []
    for r in _read_vizier_tsv(path):
        ra, dec = _sexa(r.get("RAJ2000", ""), True), _sexa(r.get("DEJ2000", ""), False)
        if ra is None or dec is None or not r.get("HR"):
            continue
        hr = r["HR"]
        nm = re.sub(r"\s+", " ", r.get("Name", "")).strip()
        aliases = [f"HR {hr}"] + ([f"HD {r['HD']}"] if r.get("HD") else []) + ([nm] if nm else [])
        mag = _f(r.get("Vmag"))
        out.append({"id": f"bsc:HR{hr}", "catalog": "bsc", "name": nm or f"HR {hr}", "aliases": aliases,
                    "type": "star", "ra": ra, "dec": dec, "major_arcmin": None, "minor_arcmin": None,
                    "pa_deg": None, "mag": mag, "mag_band": "V",
                    "info": {k: r[k] for k in ("SpType", "B-V") if r.get(k)}})
    return out


def load_harris(path: Path) -> list[dict]:
    out = []
    for r in _read_vizier_tsv(path):
        ra, dec = _sexa(r.get("RAJ2000", ""), True), _sexa(r.get("DEJ2000", ""), False)
        if ra is None or dec is None:
            continue
        gid, nm = r.get("ID", "").strip(), r.get("Name", "").strip()
        rh = _f(r.get("Rh"))
        out.append({"id": f"harris:{norm_name(gid)}", "catalog": "harris", "name": nm or gid,
                    "aliases": [x for x in (gid, nm) if x], "type": "globular_cluster", "ra": ra, "dec": dec,
                    "major_arcmin": 2 * rh if rh else None, "minor_arcmin": None, "pa_deg": None,
                    "mag": _f(r.get("Vt")), "mag_band": "V",
                    "info": {k: r[k] for k in ("Rsun", "[Fe/H]", "E(B-V)", "Rh", "Rc") if r.get(k)}})
    return out


def _sep_arcmin(ra1, dec1, ra2, dec2) -> float:
    r1, d1, r2, d2 = map(math.radians, (ra1, dec1, ra2, dec2))
    c = math.sin(d1) * math.sin(d2) + math.cos(d1) * math.cos(d2) * math.cos(r1 - r2)
    return math.degrees(math.acos(max(-1.0, min(1.0, c)))) * 60


def merge(ngc: list[dict], bsc: list[dict], harris: list[dict]) -> list[dict]:
    gcs = [o for o in ngc if o["type"] == "globular_cluster"]
    out = list(ngc)
    for h in harris:
        match = next((g for g in gcs if _sep_arcmin(g["ra"], g["dec"], h["ra"], h["dec"]) < 1.0), None)
        if match:
            match["aliases"] = list(dict.fromkeys(match["aliases"] + h["aliases"]))
            match["info"] = {**match["info"], **{f"harris_{k}": v for k, v in h["info"].items()}}
            if h["name"] and not h["name"].upper().startswith(("NGC", "IC")) and "(" not in match["name"]:
                match["name"] = f"{h['name']} ({match['name']})"  # e.g. "47 Tuc (NGC 104)"
            if not match["major_arcmin"] and h["major_arcmin"]:
                match["major_arcmin"] = h["major_arcmin"]
        else:
            out.append(h)
    out += bsc
    for o in out:
        o["score"] = _score(o["type"], o["major_arcmin"], o["mag"])
    return out


def build(man: Manifest, catalog_dir: Path) -> dict:
    t0 = time.time()
    man.db.executescript(SCHEMA)
    ngc = load_openngc(catalog_dir / "openngc_NGC.csv") + load_openngc(catalog_dir / "openngc_addendum.csv")
    objs = merge(ngc, load_bsc(catalog_dir / "V_50_catalog.tsv"), load_harris(catalog_dir / "VII_202_catalog.tsv"))
    with man.tx():
        man.db.execute("DELETE FROM objects")
        man.db.execute("DELETE FROM object_names")
        man.db.executemany(
            "INSERT OR REPLACE INTO objects VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(o["id"], o["catalog"], o["name"], json.dumps(o["aliases"]), o["type"], o["ra"], o["dec"],
              o["major_arcmin"], o["minor_arcmin"], o["pa_deg"], o["mag"], o["mag_band"], o["score"],
              json.dumps(o["info"])) for o in objs])
        names = set()
        for o in objs:
            for n in [o["name"], o["id"].split(":", 1)[1]] + o["aliases"]:
                for part in re.split(r"[()]", n):
                    if part.strip():
                        names.add((norm_name(part), o["id"]))
        man.db.executemany("INSERT INTO object_names VALUES (?,?)", sorted(names))
        man.db.execute("INSERT OR REPLACE INTO objects_meta VALUES ('built_at', ?)", [str(time.time())])
        sources = (catalog_dir / "SOURCES.txt")
        if sources.exists():
            man.db.execute("INSERT OR REPLACE INTO objects_meta VALUES ('sources', ?)", [sources.read_text()])
    res = associate(man)
    return {"objects": len(objs), "by_catalog": {c: sum(1 for o in objs if o["catalog"] == c)
                                                  for c in ("openngc", "bsc", "harris")},
            "names": len(names), **res, "seconds": round(time.time() - t0, 1)}


def _unit(ra, dec):
    r, d = np.radians(ra), np.radians(dec)
    return np.stack([np.cos(d) * np.cos(r), np.cos(d) * np.sin(r), np.sin(d)], axis=-1)


def _inside_vec(x, y, px, py):
    """Ray casting for many points (x, y arrays) against one polygon."""
    inside = np.zeros(x.shape, bool)
    n = len(px)
    j = n - 1
    for i in range(n):
        cond = (py[i] > y) != (py[j] > y)
        xc = (px[j] - px[i]) * (y - py[i]) / (py[j] - py[i] + 1e-30) + px[i]
        inside ^= cond & (x < xc)
        j = i
    return inside


def _dist_vec(x, y, px, py):
    """Distance from many points to the polygon boundary (same units)."""
    best = np.full(x.shape, np.inf)
    n = len(px)
    for i in range(n):
        ax, ay, bx, by = px[i], py[i], px[(i + 1) % n], py[(i + 1) % n]
        dx, dy = bx - ax, by - ay
        t = np.clip(((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy + 1e-30), 0.0, 1.0)
        best = np.minimum(best, np.hypot(x - (ax + t * dx), y - (ay + t * dy)))
    return best


def associate(man: Manifest) -> dict:
    """Link objects to every known skycell (manifest datasets and MAST inventory).

    Two KD-trees: objects up to 20 arcmin (search radius = cell half-diagonal + 10')
    and larger objects (radius = half-diagonal + their largest semi-major axis). The
    polygon tests are vectorised per cell.
    """
    from scipy.spatial import cKDTree

    t0 = time.time()
    man.db.executescript(SCHEMA)
    cells = {}
    for q in ("SELECT skycell, s_region FROM datasets WHERE category='skycell' AND skycell IS NOT NULL",
              "SELECT skycell, s_region FROM inventory WHERE skycell IS NOT NULL"):
        for sky, sreg in man.db.execute(q):
            if sky not in cells:
                p = parse_s_region(sreg)
                if p is not None:
                    cells[sky] = p
    objs = man.db.execute("SELECT id, ra, dec, major_arcmin FROM objects").fetchall()
    if not objs or not cells:
        return {"skycells": len(cells), "links": 0}
    ids = np.array([o[0] for o in objs])
    ora = np.array([o[1] for o in objs], float)
    odec = np.array([o[2] for o in objs], float)
    osemi = np.array([(o[3] or 0.0) / 2 for o in objs], float)  # arcmin
    small = np.nonzero(osemi <= 10.0)[0]
    big = np.nonzero(osemi > 10.0)[0]
    t_small = cKDTree(_unit(ora[small], odec[small]))
    t_big = cKDTree(_unit(ora[big], odec[big])) if big.size else None
    big_max = float(osemi[big].max()) if big.size else 0.0

    def chord(arcmin):
        return 2 * math.sin(math.radians(min(arcmin, 10800.0) / 60) / 2)

    links = []
    for sky, poly in cells.items():
        cra = math.degrees(math.atan2(np.mean(np.sin(np.radians(poly[:, 0]))), np.mean(np.cos(np.radians(poly[:, 0])))))
        cdec = float(np.mean(poly[:, 1]))
        px, py = tan_project(poly[:, 0], poly[:, 1], cra, cdec)  # arcmin; xi to the east
        if not np.all(np.isfinite(px)):
            continue
        half_diag = float(np.max(np.hypot(px, py)))
        c = _unit(cra, cdec)
        cand = small[t_small.query_ball_point(c, chord(half_diag + 10.0))]
        if t_big is not None:
            cand = np.concatenate([cand, big[t_big.query_ball_point(c, chord(half_diag + big_max))]])
        if cand.size == 0:
            continue
        x, y = tan_project(ora[cand], odec[cand], cra, cdec)
        ok = np.isfinite(x)
        cand, x, y = cand[ok], x[ok], y[ok]
        if cand.size == 0:
            continue
        inside = _inside_vec(x, y, px, py)
        hit = inside | (_dist_vec(x, y, px, py) <= osemi[cand])
        links += [(sky, ids[k], int(i)) for k, i in zip(cand[hit], inside[hit])]
    with man.tx():
        man.db.execute("DELETE FROM skycell_objects")
        man.db.executemany("INSERT OR REPLACE INTO skycell_objects VALUES (?,?,?)", links)
        man.db.execute("INSERT OR REPLACE INTO objects_meta VALUES ('associated_at', ?)", [str(time.time())])
    return {"skycells": len(cells), "links": len(links), "associate_seconds": round(time.time() - t0, 1)}


def _obj_row(r) -> dict:
    return {"id": r["id"], "name": r["name"], "type": r["type"], "ra": r["ra"], "dec": r["dec"],
            "major_arcmin": r["major_arcmin"], "minor_arcmin": r["minor_arcmin"], "pa_deg": r["pa_deg"],
            "mag": r["mag"], "mag_band": r["mag_band"], "catalog": r["catalog"],
            "aliases": json.loads(r["aliases"] or "[]")[:8], "info": json.loads(r["info"] or "{}")}


def skycell_objects(man: Manifest, skycell: str, limit: int = 50) -> list[dict]:
    man.db.executescript(SCHEMA)
    rows = man.db.execute(
        "SELECT o.*, so.inside FROM skycell_objects so JOIN objects o ON o.id=so.object_id WHERE so.skycell=? "
        "ORDER BY o.score DESC LIMIT ?", [skycell, limit]).fetchall()
    return [{**_obj_row(r), "inside": bool(r["inside"])} for r in rows]


def top_objects(man: Manifest, skycells: list[str], n: int = 3) -> dict[str, list[dict]]:
    """The n highest-ranked objects per skycell (for /renderable)."""
    man.db.executescript(SCHEMA)
    out: dict[str, list[dict]] = {}
    if not skycells:
        return out
    for i in range(0, len(skycells), 900):
        part = skycells[i:i + 900]
        rows = man.db.execute(
            f"SELECT so.skycell, o.name, o.type, o.score FROM skycell_objects so JOIN objects o ON o.id=so.object_id "
            f"WHERE so.skycell IN ({','.join('?' * len(part))}) ORDER BY so.skycell, o.score DESC", part).fetchall()
        for r in rows:
            lst = out.setdefault(r["skycell"], [])
            if len(lst) < n:
                lst.append({"name": r["name"], "type": r["type"]})
    return out


def objects_in_cone(man: Manifest, ra: float, dec: float, radius_deg: float, limit: int = 200) -> list[dict]:
    man.db.executescript(SCHEMA)
    rows = man.db.execute("SELECT * FROM objects WHERE dec BETWEEN ? AND ? ORDER BY score DESC",
                          [dec - radius_deg, dec + radius_deg]).fetchall()
    out = []
    for r in rows:
        if _sep_arcmin(ra, dec, r["ra"], r["dec"]) <= radius_deg * 60:
            o = _obj_row(r)
            o["skycells"] = [s[0] for s in man.db.execute(
                "SELECT skycell FROM skycell_objects WHERE object_id=?", [r["id"]])]
            out.append(o)
            if len(out) >= limit:
                break
    return out


def resolve(man: Manifest, name: str) -> list[dict]:
    """Objects whose name or alias matches; each with the skycells that contain it."""
    man.db.executescript(SCHEMA)
    ids = [r[0] for r in man.db.execute("SELECT DISTINCT object_id FROM object_names WHERE norm=?", [norm_name(name)])]
    out = []
    for oid in ids:
        r = man.db.execute("SELECT * FROM objects WHERE id=?", [oid]).fetchone()
        o = _obj_row(r)
        cells = man.db.execute("SELECT skycell, inside FROM skycell_objects WHERE object_id=? ORDER BY inside DESC",
                               [oid]).fetchall()
        o["skycells"] = [{"skycell": c[0], "inside": bool(c[1])} for c in cells]
        out.append(o)
    return out


def all_objects(man: Manifest) -> dict:
    """Every catalogued object (the fields of /objects) with its skycell links, best first: the public
    site's static object search and skycell cards (cloud/publish.py)."""
    man.db.executescript(SCHEMA)
    cells: dict[str, list] = {}
    for sky, oid, inside in man.db.execute("SELECT skycell, object_id, inside FROM skycell_objects"):
        cells.setdefault(oid, []).append({"skycell": sky, "inside": bool(inside)})
    names: dict[str, list] = {}
    for norm, oid in man.db.execute("SELECT DISTINCT norm, object_id FROM object_names ORDER BY norm"):
        names.setdefault(oid, []).append(norm)
    rows = man.db.execute("SELECT * FROM objects ORDER BY score DESC").fetchall()
    # "names": every normalised search form of the object (the object_names index of /resolve), so a
    # client-side search finds the same objects as the API; "aliases" stays cut to 8 for display.
    return {"count": len(rows), "objects": [{**_obj_row(r), "score": r["score"], "names": names.get(r["id"], []),
                                             "skycells": cells.get(r["id"], [])} for r in rows]}
