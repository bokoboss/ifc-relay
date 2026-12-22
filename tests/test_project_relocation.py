import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ifc_relay.projects.state_store import ProjectStateStore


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
             "manual_edits": [{"id": "E1", "kind": "walkable", "level_key": 1,
                               "polygon": [[0, 0], [1, 0], [0, 1]]}],
             "semantic": {"path": str(old / "semantic" / draft.name), "stale": False},
             "build": {"status": "semantic_ready"}}
    state_file = runtime / "project_state.json"
    state_file.write_text(json.dumps(state))
    return state_file, state, source, draft


def test_restart_recovers_verified_source_and_keeps_old_polygons_draft_only(moved, monkeypatch):
    import ifc_relay.web.app as app

    state_file, original, source, draft = moved
    before = [p.read_bytes() for p in (state_file, source, draft)]
    for _ in range(2):
        monkeypatch.setattr(app.project(), "store", ProjectStateStore(state_file))
        with TestClient(app.app) as client:
            state = client.get("/api/project").json()
            assert Path(state["upload"]["path"]) == source
            assert state["analysis"]["source_file"] == str(source)
            assert state["selection"] == original["selection"]
            assert state["manual_edits"][0]["polygon"] == original["manual_edits"][0]["polygon"]
            assert state["manual_edits"][0]["uid"] and state["manual_edits"][0]["revision"] == 1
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


def test_existing_wrong_original_is_not_bound_to_relocated_state(moved, monkeypatch):
    import ifc_relay.web.app as app

    state_file, old, source, _ = moved
    wrong = Path(old["upload"]["path"])
    wrong.parent.mkdir(parents=True)
    wrong.write_bytes(b"a different IFC revision")
    monkeypatch.setattr(app.project(), "store", ProjectStateStore(state_file))
    assert app.current_upload_or_404() == source
    assert app.project().store.read()["manual_edits"][0]["polygon"] == old["manual_edits"][0]["polygon"]
    source.unlink()
    with TestClient(app.app) as client:
        response = client.post("/api/analyze")
        assert response.status_code == 409 and "SHA-256" in response.json()["detail"]
        assert client.get("/api/project").json()["recovery_error"]


def test_restart_never_serves_a_previous_converter_build(moved, monkeypatch):
    import ifc_relay.web.app as app

    state_file, old, source, draft = moved
    artifact = state_file.parent / "previous.inpx"
    artifact.write_bytes(b"previous generation")
    old["upload"]["path"] = str(source)
    old["semantic"].update(path=str(draft), converter_version="a5.4")
    old["build"] = {"status": "success", "semantic_path": str(draft), "validation": {"build_allowed": True},
                    "result": {"output_path": str(artifact)}}
    state_file.write_text(json.dumps(old))
    monkeypatch.setattr(app.project(), "store", ProjectStateStore(state_file))
    with TestClient(app.app) as client:
        assert client.get("/api/build/latest/download").status_code != 200
        assert not client.get("/api/build-readiness").json()["validation_done"]
        restored = client.get("/api/project").json()
        assert restored["build"]["status"] == "historical"
        assert "validation" not in restored["build"]
        assert restored["semantic"]["stale"]
        assert restored["manual_edits"][0]["polygon"] == old["manual_edits"][0]["polygon"]
    assert artifact.read_bytes() == b"previous generation"


def test_current_converter_cannot_restore_another_generations_result(moved, monkeypatch):
    import ifc_relay.web.app as app
    import sys
    from types import ModuleType

    state_file, old, source, draft = moved
    old["upload"]["path"] = str(source)
    old["semantic"].update(path=str(draft), converter_version=app.SEMANTIC_CONVERTER_VERSION)
    old["build"] = {"status": "success", "semantic_path": str(draft.with_name("older.json")),
                    "result": {"output_path": str(draft), "manifest_path": str(draft)}}
    state_file.write_text(json.dumps(old))
    monkeypatch.setattr(app.project(), "store", ProjectStateStore(state_file))
    # Save eligibility uses the real bridge + ASGI routes, before opening a native dialog.
    monkeypatch.setitem(sys.modules, "webview", ModuleType("webview"))
    from ifc_relay.desktop.desktop import DesktopBridge
    bridge = DesktopBridge()
    for output in ("/api/build/latest/download", "manifest", "checklist"):
        assert bridge.save_output(output)["status"] == 404
    assert not app.build_readiness()["validation_done"]
