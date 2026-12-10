"""Cloud job format, checks and views (docs/cloud-design.md).

This module has no third-party imports: the API Lambda uses it as it is. The
checks here are the first line (types, ranges, sizes); the worker repeats the
authoritative checks of the pipeline (BoxRequest.normalised, ExportRequest.layers).
The limits copy constants of skybox.py, batch.py and export.py; a test keeps
them equal.
"""

from __future__ import annotations

import json
import math
import re
import time
import uuid

KINDS = ("skybox", "batch", "export", "composite")
FINAL = ("done", "empty", "error", "cancelled")
STATUSES = ("queued", "running") + FINAL
TELESCOPES = ("roman", "jwst", "mix")

# Copies of pipeline constants (tests/test_cloud.py checks them).
MAX_SIDE_PX = 8192            # skybox.MAX_SIDE_PX
MAX_TILES = 400               # batch.MAX_TILES
MAX_EXPORT_SIDE = 65536       # export.MAX_EXPORT_SIDE
MAX_EXPORT_PX = 2.2e9         # export.MAX_EXPORT_PX
EXPORT_FORMATS = ("tiff", "png", "fits")

MAX_BODY_BYTES = 64 * 1024
FILTER_RE = re.compile(r"^F\d{3,4}[A-Z0-9]{0,3}$")
SKYCELL_RE = re.compile(r"^\d{3}[pm]\d{2}x\d{2}y\d{2}$")
KEY_RE = re.compile(r"^[0-9a-f]{16}$")


class JobError(ValueError):
    """A request that the API refuses (HTTP 400) with this text."""


def _num(spec: dict, names: tuple[str, ...], lo: float, hi: float, required: bool = True,
         default: float | None = None) -> float | None:
    for n in names:
        if n in spec and spec[n] is not None:
            try:
                v = float(spec[n])
            except (TypeError, ValueError):
                raise JobError(f"{names[0]} must be a number") from None
            if not math.isfinite(v) or not lo <= v <= hi:
                raise JobError(f"{names[0]} must be {lo}..{hi}")
            return v
    if required:
        raise JobError(f"{names[0]} is required")
    return default


def _filters(v, telescope: str) -> list[str] | None:
    if v is None:
        return None
    items = v.split(",") if isinstance(v, str) else v
    if not isinstance(items, (list, tuple)):
        raise JobError("filters must be a list or a comma string")
    out = [str(f).strip().upper() for f in items if str(f).strip()]
    if not out:
        return None
    if len(out) not in (1, 3):
        raise JobError("give 1 or 3 filters" + (" (or none for JWST)" if telescope == "jwst" else ""))
    bad = [f for f in out if not FILTER_RE.match(f)]
    if bad:
        raise JobError(f"bad filter name(s): {', '.join(bad)}")
    return out


def _common(spec: dict, limits: dict) -> dict:
    """Fields that all render kinds share, checked and normalised."""
    tel = str(spec.get("telescope") or "roman").lower()
    if tel not in TELESCOPES:
        raise JobError(f"telescope must be one of {', '.join(TELESCOPES)}")
    out = {"telescope": tel}
    f = _filters(spec.get("filters"), tel)
    if f:
        out["filters"] = f
    elif tel == "mix":
        raise JobError("telescope=mix needs filters")
    prof = spec.get("profile")
    if prof is not None:
        if not isinstance(prof, (str, dict)):
            raise JobError("profile must be a preset name or an object")
        if isinstance(prof, str) and not re.match(r"^[a-z][a-z0-9_-]{0,31}$", prof):
            raise JobError("bad profile name")
        out["profile"] = prof
    for k in ("fetch", "bands"):
        if k in spec and spec[k] is not None:
            if not isinstance(spec[k], bool):
                raise JobError(f"{k} must be true or false")
            out[k] = spec[k]
    if spec.get("interp") is not None:
        if spec["interp"] not in ("bilinear", "nearest"):
            raise JobError("interp must be bilinear or nearest")
        out["interp"] = spec["interp"]
    if spec.get("program") is not None:
        out["program"] = int(_num(spec, ("program",), 1, 99999))
    out["budget_gb"] = _num(spec, ("budget_gb",), 0, limits["max_budget_gb"], required=False,
                            default=min(20.0, limits["max_budget_gb"]))
    return out


def _box(spec: dict, max_side: float) -> dict:
    ra = _num(spec, ("ra",), 0, 360)
    dec = _num(spec, ("dec",), -90, 90)
    w = _num(spec, ("width_arcmin", "w"), 0.01, 600)
    h = _num(spec, ("height_arcmin", "h"), 0.01, 600)
    s = _num(spec, ("scale_arcsec", "scale"), 0.005, 3600, required=False, default=0.11)
    W, H = round(w * 60 / s), round(h * 60 / s)
    if not (16 <= W <= max_side and 16 <= H <= max_side):
        raise JobError(f"output {W} x {H} px; each side must be 16..{int(max_side)} px")
    return {"ra": ra, "dec": dec, "width_arcmin": w, "height_arcmin": h, "scale_arcsec": s}


def check_spec(kind: str, spec, limits: dict) -> dict:
    """The normalised spec of a job, or JobError. limits: max_budget_gb."""
    if kind not in KINDS:
        raise JobError(f"kind must be one of {', '.join(KINDS)}")
    if not isinstance(spec, dict):
        raise JobError("spec must be an object")
    if len(json.dumps(spec, default=str)) > MAX_BODY_BYTES:
        raise JobError(f"spec larger than {MAX_BODY_BYTES} bytes")
    if kind == "composite":
        base, top = str(spec.get("base", "")), str(spec.get("top", ""))
        if not (KEY_RE.match(base) and KEY_RE.match(top)):
            raise JobError("base and top must be render keys (16 hex characters)")
        mode = spec.get("mode", "overlay")
        if mode != "overlay":
            raise JobError("mode must be overlay")
        return {"base": base, "top": top, "opacity": _num(spec, ("opacity",), 0, 1, False, 0.7), "mode": mode}
    out = _common(spec, limits)
    if kind == "skybox":
        if spec.get("snap") is not None and not isinstance(spec["snap"], bool):
            raise JobError("snap must be true or false")
        snap = {"snap": spec["snap"]} if isinstance(spec.get("snap"), bool) else {}
        return {**out, **_box(spec, MAX_SIDE_PX), **snap}
    if kind == "export":
        if spec.get("batch"):
            raise JobError("export of a batch region is not available in the cloud yet; give ra, dec, w, h")
        box = _box(spec, MAX_EXPORT_SIDE)
        W = box["width_arcmin"] * 60 / box["scale_arcsec"]
        H = box["height_arcmin"] * 60 / box["scale_arcsec"]
        if W * H > MAX_EXPORT_PX:
            raise JobError(f"{W * H / 1e9:.2f} Gpx; the limit is {MAX_EXPORT_PX / 1e9:.1f} Gpx")
        fm = spec.get("formats") or ["tiff"]
        fm = [x.strip().lower() for x in (fm.split(",") if isinstance(fm, str) else fm) if str(x).strip()]
        if not fm or any(x not in EXPORT_FORMATS for x in fm):
            raise JobError(f"formats must be from {', '.join(EXPORT_FORMATS)}")
        out = {**out, **box, "formats": fm}
        if spec.get("overlay") is not None:
            ov = spec["overlay"]
            if not isinstance(ov, dict):
                raise JobError("overlay must be an object")
            o = {k: v for k, v in _common(ov, limits).items() if k in ("telescope", "filters", "profile")}
            o["opacity"] = _num(ov, ("opacity",), 0.001, 1, False, 0.6)
            out["overlay"] = o
        return out
    # batch
    tiles, cells = spec.get("tiles") or [], spec.get("skycells") or []
    if bool(tiles) == bool(cells):
        raise JobError("give either tiles:[{ra,dec,w,h,scale}] or skycells:[names]")
    if not isinstance(tiles, list) or not isinstance(cells, list):
        raise JobError("tiles and skycells must be lists")
    if len(tiles) + len(cells) > MAX_TILES:
        raise JobError(f"{len(tiles) + len(cells)} tiles; the limit per batch is {MAX_TILES}")
    t_out = []
    for i, t in enumerate(tiles):
        if not isinstance(t, dict):
            raise JobError(f"tile {i} must be an object")
        try:
            t_out.append(_box(t, MAX_SIDE_PX))
        except JobError as e:
            raise JobError(f"tile {i}: {e}") from None
    bad = [c for c in cells if not isinstance(c, str) or not SKYCELL_RE.match(c)]
    if bad:
        raise JobError(f"bad skycell name(s): {', '.join(map(str, bad[:5]))}")
    out["tiles" if tiles else "skycells"] = t_out or cells
    if cells and spec.get("scale") is not None:
        out["scale"] = _num(spec, ("scale",), 0.005, 3600)
    return out


def new_job(kind: str, spec: dict, owner: str, owner_name: str, label: str = "", now: float | None = None) -> dict:
    """A queued job. "dispatch" puts it in the dispatch-lease index; lease_until = created makes it
    claimable at once. No "ttl": only a final job expires (aws.Cloud.finish sets it)."""
    now = now or time.time()
    return {"id": "j" + uuid.uuid4().hex[:15], "kind": kind, "owner": owner, "owner_name": owner_name[:120],
            "status": "queued", "label": str(label)[:200], "spec": json.dumps(spec), "created": now,
            "stage": "queued", "dispatch": "1", "lease_until": now}


def view(item: dict, url_for=None) -> dict:
    """The public JSON form of a job item. url_for(s3_key) -> URL (presigned for members/)."""
    v = {k: item.get(k) for k in ("id", "kind", "status", "label", "owner_name", "created", "started",
                                  "finished", "stage", "detail", "worker", "error", "attempts")}
    v = {k: (float(x) if hasattr(x, "as_tuple") else x) for k, x in v.items() if x is not None}  # Decimal
    v["spec"] = json.loads(item.get("spec") or "{}")
    if item.get("cancel") and item.get("status") in ("queued", "running"):
        v["cancel_requested"] = True
    if item.get("result"):
        res = json.loads(item["result"])
        if url_for:
            for f in res.get("files", []):
                f["url"] = url_for(f["s3_key"])
        v["result"] = res
    end = v.get("finished") or time.time()
    v["elapsed_s"] = round(end - (v.get("started") or v["created"]), 1)
    return v
