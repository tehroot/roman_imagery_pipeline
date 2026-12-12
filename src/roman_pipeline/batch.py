"""Work queue for batches (many skybox renders) and exports (one stitched image).

The queue lives in the API process: one worker thread takes the oldest queued
item; a batch renders its tiles with BATCH_PARALLEL threads (the GPU daemon
serialises the GPU step; downloads of one file are serialised in fetch.py).
State is in the manifest (tables work, work_tiles), so an API restart resumes
the queue: running items go back to queued; finished tiles stay finished.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

import numpy as np

from .config import Config
from .manifest import Manifest
from .skybox import BoxRequest, Progress, parse_s_region, render_box, tan_project

log = logging.getLogger(__name__)

MAX_TILES = 400
BATCH_PARALLEL = 2
DEFAULT_BUDGET_GB = 100.0
SKYCELL_SCALE = 0.055

SCHEMA = """
CREATE TABLE IF NOT EXISTS work (
    id TEXT PRIMARY KEY, kind TEXT, label TEXT, status TEXT,   -- queued, running, done, cancelled, error
    created REAL, started REAL, finished REAL,
    spec_json TEXT, result_json TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS work_tiles (
    work TEXT, idx INTEGER, skycell TEXT, request_json TEXT,
    status TEXT,                                               -- queued, running, done, empty, error, cancelled
    key TEXT, png TEXT, error TEXT, downloaded INTEGER, download_gb REAL, seconds REAL, finished REAL,
    PRIMARY KEY (work, idx)
);
"""

COMMON = ("filters", "profile", "fetch", "interp", "telescope", "program", "bands")


def skycell_box(man: Manifest, name: str, scale: float = SKYCELL_SCALE) -> dict:
    """The box (centre, size in arcmin) of a skycell, from its s_region extent."""
    row = man.db.execute("SELECT s_region FROM datasets WHERE skycell=? AND s_region IS NOT NULL LIMIT 1",
                         [name]).fetchone() or \
        man.db.execute("SELECT s_region FROM inventory WHERE skycell=? AND s_region IS NOT NULL LIMIT 1",
                       [name]).fetchone()
    poly = parse_s_region(row[0]) if row else None
    if poly is None:
        raise ValueError(f"unknown skycell {name!r} (not in the manifest or the MAST inventory)")
    v = np.column_stack([np.cos(np.radians(poly[:, 1])) * np.cos(np.radians(poly[:, 0])),
                         np.cos(np.radians(poly[:, 1])) * np.sin(np.radians(poly[:, 0])), np.sin(np.radians(poly[:, 1]))])
    m = v.mean(axis=0)
    ra = math.degrees(math.atan2(m[1], m[0])) % 360
    dec = math.degrees(math.asin(m[2] / np.linalg.norm(m)))
    xi, eta = tan_project(poly[:, 0], poly[:, 1], ra, dec)
    return {"ra": ra, "dec": dec, "w": float(xi.max() - xi.min()), "h": float(eta.max() - eta.min()), "scale": scale}


def build_tiles(man: Manifest, body: dict) -> list[tuple[str | None, BoxRequest]]:
    """Validated tile requests from a POST /batch body. Raises ValueError with the reason."""
    tiles, cells = body.get("tiles") or [], body.get("skycells") or []
    if bool(tiles) == bool(cells):
        raise ValueError("give either tiles:[{ra,dec,w,h,scale}] or skycells:[names]")
    if len(tiles) + len(cells) > MAX_TILES:
        raise ValueError(f"{len(tiles) + len(cells)} tiles; the limit per batch is {MAX_TILES}")
    common = {k: body[k] for k in COMMON if k in body and body[k] is not None}
    if "filters" in common:
        f = common["filters"]
        common["filters"] = tuple(f.split(",") if isinstance(f, str) else f)
    out = []
    items = [(None, t) for t in tiles] + [(n, skycell_box(man, n, float(body.get("scale", SKYCELL_SCALE))))
                                         for n in cells]
    for i, (name, t) in enumerate(items):
        try:
            req = BoxRequest(ra=float(t["ra"]), dec=float(t["dec"]), width_arcmin=float(t["w"]),
                             height_arcmin=float(t["h"]), scale_arcsec=float(t.get("scale", 0.11)), **common)
            out.append((name, req.normalised()))
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(f"tile {i}{' (' + name + ')' if name else ''}: {e}") from e
    return out


class WorkQueue:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._tls = threading.local()
        self.live: dict[tuple, Progress] = {}       # (work, idx) or (work, None) -> progress of running parts
        self._wake = threading.Event()
        # seq of a work item (long poll with since=): its own counter, plus the seq of its live
        # Progress objects (added to the counter when one ends, so seq never goes back), plus a
        # counter that grows when any work item starts or ends (queue positions change).
        self._seq: dict[str, int] = {}
        self._seq_all = 0
        self._seq_lock = threading.Lock()
        man = self.man()
        man.db.executescript(SCHEMA)
        # Restart: running parts go back to the queue (stored renders make repeats fast).
        man.db.execute("UPDATE work SET status='queued' WHERE status='running'")
        man.db.execute("UPDATE work_tiles SET status='queued' WHERE status='running'")
        self.thread = threading.Thread(target=self._loop, name="work-queue", daemon=True)
        self.thread.start()

    def man(self) -> Manifest:
        if not hasattr(self._tls, "man"):
            self._tls.man = Manifest(self.cfg.manifest_path)
            self._tls.man.db.executescript(SCHEMA)
        return self._tls.man

    # --- submit -----------------------------------------------------------------------
    def submit_batch(self, body: dict) -> dict:
        tiles = build_tiles(self.man(), body)
        budget = float(body.get("budget_gb", DEFAULT_BUDGET_GB))
        if not 0 <= budget <= 900:
            raise ValueError("budget_gb must be 0..900")
        wid = "b" + uuid.uuid4().hex[:11]
        man = self.man()
        spec = {k: v for k, v in body.items() if k not in ("tiles", "skycells")}
        spec["budget_gb"] = budget
        with man.tx():
            man.db.execute("INSERT INTO work VALUES (?,?,?,?,?,?,?,?,?,?)",
                           [wid, "batch", str(body.get("label", ""))[:200], "queued", time.time(), None, None,
                            json.dumps(spec, default=str), None, None])
            man.db.executemany("INSERT INTO work_tiles (work, idx, skycell, request_json, status) VALUES (?,?,?,?,?)",
                               [(wid, i, n, json.dumps(asdict(r), default=str), "queued")
                                for i, (n, r) in enumerate(tiles)])
        self._wake.set()
        return self.view(wid)

    def submit_export(self, body: dict) -> dict:
        from .export import ExportRequest

        body = dict(body)
        if body.get("batch"):
            body = {**self._batch_region(body["batch"]), **{k: v for k, v in body.items() if k != "batch"}}
        try:
            fields = {k: body[k] for k in ("ra", "dec", "width_arcmin", "height_arcmin", "scale_arcsec",
                                           "telescope", "filters", "profile", "fetch", "interp", "formats",
                                           "overlay", "label", "budget_gb", "program", "render_key")
                      if body.get(k) is not None}
            for short, long in (("w", "width_arcmin"), ("h", "height_arcmin"), ("scale", "scale_arcsec")):
                if short in body and long not in fields:
                    fields[long] = body[short]
            for k in ("filters", "formats"):
                if k in fields:
                    v = fields[k]
                    fields[k] = tuple(x.strip() for x in (v.split(",") if isinstance(v, str) else v) if x.strip())
            ereq = ExportRequest(**fields)
            layers = ereq.layers()  # validates
        except (KeyError, TypeError) as e:
            raise ValueError(f"export request: {e}") from e
        W, H = layers[0][0].size_px
        wid = "e" + uuid.uuid4().hex[:11]
        man = self.man()
        man.db.execute("INSERT INTO work VALUES (?,?,?,?,?,?,?,?,?,?)",
                       [wid, "export", ereq.label[:200], "queued", time.time(), None, None,
                        json.dumps({**asdict(ereq), "size_px": [W, H]}, default=str), None, None])
        self._wake.set()
        return self.view(wid)

    def _batch_region(self, bid: str) -> dict:
        """The region of a batch: the box around all its tiles, with the batch's common settings."""
        man = self.man()
        w = man.db.execute("SELECT spec_json FROM work WHERE id=? AND kind='batch'", [bid]).fetchone()
        if not w:
            raise ValueError(f"unknown batch {bid}")
        reqs = [json.loads(r[0]) for r in man.db.execute("SELECT request_json FROM work_tiles WHERE work=?", [bid])]
        from .skybox import tan_inverse_deg

        ra0 = float(np.degrees(np.arctan2(np.mean([math.sin(math.radians(r["ra"])) for r in reqs]),
                                          np.mean([math.cos(math.radians(r["ra"])) for r in reqs])))) % 360
        dec0 = float(np.mean([r["dec"] for r in reqs]))
        xs, ys = [], []
        for r in reqs:
            for sx in (-1, 1):
                for sy in (-1, 1):
                    xi, eta = tan_project(np.array([r["ra"]]), np.array([r["dec"]]), ra0, dec0)
                    xs.append(float(xi[0]) + sx * r["width_arcmin"] / 2)
                    ys.append(float(eta[0]) + sy * r["height_arcmin"] / 2)
        ra, dec = tan_inverse_deg((max(xs) + min(xs)) / 2 / 60, (max(ys) + min(ys)) / 2 / 60, ra0, dec0)
        spec = json.loads(w[0])
        first = reqs[0]
        return {"ra": ra, "dec": dec, "width_arcmin": max(xs) - min(xs), "height_arcmin": max(ys) - min(ys),
                "scale_arcsec": first["scale_arcsec"], "telescope": first["telescope"],
                "filters": first["filters"] or None, "profile": spec.get("profile") or "core",
                "interp": first["interp"], "fetch": bool(spec.get("fetch", True))}

    # --- control and views -------------------------------------------------------------
    def cancel(self, wid: str) -> dict:
        man = self.man()
        if not man.db.execute("SELECT 1 FROM work WHERE id=?", [wid]).fetchone():
            raise KeyError(wid)
        with man.tx():
            man.db.execute("UPDATE work SET status='cancelled', finished=? WHERE id=? AND status IN ('queued','running')",
                           [time.time(), wid])
            man.db.execute("UPDATE work_tiles SET status='cancelled' WHERE work=? AND status='queued'", [wid])
        self._bump()
        return self.view(wid)

    def _bump(self, wid: str | None = None, n: int = 1) -> None:
        with self._seq_lock:
            if wid is None:
                self._seq_all += n
            else:
                self._seq[wid] = self._seq.get(wid, 0) + n

    def _retire(self, key: tuple) -> None:
        """Remove a live Progress; its seq stays counted in the work item's seq."""
        p = self.live.pop(key, None)
        if p is not None:
            self._bump(key[0], p.seq + 1)

    def seq(self, wid: str) -> int:
        with self._seq_lock:
            base = self._seq.get(wid, 0) + self._seq_all
        return base + sum(p.seq for (w, _), p in list(self.live.items()) if w == wid)

    def _status(self, wid: str) -> str:
        r = self.man().db.execute("SELECT status FROM work WHERE id=?", [wid]).fetchone()
        return r[0] if r else "missing"

    def view(self, wid: str, jobs: bool = True) -> dict:
        man = self.man()
        w = man.db.execute("SELECT * FROM work WHERE id=?", [wid]).fetchone()
        if not w:
            raise KeyError(wid)
        v = {"id": wid, "kind": w["kind"], "label": w["label"], "status": w["status"],
             "created": w["created"], "elapsed_s": round((w["finished"] or time.time()) - (w["started"] or w["created"]), 1),
             "seq": self.seq(wid)}
        if w["error"]:
            v["error"] = w["error"]
        if w["status"] == "queued":                # 1 = the next batch or export to start
            v["queue_position"] = 1 + man.db.execute(
                "SELECT count(*) FROM work WHERE status='queued' AND created < ?", [w["created"]]).fetchone()[0]
        spec = json.loads(w["spec_json"])
        if w["kind"] == "batch":
            v["batch"] = wid
            rows = man.db.execute("SELECT * FROM work_tiles WHERE work=? ORDER BY idx", [wid]).fetchall()
            counts = {k: 0 for k in ("queued", "running", "done", "empty", "error", "cancelled")}
            for r in rows:
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            v["counts"] = counts
            v["n"] = len(rows)
            v["downloaded_files"] = int(sum(r["downloaded"] or 0 for r in rows))
            v["download_gb"] = round(sum(r["download_gb"] or 0 for r in rows), 2)
            v["budget_gb"] = spec.get("budget_gb")
            v["budget_reached"] = v["download_gb"] >= float(spec.get("budget_gb") or 0)
            # Download progress of the whole batch: the running tiles' download/partial steps.
            snaps = {}
            for r in rows:
                p = self.live.get((wid, r["idx"]))
                if p is not None and r["status"] == "running":
                    sn = p.snapshot()
                    if sn is not None:
                        snaps[r["idx"]] = sn
            dl = [x for x in snaps.values() if x["step"] in ("download", "partial")]
            if dl:
                agg = {k: sum(x.get(k) or 0 for x in dl) for k in ("files_done", "files_total", "bytes_done",
                                                                       "bytes_total", "rate_bps")}
                left = agg["bytes_total"] - agg["bytes_done"]
                agg["eta_s"] = round(left / agg["rate_bps"]) if agg["rate_bps"] > 0 and agg["bytes_total"] else None
                v["download"] = agg
            queued_idx = [r["idx"] for r in rows if r["status"] == "queued"]
            if jobs:
                v["jobs"] = []
                for r in rows:
                    p = self.live.get((wid, r["idx"]))
                    j = {"job": f"{wid}-{r['idx']}", "idx": r["idx"], "skycell": r["skycell"], "status": r["status"],
                         "stage": p.stage if p and r["status"] == "running" else r["status"],
                         "detail": p.detail if p and r["status"] == "running" else None,
                         "downloaded": r["downloaded"] or 0, "error": r["error"]}
                    if r["idx"] in snaps:
                        j["progress"] = {k: snaps[r["idx"]][k] for k in
                                         ("step", "files_done", "files_total", "bytes_done", "bytes_total")
                                         if k in snaps[r["idx"]]}
                    elif r["status"] == "queued":
                        j["queue_position"] = 1 + queued_idx.index(r["idx"])
                    req = json.loads(r["request_json"])
                    j["tile"] = {"ra": req["ra"], "dec": req["dec"], "w": req["width_arcmin"],
                                 "h": req["height_arcmin"], "scale": req["scale_arcsec"]}
                    if r["png"]:
                        j["png_url"] = f"/files/{r['png']}"
                        j["key"] = r["key"]
                    v["jobs"].append(j)
        else:
            v["export"] = wid
            v["size_px"] = spec.get("size_px")
            p = self.live.get((wid, None))
            v["stage"] = p.stage if p and w["status"] == "running" else w["status"]
            v["detail"] = p.detail if p and w["status"] == "running" else None
            sn = p.snapshot() if p and w["status"] == "running" else None
            if sn is not None:
                v["progress"] = sn
            if w["result_json"]:
                res = json.loads(w["result_json"])
                v["files"] = {name: {**f, "url": f"/exports/{wid}/{name}"} for name, f in res.get("files", {}).items()}
                v["meta_url"] = f"/exports/{wid}/meta.json"
                v["timing"] = res.get("timing")
            v["request"] = spec
        return v

    def list(self, kind: str | None = None, limit: int = 50) -> list[dict]:
        q = "SELECT id FROM work" + (" WHERE kind=?" if kind else "") + " ORDER BY created DESC LIMIT ?"
        return [self.view(r[0], jobs=False) for r in self.man().db.execute(q, ([kind] if kind else []) + [limit])]

    def wait(self, wid: str, timeout: float, since: int | None = None) -> dict:
        """Until the work ends or the timeout; with since: also when its seq grows, but not
        before 1 s (as GET /jobs/{id})."""
        t0 = time.time()
        end = t0 + timeout
        while time.time() < end and self._status(wid) in ("queued", "running"):
            if since is not None and self.seq(wid) > since and time.time() - t0 >= min(1.0, timeout):
                break
            time.sleep(0.2 if since is not None else 0.5)
        return self.view(wid)

    # --- the worker ----------------------------------------------------------------------
    def _loop(self) -> None:
        while True:
            try:
                r = self.man().db.execute("SELECT id, kind FROM work WHERE status='queued' ORDER BY created LIMIT 1"
                                          ).fetchone()
                if not r:
                    self._wake.wait(10)
                    self._wake.clear()
                    continue
                self.man().db.execute("UPDATE work SET status='running', started=COALESCE(started, ?) WHERE id=?",
                                      [time.time(), r[0]])
                self._bump()                       # queue positions of the waiting items change
                try:
                    res = self._run_batch(r[0]) if r[1] == "batch" else self._run_export(r[0])
                    if self._status(r[0]) == "running":
                        self.man().db.execute("UPDATE work SET status=?, finished=?, result_json=? WHERE id=?",
                                              [res.get("status", "done"), time.time(),
                                               json.dumps(res, default=str), r[0]])
                        if r[1] == "export" and res.get("status", "done") == "done":
                            from . import target_links

                            target_links.notify("export", r[0])          # T2 automatic target links
                except Exception as e:  # noqa: BLE001
                    log.exception("work %s failed", r[0])
                    self.man().db.execute("UPDATE work SET status='error', finished=?, error=? WHERE id=?",
                                          [time.time(), f"{e}\n{traceback.format_exc()[-1500:]}", r[0]])
                finally:
                    self._retire((r[0], None))
                    self._bump()
            except Exception:  # noqa: BLE001 - the loop must not die
                log.exception("work queue loop")
                time.sleep(5)

    def _run_batch(self, wid: str) -> dict:
        spec = json.loads(self.man().db.execute("SELECT spec_json FROM work WHERE id=?", [wid]).fetchone()[0])
        budget = float(spec.get("budget_gb", DEFAULT_BUDGET_GB))
        lock = threading.Lock()

        def used_gb() -> float:
            return float(self.man().db.execute("SELECT COALESCE(sum(download_gb), 0) FROM work_tiles WHERE work=?",
                                               [wid]).fetchone()[0])

        def one(idx: int) -> None:
            man = self.man()
            if self._status(wid) != "running":
                return
            row = man.db.execute("SELECT * FROM work_tiles WHERE work=? AND idx=?", [wid, idx]).fetchone()
            if row["status"] != "queued":
                return
            d = json.loads(row["request_json"])
            d["filters"] = tuple(d["filters"]) if d.get("filters") is not None else None
            req = BoxRequest(**d)
            with lock:
                if req.fetch and used_gb() >= budget:
                    req.fetch = False  # the batch download budget is used up: local data only
            prog = Progress(job=f"{wid}-{idx}")
            self.live[(wid, idx)] = prog
            man.db.execute("UPDATE work_tiles SET status='running' WHERE work=? AND idx=?", [wid, idx])
            self._bump(wid)
            t0 = time.time()
            try:
                res = render_box(self.cfg, man, req, prog)
                f = res.get("fetch") or {}
                dl = (f.get("download") or {}).get("done", 0) if isinstance(f, dict) else 0
                reads = ((res.get("jwst") or {}).get("reads") or {}).values()
                gb = (float(f.get("download_gb", 0) or 0) if isinstance(f, dict) else 0.0) + \
                    sum(r.get("mb", 0) for r in reads if r.get("source") == "range") / 1000
                dl += sum(1 for r in reads if r.get("source") == "range" or "download_s" in r)
                man.db.execute("UPDATE work_tiles SET status=?, key=?, png=?, downloaded=?, download_gb=?, seconds=?, "
                               "finished=?, error=? WHERE work=? AND idx=?",
                               [res.get("status", "done"), res.get("key"), res.get("png"), dl, round(gb, 3),
                                round(time.time() - t0, 1), time.time(),
                                res.get("reason") if res.get("status") == "empty" else None, wid, idx])
                if res.get("status", "done") == "done" and res.get("key"):
                    from . import target_links

                    target_links.notify("render", res["key"])               # T2 automatic target links
            except Exception as e:  # noqa: BLE001 - one tile must not stop the batch
                man.db.execute("UPDATE work_tiles SET status='error', error=?, seconds=?, finished=? "
                               "WHERE work=? AND idx=?", [str(e)[:1000], round(time.time() - t0, 1), time.time(),
                                                          wid, idx])
            finally:
                self._retire((wid, idx))

        todo = [r[0] for r in self.man().db.execute(
            "SELECT idx FROM work_tiles WHERE work=? AND status='queued' ORDER BY idx", [wid])]
        with ThreadPoolExecutor(BATCH_PARALLEL) as ex:
            list(ex.map(one, todo))
        v = self.view(wid, jobs=False)
        return {"status": "cancelled" if self._status(wid) == "cancelled" else "done", "counts": v["counts"]}

    def _run_export(self, wid: str) -> dict:
        from .export import ExportRequest, run_export

        spec = json.loads(self.man().db.execute("SELECT spec_json FROM work WHERE id=?", [wid]).fetchone()[0])
        spec.pop("size_px", None)
        for k in ("filters", "formats"):
            if spec.get(k) is not None:
                spec[k] = tuple(spec[k])
        prog = Progress(job=wid)
        self.live[(wid, None)] = prog
        out_dir = self.cfg.products_dir / "exports" / wid
        return run_export(self.cfg, self.man(), ExportRequest(**spec), out_dir, prog,
                          cancelled=lambda: self._status(wid) == "cancelled")
