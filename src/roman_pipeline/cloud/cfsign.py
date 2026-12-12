"""CloudFront signed URLs for the private member files (route /members/*; owner decision 2026-12-11).

Canned policy, RSA-SHA1 PKCS#1 v1.5, as CloudFront requires. Pure Python: the private key is kept
in SSM (SecureString) as JSON {"n": hex, "d": hex}, so the Lambda needs no crypto library; the
signature is pow(EM, d, n). The URL is root-relative (the app and the dev proxy add the host; the
policy names the full https URL of the site, which is what the browser requests).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time

LIFETIME_S = 3600
_SHA1_DIGEST_INFO = bytes.fromhex("3021300906052b0e03021a05000414")
_KEY: dict = {}


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode().replace("+", "-").replace("=", "_").replace("/", "~")


def rsa_sha1_sign(msg: bytes, n: int, d: int) -> bytes:
    k = (n.bit_length() + 7) // 8
    t = _SHA1_DIGEST_INFO + hashlib.sha1(msg).digest()
    if k < len(t) + 11:
        raise ValueError("key too short")
    em = b"\x00\x01" + b"\xff" * (k - len(t) - 3) + b"\x00" + t
    return pow(int.from_bytes(em, "big"), d, n).to_bytes(k, "big")


def canned_policy(url: str, expires: int) -> str:
    return json.dumps({"Statement": [{"Resource": url, "Condition": {"DateLessThan": {"AWS:EpochTime": expires}}}]},
                      separators=(",", ":"))


def sign_path(path: str, site: str, key_pair_id: str, n: int, d: int, now: float | None = None,
              lifetime: int = LIFETIME_S) -> str:
    """A root-relative signed URL for /<path> on https://<site>."""
    expires = int((now or time.time()) + lifetime)
    url = f"https://{site}/{path.lstrip('/')}"
    sig = _b64(rsa_sha1_sign(canned_policy(url, expires).encode(), n, d))
    return f"/{path.lstrip('/')}?Expires={expires}&Signature={sig}&Key-Pair-Id={key_pair_id}"


def configured() -> bool:
    e = os.environ
    return bool(e.get("CF_KEY_PAIR_ID") and e.get("CF_SIGNING_PARAM") and e.get("SITE_DOMAIN"))


def _private_key() -> tuple[int, int]:
    if not _KEY or time.time() - _KEY.get("t", 0) > 600:
        import boto3

        v = boto3.client("ssm").get_parameter(Name=os.environ["CF_SIGNING_PARAM"], WithDecryption=True)
        k = json.loads(v["Parameter"]["Value"])
        _KEY.update(n=int(k["n"], 16), d=int(k["d"], 16), t=time.time())
    return _KEY["n"], _KEY["d"]


def signed_member_url(s3_key: str) -> str:
    n, d = _private_key()
    return sign_path(s3_key, os.environ["SITE_DOMAIN"], os.environ["CF_KEY_PAIR_ID"], n, d)
