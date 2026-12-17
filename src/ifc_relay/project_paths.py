"""Where the app finds the Geometry Engine, the Vissim base network and outputs.

Geometry Engine (05_geometry_engine_v03.py), first match wins:
1. ``VBB_GEOMETRY_ENGINE`` environment variable (a file path).
2. ``<app>/local/05_geometry_engine_v03.py`` (local override).
3. ``<app>/engine/05_geometry_engine_v03.py`` (bundled with the repository).
4. ``<app>/../05_geometry_engine_v03.py`` (original parent-folder layout).

Project root (base_empty.inpx, Fixture #1, output/):
1. ``VBB_PROJECT_ROOT`` environment variable.
2. ``<app>/local`` if it contains base_empty.inpx or the engine.
3. The app's parent folder if it contains base_empty.inpx or the engine.
4. ``<app>/local`` (default for a fresh install).

base_empty.inpx is created with licensed Vissim and is never committed.
"""

from __future__ import annotations

import os
from pathlib import Path


def checkout_root(source: Path = Path(__file__)) -> Path:
    """Find the installation root from a source file in the flat or src layout."""
    for directory in source.resolve().parents:
        if (directory / "start.bat").is_file() and (directory / "requirements.txt").is_file():
            return directory
    raise RuntimeError(f"IFC Relay checkout not found above {source}")


CHECKOUT_ROOT = checkout_root()
STATIC_DIR = CHECKOUT_ROOT / "static"
ENGINE_FILE = "05_geometry_engine_v03.py"
BASE_NETWORK_FILE = "base_empty.inpx"


def _has_local_assets(folder: Path) -> bool:
    return (folder / BASE_NETWORK_FILE).exists() or (folder / ENGINE_FILE).exists()


def runtime_path() -> Path:
    return Path(os.environ.get("VBB_RUNTIME_DIR", CHECKOUT_ROOT / "runtime"))


def project_root() -> Path:
    env = os.environ.get("VBB_PROJECT_ROOT", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    local = CHECKOUT_ROOT / "local"
    if _has_local_assets(local):
        return local
    if _has_local_assets(CHECKOUT_ROOT.parent):
        return CHECKOUT_ROOT.parent
    return local


def engine_path() -> Path:
    env = os.environ.get("VBB_GEOMETRY_ENGINE", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    for candidate in (
        CHECKOUT_ROOT / "local" / ENGINE_FILE,
        CHECKOUT_ROOT / "engine" / ENGINE_FILE,
        CHECKOUT_ROOT.parent / ENGINE_FILE,
    ):
        if candidate.exists():
            return candidate
    return CHECKOUT_ROOT / "engine" / ENGINE_FILE


def base_network_path() -> Path:
    return project_root() / BASE_NETWORK_FILE
