"""Home worker: takes cloud jobs from the DynamoDB job table, runs the pipeline, uploads results to S3.

Runs next to the local API (separate process, same data root, same GPU daemon); it opens only
outbound HTTPS connections (DynamoDB and S3 us-east-1). docs/cloud-design.md, "Job protocol":
poll the dispatch-lease index, claim with a conditional write (attempts = fencing token),
renew the lease every minute, end the job with a fenced write.

    rp cloud-worker --name c240      (environment: ROMAN_JOBS_TABLE, ROMAN_BUCKET, AWS credentials)
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import random
import re
import shutil
import socket
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..config import Config
from ..skybox import Progress
from .messages import JobLimit, clean_detail, member_message, safe_text

log = logging.getLogger(__name__)

HEARTBEAT_S = 60          # worker heartbeat and job lease renewal (the lease lasts aws.LEASE_S)
PROGRESS_MIN_S = 5        # DynamoDB stage writes: at most this often (and at each stage change)
PROGRESS_TICK_S = 10      # step progress (files, bytes, rate, eta): at most one write per this, when it changed
POLL_S = 5                # wait between empty polls (with +-20 % jitter)
POLL_LIMIT = 10           # candidates per poll; tried in random order (several workers spread out)
BACKOFF_MIN_S, BACKOFF_MAX_S = 15, 300   # after a failed poll (network outage): doubles, with jitter
BATCH_PARALLEL = 2        # as the local queue (batch.BATCH_PARALLEL)
HARD_STOP_S = 120         # after the time limit: if the job has not stopped by then, the process exits
PNG_RE = re.compile(r"^[0-9a-f]{16}\.png$")   # render PNG names (content keys)
CONTENT_TYPES = {".png": "image/png", ".json": "application/json", ".tif": "image/tiff",
                 ".fits": "application/fits", ".bin": "application/octet-stream", ".ecsv": "text/plain; charset=utf-8"}


def worker_client_config():
    """botocore client settings of the home worker. account_id_endpoint_mode="disabled" keeps the
    endpoint dynamodb.<region>.amazonaws.com (inside the published DYNAMODB ranges that the LAB
    firewall allows), whatever credentials are used later."""
    from botocore.config import Config as BotoConfig

    return BotoConfig(connect_timeout=5, read_timeout=30, retries={"mode": "standard", "max_attempts": 4},
                      account_id_endpoint_mode="disabled")


def content_type(p: Path) -> str:
    return CONTENT_TYPES.get(p.suffix.lower()) or mimetypes.guess_type(p.name)[0] or "application/octet-stream"


class CloudProgress(Progress):
    """skybox.Progress that also writes the stage to the job item (throttled). With a deadline,
    the next progress step after it raises JobLimit: the pipeline stops at a clean point."""

    def __init__(self, push, deadline: float | None = None, limit_text: str = "", names=()):
        super().__init__()
        self._push, self._last, self._last_stage = push, 0.0, None
        self.deadline, self.limit_text, self.names = deadline, limit_text, tuple(names)

    def set(self, stage: str, detail: str = "") -> None:
        if self.deadline is not None and time.time() > self.deadline:
            raise JobLimit(self.limit_text)
        super().set(stage, detail)
        now = time.time()
        if stage != self._last_stage or now - self._last >= PROGRESS_MIN_S:
            self._last, self._last_stage = now, stage
            self._push(stage, clean_detail(detail, self.names), self.snapshot())   # no host names or paths (F10)


class Worker:
    def __init__(self, cfg: Config, cloud, name: str | None = None):
        self.cfg, self.cloud = cfg, cloud
        self.name = name or socket.gethostname()
        self.current: str | None = None
        self.stop = threading.Event()
        self.max_upload: int | None = None     # bytes, for the current job
        self.uploaded = 0
        # Names that must not reach a job item (F10): GPU host, this host, bucket, table.
        self.names = tuple(n for n in {cfg.gpu.host, socket.gethostname(), getattr(cloud, "bucket", None),
                                       getattr(cloud, "table_name", None)} if n)

    def man(self):
        from ..manifest import Manifest

        return Manifest(self.cfg.manifest_path)

    # --- loop -------------------------------------------------------------------------
    def run_forever(self) -> None:
        threading.Thread(target=self._beat, name="cloud-worker-heartbeat", daemon=True).start()
        log.info("cloud worker %s: waiting for jobs", self.name)
        backoff = 0.0
        while not self.stop.is_set():
            try:
                done = self.poll_once()
                backoff = 0.0
                if done is None:
                    self.stop.wait(POLL_S * random.uniform(0.8, 1.2))
            except Exception:
                backoff = min(BACKOFF_MAX_S, max(BACKOFF_MIN_S, backoff * 2))
                log.exception("cloud worker poll failed; next try in about %.0f s", backoff)
                self.stop.wait(backoff * random.uniform(0.8, 1.2))

    def _beat(self) -> None:
        while not self.stop.is_set():
            try:
                info = {"job": self.current, "host": socket.gethostname()}
                try:      # free space on the data disk, for the daily usage report (cloud/usage.py)
                    import shutil

                    info["data_free_gb"] = round(shutil.disk_usage(self.cfg.root).free / 1e9, 1)
                except OSError:
                    pass
                self.cloud.worker_heartbeat(self.name, info, time.time())
            except Exception:
                log.warning("worker heartbeat failed", exc_info=True)
            self.stop.wait(HEARTBEAT_S)

    def poll_once(self) -> str | None:
        """Claim and run one job; None when there was nothing to claim."""
        ids = self.cloud.poll(time.time(), POLL_LIMIT)
        random.shuffle(ids)
        for jid in ids:
            item = self.cloud.claim(jid, self.name, time.time())
            if item is not None:
                return self.run(item)
            try:      # a cancelled job whose worker stopped would block the queue (security review A6)
                if self.cloud.end_cancelled(jid, time.time()):
                    log.info("cloud job %s: ended as cancelled (cancel flag, expired lease)", jid)
            except Exception:  # noqa: BLE001
                log.warning("end_cancelled failed for %s", jid, exc_info=True)
        return None

    # --- one job ------------------------------------------------------------------------
    def run(self, item: dict) -> str:
        """Run a claimed job. Returns what happened (for logs and tests)."""
        from .aws import MAX_ATTEMPTS
        from .jobs import MEMBER, worker_limits

        jid, attempt = item["id"], int(item["attempts"])
        fin = {"owner": item.get("owner"), "counted": bool(item.get("counted"))}
        if attempt > MAX_ATTEMPTS:
            self.cloud.finish(jid, self.name, attempt, "error", time.time(),
                              error=f"stopped after {MAX_ATTEMPTS} attempts: the worker failed or lost the job "
                                    "each time (crash, outage or a job that stops the worker)", **fin)
            return "error"
        # Limits from the item (the API wrote them; a member cannot). Older items: member limits.
        lim = json.loads(item.get("limits") or "null") or worker_limits(MEMBER, item["kind"])
        runtime = float(lim["runtime_s"])
        self.max_upload, self.uploaded = int(lim["max_upload_bytes"]), 0
        self.public = lim.get("tier") == "public"   # anonymous: local data only, results tagged for expiry
        limit_text = f"time limit of {runtime / 60:.0f} min reached ({lim.get('tier', 'member')} limit)"
        deadline = time.time() + runtime
        self.current = jid
        lost = threading.Event()
        cancel = threading.Event()
        lease_stop = threading.Event()

        pushed = {"seq": None}

        def push(stage, detail, snap):
            try:
                pushed["seq"] = (snap or {}).get("seq")
                if not self.cloud.progress(jid, self.name, attempt, stage, detail, time.time(), snapshot=snap):
                    lost.set()
            except Exception:
                log.warning("progress write failed", exc_info=True)

        def ticker():
            """Step progress (download bytes, files): one write per PROGRESS_TICK_S when it changed."""
            while not lease_stop.wait(PROGRESS_TICK_S):
                snap = prog.snapshot()
                if snap is not None and snap.get("seq") != pushed["seq"]:
                    push(prog.stage, clean_detail(prog.detail, self.names), snap)

        def lease():
            while not lease_stop.wait(HEARTBEAT_S):
                try:
                    if self.cloud.cancel_requested(jid):
                        cancel.set()
                    if not self.cloud.progress(jid, self.name, attempt, prog.stage, prog.detail, time.time()):
                        lost.set()
                except Exception:
                    log.warning("lease renewal failed", exc_info=True)

        def watchdog():
            # The cooperative stop failed (for example a hung download): end the job, then the process.
            if lease_stop.wait(max(0.0, deadline - time.time()) + HARD_STOP_S):
                return
            log.error("cloud job %s still running %d s after its time limit: ending the worker process",
                      jid, HARD_STOP_S)
            try:
                self.cloud.finish(jid, self.name, attempt, "error", time.time(), error=f"{limit_text} (job {jid})", **fin)
            finally:
                os._exit(3)   # systemd restarts the worker (Restart=on-failure)

        prog = CloudProgress(push, deadline, limit_text, self.names)
        threading.Thread(target=lease, name=f"lease-{jid}", daemon=True).start()
        threading.Thread(target=ticker, name=f"progress-{jid}", daemon=True).start()
        threading.Thread(target=watchdog, name=f"watchdog-{jid}", daemon=True).start()
        log.info("cloud job %s (%s) attempt %d started (limit %.0f s)", jid, item["kind"], attempt, runtime)
        over = lambda: time.time() > deadline  # noqa: E731
        try:
            spec = json.loads(item["spec"])
            if self.public and item["kind"] != "skybox":
                raise JobLimit("public rendering supports kind skybox only")
            res = RUNNERS[item["kind"]](self, jid, spec, prog, lambda: cancel.is_set() or lost.is_set() or over())
            status = res.pop("status", "done")
            if lost.is_set():
                return "lost"
            if cancel.is_set():
                status = "cancelled"
            elif over():
                if not self.cloud.finish(jid, self.name, attempt, "error", time.time(),
                                         error=f"{limit_text} (job {jid})", **fin):
                    return "lost"
                return "error"
            if not self.cloud.finish(jid, self.name, attempt, status, time.time(), result=res, **fin):
                return "lost"
            return status
        except JobLimit as e:
            log.warning("cloud job %s: %s", jid, e)
            if not self.cloud.finish(jid, self.name, attempt, "error", time.time(),
                                     error=member_message(e, prog.stage, jid), **fin):
                return "lost"
            return "error"
        except Exception as e:  # noqa: BLE001 - the job fails, the worker goes on
            log.error("cloud job %s failed at stage %s\n%s", jid, prog.stage, traceback.format_exc())
            msg = member_message(e, prog.stage, jid, names=self.names)   # the full text stays in the journal
            if not self.cloud.finish(jid, self.name, attempt, "error", time.time(), error=msg, **fin):
                return "lost"
            return "error"
        finally:
            lease_stop.set()
            self.current = None
            self.max_upload = None

    def upload(self, p: Path, key: str) -> None:
        """Upload one result file within the job's upload limit."""
        size = p.stat().st_size
        if self.max_upload is not None and self.uploaded + size > self.max_upload:
            raise JobLimit(f"output larger than the upload limit of {self.max_upload / 1e9:.0f} GB for this job")
        self.cloud.upload(p, key, content_type(p), tagging="class=public" if getattr(self, "public", False) else None)
        self.uploaded += size
        try:
            self.cloud.count_upload(time.time(), size, bool(getattr(self, "public", False)))
        except Exception:  # noqa: BLE001 - statistics only
            log.warning("upload counter failed", exc_info=True)

    # --- results ----------------------------------------------------------------------
    def upload_render(self, info: dict) -> tuple[list[dict], dict]:
        """Upload a stored skybox render (png, json, bands) to data/skybox/; the catalog entry."""
        d = self.cfg.products_dir / "skybox"
        names = [info["png"], f"{info['key']}.json"] + ([info["bands"]["file"]] if info.get("bands") else [])
        files, new = [], 0
        for n in names:
            p, key = d / n, f"data/skybox/{n}"
            if not self.cloud.exists(key):   # content-addressed: an existing object is the same render
                self.upload(p, key)
                new += 1
            files.append({"name": n, "s3_key": key, "bytes": p.stat().st_size})
        req = info.get("request") or {}
        prof = info.get("profile")
        entry = {"key": info["key"], "png": f"data/skybox/{info['png']}", "json": f"data/skybox/{info['key']}.json",
                 "telescope": info.get("telescope") or req.get("telescope"), "filters": req.get("filters"),
                 "profile": prof.get("name") if isinstance(prof, dict) else prof,
                 "ra": req.get("ra"), "dec": req.get("dec"), "w": req.get("width_arcmin"),
                 "h": req.get("height_arcmin"), "scale": req.get("scale_arcsec"), "created": time.time()}
        if info.get("mode"):  # a composite
            entry.update({"kind": "composite", "base": info.get("base"), "top": info.get("top")})
        marker = d / f"{info['key']}.public"     # local copy of a public-only render: cleaned up like S3
        if getattr(self, "public", False) and new == len(names):    # files tagged class=public: they expire
            from .jobs import PUBLIC_RESULT_DAYS

            entry["expires"] = entry["created"] + PUBLIC_RESULT_DAYS * 86400
            marker.touch()
        elif not getattr(self, "public", False):
            marker.unlink(missing_ok=True)         # a member uses it too: keep it
        return files, entry

    def fetch_render(self, key: str) -> None:
        """A render that is in S3 but not in the local store (made by another worker)."""
        d = self.cfg.products_dir / "skybox"
        if (d / f"{key}.json").exists():
            return
        d.mkdir(parents=True, exist_ok=True)
        try:
            meta = json.loads(self.cloud.s3.get_object(Bucket=self.cloud.bucket,
                                                       Key=f"data/skybox/{key}.json")["Body"].read())
        except Exception as e:
            raise ValueError(f"unknown render {key}") from e
        png = meta.get("png") if isinstance(meta, dict) else None
        if not isinstance(png, str) or not PNG_RE.match(png):   # a local file name: no paths (F5)
            raise ValueError(f"render {key}: bad PNG name in its metadata")
        self.cloud.s3.download_file(self.cloud.bucket, f"data/skybox/{png}", str(d / png))
        (d / f"{key}.json").write_text(json.dumps(meta))


# --- runners: (worker, job id, spec, progress, cancelled) -> result dict ------------------

BOX_FIELDS = ("ra", "dec", "width_arcmin", "height_arcmin", "scale_arcsec", "telescope", "filters", "profile",
              "fetch", "interp", "program", "bands")


def _box_request(spec: dict):
    from ..skybox import BoxRequest

    d = {k: spec[k] for k in BOX_FIELDS if k in spec}
    if d.get("filters") is not None:
        d["filters"] = tuple(d["filters"])
    if spec.get("budget_gb") == 0:
        d["fetch"] = False
    return BoxRequest(**d).normalised()


def _link(kind: str, key: str) -> None:
    """T2 automatic target links (background thread; never fails the job)."""
    from .. import target_links

    target_links.notify(kind, key)


def _link_export(jid: str, out_dir: Path) -> None:
    from .. import target_links
    from .targets import footprint_from_wcs

    try:
        m = json.loads((out_dir / "meta.json").read_text())
        fp = footprint_from_wcs(m.get("wcs") or {})
        if fp:
            req = m.get("request") or {}
            target_links.notify("export", jid, {"footprint": fp, "filters": req.get("filters"),
                                                "programs": m.get("programs")}, out_dir / "image.png")
    except (OSError, ValueError):
        pass


def run_skybox(w: Worker, jid: str, spec: dict, prog, cancelled) -> dict:
    from ..skybox import render_box, snap_request

    if getattr(w, "public", False):   # again here (the API forces it too): no downloads, no MAST partial reads
        spec = {**spec, "budget_gb": 0, "fetch": False, "bands": False}
    from ..diskguard import check as disk_check

    # Renders write to the data disk too (security review A2): the same stop as for downloads.
    disk_check(w.cfg.root, 0, what="Renders")
    req = _box_request(spec)
    if spec.get("snap", True):        # as the local API: a grid-aligned box, for render-cache hits
        req = snap_request(req)
    info = render_box(w.cfg, w.man(), req, prog, max_fetch_gb=float(spec.get("budget_gb", 20)))
    if info.get("status") == "empty":
        return {"status": "empty", "reason": safe_text(info.get("reason"), w.names) or "no data for this box"}
    files, entry = w.upload_render(info)
    w.cloud.catalog_add([entry])
    _link("render", info["key"])
    return {"key": info["key"], "files": files, "wcs": info.get("wcs"), "cached": bool(info.get("cached"))}


def run_batch(w: Worker, jid: str, spec: dict, prog, cancelled) -> dict:
    from ..batch import build_tiles
    from ..skybox import render_box

    body = {k: v for k, v in spec.items() if k not in ("tiles", "budget_gb")}
    if spec.get("tiles"):
        body["tiles"] = [{"ra": t["ra"], "dec": t["dec"], "w": t["width_arcmin"], "h": t["height_arcmin"],
                          "scale": t["scale_arcsec"]} for t in spec["tiles"]]
    tiles = build_tiles(w.man(), body)
    budget = float(spec.get("budget_gb", 20))
    used = [0.0]
    lock = threading.Lock()
    out: list[dict] = [{} for _ in tiles]
    done = [0]

    def one(i: int) -> None:
        name, req = tiles[i]
        r = {"idx": i, "skycell": name, "tile": {"ra": req.ra, "dec": req.dec, "w": req.width_arcmin,
                                                 "h": req.height_arcmin, "scale": req.scale_arcsec}}
        if cancelled():
            out[i] = {**r, "status": "cancelled"}
            return
        with lock:
            left = budget - used[0]
        if req.fetch and left <= 0:
            req.fetch = False  # the batch download budget is used up: local data only
        tp = Progress()
        try:
            info = render_box(w.cfg, w.man(), req, tp, max_fetch_gb=max(left, 0.001))
            f = info.get("fetch") or {}
            gb = float(f.get("download_gb", 0) or 0) if isinstance(f, dict) else 0.0
            with lock:
                used[0] += gb
            if info.get("status") == "empty":
                out[i] = {**r, "status": "empty", "reason": safe_text(info.get("reason"), w.names) or "no data"}
            else:
                files, entry = w.upload_render(info)
                w.cloud.catalog_add([entry])
                _link("render", info["key"])
                out[i] = {**r, "status": "done", "key": info["key"], "png": f"data/skybox/{info['png']}",
                          "files": files}
        except Exception as e:  # noqa: BLE001 - one tile must not stop the batch
            log.error("cloud job %s tile %d failed at stage %s\n%s", jid, i, tp.stage, traceback.format_exc())
            out[i] = {**r, "status": "error", "error": member_message(e, tp.stage, jid, tile=i, names=w.names)}
        with lock:
            done[0] += 1
            prog.set("tiles", f"{done[0]}/{len(tiles)}")
            prog.set_files("tiles", done[0], len(tiles))

    prog.set("tiles", f"0/{len(tiles)}")
    with ThreadPoolExecutor(BATCH_PARALLEL) as ex:
        list(ex.map(one, range(len(tiles))))
    counts: dict[str, int] = {}
    for t in out:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    files = [f for t in out for f in t.pop("files", [])]
    return {"status": "cancelled" if cancelled() else "done", "counts": counts, "tiles": out,
            "download_gb": round(used[0], 3), "files": files}


def run_export(w: Worker, jid: str, spec: dict, prog, cancelled) -> dict:
    from ..export import ExportRequest
    from ..export import run_export as _run

    if spec.get("render_key") and list(spec.get("formats") or []) == ["fits"]:
        # The FITS of a stored render: the render's own plan and cells (MAST partial reads included),
        # not a new export plan (that one reads local coadds only).
        from ..skybox import render_fits

        key = spec["render_key"]
        w.fetch_render(key)
        res = render_fits(w.cfg, w.man(), key, prog, max_fetch_gb=float(spec.get("budget_gb", 20)))
        p = w.cfg.products_dir / "skybox" / res["fits"]
        prog.set("upload", "S3")
        s3key = f"members/exports/{jid}/{key}.fits"
        w.upload(p, s3key)
        _link("fits", key)
        return {"files": [{"name": p.name, "s3_key": s3key, "bytes": p.stat().st_size}], "render_key": key,
                "wcs": res.get("wcs")}

    d = {k: spec[k] for k in ("ra", "dec", "width_arcmin", "height_arcmin", "scale_arcsec", "telescope", "filters",
                              "profile", "fetch", "interp", "formats", "overlay", "program", "render_key") if k in spec}
    for k in ("filters", "formats"):
        if d.get(k) is not None:
            d[k] = tuple(d[k])
    d["budget_gb"] = float(spec.get("budget_gb", 20))
    if d["budget_gb"] == 0:
        d["fetch"] = False
    ereq = ExportRequest(label=f"cloud {jid}", **d)
    out_dir = w.cfg.products_dir / "exports" / jid
    try:
        res = _run(w.cfg, w.man(), ereq, out_dir, prog, cancelled=cancelled)
        if res.get("status") == "cancelled":
            return {"status": "cancelled"}
        out = [p for p in sorted(out_dir.iterdir()) if p.is_file() and not p.name.startswith("work_")]
        total = sum(p.stat().st_size for p in out)
        if w.max_upload is not None and total > w.max_upload:   # check all before the first upload
            raise JobLimit(f"export of {total / 1e9:.1f} GB is larger than the upload limit of "
                           f"{w.max_upload / 1e9:.0f} GB for this job")
        prog.set("upload", "S3")
        files = []
        for p in out:
            key = f"members/exports/{jid}/{p.name}"
            w.upload(p, key)
            files.append({"name": p.name, "s3_key": key, "bytes": p.stat().st_size})
        _link_export(jid, out_dir)                 # before the directory goes: footprint and thumbnail now
        return {"files": files, "size_px": res.get("size")}
    finally:
        shutil.rmtree(out_dir, ignore_errors=True)   # the S3 copy is the result; no copy stays on tank


def run_composite(w: Worker, jid: str, spec: dict, prog, cancelled) -> dict:
    from ..export import composite_skybox

    for k in (spec["base"], spec["top"]):
        w.fetch_render(k)
    prog.set("composite", "")
    info = composite_skybox(w.cfg, spec["base"], spec["top"], float(spec.get("opacity", 0.7)),
                            spec.get("mode", "overlay"))
    base = json.loads((w.cfg.products_dir / "skybox" / f"{spec['base']}.json").read_text())
    files, entry = w.upload_render({**info, "request": base.get("request") or {}, "telescope": "composite",
                                    "profile": None, "base": spec["base"], "top": spec["top"]})
    w.cloud.catalog_add([entry])
    _link("composite", info["key"])
    return {"key": info["key"], "files": files}


def run_analyze(w: Worker, jid: str, spec: dict, prog, cancelled) -> dict:
    """Phase 1 of the render analysis: the render's FITS (made if missing, through the render path),
    then render_analysis on the C240 CPU; files to members/analysis/<job id>/, the summary inline."""
    from ..diskguard import check as disk_check
    from ..render_analysis import FILES, run_analysis, summary
    from ..skybox import render_fits
    from .regions import RegionError, normalise_regions

    disk_check(w.cfg.root, 0, what="Analyses")
    key, params = spec["render"], spec["params"]
    w.fetch_render(key)
    prog.set("fits", "render FITS")
    render_fits(w.cfg, w.man(), key, prog)
    info = json.loads((w.cfg.products_dir / "skybox" / f"{key}.json").read_text())
    wcs = info.get("wcs") or {}
    try:
        regions = normalise_regions(spec.get("regions"), wcs, wcs.get("naxis"))  # again here (defence)
    except RegionError as e:
        raise ValueError(e.job_text()) from None                               # the job view adds error_region
    res, out_dir, cached = run_analysis(w.cfg.products_dir, key, info, params, regions, prog)
    prog.set("upload", "S3")
    files = []
    for name in FILES:
        p = out_dir / name
        s3key = f"members/analysis/{jid}/{name}"
        w.upload(p, s3key)
        files.append({"name": name, "s3_key": s3key, "bytes": p.stat().st_size})
    _link("analysis", res["analysis_id"])
    return {"files": files, "render_key": key, "analysis_id": res["analysis_id"], "analysis": summary(res),
            "cached": cached}


RUNNERS = {"skybox": run_skybox, "batch": run_batch, "export": run_export, "composite": run_composite,
           "analyze": run_analyze}
