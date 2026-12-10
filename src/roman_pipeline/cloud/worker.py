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
import random
import socket
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ..config import Config
from ..skybox import Progress

log = logging.getLogger(__name__)

HEARTBEAT_S = 60          # worker heartbeat and job lease renewal (the lease lasts aws.LEASE_S)
PROGRESS_MIN_S = 5        # DynamoDB progress writes: at most this often (and at each stage change)
POLL_S = 5                # wait between empty polls (with +-20 % jitter)
POLL_LIMIT = 10           # candidates per poll; tried in random order (several workers spread out)
BACKOFF_MIN_S, BACKOFF_MAX_S = 15, 300   # after a failed poll (network outage): doubles, with jitter
BATCH_PARALLEL = 2        # as the local queue (batch.BATCH_PARALLEL)
CONTENT_TYPES = {".png": "image/png", ".json": "application/json", ".tif": "image/tiff",
                 ".fits": "application/fits", ".bin": "application/octet-stream"}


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
    """skybox.Progress that also writes the stage to the job item (throttled)."""

    def __init__(self, push):
        super().__init__()
        self._push, self._last, self._last_stage = push, 0.0, None

    def set(self, stage: str, detail: str = "") -> None:
        super().set(stage, detail)
        now = time.time()
        if stage != self._last_stage or now - self._last >= PROGRESS_MIN_S:
            self._last, self._last_stage = now, stage
            self._push(stage, detail)


class Worker:
    def __init__(self, cfg: Config, cloud, name: str | None = None):
        self.cfg, self.cloud = cfg, cloud
        self.name = name or socket.gethostname()
        self.current: str | None = None
        self.stop = threading.Event()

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
                self.cloud.worker_heartbeat(self.name, {"job": self.current, "host": socket.gethostname()}, time.time())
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
        return None

    # --- one job ------------------------------------------------------------------------
    def run(self, item: dict) -> str:
        """Run a claimed job. Returns what happened (for logs and tests)."""
        from .aws import MAX_ATTEMPTS

        jid, attempt = item["id"], int(item["attempts"])
        if attempt > MAX_ATTEMPTS:
            self.cloud.finish(jid, self.name, attempt, "error", time.time(),
                              error=f"stopped after {MAX_ATTEMPTS} attempts: the worker failed or lost the job "
                                    "each time (crash, outage or a job that stops the worker)")
            return "error"
        self.current = jid
        lost = threading.Event()
        cancel = threading.Event()
        lease_stop = threading.Event()

        def push(stage, detail):
            try:
                if not self.cloud.progress(jid, self.name, attempt, stage, detail, time.time()):
                    lost.set()
            except Exception:
                log.warning("progress write failed", exc_info=True)

        def lease():
            while not lease_stop.wait(HEARTBEAT_S):
                try:
                    if self.cloud.cancel_requested(jid):
                        cancel.set()
                    if not self.cloud.progress(jid, self.name, attempt, prog.stage, prog.detail, time.time()):
                        lost.set()
                except Exception:
                    log.warning("lease renewal failed", exc_info=True)

        prog = CloudProgress(push)
        threading.Thread(target=lease, name=f"lease-{jid}", daemon=True).start()
        log.info("cloud job %s (%s) attempt %d started", jid, item["kind"], attempt)
        try:
            spec = json.loads(item["spec"])
            res = RUNNERS[item["kind"]](self, jid, spec, prog, lambda: cancel.is_set() or lost.is_set())
            status = res.pop("status", "done")
            if lost.is_set():
                return "lost"
            if cancel.is_set():
                status = "cancelled"
            if not self.cloud.finish(jid, self.name, attempt, status, time.time(), result=res):
                return "lost"
            return status
        except Exception as e:  # noqa: BLE001 - the job fails, the worker goes on
            log.error("cloud job %s failed\n%s", jid, traceback.format_exc())
            if not self.cloud.finish(jid, self.name, attempt, "error", time.time(),
                                     error=str(e)[:2000] or type(e).__name__):
                return "lost"
            return "error"
        finally:
            lease_stop.set()
            self.current = None

    # --- results ----------------------------------------------------------------------
    def upload_render(self, info: dict) -> tuple[list[dict], dict]:
        """Upload a stored skybox render (png, json, bands) to data/skybox/; the catalog entry."""
        d = self.cfg.products_dir / "skybox"
        names = [info["png"], f"{info['key']}.json"] + ([info["bands"]["file"]] if info.get("bands") else [])
        files = []
        for n in names:
            p, key = d / n, f"data/skybox/{n}"
            if not self.cloud.exists(key):   # content-addressed: an existing object is the same render
                self.cloud.upload(p, key, content_type(p))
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
        self.cloud.s3.download_file(self.cloud.bucket, f"data/skybox/{meta['png']}", str(d / meta["png"]))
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


def run_skybox(w: Worker, jid: str, spec: dict, prog, cancelled) -> dict:
    from ..skybox import render_box, snap_request

    req = _box_request(spec)
    if spec.get("snap", True):        # as the local API: a grid-aligned box, for render-cache hits
        req = snap_request(req)
    info = render_box(w.cfg, w.man(), req, prog, max_fetch_gb=float(spec.get("budget_gb", 20)))
    if info.get("status") == "empty":
        return {"status": "empty", "reason": info.get("reason")}
    files, entry = w.upload_render(info)
    w.cloud.catalog_add([entry])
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
        try:
            info = render_box(w.cfg, w.man(), req, Progress(), max_fetch_gb=max(left, 0.001))
            f = info.get("fetch") or {}
            gb = float(f.get("download_gb", 0) or 0) if isinstance(f, dict) else 0.0
            with lock:
                used[0] += gb
            if info.get("status") == "empty":
                out[i] = {**r, "status": "empty", "reason": info.get("reason")}
            else:
                files, entry = w.upload_render(info)
                w.cloud.catalog_add([entry])
                out[i] = {**r, "status": "done", "key": info["key"], "png": f"data/skybox/{info['png']}",
                          "files": files}
        except Exception as e:  # noqa: BLE001 - one tile must not stop the batch
            out[i] = {**r, "status": "error", "error": str(e)[:500]}
        with lock:
            done[0] += 1
            prog.set("tiles", f"{done[0]}/{len(tiles)}")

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

    d = {k: spec[k] for k in ("ra", "dec", "width_arcmin", "height_arcmin", "scale_arcsec", "telescope", "filters",
                              "profile", "fetch", "interp", "formats", "overlay", "program") if k in spec}
    for k in ("filters", "formats"):
        if d.get(k) is not None:
            d[k] = tuple(d[k])
    d["budget_gb"] = float(spec.get("budget_gb", 20))
    if d["budget_gb"] == 0:
        d["fetch"] = False
    ereq = ExportRequest(label=f"cloud {jid}", **d)
    out_dir = w.cfg.products_dir / "exports" / jid
    res = _run(w.cfg, w.man(), ereq, out_dir, prog, cancelled=cancelled)
    if res.get("status") == "cancelled":
        return {"status": "cancelled"}
    prog.set("upload", "S3")
    files = []
    for p in sorted(out_dir.iterdir()):
        if p.is_file() and not p.name.startswith("work_"):
            key = f"members/exports/{jid}/{p.name}"
            w.cloud.upload(p, key, content_type(p))
            files.append({"name": p.name, "s3_key": key, "bytes": p.stat().st_size})
    return {"files": files, "size_px": res.get("size")}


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
    return {"key": info["key"], "files": files}


RUNNERS = {"skybox": run_skybox, "batch": run_batch, "export": run_export, "composite": run_composite}
