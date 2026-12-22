import json

import pytest
from fastapi.testclient import TestClient

from ifc_relay.engineering.engineering_edits import Confirmation, bind_confirmation
from ifc_relay.projects.project_state_schema import LEGACY_STATE_FILENAME, PROJECT_STATE_FILENAME, ProjectStateError
from ifc_relay.projects.state_store import ProjectStateStore


def _store(tmp_path):
    return ProjectStateStore(tmp_path / PROJECT_STATE_FILENAME, legacy_path=tmp_path / LEGACY_STATE_FILENAME)


def _legacy_edit():
    return {"id": "E1", "kind": "passage", "level_key": 1,
            "polygon": [[0, 0], [2, 0], [2, 1], [0, 1]], "level_z": 1.25}


def _engineered_edit():
    edit = {"id": "E2", "uid": "known-corridor", "revision": 3, "schema_version": 1, "kind": "corridor_set",
            "level_key": 1, "authored_ifc_sha256": "1"*64, "issue_id": "2"*64,
            "target_fingerprint": "3"*64, "target": {"flight_global_id": "flight"},
            "payload": {"intervals_m": [[.1, 1.7]]}}
    edit["confirmation"] = bind_confirmation(edit, Confirmation(actor="QA", rationale="Verified", evidence_refs=["IFC"]))
    return edit


def test_legacy_snapshot_migrates_once_and_survives_a4_writes(tmp_path):
    store = _store(tmp_path)
    decision = _engineered_edit()
    legacy = {"schema_version": "0.6", "upload": None, "selection": {"overrides": {"flight": "include"}},
              "manual_edits": [_legacy_edit(), decision]}
    store.legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
    before = store.legacy_path.read_bytes()
    first = store.read()
    assert first["schema_version"] == "0.7" and first["selection"] == legacy["selection"]
    legacy_edit, typed_edit = first["manual_edits"]
    assert {key: legacy_edit[key] for key in _legacy_edit()} == _legacy_edit()
    assert legacy_edit["uid"] and legacy_edit["revision"] == 1 and legacy_edit["shape_type"] == "polygon"
    assert typed_edit == decision
    assert store.legacy_path.read_bytes() == before
    assert _store(tmp_path).read() == first
    # Pinned A4 reads/writes the old filename. It has no forward schema check.
    store.legacy_path.write_text('{"schema_version":"0.6","manual_edits":[]}', encoding="utf-8")
    assert _store(tmp_path).read() == first
    store.reset()
    assert _store(tmp_path).read()["manual_edits"] == []


def test_migration_quarantines_unknown_and_malformed_records(tmp_path):
    store = _store(tmp_path)
    future = {**_engineered_edit(), "schema_version": 2}
    malformed = {**_legacy_edit(), "id": "E3", "polygon": [None, None, None]}
    tampered = {**_engineered_edit(), "id": "E4", "payload": {"intervals_m": [[0, 1]]}}
    original = {**_legacy_edit(), "uid": "known-legacy", "revision": 4}
    store.legacy_path.write_text(json.dumps({"schema_version": "0.6",
        "manual_edits": [original, future, malformed, tampered]}), encoding="utf-8")
    migrated = store.read()
    assert migrated["manual_edits"][0]["uid"] == "known-legacy" and migrated["manual_edits"][0]["revision"] == 4
    assert [row["record"] for row in migrated["inactive_manual_edits"]] == [future, malformed, tampered]
    assert "unsupported" in migrated["inactive_manual_edits"][0]["reason"]
    assert store.read() == migrated


@pytest.mark.parametrize("filename", [LEGACY_STATE_FILENAME, PROJECT_STATE_FILENAME])
def test_future_project_is_rejected_without_import_or_reset(tmp_path, monkeypatch, filename):
    import ifc_relay.web.app as app

    store = _store(tmp_path)
    path = tmp_path / filename
    path.write_text('{"schema_version":"9.0","manual_edits":[]}', encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ProjectStateError, match="Unsupported"):
        store.read()
    monkeypatch.setattr(app.project(), "store", store)
    client = TestClient(app.app)
    assert client.get("/api/project").status_code == 409
    assert client.post("/api/project/reset").status_code == 409
    assert client.post("/api/import", files={"file": ("synthetic.ifc", b"fixture")}).status_code == 409
    assert path.read_bytes() == before
