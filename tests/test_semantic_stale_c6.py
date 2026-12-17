"""C6: semantic.stale is backend-authoritative, including a long-running
generation whose inputs change before its result is committed.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ifc_relay.projects.state_store import ProjectStateStore


@pytest.fixture()
def ctx(tmp_path, monkeypatch):
    import ifc_relay.web.app as module

    source = tmp_path / "model.ifc"
    source.write_bytes(b"synthetic-ifc-placeholder")
    sem_dir = tmp_path / "semantic"
    sem_dir.mkdir()
    monkeypatch.setattr(module.project(), "store", ProjectStateStore(tmp_path / "project.json"))
    monkeypatch.setattr(module.project(), "semantic", sem_dir)
    monkeypatch.setattr(module.project(), "cache", tmp_path / "cache")
    monkeypatch.setattr(module, "prune_semantic_generations", lambda *a, **k: None)
    monkeypatch.setattr(module, "prune_geometry_cache", lambda *a, **k: None)
    state = {
        "schema_version": module.PROJECT_STATE_VERSION,
        "upload": {"path": str(source), "extension": ".ifc",
                   "original_name": source.name, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()},
        "analysis": {"kind": "ifc", "status": "audited"},
        "geometry": {"status": "loaded"},
        "selection": {"mode": "auto", "overrides": {}},
        "manual_edits": [],
        "semantic": None,
        "build": {"status": "not_ready"},
    }
    module.project().store.write(state)
    return module, TestClient(module.app)


def _install_semantic_job(module, monkeypatch, *, mutate_inputs):
    """Use deterministic fake job output to test the commit race, not IFC geometry."""
    def complete_job(name, target, source, output_path, overrides, edits, **kwargs):
        assert name == "semantic"
        payload = {"ifc_semantic": {
            "summary": {"walkable_areas": 1}, "warnings": [],
            "manual_edits": [], "manual_edits_status": {},
        }, "levels": [], "areas": []}
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_text(json.dumps(payload), encoding="utf-8")
        if mutate_inputs:
            with module.project().store.lock:
                latest = module.project().store.read()
                latest["selection"]["overrides"]["changed_during_job"] = "exclude"
                latest["manual_edits"].append({"id": "E99", "kind": "obstacle",
                    "level_key": 1, "polygon": [[0,0],[1,0],[1,1],[0,1]]})
                module.project().store.write(latest)
        return None

    monkeypatch.setattr(module.model_jobs, "run", complete_job)


def test_c6_changed_inputs_during_generation_never_expose_export_or_validate(ctx, monkeypatch):
    module, client = ctx
    _install_semantic_job(module, monkeypatch, mutate_inputs=True)
    response = client.post("/api/ifc/semantic")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "stale"
    assert payload["stale"] is True
    assert payload["semantic_state"] == {"status": "ready", "stale": True}
    assert payload["download_url"] is None
    assert payload["engine_export_url"] is None

    state = client.get("/api/project").json()
    assert state["semantic"]["stale"] is True
    assert state["build"]["status"] == "selection_changed"
    assert state["selection"]["overrides"] == {"changed_during_job": "exclude"}

    readiness = client.get("/api/build-readiness").json()
    assert readiness["semantic_stale"] is True
    assert readiness["semantic_export_ready"] is False
    assert readiness["ifc_semantic_mapping_ready"] is False
    assert readiness["can_build_current_ifc"] is False

    assert client.get("/api/ifc/semantic").status_code == 409
    assert client.get("/api/ifc/semantic/download").status_code == 409
    assert client.get("/api/ifc/semantic/engine-download").status_code == 409
    assert client.post("/api/ifc/semantic/export-engine-input").status_code == 409
    assert client.post("/api/validate").status_code == 400
    draft = client.get("/api/ifc/semantic?draft=1")
    assert draft.status_code == 200 and draft.json()["stale"] is True


def test_c6_unchanged_generation_returns_ready_and_export_state(ctx, monkeypatch):
    module, client = ctx
    _install_semantic_job(module, monkeypatch, mutate_inputs=False)
    response = client.post("/api/ifc/semantic")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "ok" and payload["stale"] is False
    assert payload["semantic_state"] == {"status": "ready", "stale": False}
    assert payload["download_url"] == "/api/ifc/semantic/download"
    assert payload["engine_export_url"] == "/api/ifc/semantic/export-engine-input"

    readiness = client.get("/api/build-readiness").json()
    assert readiness["semantic_stale"] is False
    assert readiness["semantic_export_ready"] is True
    assert readiness["ifc_semantic_mapping_ready"] is True
    assert client.get("/api/ifc/semantic").status_code == 200
    assert client.get("/api/ifc/semantic/download").status_code == 200


def test_c6_missing_semantic_file_never_reports_ready(ctx):
    module, client = ctx
    state = module.project().store.read()
    state["semantic"] = {
        "status": "ready", "stale": False, "path": "/tmp/does-not-exist-ifcrelay-semantic.json",
    }
    module.project().store.write(state)
    readiness = client.get("/api/build-readiness").json()
    assert readiness["semantic_export_ready"] is False
    assert readiness["ifc_semantic_mapping_ready"] is False


def test_current_build_survives_restart_but_not_regeneration_during_build(ctx, monkeypatch, tmp_path):
    module, client = ctx
    _install_semantic_job(module, monkeypatch, mutate_inputs=False)
    client.post("/api/ifc/semantic").raise_for_status()
    artifact = tmp_path / "accepted.inpx"
    artifact.write_bytes(b"first generation")
    semantic_path = module.current_semantic_path_not_stale()
    module.commit_build_status(semantic_path, {"status": "success", "result": {"output_path": str(artifact)}})
    monkeypatch.setattr(module.project(), "store", ProjectStateStore(module.project().store.path))
    assert client.get("/api/build/latest/download").content == artifact.read_bytes()
    assert client.get("/api/build-readiness").json()["validation_done"]
    monkeypatch.setattr(module, "build_preflight", lambda *args: [])
    monkeypatch.setattr(module, "validate_engine_input", lambda *args: {"build_allowed": True})
    monkeypatch.setattr(module, "_current_gate", lambda *args: {"passed": True})
    monkeypatch.setattr(module, "write_build_manifest", lambda *args: None)

    def finish_after_regeneration(*args):
        assert args[2] == semantic_path
        assert module.generate_ifc_semantic()["status"] == "ok"
        return {"output_path": str(artifact)}

    monkeypatch.setattr(module, "build_vissim_model", finish_after_regeneration)
    assert client.post("/api/build-vissim").status_code == 409
    assert module.current_semantic_path_not_stale() != semantic_path
    assert not client.get("/api/build-readiness").json()["validation_done"]
    assert client.get("/api/build/latest/download").status_code == 404
    assert artifact.read_bytes() == b"first generation"


def test_null_revision_cannot_bypass_stale_export_validate_or_build(ctx, monkeypatch):
    from fastapi import HTTPException

    module, client = ctx
    semantic_path = module.project().semantic / "ready.json"
    semantic_path.write_text("{}", encoding="utf-8")
    state = module.project().store.read()
    state["revision"] = None
    state["semantic"] = {"status": "ready", "stale": False, "path": str(semantic_path)}
    module.project().store.write(state)

    def unexpected(*args, **kwargs):
        pytest.fail("A stale model reached validation/build work")

    monkeypatch.setattr(module, "validate_engine_input", unexpected)
    monkeypatch.setattr(module, "build_preflight", unexpected)
    monkeypatch.setattr(module, "build_vissim_model", unexpected)
    assert client.post("/api/selection", json={"global_id": "changed", "status": "exclude"}).status_code == 200
    assert module.project().store.read()["revision"] is None
    readiness = client.get("/api/build-readiness").json()
    assert readiness["semantic_stale"] is True
    assert readiness["semantic_export_ready"] is False
    assert readiness["can_build_current_ifc"] is False
    for endpoint in ("/api/ifc/semantic", "/api/ifc/semantic/download", "/api/ifc/semantic/engine-download"):
        assert client.get(endpoint).status_code == 409
    assert client.post("/api/ifc/semantic/export-engine-input").status_code == 409
    assert client.post("/api/validate").status_code == 400
    assert client.post("/api/build-vissim").status_code == 400
    assert client.get("/api/gate").status_code == 400
    with pytest.raises(HTTPException) as error:
        module.commit_build_status(semantic_path, {"status": "success"})
    assert error.value.status_code == 409
    assert module.project().store.read()["semantic"]["stale"] is True
