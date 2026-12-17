"""Vissim release selection (2026 / 2025) and Windows script hygiene."""
from __future__ import annotations

from pathlib import Path

import ifc_relay.viswalk.vissim_com as vissim_com

ROOT = Path(__file__).resolve().parent.parent


def _fake(monkeypatch, registered: set[str]):
    monkeypatch.setattr(vissim_com, "_registered", lambda prog_id: prog_id in registered)
    monkeypatch.delenv("VBB_VISSIM_PROGID", raising=False)


def test_newest_registered_release_wins(monkeypatch):
    _fake(monkeypatch, {"Vissim.Vissim.2025", "Vissim.Vissim.2026", "Vissim.Vissim"})
    assert vissim_com.resolve_prog_id()[0] == "Vissim.Vissim.2026"
    info = vissim_com.describe()
    assert info["vissim_release"] == 2026 and info["vissim_release_tested"] is True


def test_2025_only_and_fallbacks(monkeypatch):
    _fake(monkeypatch, {"Vissim.Vissim.2025"})
    assert vissim_com.resolve_prog_id()[0] == "Vissim.Vissim.2025"
    assert vissim_com.describe()["vissim_release_tested"] is True
    _fake(monkeypatch, {"Vissim.Vissim"})
    assert vissim_com.resolve_prog_id()[0] == "Vissim.Vissim"
    _fake(monkeypatch, set())
    assert vissim_com.resolve_prog_id()[0] is None


def test_explicit_prog_id(monkeypatch):
    _fake(monkeypatch, {"Vissim.Vissim.2026"})
    monkeypatch.setenv("VBB_VISSIM_PROGID", "Vissim.Vissim.2025")
    assert vissim_com.resolve_prog_id() == ("Vissim.Vissim.2025", "VBB_VISSIM_PROGID")


def test_windows_scripts_are_ascii_crlf():
    for path in list(ROOT.glob("*.bat")) + list((ROOT / "tools" / "windows").glob("*.ps1")):
        data = path.read_bytes()
        data.decode("ascii")
        assert b"\n" not in data.replace(b"\r\n", b""), f"{path.name} has LF-only line endings"


def test_a6_reference_is_not_installed_service_pack(monkeypatch):
    _fake(monkeypatch, {"Vissim.Vissim.2025", "Vissim.Vissim.2026"})
    info = vissim_com.describe()
    assert info["vissim_release"] == 2026
    assert info["vissim_installed_service_pack"] is None
    reference = info["vissim_reference_qualification"]
    assert reference["service_pack"] == "SP10"
    assert reference["com_startup"] == "failed"
    assert reference["draft_export"] == "not_qualified"
    assert reference["pedestrian_movement"] == "not_run"
    monkeypatch.setenv("VBB_VISSIM_PROGID", "Vissim.Vissim.2025")
    reference = vissim_com.describe()["vissim_reference_qualification"]
    assert reference["service_pack"] == "SP15"
    assert reference["draft_export"] == "qualified"
    assert reference["full_building_initialization"] == "blocked"
    assert reference["pedestrian_movement"] == "observed_on_test_copies"
    assert (reference["draft_models"], reference["initialized_models"], reference["ambulatory_routes"]) == (4, 3, 2)
    reference["draft_export"] = "incorrect"
    assert vissim_com.qualification_reference(2025)["draft_export"] == "qualified"


def test_actual_build_provenance_records_fallback_and_unknown_alias():
    candidates = ["Vissim.Vissim.2026", "Vissim.Vissim.2025"]
    evidence = vissim_com.build_provenance("Vissim.Vissim.2025", candidates)
    assert evidence["actual_release"] == 2025
    assert evidence["actual_prog_id"] != evidence["requested_candidates"][0]
    assert evidence["installed_service_pack"] is None
    assert evidence["reference_qualification"]["service_pack"] == "SP15"
    candidates.clear()
    assert len(evidence["requested_candidates"]) == 2
    alias = vissim_com.build_provenance("Vissim.Vissim", ["Vissim.Vissim"])
    assert alias["actual_release"] is None
    assert alias["reference_qualification"] is None
