"""A6 diagnostic evidence: no Vissim or real IFC needed."""
import hashlib
import json

import pytest

from scripts.a6_diagnostics import collect_diagnostics, main


def _write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def artifacts(tmp_path):
    network = tmp_path / "test_viswalk.inpx"
    network.write_bytes(b"synthetic network bytes")
    validation = tmp_path / "test_validation.json"
    provenance = {"actual_prog_id": "Vissim.Vissim.2025", "installed_service_pack": None}
    _write_json(validation, {"vissim_build": provenance, "object_mapping": {
        "ramps": {"55": {"stair_output_identity": "flight:2"}},
        "obstacles": {"17": {"source_global_id": "source-rail"}},
    }})
    manifest = tmp_path / "test_build_manifest.json"
    _write_json(manifest, {
        "output_inpx_sha256": _sha(network),
        "validation_report": {"file": validation.name, "sha256": _sha(validation)},
        "vissim_build": provenance,
    })
    log = tmp_path / "test_viswalk.err"
    log.write_text('Error\tThe obstacle "17: rail" intersects with the bottom of ramp "55: entry".\n'
                   'Unknown line\n', encoding="utf-8")
    return manifest, network, validation, log


def test_collects_mapped_and_unknown_records_without_certifying(artifacts):
    manifest, network, validation, log = artifacts
    original = [_sha(p) for p in artifacts]
    result = collect_diagnostics(manifest, network, validation, [log], observed_initialization="failed")
    collision, unknown = result["findings"]
    assert collision["objects"]["obstacle"]["source_global_id"] == "source-rail"
    assert collision["objects"]["stair"]["stair_output_identity"] == "flight:2"
    assert collision["root_cause"] == "unclassified"
    assert unknown["raw"] == "Unknown line" and unknown["severity"] == "unknown"
    assert result["finding_counts"] == {"error": 1, "unknown": 1}
    assert result["logs"][0]["sha256"] == _sha(log)
    assert result["logs"][0]["association"] == "operator_selected_unverified"
    assert result["operator_observed_initialization"] == "failed"
    assert not result["initialization_verified"] and not result["simulation_verified"]
    assert [_sha(p) for p in artifacts] == original


@pytest.mark.parametrize("index,match", [(1, "INPX SHA-256 mismatch"), (2, "Validation report SHA-256 mismatch")])
def test_rejects_mixed_artifacts(artifacts, index, match):
    artifacts[index].write_bytes(b"different")
    manifest, network, validation, log = artifacts
    with pytest.raises(ValueError, match=match):
        collect_diagnostics(manifest, network, validation, [log])


def test_rejects_wrong_log_name_and_duplicate_selection(artifacts):
    manifest, network, validation, log = artifacts
    wrong = log.with_name("different.err")
    wrong.write_bytes(log.read_bytes())
    with pytest.raises(ValueError, match="Log name"):
        collect_diagnostics(manifest, network, validation, [wrong])
    with pytest.raises(ValueError, match="Duplicate log"):
        collect_diagnostics(manifest, network, validation, [log, log])


def test_empty_log_and_operator_pass_do_not_qualify(artifacts):
    manifest, network, validation, log = artifacts
    log.write_bytes(b"")
    report = collect_diagnostics(manifest, network, validation, [log], observed_initialization="passed")
    assert not report["findings"] and report["qualification"] == "not_assessed"
    assert not report["initialization_verified"]


def test_utf16_log_and_explicit_encoding(artifacts):
    manifest, network, validation, log = artifacts
    log.write_text("Warning\tUnrecognized warning\n", encoding="utf-16")
    assert collect_diagnostics(manifest, network, validation, [log])["finding_counts"] == {"warning": 1}
    log.write_bytes("Warning\tCaf\xe9\n".encode("latin-1"))
    with pytest.raises(UnicodeDecodeError):
        collect_diagnostics(manifest, network, validation, [log])
    report = collect_diagnostics(manifest, network, validation, [log], encoding="latin-1")
    assert report["findings"][0]["message"] == "Caf\xe9"


def test_manifest_provenance_mismatch_fails(artifacts):
    manifest, network, validation, log = artifacts
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["vissim_build"]["actual_prog_id"] = "Vissim.Vissim.2026"
    _write_json(manifest, data)
    with pytest.raises(ValueError, match="provenance differs"):
        collect_diagnostics(manifest, network, validation, [log])


def test_cli_creates_only_new_report(artifacts, tmp_path):
    manifest, network, validation, log = artifacts
    report = tmp_path / "a6_report.json"
    args = ["--manifest", str(manifest), "--inpx", str(network), "--validation", str(validation),
            "--log", str(log), "--output", str(report)]
    assert main(args) == 0
    original = _sha(report)
    assert main(args) == 2
    assert _sha(report) == original
    assert json.loads(report.read_text(encoding="utf-8"))["schema"] == "a6.diagnostics.1"
