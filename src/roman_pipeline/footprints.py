"""One skycell footprint, one name.

MAST lists some skycell footprints under two names: the same four corners, but the skycell index
turned by 90 degrees (x, y) -> (100 - y, x), e.g. 082m68x31y37 and 082m68x63y31. Each name has its
own datasets. Selections that keep "the deepest dataset per (skycell, filter)" then keep two
datasets for one footprint: twice the download, binning and GPU work, and the later cell (not
necessarily the deeper one) wins in the mosaic.

Here every name maps to a canonical name: the alphabetically first name of all names known for
its footprint (inventory and registered datasets). The footprint key is the polygon's corners,
rounded to 1e-5 degree and sorted, so the corner order does not matter. Names without an alias
map to themselves.

The map lives in the manifest table skycell_alias (only names whose canonical name differs).
build_aliases() rewrites it; the inventory refresh calls it, and the first use in a process builds
it when it was never built.
"""

from __future__ import annotations

import re
import threading
import time

ROUND_DEG = 5                 # 1e-5 degree = 0.036 arcsec
REFRESH_S = 300               # how often a process reads the table again

ALIAS_SCHEMA = """
CREATE TABLE IF NOT EXISTS skycell_alias (
    name      TEXT PRIMARY KEY,
    canonical TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS skycell_alias_runs (
    built_at REAL,
    names    INTEGER,
    aliases  INTEGER
);
"""

_POLY = re.compile(r"POLYGON[^0-9+-]*([-+0-9. eE]+)", re.IGNORECASE)
_CACHE: dict = {"t": 0.0, "built": None, "map": {}}
_LOCK = threading.Lock()


def footprint_key(s_region: str | None) -> tuple | None:
    """The sorted, rounded corners of an s_region POLYGON, or None."""
    if not s_region:
        return None
    m = _POLY.search(s_region)
    if not m:
        return None
    try:
        v = [float(x) for x in m.group(1).split()]
    except ValueError:
        return None
    if len(v) < 6 or len(v) % 2:
        return None
    return tuple(sorted((round(v[i] % 360.0, ROUND_DEG), round(v[i + 1], ROUND_DEG)) for i in range(0, len(v), 2)))


def build_aliases(man) -> dict:
    """Rewrite skycell_alias from the inventory and the registered skycell datasets."""
    man.db.executescript(ALIAS_SCHEMA)
    groups: dict[tuple, set] = {}
    names: set = set()
    for q in ("SELECT DISTINCT skycell, s_region FROM inventory WHERE skycell IS NOT NULL",
              "SELECT DISTINCT skycell, s_region FROM datasets WHERE category='skycell' AND skycell IS NOT NULL"):
        for sky, reg in man.db.execute(q):
            k = footprint_key(reg)
            names.add(sky)
            if k is not None:
                groups.setdefault(k, set()).add(sky)
    rows = []
    for g in groups.values():
        if len(g) > 1:
            c = min(g)
            rows += [(n, c) for n in g if n != c]
    with man.tx():
        man.db.execute("DELETE FROM skycell_alias")
        man.db.executemany("INSERT OR REPLACE INTO skycell_alias VALUES (?,?)", rows)
        man.db.execute("DELETE FROM skycell_alias_runs")
        man.db.execute("INSERT INTO skycell_alias_runs VALUES (?,?,?)", [time.time(), len(names), len(rows)])
    with _LOCK:
        _CACHE.update(t=0.0)              # the next aliases() call reads the new table
    return {"names": len(names), "aliases": len(rows), "footprints_with_aliases": sum(len(g) > 1 for g in groups.values())}


def aliases(man) -> dict[str, str]:
    """name -> canonical name, for the names that have one. Read from the table, cached."""
    now = time.time()
    with _LOCK:
        if now - _CACHE["t"] < REFRESH_S:
            return _CACHE["map"]
    man.db.executescript(ALIAS_SCHEMA)
    run = man.db.execute("SELECT built_at FROM skycell_alias_runs").fetchone()
    if run is None:
        build_aliases(man)
        run = man.db.execute("SELECT built_at FROM skycell_alias_runs").fetchone()
    with _LOCK:
        if _CACHE["built"] != run[0] or now - _CACHE["t"] >= REFRESH_S:
            _CACHE["map"] = dict(man.db.execute("SELECT name, canonical FROM skycell_alias").fetchall())
            _CACHE["built"] = run[0]
        _CACHE["t"] = now
        return _CACHE["map"]


def canonical(man, name: str | None) -> str | None:
    """The canonical name of a skycell (itself when it has no alias)."""
    if name is None:
        return None
    return aliases(man).get(name, name)
