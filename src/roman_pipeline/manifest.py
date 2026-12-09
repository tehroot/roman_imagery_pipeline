"""SQLite manifest: the record of datasets, files and stage status.

One row in `datasets` is one MAST dataset (fileSetName): a detector exposure
(L1/L2/L4) or a skycell (L3/L4). One row in `files` is one product file of a
dataset. One row in `stages` records the result of one pipeline stage for one
input file.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
    name            TEXT PRIMARY KEY,      -- MAST fileSetName
    category        TEXT,                  -- 'detector' or 'skycell'
    program         INTEGER,
    optical_element TEXT,
    detector        TEXT,                  -- WFI01..WFI18, NULL for skycells
    skycell         TEXT,                  -- e.g. 048m38x31y55, NULL for detectors
    visit_id        TEXT,
    exposure        TEXT,
    ra              REAL,
    dec             REAL,
    exposure_time   REAL,
    start_time      TEXT,
    s_region        TEXT,
    meta_json       TEXT,
    registered_at   REAL
);
CREATE TABLE IF NOT EXISTS files (
    filename     TEXT PRIMARY KEY,
    dataset      TEXT REFERENCES datasets(name),
    uri          TEXT,                     -- MAST product URI (dataset/filename)
    suffix       TEXT,                     -- uncal, cal, coadd, cat, segm, asn, ...
    category     TEXT,                     -- MAST category: 1,2,3,4, REFERENCE, ...
    size         INTEGER,
    local_path   TEXT,
    status       TEXT DEFAULT 'new',       -- new, done, failed
    error        TEXT,
    fetched_at   REAL
);
CREATE TABLE IF NOT EXISTS stages (
    stage       TEXT,
    input       TEXT,
    output      TEXT,
    status      TEXT,                      -- done, failed
    host        TEXT,
    seconds     REAL,
    info_json   TEXT,
    finished_at REAL,
    PRIMARY KEY (stage, input)
);
CREATE TABLE IF NOT EXISTS inventory (       -- all Roman L3 skycell datasets known in MAST
    name            TEXT PRIMARY KEY,      -- MAST fileSetName
    program         INTEGER,
    skycell         TEXT,
    optical_element TEXT,
    ra              REAL,
    dec             REAL,
    s_region        TEXT,
    exposure_time   REAL,
    refreshed_at    REAL
);
CREATE TABLE IF NOT EXISTS inventory_runs (
    program      INTEGER PRIMARY KEY,
    n            INTEGER,
    refreshed_at REAL
);
CREATE INDEX IF NOT EXISTS inventory_dec ON inventory(dec);
CREATE INDEX IF NOT EXISTS inventory_cell ON inventory(program, skycell);
CREATE INDEX IF NOT EXISTS datasets_dec ON datasets(dec);
CREATE INDEX IF NOT EXISTS files_dataset ON files(dataset);
CREATE INDEX IF NOT EXISTS files_suffix_status ON files(suffix, status);
CREATE INDEX IF NOT EXISTS datasets_prog ON datasets(program, optical_element, category);
"""


class Manifest:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.db = sqlite3.connect(path, timeout=60, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    # --- datasets and files -------------------------------------------------
    def upsert_dataset(self, row: dict) -> None:
        cols = [
            "name", "category", "program", "optical_element", "detector", "skycell",
            "visit_id", "exposure", "ra", "dec", "exposure_time", "start_time",
            "s_region", "meta_json",
        ]
        vals = [row.get(c) for c in cols] + [time.time()]
        self.db.execute(
            f"INSERT INTO datasets ({','.join(cols)},registered_at) VALUES "
            f"({','.join('?' * (len(cols) + 1))}) ON CONFLICT(name) DO UPDATE SET "
            + ",".join(f"{c}=excluded.{c}" for c in cols[1:]),
            vals,
        )

    def upsert_file(self, row: dict) -> None:
        # A new listing never resets the status of a file that we already have.
        self.db.execute(
            "INSERT INTO files (filename,dataset,uri,suffix,category,size) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(filename) DO UPDATE SET dataset=excluded.dataset, uri=excluded.uri, "
            "suffix=excluded.suffix, category=excluded.category, size=excluded.size",
            [row["filename"], row["dataset"], row["uri"], row["suffix"], row["category"], row["size"]],
        )

    def mark_file(self, filename: str, status: str, local_path: str | None = None,
                  error: str | None = None) -> None:
        self.db.execute(
            "UPDATE files SET status=?, local_path=COALESCE(?, local_path), error=?, fetched_at=? "
            "WHERE filename=?",
            [status, local_path, error, time.time(), filename],
        )

    def files(self, where: str = "1=1", params: list | tuple = ()) -> list[sqlite3.Row]:
        return self.db.execute(
            f"SELECT f.*, d.program, d.optical_element, d.detector, d.skycell, d.category AS dcat "
            f"FROM files f JOIN datasets d ON d.name=f.dataset WHERE {where} ORDER BY f.filename",
            params,
        ).fetchall()

    # --- stages -------------------------------------------------------------
    def record_stage(self, stage: str, input_: str, output: str | None, status: str,
                     host: str, seconds: float, info: dict | None = None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO stages VALUES (?,?,?,?,?,?,?,?)",
            [stage, input_, output, status, host, seconds, json.dumps(info or {}, default=str), time.time()],
        )

    def stage_done(self, stage: str, input_: str) -> bool:
        r = self.db.execute(
            "SELECT 1 FROM stages WHERE stage=? AND input=? AND status='done'", [stage, input_]
        ).fetchone()
        return r is not None

    def summary(self) -> dict:
        q = self.db.execute
        return {
            "datasets": {r[0]: r[1] for r in q("SELECT category, count(*) FROM datasets GROUP BY 1")},
            "files": [dict(r) for r in q(
                "SELECT suffix, status, count(*) n, round(sum(size)/1e9,2) gb FROM files GROUP BY 1,2 ORDER BY 1,2")],
            "stages": [dict(r) for r in q(
                "SELECT stage, status, count(*) n, round(avg(seconds),1) avg_s FROM stages GROUP BY 1,2")],
        }
