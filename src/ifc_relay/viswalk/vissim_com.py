"""Which PTV Vissim installation the COM build talks to.

Vissim registers one versioned COM ProgID per installed release
(``Vissim.Vissim.2025``, ``Vissim.Vissim.2026`` ...) plus the version-independent
``Vissim.Vissim`` for the most recently registered one. ProgIDs are case-insensitive.

Order: ``VBB_VISSIM_PROGID`` (explicit choice, e.g. picked in the app) -> newest
supported release that is registered -> version-independent ProgID. Without an
explicit choice the build falls back to the next registered release when one
release will not start (see ``candidates``).
"""
from __future__ import annotations

import os
import sys

SUPPORTED_RELEASES = (2026, 2025)          # newest first
TESTED_RELEASES = (2026, 2025)             # historical build/reopen evidence, not current qualification
VERSION_INDEPENDENT = "Vissim.Vissim"


def _registered(prog_id: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog_id):
            return True
    except OSError:
        return False


def registered_releases() -> list[int]:
    return [r for r in SUPPORTED_RELEASES if _registered(f"Vissim.Vissim.{r}")]


def resolve_prog_id() -> tuple[str | None, str]:
    """(prog_id, how) - prog_id is None when no Vissim COM server is registered."""
    explicit = os.environ.get("VBB_VISSIM_PROGID", "").strip()
    if explicit:
        return explicit, "VBB_VISSIM_PROGID"
    for release in registered_releases():
        return f"Vissim.Vissim.{release}", f"newest registered release ({release})"
    if _registered(VERSION_INDEPENDENT):
        return VERSION_INDEPENDENT, "version-independent ProgID"
    return None, "no Vissim COM server registered"


def candidates() -> list[str]:
    """ProgIDs to try, in order. An explicit choice is the only candidate."""
    explicit = os.environ.get("VBB_VISSIM_PROGID", "").strip()
    if explicit:
        return [explicit]
    out = [f"Vissim.Vissim.{r}" for r in registered_releases()]
    if not out and _registered(VERSION_INDEPENDENT):
        out.append(VERSION_INDEPENDENT)
    return out


def release_of(prog_id: str | None) -> int | None:
    if not prog_id:
        return None
    tail = prog_id.rsplit(".", 1)[-1]
    return int(tail) if tail.isdigit() else None


# Model-specific historical evidence, never a claim about this installation.
_A6_REFERENCE = {
    2025: {
        "service_pack": "SP15", "com_startup": "passed",
        "draft_export": "qualified", "full_building_initialization": "blocked",
        "pedestrian_movement": "observed_on_test_copies",
        "draft_models": 4, "initialized_models": 3, "ambulatory_routes": 2,
    },
    2026: {
        "service_pack": "SP10", "com_startup": "failed",
        "draft_export": "not_qualified", "full_building_initialization": "not_run",
        "pedestrian_movement": "not_run",
    },
}


def qualification_reference(release: int | None) -> dict[str, object] | None:
    """A6 reference by major release; does not infer the installed SP."""
    row = _A6_REFERENCE.get(release)
    if row is None:
        return None
    return {
        **row,
        "release": release,
        "scope": "A6 tested inputs only, full_building_initialization refers to the large model",
        "evidence": "https://github.com/bokoboss/ifc-relay/pull/21",
        "qualification_head": "b09113de44685d3193b3888e1aef53affef0b8a6",
        "baseline": "d57298773508d425d9ee335779b02f7aae92f7fc",
    }


def build_provenance(actual_prog_id: str, requested_candidates: list[str]) -> dict[str, object]:
    """Record the successful adapter ProgID, not the requested selection."""
    release = release_of(actual_prog_id)
    return {
        "actual_prog_id": actual_prog_id,
        "actual_release": release,
        "requested_candidates": list(requested_candidates),
        "installed_service_pack": None,
        "reference_qualification": qualification_reference(release),
    }


def describe() -> dict[str, object]:
    prog_id, how = resolve_prog_id()
    release = release_of(prog_id)
    return {
        "vissim_prog_id": prog_id,
        "vissim_selection": how,
        "vissim_release": release,
        "vissim_registered_releases": registered_releases(),
        "vissim_release_tested": release in TESTED_RELEASES if release else None,  # historical legacy field
        "vissim_installed_service_pack": None,
        "vissim_reference_qualification": qualification_reference(release),
    }
