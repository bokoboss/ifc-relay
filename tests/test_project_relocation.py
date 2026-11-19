import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from state_store import ProjectStateStore


@pytest.fixture
def moved(tmp_path):
    runtime = tmp_path / "new" / "runtime"
    old = tmp_path / "original" / "runtime"
    (runtime / "uploads").mkdir(parents=True)
    (runtime / "semantic").mkdir()
    source = runtime / "uploads" / "sample.ifc"
    source.write_bytes(b"synthetic source bytes")
    draft = runtime / "semantic" / "sample.json"
    draft.write_text(json.dumps({"areas": [{"polygon": [[0, 0], [1, 0], [0, 1]]}]}))
    old_source = str(old / "uploads" / source.name)
    state = {"upload": {"path": old_source, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()},
             "analysis": {"source_file": old_source},
             "selection": {"overrides": {f"test-{n}": "include" for n in range(70)}},
             "manual_edits": [{"id": "E1"}],
             "semantic": {"path": str(old / "semantic" / draft.name), "stale": False},
             "build": {"status": "semantic_ready"}}
    state_file = runtime / "project_state.json"
    state_file.write_text(json.dumps(state))
    return state_file, state, source, draft


def test_restart_recovers_verified_source_and_keeps_old_polygons_draft_only(moved, monkeypatch):
    import app

    state_file, original, source, draft = moved
    before = [p.read_bytes() for p in (state_file, source, draft)]
    for _ in range(2):
        monkeypatch.setattr(app, "store", ProjectStateStore(state_file))
        with TestClient(app.app) as client:
            state = client.get("/api/project").json()
            assert Path(state["upload"]["path"]) == source
            assert state["analysis"]["source_file"] == str(source)
            assert state["selection"] == original["selection"] and state["manual_edits"] == original["manual_edits"]
            assert app.current_upload_or_404() == source
            assert state["semantic"]["stale"]
            preview = client.get("/api/ifc/semantic?draft=1")
            assert preview.status_code == 200 and preview.json()["stale"]
            assert client.get("/api/ifc/semantic/engine-download").status_code == 409
    assert [p.read_bytes() for p in (state_file, source, draft)] == before


@pytest.mark.parametrize("digest", [None, "0" * 64])
def test_recovery_requires_matching_source_hash(moved, digest):
    state_file, old, source, draft = moved
    old["upload"]["sha256"] = digest
    state_file.write_text(json.dumps(old))
    state = ProjectStateStore(state_file).read()
    assert state["upload"] == old["upload"] and state["semantic"]["path"] == old["semantic"]["path"]


def test_previous_converter_at_existing_path_is_stale(moved):
    state_file, old, source, draft = moved
    old["upload"]["path"] = str(source)
    old["semantic"].update(path=str(draft), converter_version="previous")
    state_file.write_text(json.dumps(old))
    assert ProjectStateStore(state_file).read()["semantic"]["stale"]
