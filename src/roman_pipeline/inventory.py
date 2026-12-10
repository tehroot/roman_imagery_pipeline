"""MAST inventory of Roman WFI L3 skycell datasets (table `inventory`).

Only the dataset rows (name, program, filter, centre, footprint, exposure
time); no product lists. /renderable uses the table for status "mast".

MAST facts (measured 2026-12-09): one page of 5000 rows takes 26-46 s; paging
with `offset` works inside one program (offset 55,000 in program 1009). The
whole mission had 469,440 skycell datasets, all commissioning ("COM"). A
refresh first counts each program and fetches only programs whose count
changed. Programs are discovered by a count over a range of program numbers;
science programs from 2027 may use other numbers (extend --scan then).
"""

from __future__ import annotations

import logging
import re
import time

from .manifest import Manifest

log = logging.getLogger(__name__)
PAGE = 5000
COLS = ["fileSetName", "program", "optical_element", "ra", "dec", "s_region", "exposure_time"]
_SKY = re.compile(r"_(\d{3}[mp]\d+x\d+y\d+)_")

# STScI "Roman Commissioning Datasets" (roman-docs.stsci.edu/roman-news-hub/roman-commissioning-datasets,
# published 2026-12-08): the curated, recommended commissioning datasets A-R. Other commissioning
# observations are "not recommended for use" (Roman Data Access FAQ). Program IDs are shared between
# some datasets (1054: B and J; 1083: C and K; 1089: H and I), so a program can hold more than one.
# The mosaics on the STScI pages are illustrations; MAST has the L3 skycells, not those mosaics.
RECOMMENDED = [
    {"id": "A", "title": "HLTDS Test Field Observing Strategy", "programs": [1062], "ra": 58.90, "dec": -49.32,
     "filters": ["F062", "F087", "F106", "F129", "F158", "F184"], "category": "image mosaics"},
    {"id": "B", "title": "Galactic Center and Bulge Region Imaging", "programs": [1054], "ra": 267.04, "dec": -28.97,
     "filters": ["F062", "F106", "F129", "F158", "F184", "F213"], "category": "image mosaics"},
    {"id": "C", "title": "Orion Nebula and Trapezium", "programs": [1083], "ra": 83.82, "dec": -5.39,
     "filters": ["F062", "F106", "F146", "F158", "F213"], "category": "image mosaics"},
    {"id": "D", "title": "High-Latitude Wide-Area Survey Tiling Strategy", "programs": [1086], "ra": 312.26,
     "dec": -19.94, "filters": ["F106"], "category": "image mosaics"},
    {"id": "E", "title": "Kepler Field Tiling Snapshots in F146", "programs": [1087], "ra": 289.53, "dec": 44.30,
     "filters": ["F146"], "category": "image mosaics"},
    {"id": "F", "title": "WFI First Images: Gum 31, NGC 1316, Abell 3128", "programs": [1059, 1060, 1061],
     "ra": 50.72, "dec": -37.20, "filters": ["F062", "F087", "F106", "F129", "F146", "F158", "F184", "F213"],
     "category": "image mosaics",
     "fields": [{"name": "Gum 31", "program": 1059, "ra": 159.49, "dec": -58.56},
                {"name": "NGC 1316", "program": 1060, "ra": 50.72, "dec": -37.20},
                {"name": "Abell 3128", "program": 1061, "ra": 52.68, "dec": -52.53}]},
    {"id": "G", "title": "RAPID Processing Test (COSMOS)", "programs": [1049], "ra": 150.21, "dec": 2.28,
     "filters": ["F062", "F158"], "category": "image mosaics"},
    {"id": "H", "title": "NGC 1433 and Supernova 2026ahvu", "programs": [1089], "ra": 55.64, "dec": -47.30,
     "filters": ["F062", "F087", "F106", "F129", "F158", "F184", "F213"], "category": "image mosaics"},
    {"id": "I", "title": "NGC 300", "programs": [1089], "ra": 13.72, "dec": -37.68,
     "filters": ["F062", "F158", "F184"], "category": "image mosaics"},
    {"id": "J", "title": "Galactic Bulge Short Time Series", "programs": [1054], "ra": 267.87, "dec": -29.25,
     "filters": ["F087", "F146", "F213"], "category": "high-cadence time series"},
    {"id": "K", "title": "Ecliptic-Plane Moving-Object Study", "programs": [1083], "ra": 303.12, "dec": -19.93,
     "filters": ["F146", "F106", "F158"], "category": "high-cadence time series"},
    {"id": "L", "title": "M13 Time Series", "programs": [1055], "ra": 250.34, "dec": 36.35,
     "filters": ["F087", "F146", "F158", "F213"], "category": "high-cadence time series"},
    {"id": "M", "title": "Crowded Field Time Series in the LMC", "programs": [1018], "ra": 80.39, "dec": -69.57,
     "filters": ["F146"], "category": "high-cadence time series"},
    {"id": "N", "title": "Ice Characterization Imaging and Spectroscopy", "programs": [1043, 1042], "ra": 294.32,
     "dec": 46.38, "filters": ["F062", "F087", "F106", "F129", "F146", "F158", "F184", "F213"],
     "category": "deep imaging and spectroscopy"},
    {"id": "O", "title": "Deep Imaging and Spectroscopy in the Focus and Alignment Field", "programs": [1084, 1088],
     "ra": 264.25, "dec": 73.13, "filters": ["F087", "F106", "F129", "F158", "F184"],
     "category": "deep imaging and spectroscopy"},
    {"id": "P", "title": "Standard Fields", "programs": [1009, 1052, 1093], "ra": None, "dec": None,
     "filters": ["F062", "F087", "F106", "F129", "F146", "F158", "F184", "F213"],
     "category": "photometric and astrometric performance"},
    {"id": "Q", "title": "LMC Bar: Photometric and Astrometric Performance", "programs": [1006], "ra": 80.50,
     "dec": -69.50, "filters": ["F062", "F087", "F106", "F129", "F146", "F158", "F184", "F213"],
     "category": "photometric and astrometric performance"},
    {"id": "R", "title": "WFI Defocused Imaging Before ACM Deployment", "programs": [1035], "ra": 264.24,
     "dec": 73.13, "filters": ["F158"], "category": "first on-sky images"},
]
RECOMMENDED_SOURCE = "https://roman-docs.stsci.edu/roman-news-hub/roman-commissioning-datasets"


def recommended_programs() -> list[int]:
    seen: list[int] = []
    for d in RECOMMENDED:
        for p in d["programs"]:
            if p not in seen:
                seen.append(p)
    return seen


def _missions():
    from astroquery.mast import MastMissions

    return MastMissions(mission="roman")


def count(m, program: int) -> int:
    return int(m.query_criteria(program=str(program), dataset_category="skycell", count_only=True))


def refresh_program(man: Manifest, m, program: int, n: int) -> int:
    rows = []
    for off in range(0, n, PAGE):
        t = m.query_criteria(program=str(program), dataset_category="skycell", limit=PAGE, offset=off,
                             select_cols=COLS)
        for r in t:
            name = str(r["fileSetName"])
            sky = _SKY.search(name + "_")

            def num(c):
                v = r[c]
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None

            rows.append((name, program, sky.group(1) if sky else None, str(r["optical_element"]).upper(),
                         num("ra"), num("dec"), str(r["s_region"]), num("exposure_time"), time.time()))
        log.info("inventory %d: %d/%d rows", program, min(off + PAGE, n), n)
    with man.tx():
        man.db.execute("DELETE FROM inventory WHERE program=?", [program])
        man.db.executemany("INSERT OR REPLACE INTO inventory VALUES (?,?,?,?,?,?,?,?,?)", rows)
        man.db.execute("INSERT OR REPLACE INTO inventory_runs VALUES (?,?,?)", [program, n, time.time()])
    return len(rows)


def refresh(man: Manifest, programs: list[int] | None = None, scan: tuple[int, int] | None = None,
            force: bool = False) -> dict:
    m = _missions()
    progs = list(programs or [])
    for p in recommended_programs():
        if p not in progs:
            progs.append(p)
    known = [r[0] for r in man.db.execute("SELECT program FROM inventory_runs")]
    for p in known + (list(range(scan[0], scan[1] + 1)) if scan else []):
        if p not in progs:
            progs.append(p)
    stored = {r[0]: r[1] for r in man.db.execute("SELECT program, n FROM inventory_runs")}
    out = {"checked": 0, "fetched": {}, "unchanged": [], "empty": 0, "errors": {}}
    for p in progs:
        try:
            n = count(m, p)
        except Exception as e:  # noqa: BLE001 - one program must not stop the refresh
            out["errors"][p] = str(e)[:200]
            continue
        out["checked"] += 1
        if n == 0:
            out["empty"] += 1
            if p in stored:  # the program had rows before: clear them
                with man.tx():
                    man.db.execute("DELETE FROM inventory WHERE program=?", [p])
                    man.db.execute("DELETE FROM inventory_runs WHERE program=?", [p])
            continue
        if not force and stored.get(p) == n:
            out["unchanged"].append(p)
            continue
        try:
            out["fetched"][p] = refresh_program(man, m, p, n)
        except Exception as e:  # noqa: BLE001
            out["errors"][p] = str(e)[:200]
    out["inventory_rows"] = man.db.execute("SELECT count(*) FROM inventory").fetchone()[0]
    try:  # skycell names that share one footprint (footprints.py)
        from .footprints import build_aliases

        out["skycell_aliases"] = build_aliases(man)
    except Exception as e:  # noqa: BLE001 - the inventory must not fail on this
        out["skycell_aliases_error"] = str(e)[:200]
    if out["fetched"]:  # new skycells: link the catalogued objects again (seconds)
        from .objects import associate

        try:
            out["objects"] = associate(man)
        except Exception as e:  # noqa: BLE001 - the inventory must not fail on this
            out["objects_error"] = str(e)[:200]
    return out


def datasets_view(man: Manifest) -> dict:
    """The body of GET /datasets: the recommended commissioning datasets and the inventory state per program
    (also published to the public site's static catalog, cloud/publish.py)."""
    runs = {r[0]: {"skycell_datasets": r[1], "refreshed_at": r[2]} for r in
            man.db.execute("SELECT program, n, refreshed_at FROM inventory_runs")}
    return {"source": RECOMMENDED_SOURCE, "note": "Mosaics on the STScI pages are illustrations; MAST has the "
            "L3 skycells. Spectroscopic data (GRISM, PRISM) have no L3 product.",
            "datasets": [{**d, "inventory": {p: runs.get(p) for p in d["programs"]}} for d in RECOMMENDED]}
