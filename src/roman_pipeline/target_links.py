"""Automatic target links, thumbnails, outbox and back-fill: phase T2 (docs/targets-design.md 4.4, 7).
Runs on the C240 only (the local API and the cloud worker); it uses PIL, so it is not in the Lambda.

When a render, composite, FITS, export or analysis finishes, notify() takes its footprint and its
thumbnail at once (a cloud export's directory is deleted after the upload). A single background
thread then reads all targets, tests the footprint, uploads the thumbnail once and writes one
automatic link for each target that the footprint touches. Link writes are idempotent; a link that a
person removed is never added again.

When the registry does not answer, the product goes to an outbox file (one JSON line for each
product, not each link: the targets cannot be read then). A retry runs every 10 minutes. The outbox
has no line limit, only a disk guard of 1 GB; `roman-pipeline targets backfill` recomputes every
automatic link, so a lost outbox loses nothing.

Settings (environment): ROMAN_TARGETS_TABLE; the bucket in ROMAN_TARGETS_BUCKET or ROMAN_BUCKET;
credentials in ROMAN_TARGETS_KEY_ID / ROMAN_TARGETS_KEY_SECRET (local API) or the default chain
(the worker's key). Missing table: notify() does nothing.
"""

from __future__ import annotations

import io
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

log = logging.getLogger("roman_pipeline.target_links")

THUMB_PX = 512
THUMB_PREFIX = "data/catalog/targets/"
OUTBOX_LIMIT = 1 << 30            # 1 GB disk guard (owner decision D6)
RETRY_S = 600
MAX_THUMB_SOURCE_PX = 60_000_000  # larger images (big exports) get no thumbnail rather than a memory peak


def thumb_key(kind: str, key: str) -> str:
    """One thumbnail for each image, shared by every target that links to it (relative to the prefix)."""
    if kind in ("render", "fits", "analysis"):
        return f"thumbs/render-{key.split('/')[0]}.png"
    return f"thumbs/{kind}-{key}.png"


def product_info(products_dir: Path, kind: str, key: str) -> tuple[dict | None, Path | None]:
    """(info {"footprint","filters","programs"}, source PNG) of a stored product, or (None, None)."""
    from .cloud.targets import footprint_from_wcs

    if kind == "export":
        meta_p, png = products_dir / "exports" / key / "meta.json", products_dir / "exports" / key / "image.png"
    else:
        rk = key.split("/")[0]
        meta_p = products_dir / "skybox" / f"{rk}.json"
        png = None
    try:
        m = json.loads(meta_p.read_text())
    except (OSError, ValueError):
        return None, None
    if kind != "export":
        png = products_dir / "skybox" / m["png"] if m.get("png") else None
    fp = footprint_from_wcs(m.get("wcs") or {})
    if not fp:
        return None, None
    req = m.get("request") or {}
    info = {"footprint": fp, "filters": req.get("filters"), "programs": m.get("programs")}
    if kind == "analysis" and "/" in key:          # T3: the analysis numbers go with the link
        from .cloud.targets_dossier import analysis_numbers

        rk, h = key.split("/", 1)
        try:
            info["numbers"] = analysis_numbers(json.loads((products_dir / "analysis" / rk / h / "result.json").read_text()))
        except (OSError, ValueError):
            pass
    return info, png


def make_thumb(png: Path | None) -> bytes | None:
    """A PNG of at most 512 px on the long side, or None (no file, too large, unreadable)."""
    if png is None or not png.is_file():
        return None
    try:
        from PIL import Image

        with Image.open(png) as im:
            if im.width * im.height > MAX_THUMB_SOURCE_PX:
                return None
            im.thumbnail((THUMB_PX, THUMB_PX))
            buf = io.BytesIO()
            im.convert("RGBA").save(buf, "PNG", optimize=True)
            return buf.getvalue()
    except Exception:  # noqa: BLE001 - a thumbnail is optional
        log.warning("thumbnail of %s failed", png, exc_info=True)
        return None


class Linker:
    def __init__(self, store, s3, bucket: str, products_dir: Path, where: str, outbox: Path | None):
        self.store, self.s3, self.bucket = store, s3, bucket
        self.products_dir, self.where, self.outbox = Path(products_dir), where, outbox
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="target-links")
        self._uploaded: set[str] = set()
        self._olock = threading.Lock()

    # --- entry points ------------------------------------------------------------------------------
    def notify(self, kind: str, key: str, info: dict | None = None, png: Path | None = None):
        """Called when a product finishes. Takes the footprint and the thumbnail now; links later."""
        try:
            if info is None:
                info, src = product_info(self.products_dir, kind, key)
                png = png or src
            if info is None:
                return None
            thumb = make_thumb(png)
            return self.pool.submit(self._safe, kind, key, info, thumb)
        except Exception:  # noqa: BLE001 - a link must never fail the job
            log.exception("target link of %s %s", kind, key)
            return None

    def link_now(self, kind: str, key: str, info: dict | None = None, png: Path | None = None) -> list[str]:
        """Synchronous (back-fill): returns the target ids linked or updated."""
        if info is None:
            info, src = product_info(self.products_dir, kind, key)
            png = png or src
        if info is None:
            return []
        return self._link(kind, key, info, make_thumb(png))

    def ensure_thumb(self, kind: str, key: str) -> str | None:
        """Upload the thumbnail of a stored product now (a manual link from the local API); its key or None."""
        try:
            _info, png = product_info(self.products_dir, kind, key)
            data = make_thumb(png)
            if data is None:
                return None
            tkey = thumb_key(kind, key)
            if tkey not in self._uploaded:
                self.s3.put_object(Bucket=self.bucket, Key=THUMB_PREFIX + tkey, Body=data, ContentType="image/png",
                                   CacheControl="public, max-age=86400")
                self._uploaded.add(tkey)
            return tkey
        except Exception:  # noqa: BLE001 - the link works without a thumbnail
            log.warning("thumbnail upload of %s %s failed", kind, key, exc_info=True)
            return None

    # --- work --------------------------------------------------------------------------------------
    def _safe(self, kind, key, info, thumb):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return self._link(kind, key, info, thumb)
        except (BotoCoreError, ClientError) as e:
            log.warning("target registry not reachable (%s): %s %s goes to the outbox", type(e).__name__, kind, key)
            self._outbox_add({"kind": kind, "key": key, "info": info, "where": self.where, "t": time.time()})
        except Exception:  # noqa: BLE001
            log.exception("target link of %s %s", kind, key)
        return None

    def _link(self, kind: str, key: str, info: dict, thumb: bytes | None) -> list[str]:
        from .cloud import skygeom as sg
        from .cloud.targets import _plain

        fp = sg.footprint_shape(info["footprint"]["corners"])
        hits = []
        for m in self.store.all_targets():
            m = _plain(m)
            try:
                if sg.intersects(sg.shape(m), fp):
                    hits.append(m["id"])
            except sg.GeomError:
                continue
        if not hits:
            return []
        tkey = thumb_key(kind, key)
        stored_thumb = None
        if thumb is not None:
            if tkey not in self._uploaded:
                self.s3.put_object(Bucket=self.bucket, Key=THUMB_PREFIX + tkey, Body=thumb, ContentType="image/png",
                                   CacheControl="public, max-age=86400")
                self._uploaded.add(tkey)
            stored_thumb = tkey
        done = []
        for tid in hits:
            r = self.store.auto_link(tid, kind, key, self.where, info, stored_thumb)
            if r != "same":
                done.append(tid)
        if done:
            log.info("target links: %s %s -> %d target(s)", kind, key, len(done))
        return done

    # --- outbox ------------------------------------------------------------------------------------
    def _outbox_add(self, rec: dict) -> None:
        if self.outbox is None:
            return
        with self._olock:
            try:
                if self.outbox.exists() and self.outbox.stat().st_size > OUTBOX_LIMIT:
                    log.error("target outbox above 1 GB: %s %s not kept (run the back-fill later)",
                              rec["kind"], rec["key"])
                    return
                self.outbox.parent.mkdir(parents=True, exist_ok=True)
                with self.outbox.open("a") as f:
                    f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            except OSError:
                log.exception("target outbox write failed")

    def drain(self) -> tuple[int, int]:
        """Retry the outbox (in the link thread). Returns (done, still waiting)."""
        from botocore.exceptions import BotoCoreError, ClientError

        if self.outbox is None or not self.outbox.exists():
            return 0, 0
        with self._olock:
            lines = self.outbox.read_text().splitlines()
            self.outbox.write_text("")
        done, keep = 0, []
        for i, ln in enumerate(lines):
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            try:
                _info, src = product_info(self.products_dir, rec["kind"], rec["key"])
                self._link(rec["kind"], rec["key"], rec["info"], make_thumb(src))
                done += 1
            except (BotoCoreError, ClientError):
                keep = lines[i:]                   # still down: keep this and the rest, in order
                break
            except Exception:  # noqa: BLE001
                log.exception("outbox line dropped: %s", ln[:200])
        if keep:
            with self._olock:
                rest = self.outbox.read_text()
                self.outbox.write_text("\n".join(keep) + "\n" + rest)
        return done, len(keep)

    def start_retry(self, every_s: float = RETRY_S) -> None:
        def loop():
            while True:
                time.sleep(every_s)
                try:
                    self.pool.submit(self.drain).result()
                except Exception:  # noqa: BLE001
                    log.exception("target outbox retry")

        threading.Thread(target=loop, name="target-outbox", daemon=True).start()

    # --- back-fill ---------------------------------------------------------------------------------
    def backfill(self, cloud_keys: set[str] | None = None) -> dict:
        """Every stored render, composite, export and analysis (and, with cloud_keys, the renders that
        are in the cloud catalog as "cloud"). Idempotent."""
        n = {"products": 0, "links": 0}
        sky = self.products_dir / "skybox"
        for j in sorted(sky.glob("*.json")) if sky.is_dir() else []:
            try:
                m = json.loads(j.read_text())
            except (OSError, ValueError):
                continue
            if not m.get("png") or not m.get("wcs"):
                continue
            key = m.get("key") or j.stem
            kind = "composite" if isinstance(m.get("base"), dict) else "render"
            n["products"] += 1
            n["links"] += len(self.link_now(kind, key))
            if cloud_keys and key in cloud_keys:
                n["links"] += len(_with_where(self, "cloud").link_now(kind, key))
        exp = self.products_dir / "exports"
        for d in sorted(exp.iterdir()) if exp.is_dir() else []:
            if (d / "meta.json").is_file() and d.name.isalnum():
                n["products"] += 1
                n["links"] += len(self.link_now("export", d.name))
        ana = self.products_dir / "analysis"
        for r in sorted(ana.glob("*/*/result.json")) if ana.is_dir() else []:
            aid = f"{r.parent.parent.name}/{r.parent.name}"
            n["products"] += 1
            n["links"] += len(self.link_now("analysis", aid))
        return n


def _with_where(lk: Linker, where: str) -> Linker:
    other = Linker.__new__(Linker)
    other.__dict__.update(lk.__dict__)
    other.where = where
    return other


# --- process-wide linker ---------------------------------------------------------------------------
_LINKER: dict = {}


def configure(products_dir: Path, where: str, outbox: Path | None, retry: bool = True) -> Linker | None:
    """Build the linker of this process from the environment (None when the registry is not set up)."""
    table = os.environ.get("ROMAN_TARGETS_TABLE")
    bucket = os.environ.get("ROMAN_TARGETS_BUCKET") or os.environ.get("ROMAN_BUCKET")
    if not (table and bucket):
        return None
    import boto3
    from botocore.config import Config as BotoConfig

    from .cloud.targets import TargetStore

    kid, secret = os.environ.get("ROMAN_TARGETS_KEY_ID"), os.environ.get("ROMAN_TARGETS_KEY_SECRET")
    sess = boto3.Session(aws_access_key_id=kid, aws_secret_access_key=secret, region_name="us-east-1") if kid \
        else boto3.Session(region_name=os.environ.get("AWS_REGION", "us-east-1"))
    cfg = BotoConfig(connect_timeout=5, read_timeout=20, retries={"mode": "standard", "max_attempts": 3},
                     account_id_endpoint_mode="disabled")
    lk = Linker(TargetStore(table, session=sess, client_config=cfg), sess.client("s3", config=cfg), bucket,
                products_dir, where, outbox)
    if retry:
        lk.start_retry()
    _LINKER["l"] = lk
    return lk


def notify(kind: str, key: str, info: dict | None = None, png: Path | None = None):
    lk = _LINKER.get("l")
    return lk.notify(kind, key, info, png) if lk else None
