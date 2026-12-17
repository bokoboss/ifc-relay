"""A6 diagnostic evidence: no Vissim or real IFC needed."""
import hashlib
import json

import pytest

from tools.cli.a6_diagnostics import collect_diagnostics, main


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


def test_missing_ground_groups_by_flight_and_end_without_inventing_sources(artifacts):
    manifest, network, validation, log = artifacts
    data = json.loads(validation.read_text(encoding="utf-8"))
    data["object_mapping"]["ramps"].update({
        "11": {"source_global_id": "flight", "corridor_index": 1},
        "12": {"source_global_id": "flight", "corridor_index": 2},
        "13": {"source_global_id": "other"},
    })
    _write_json(validation, data)
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    meta["validation_report"]["sha256"] = _sha(validation)
    _write_json(manifest, meta)
    log.write_text("Warning\tOther warning\n" + "".join(
        f"Error\tThere must be walkable ground at the {side} of ramp {key}.\n"
        for side, key in [("start", 12), ("start", 11), ("destination", 11),
                          ("start", 13), ("start", 55), ("start", 99)]), encoding="utf-8")
    second = log.with_name(log.stem + "_001.err")
    second.write_text("Error\tMissing walkable ground at the bottom of stair 11.\n", encoding="utf-8")
    report = collect_diagnostics(manifest, network, validation, [log, second])
    summary = report["missing_ground"]
    assert len(report["findings"]) == 8
    assert summary["unmapped_finding_indices"] == [5, 6]
    assert summary["source_endpoints"] == [
        {"source_global_id": "flight", "end": "start", "stair_keys": [11, 12], "finding_indices": [1, 2, 7]},
        {"source_global_id": "flight", "end": "end", "stair_keys": [11], "finding_indices": [3]},
        {"source_global_id": "other", "end": "start", "stair_keys": [13], "finding_indices": [4]},
    ]



def test_shared_bytes_collector_matches_cli_without_writing_files(artifacts):
    from ifc_relay.viswalk.diagnostic_evidence import collect_diagnostics_from_bytes

    manifest, network, validation, log = artifacts
    expected = collect_diagnostics(manifest, network, validation, [log], observed_initialization="failed")
    files_before = sorted(p.name for p in log.parent.iterdir())
    result = collect_diagnostics_from_bytes(
        manifest, network, validation, [(log.name, log.read_bytes())],
        observed_initialization="failed",
    )
    assert result == expected
    assert sorted(p.name for p in log.parent.iterdir()) == files_before
    assert result["qualification"] == "not_assessed"


@pytest.mark.parametrize("name", ["../test_viswalk.err", "other.err", "test_viswalk.err.exe",
                                  r"..\test_viswalk.err"])
def test_shared_collector_treats_log_name_as_data(artifacts, name):
    from ifc_relay.viswalk.diagnostic_evidence import collect_diagnostics_from_bytes

    manifest, network, validation, log = artifacts
    with pytest.raises(ValueError, match="Log name"):
        collect_diagnostics_from_bytes(manifest, network, validation, [(name, log.read_bytes())])


def test_shared_collector_rejects_duplicate_names_case_insensitively(artifacts):
    from ifc_relay.viswalk.diagnostic_evidence import collect_diagnostics_from_bytes

    manifest, network, validation, log = artifacts
    raw = log.read_bytes()
    with pytest.raises(ValueError, match="Duplicate log"):
        collect_diagnostics_from_bytes(
            manifest, network, validation, [(log.name, raw), (log.name.upper(), raw)]
        )
