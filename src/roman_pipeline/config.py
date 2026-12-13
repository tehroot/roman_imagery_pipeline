"""Pipeline configuration.

The configuration comes from a YAML file. The environment variable
ROMAN_PIPELINE_CONFIG gives the path. If it is not set, the defaults below
apply. The defaults match the C240 layout (tank/roman).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml


@dataclass
class GpuConfig:
    host: str = "big-dumb"  # ssh alias in ~/.ssh/config on the C240
    python: str = "/srv_big/roman-gpu/.venv/bin/python"
    scratch: str = "/srv_big/roman-gpu/scratch"
    worker: str = "/srv_big/roman-gpu/gpu_worker.py"
    devices: list[int | str] = field(default_factory=lambda: [0, 1])   # CUDA index or "GPU-<uuid>"
    # Persistent cache of binned skycells on big-dumb: each cell goes over the link once.
    cell_cache: str = "/srv_big/roman-gpu/cellcache"
    cell_cache_gb: float = 30.0   # LRU limit (/srv_big had 44 GB free on 2026-12-08)


@dataclass
class Config:
    root: Path = Path("/tank/roman")
    mast_mission: str = "roman"
    download_workers: int = 8
    calibrate_workers: int = 8
    analysis_workers: int = 16
    crds_server_url: str = "https://roman-crds.stsci.edu"
    gpu: GpuConfig = field(default_factory=GpuConfig)

    # Derived paths. One directory per purpose, under root.
    @property
    def archive_dir(self) -> Path:
        """Files as downloaded from MAST, unchanged."""
        return self.root / "archive"

    @property
    def local_l2_dir(self) -> Path:
        """L2 files that our own romancal run makes from L1."""
        return self.root / "local_l2"

    @property
    def products_dir(self) -> Path:
        """Images, catalogs and reports that this pipeline makes."""
        return self.root / "products"

    @property
    def crds_path(self) -> Path:
        return self.root / "crds_cache"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def manifest_path(self) -> Path:
        return self.state_dir / "manifest.sqlite"


def load_config(path: str | os.PathLike | None = None) -> Config:
    path = path or os.environ.get("ROMAN_PIPELINE_CONFIG")
    cfg = Config()
    if not path:
        return cfg
    raw = yaml.safe_load(Path(path).read_text()) or {}
    gpu_raw = raw.pop("gpu", {}) or {}
    known = {f.name for f in fields(Config)}
    for k, v in raw.items():
        if k not in known:
            raise ValueError(f"unknown config key: {k}")
        setattr(cfg, k, Path(v) if k == "root" else v)
    for k, v in gpu_raw.items():
        setattr(cfg.gpu, k, v)
    return cfg


def crds_environment(cfg: Config) -> None:
    """Set the CRDS variables before romancal or crds is imported."""
    cfg.crds_path.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("CRDS_SERVER_URL", cfg.crds_server_url)
    os.environ.setdefault("CRDS_PATH", str(cfg.crds_path))
