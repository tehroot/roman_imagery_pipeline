"""Parameters of the render analysis (docs/analysis-design.md): checked in the API Lambda and on the
C240. Pure Python (the Lambda has no NumPy)."""

from __future__ import annotations

import hashlib
import json
import math

ANALYSIS_VERSION = "1"        # part of the cache key: a changed method gives new results
FILES = ("result.json", "sb_map.png", "sources.ecsv", "segm.fits", "sb_figure.png")
DEFAULTS = {"nsigma": 1.5, "npixels": 5, "deblend": False, "n_apertures": 2000, "aperture_min_valid": 0.8,
            "aperture_arcsec": [0.25, 0.5, 1.0, 2.0, 5.0, 10.0], "smooth_px": 2.0, "block_px": 64,
            "sb_levels": [24.0, 25.0, 26.0, 27.0], "black_mu": 28.5, "white_mu": 21.0, "seed": 0}
LIMITS = {"nsigma": (0.5, 20.0), "npixels": (3, 10000), "n_apertures": (100, 5000), "smooth_px": (0.0, 10.0),
          "aperture_min_valid": (0.5, 1.0),
          "block_px": (16, 512), "black_mu": (15.0, 35.0), "white_mu": (10.0, 32.0)}


class AnalysisError(ValueError):
    pass


def normalise_params(p: dict | None) -> dict:
    """Known keys only, finite numbers in range (the job API and the local route use this)."""
    p = dict(p or {})
    unknown = sorted(set(p) - set(DEFAULTS))
    if unknown:
        raise AnalysisError(f"unknown analysis parameters: {', '.join(unknown)}")
    out = dict(DEFAULTS)
    for k, (lo, hi) in LIMITS.items():
        if k in p:
            try:
                v = float(p[k])
            except (TypeError, ValueError):
                raise AnalysisError(f"{k} must be a number") from None
            if not (math.isfinite(v) and lo <= v <= hi):
                raise AnalysisError(f"{k} must be in {lo}..{hi}")
            out[k] = int(v) if k in ("npixels", "n_apertures", "block_px") else v
    if "deblend" in p:
        if not isinstance(p["deblend"], bool):
            raise AnalysisError("deblend must be true or false")
        out["deblend"] = p["deblend"]
    for k, lo, hi, n in (("aperture_arcsec", 0.05, 60.0, 8), ("sb_levels", 15.0, 32.0, 6)):
        if k in p:
            v = p[k]
            if not isinstance(v, list) or not 1 <= len(v) <= n:
                raise AnalysisError(f"{k} must be a list of 1..{n} numbers")
            try:
                v = sorted(float(x) for x in v)
            except (TypeError, ValueError):
                raise AnalysisError(f"{k} must be numbers") from None
            if not all(math.isfinite(x) and lo <= x <= hi for x in v):
                raise AnalysisError(f"{k} values must be in {lo}..{hi}")
            out[k] = v
    if out["white_mu"] >= out["black_mu"]:
        raise AnalysisError("white_mu must be brighter (smaller) than black_mu")
    if "seed" in p:
        out["seed"] = int(p["seed"]) if isinstance(p["seed"], int) and 0 <= p["seed"] < 2**31 else 0
    return out


def params_hash(params: dict) -> str:
    return hashlib.sha1(json.dumps([ANALYSIS_VERSION, params], sort_keys=True).encode()).hexdigest()[:12]




def full_hash(params: dict, regions: list) -> str:
    """The cache key of an analysis with regions (phase 1 keeps params_hash, so a regions job reuses it)."""
    if not regions:
        return params_hash(params)
    return hashlib.sha1(json.dumps([ANALYSIS_VERSION, params, regions], sort_keys=True).encode()).hexdigest()[:12]
