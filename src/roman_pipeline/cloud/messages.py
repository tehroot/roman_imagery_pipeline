"""What a member sees of a failed cloud job (security review 2026-12-10, F10).

Exception texts can carry local paths, host names, addresses, bucket or table names, or the raw
answer of the GPU daemon. A job item (which the member reads) gets a short fixed message with
the job id; the full text and the traceback go to the worker's journal on the C240.

Passed through unchanged: JobLimit messages (written by the worker from the job's tier), and
ValueError messages raised by this package's own code (validation and limit texts that echo the
member's input), but only when they contain no path, address or listed name.
Standard library only.
"""

from __future__ import annotations

import re
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parents[1]          # src/roman_pipeline
VENDOR_DIR = PKG_DIR / "vendor"
MAX_LEN = 300

_IP_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_UNSAFE_RE = re.compile(r"[/\\@]|s3:|https?:|arn:|\.local\b|\.internal\b", re.IGNORECASE)

DOWNLOAD = "download from MAST failed"
GPU = "GPU step failed"
RENDER = "render failed"
STORAGE = "storage failed"
INTERNAL = "internal error"
DISK = "MAST downloads are paused: the render server is short of disk space; try again later"

STAGES = {
    DOWNLOAD: {"mast_search", "mast_register", "download", "partial", "fetch"},
    GPU: {"gpu"},
    STORAGE: {"upload"},
    RENDER: {"select", "bin", "plan", "read", "prefetch", "coarse", "field", "blocks", "write", "composite",
             "tiles", "empty"},
}


class JobLimit(RuntimeError):
    """The job reached a limit of its tier (time, upload size); the message is for the member."""


def safe_text(text, names=()) -> str | None:
    """The text if it can go to a member: short, no path, URL, address or listed name; else None."""
    if not isinstance(text, str):
        return None
    t = text.strip()
    if not t or len(t) > MAX_LEN or _UNSAFE_RE.search(t) or _IP_RE.search(t):
        return None
    low = t.lower()
    if any(n and n.lower() in low for n in names):
        return None
    return t


def clean_detail(detail, names=()) -> str:
    """A progress detail for the job item: listed names replaced, nothing with a path or address."""
    t = str(detail or "")
    for n in names:
        if n:
            t = re.sub(re.escape(n), "the server", t, flags=re.IGNORECASE)
    return safe_text(t, ()) or ""


def _raised_in_package(e: BaseException) -> bool:
    tb = e.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    try:
        f = Path(tb.tb_frame.f_code.co_filename).resolve()
    except (OSError, ValueError):
        return False
    return PKG_DIR in f.parents and VENDOR_DIR not in f.parents


def member_message(e: BaseException, stage: str | None, jid: str, tile: int | None = None, names=()) -> str:
    """The message for the job item (or a batch tile) of a failed job."""
    ref = f" (job {jid}" + (f", tile {tile}" if tile is not None else "") + ")"
    if isinstance(e, JobLimit):
        return str(e) + ref
    if type(e).__name__ == "DiskFull":
        return DISK + ref
    if isinstance(e, ValueError) and _raised_in_package(e):
        t = safe_text(str(e), names)
        if t:
            return t + ref
    if type(e).__module__.split(".")[0] in ("botocore", "boto3", "s3transfer"):
        return STORAGE + ref
    for msg, stages in STAGES.items():
        if stage in stages:
            return msg + ref
    return INTERNAL + ref
