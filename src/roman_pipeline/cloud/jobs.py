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

KINDS = ("skybox", "batch", "export", "composite", "analyze")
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
PROFILE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

# Limits per tier (security review 2026-12-10, F3/F4). The API picks the tier from the caller's
# Cognito groups ("trusted" or "admins": TRUSTED) and writes the worker's part ("runtime_s",
# "max_upload_bytes") into the job item; the worker enforces what the item says.
MEMBER = {"tier": "member", "jobs_per_day": 50, "active_jobs": 3, "max_budget_gb": 20.0,
          "max_export_side": 16384, "max_upload_bytes": 2 * 10**9,
          "runtime_s": {"skybox": 600, "composite": 600, "batch": 3600, "export": 3600, "analyze": 600}}
# Anonymous public renders (owner decisions 2026-12-11): skybox only, local data only (budget 0:
# no downloads, no MAST partial reads), member box limits, 5 min, the lowest priority.
PUBLIC = {"tier": "public", "jobs_per_day": 1000, "active_jobs": 20, "max_budget_gb": 0.0,
          "max_export_side": 16384, "max_upload_bytes": 300 * 10**6, "per_ip_per_hour": 5,
          "runtime_s": {"skybox": 300}}
PUBLIC_KINDS = ("skybox",)
PUBLIC_RESULT_DAYS = 30     # S3 lifecycle on the tag class=public (infra/template.yaml)
PUBLIC_JOB_TTL_S = 86400    # a public job item expires one day after its end

# Dispatch classes, served in this order (no preemption): trusted/admins, members, public.
DISPATCH_ORDER = ("t", "1", "p")


def dispatch_class(tier: dict | None) -> str:
    return {"trusted": "t", "public": "p"}.get((tier or {}).get("tier"), "1")


def new_token() -> tuple[str, str]:
    """A public job's secret (returned once) and its stored hash."""
    import hashlib
    import secrets

    tok = secrets.token_urlsafe(24)
    return tok, hashlib.sha256(tok.encode()).hexdigest()


def token_ok(item: dict, token: str | None) -> bool:
    import hashlib
    import hmac

    h = item.get("token_hash")
    return bool(h and token) and hmac.compare_digest(hashlib.sha256(token.encode()).hexdigest(), h)


TRUSTED = {"tier": "trusted", "jobs_per_day": 500, "active_jobs": 10, "max_budget_gb": 100.0,
           "max_export_side": MAX_EXPORT_SIDE, "max_upload_bytes": 25 * 10**9,
           "runtime_s": {"skybox": 21600, "composite": 21600, "batch": 21600, "export": 21600, "analyze": 21600}}


def worker_limits(tier: dict, kind: str) -> dict:
    """The part of a tier that the worker enforces for one job."""
    return {"tier": tier["tier"], "runtime_s": tier["runtime_s"][kind], "max_upload_bytes": tier["max_upload_bytes"]}


# Custom profile objects (F1): known keys only, finite numbers in a range. The name reaches the
# public catalog, so it must look like a preset name.
PROFILE_NUM = {"black_sigma": (-10, 10), "q": (0.01, 1000), "stretch_sigma": (0.1, 10000),
               "max_percentile": (50, 100), "softening_sigma": (0.01, 1000), "smooth_px": (0, 20),
               "saturation": (0, 10), "gamma": (0.1, 10)}
PROFILE_MODES = ("rgb", "gray", "chi")
PROFILE_KEYS = set(PROFILE_NUM) | {"name", "base", "mode", "weights", "psf_match", "doc"}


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


def _profile(prof) -> str | dict:
    if isinstance(prof, str):
        if not PROFILE_NAME_RE.match(prof):
            raise JobError("bad profile name")
        return prof
    if not isinstance(prof, dict):
        raise JobError("profile must be a preset name or an object")
    bad = sorted(set(prof) - PROFILE_KEYS)
    if bad:
        raise JobError(f"unknown profile key(s): {', '.join(map(str, bad[:5]))}")
    out = {}
    for k in ("name", "base"):
        if k in prof:
            if not isinstance(prof[k], str) or not PROFILE_NAME_RE.match(prof[k]):
                raise JobError(f"profile {k} must match {PROFILE_NAME_RE.pattern}")
            out[k] = prof[k]
    if "mode" in prof:
        if prof["mode"] not in PROFILE_MODES:
            raise JobError(f"profile mode must be one of {', '.join(PROFILE_MODES)}")
        out["mode"] = prof["mode"]
    for k, (lo, hi) in PROFILE_NUM.items():
        if k in prof:
            v = prof[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
                raise JobError(f"profile {k} must be a number {lo}..{hi}")
            out[k] = v
    if "psf_match" in prof:
        if not isinstance(prof["psf_match"], bool):
            raise JobError("profile psf_match must be true or false")
        out["psf_match"] = prof["psf_match"]
    if "weights" in prof:
        w = prof["weights"]
        if not isinstance(w, dict) or len(w) > 8:
            raise JobError("profile weights must be an object of at most 8 filters")
        for f, v in w.items():
            if not isinstance(f, str) or not FILTER_RE.match(f.upper()):
                raise JobError(f"bad filter name in profile weights: {str(f)[:20]}")
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not 0 <= v <= 100:
                raise JobError("profile weights must be numbers 0..100")
        out["weights"] = {f.upper(): v for f, v in w.items()}
    if "doc" in prof:
        if not isinstance(prof["doc"], str) or len(prof["doc"]) > 300:
            raise JobError("profile doc must be text of at most 300 characters")
        out["doc"] = prof["doc"]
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
    if spec.get("profile") is not None:
        out["profile"] = _profile(spec["profile"])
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


def export_spec_from_render(info: dict, key: str, formats=("fits",)) -> dict:
    """An export spec for a stored skybox render (its <key>.json): the render's snapped box, scale,
    filters, program, telescope and fetch setting, so the export has the render's pixel grid. The
    display profile does not matter for FITS (science values); "core" keeps the spec valid."""
    if not KEY_RE.match(key):
        raise JobError("render must be a render key (16 hex characters)")
    r = info.get("request") or {}
    try:
        spec = {"ra": float(r["ra"]), "dec": float(r["dec"]), "w": float(r["width_arcmin"]),
                "h": float(r["height_arcmin"]), "scale": float(r["scale_arcsec"])}
    except (KeyError, TypeError, ValueError):
        raise JobError("the render has no usable box") from None
    spec.update(telescope=str(info.get("telescope") or r.get("telescope") or "roman"), profile="core",
                formats=list(formats), render_key=key)
    if r.get("filters"):
        spec["filters"] = list(r["filters"])
    if r.get("program") is not None:
        spec["program"] = r["program"]
    if isinstance(r.get("fetch"), bool):
        spec["fetch"] = r["fetch"]
    return spec


def check_spec(kind: str, spec, limits: dict) -> dict:
    """The normalised spec of a job, or JobError. limits: a tier (MEMBER, TRUSTED) or a dict with
    max_budget_gb and optionally max_export_side."""
    if kind not in KINDS:
        raise JobError(f"kind must be one of {', '.join(KINDS)}")
    if not isinstance(spec, dict):
        raise JobError("spec must be an object")
    if len(json.dumps(spec, default=str)) > MAX_BODY_BYTES:
        raise JobError(f"spec larger than {MAX_BODY_BYTES} bytes")
    if kind == "analyze":
        # Phase 1 of the render analysis (docs/analysis-design.md): a render key and parameters.
        from .analysis_params import AnalysisError, normalise_params

        if limits.get("tier") == "public":
            raise JobError("analysis is for members")
        key = str(spec.get("render", ""))
        if not KEY_RE.match(key):
            raise JobError("render must be a render key (16 hex characters)")
        try:
            params = normalise_params(spec.get("params"))
        except AnalysisError as e:
            raise JobError(str(e)) from None
        from .regions import normalise_regions

        regions = normalise_regions(spec.get("regions"))      # RegionError: 400 with the region name
        out = {"render": key, "params": params}
        if regions:
            out["regions"] = regions
        return out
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
        box = _box(spec, limits.get("max_export_side", MAX_EXPORT_SIDE))
        W = box["width_arcmin"] * 60 / box["scale_arcsec"]
        H = box["height_arcmin"] * 60 / box["scale_arcsec"]
        if W * H > MAX_EXPORT_PX:
            raise JobError(f"{W * H / 1e9:.2f} Gpx; the limit is {MAX_EXPORT_PX / 1e9:.1f} Gpx")
        fm = spec.get("formats") or ["tiff"]
        fm = [x.strip().lower() for x in (fm.split(",") if isinstance(fm, str) else fm) if str(x).strip()]
        if not fm or any(x not in EXPORT_FORMATS for x in fm):
            raise JobError(f"formats must be from {', '.join(EXPORT_FORMATS)}")
        out = {**out, **box, "formats": fm}
        if spec.get("render_key") is not None:
            if not KEY_RE.match(str(spec["render_key"])):
                raise JobError("render_key must be a render key (16 hex characters)")
            out["render_key"] = str(spec["render_key"])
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


def new_job(kind: str, spec: dict, owner: str, owner_name: str, label: str = "", now: float | None = None,
            tier: dict | None = None) -> dict:
    """A queued job. "dispatch" puts it in the dispatch-lease index; lease_until = created makes it
    claimable at once. No "ttl": only a final job expires (aws.Cloud.finish sets it).
    "limits": what the worker enforces (run time, upload bytes), from the caller's tier."""
    now = now or time.time()
    return {"id": "j" + uuid.uuid4().hex[:15], "kind": kind, "owner": owner, "owner_name": owner_name[:120],
            "status": "queued", "label": str(label)[:200], "spec": json.dumps(spec), "created": now,
            "stage": "queued", "dispatch": dispatch_class(tier), "lease_until": now,
            "limits": json.dumps(worker_limits(tier or MEMBER, kind))}


def view(item: dict, url_for=None, admin: bool = False) -> dict:
    """The public JSON form of a job item. url_for(s3_key) -> URL (presigned for members/).
    "worker" (a worker name, possibly a host name) only for admins."""
    keys = ("id", "kind", "status", "label", "owner_name", "created", "started", "finished", "stage", "detail",
            "error", "attempts") + (("worker",) if admin else ())
    if item.get("owner") == "public":       # anonymous: no owner fields
        keys = tuple(k for k in keys if k != "owner_name")
    v = {k: item.get(k) for k in keys}
    v = {k: (float(x) if hasattr(x, "as_tuple") else x) for k, x in v.items() if x is not None}  # Decimal
    v["spec"] = json.loads(item.get("spec") or "{}")
    if item.get("kind") == "analyze" and item.get("error"):
        from .regions import error_region

        if (r := error_region(item["error"])) is not None:
            v["error_region"] = r
    if item.get("progress") and item.get("status") == "running":
        try:
            v["progress"] = json.loads(item["progress"])
        except ValueError:
            pass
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
