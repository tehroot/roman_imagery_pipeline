"""The site's Content-Security-Policy exists twice: as the default of the stack parameter
SiteContentSecurityPolicy (infra/template.yaml; CloudFormation cannot read a repo file) and as
skymap/app/csp.txt (the sky-map app tests its build against it). They must be equal."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def template_csp() -> str:
    text = (ROOT / "infra" / "template.yaml").read_text()
    block = text[text.index("  SiteContentSecurityPolicy:\n"):]
    m = re.search(r'^    Default: "([^"]*)"$', block, re.MULTILINE)
    assert m, "no Default line under SiteContentSecurityPolicy"
    return m.group(1)


def test_template_csp_equals_skymap_csp_txt():
    f = ROOT / "skymap" / "app" / "csp.txt"
    if not f.exists():
        pytest.skip("skymap/app/csp.txt is not in this checkout yet")
    app = f.read_text().strip()                   # vite preview trims it too
    assert template_csp() == app, ("CSP differs between infra/template.yaml (SiteContentSecurityPolicy) "
                                   "and skymap/app/csp.txt: change both together")


def test_template_csp_is_strict():
    csp = template_csp()
    for part in ("default-src 'self'", "frame-ancestors 'none'", "object-src 'none'", "base-uri 'self'"):
        assert part in csp
    assert "'unsafe-eval'" not in csp and len(csp) <= 1783
    script = re.search(r"script-src ([^;]*)", csp).group(1)
    assert "'unsafe-inline'" not in script
