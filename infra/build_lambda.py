"""Build the API Lambda zip: roman_pipeline/__init__.py, roman_pipeline/cloud/*.py except worker.py,
and roman_pipeline/cloud/*.json.

Reproducible: sorted entries, fixed timestamps and modes, so the same source gives the same
bytes (and the same SHA-256) on a Mac and in GitHub Actions. The Lambda runtime has boto3;
the zip holds no third-party code.

    python infra/build_lambda.py            -> build/lambda-api.zip, prints its SHA-256
"""

from __future__ import annotations

import hashlib
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
OUT = ROOT / "build" / "lambda-api.zip"
FIXED_TIME = (1980, 1, 1, 0, 0, 0)


def files() -> list[Path]:
    pkg = SRC / "roman_pipeline"
    # worker.py runs on the C240 and imports the pipeline: not part of the Lambda.
    out = [pkg / "__init__.py"] + sorted(p for p in (pkg / "cloud").glob("*.py") if p.name != "worker.py")
    out += sorted((pkg / "cloud").glob("*.json"))      # data files of the cloud code (targets_vocab.json)
    missing = [p for p in out if not p.is_file()]
    if missing:
        sys.exit(f"missing: {missing}")
    return out


def build(out: Path = OUT) -> str:
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in files():
            info = zipfile.ZipInfo(p.relative_to(SRC).as_posix(), FIXED_TIME)
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, p.read_bytes(), compresslevel=9)
    return hashlib.sha256(out.read_bytes()).hexdigest()


if __name__ == "__main__":
    digest = build()
    print(f"{OUT.relative_to(ROOT)} {OUT.stat().st_size} bytes sha256 {digest}")
