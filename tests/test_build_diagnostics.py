"""Private diagnostic workflow with synthetic artifacts and no Vissim COM."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
from threading import Barrier, Event

from fastapi.testclient import TestClient
import pytest

from ifc_relay.projects.state_store import ProjectStateStore, file_sha256
from ifc_relay.version import SEMANTIC_CONVERTER_VERSION


ROUTE = "/api/build/diagnostics"
LOG_NAME = "fixture_viswalk.err"
GROUND = b'Error\tNo walkable ground at the top of ramp "55: entry".\n'
PAYLOAD = GROUND + b'Unknown <img src=x onerror=alert(1)>\n'


def seed_build(directory, state, guid="flight"):
    """Record a synthetic build for the given semantic generation."""
    directory.mkdir()
    generation = Path(state["semantic"]["path"])
    inpx = directory / LOG_NAME.replace(".err", ".inpx")
    inpx.write_bytes(b"synthetic saved network")
    provenance = {"actual_prog_id": "Vissim.Vissim.2025"}
    validation = directory / "validation.json"
    result = {
        "build_allowed": True, "vissim_build": provenance,
        "saved_topology": {"passed": True}, "readback": {"passed": True},
        "object_mapping": {"ramps": {"55": {"source_key": 55, "source_global_id": guid}}},
    }
    validation.write_text(json.dumps(result), encoding="utf-8")
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps({
        "source_ifc": {"sha256": state["upload"]["sha256"]},
        "semantic_model": {"file": generation.name, "sha256": file_sha256(generation)},
        "output_inpx": inpx.name, "output_inpx_sha256": file_sha256(inpx),
        "validation_report": {"file": validation.name, "sha256": file_sha256(validation)},
        "vissim_build": provenance,
    }), encoding="utf-8")
    state["build"] = {
        "status": "success", "semantic_path": str(generation), "validation": result,
        "result": {"output_path": str(inpx), "validation_path": str(validation),
                   "manifest_path": str(manifest), "manifest_sha256": file_sha256(manifest)},
    }
    return inpx, validation, manifest


@pytest.fixture
def module():
    import ifc_relay.web.app as app
    return app


@pytest.fixture
def build(tmp_path, module):
    source = tmp_path / "synthetic.ifc"
    source.write_bytes(b"synthetic source")
    generation = tmp_path / "generation.json"
    generation.write_text("{}", encoding="utf-8")
    state = module.project().store.read()
    state.update(upload={"path": str(source), "sha256": file_sha256(source)},
                 semantic={"path": str(generation), "status": "ready",
                           "converter_version": SEMANTIC_CONVERTER_VERSION})
    artifacts = seed_build(tmp_path / "output", state)
    module.project().store.write(state)
    return TestClient(module.app), artifacts


def post_logs(client, token, logs=((LOG_NAME, PAYLOAD),), **fields):
    return client.post(ROUTE, data={"token": token, **fields},
                       files=[("logs", (name, raw, "application/octet-stream")) for name, raw in logs])


def test_validation_cannot_replace_build_in_progress(build, monkeypatch, module):
    client, _ = build
    monkeypatch.setattr(module, "validate_engine_input", lambda *args: {"build_allowed": True})
    with module.BUILD_LOCK:
        assert client.post("/api/validate").status_code == 409
    assert client.get(ROUTE).json()["import_token"]


def test_import_maps_groups_and_restores_privately(build, monkeypatch, module):
    client, _ = build
    before = client.get(ROUTE)
    assert before.headers["Cache-Control"] == "no-store"
    token = before.json()["import_token"]
    response = post_logs(client, token, observed_initialization="failed")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["operator_observation"] == "failed"
    assert body["qualification"] == {
        "q1": "passed", "q2": "unassessed", "q3": "unassessed", "q4": "unassessed",
        "q2_evidence": {"draft_saved": True, "saved_topology": True, "adapter_readback": True,
                        "visible_gui_opening": None},
    }
    report = body["report"]
    assert report["logs"][0]["sha256"] == sha256(PAYLOAD).hexdigest()
    assert report["finding_counts"] == {"error": 1, "unknown": 1}
    assert report["missing_ground"]["source_endpoints"] == [
        {"source_global_id": "flight", "end": "end", "stair_keys": [55], "finding_indices": [0]}
    ]
    assert report["findings"][1]["message"] == "Unknown <img src=x onerror=alert(1)>"
    assert post_logs(client, token).status_code == 409
    assert "Unknown <img" not in client.get("/api/project").text
    assert client.get("/static/viswalk_diagnostics.json").status_code == 404
    monkeypatch.setattr(module.project(), "store", ProjectStateStore(module.project().store.path))
    assert client.get(ROUTE).json() == body


@pytest.mark.parametrize("artifact", [0, 1, 2])
def test_mixed_artifacts_hide_the_previous_report(build, artifact):
    client, artifacts = build
    token = client.get(ROUTE).json()["import_token"]
    saved = post_logs(client, token).json()
    artifacts[artifact].write_bytes(b"swapped artifact")
    assert post_logs(client, saved["import_token"]).status_code == 409
    current = client.get(ROUTE).json()
    assert current["report_state"] == "historical" and current["report"] is None
    assert current["qualification"]["q1"] == "unassessed"
    assert client.get("/api/build/latest/download").status_code == 409
    assert client.get("/api/build/latest/validation").status_code == 409


@pytest.mark.parametrize("change", ["edit", "regenerate", "new import", "rebuild", "converter"])
def test_rejects_stale_selection(build, tmp_path, change, module):
    client, _ = build
    token = client.get(ROUTE).json()["import_token"]
    saved = post_logs(client, token).json()
    state = module.project().store.read()
    if change == "edit":
        module._mark_semantic_stale(state, "edited")
    elif change == "regenerate":
        next_generation = tmp_path / "generation2.json"
        next_generation.write_text("{}", encoding="utf-8")
        state["semantic"]["path"] = str(next_generation)
    elif change == "new import":
        state = module.ProjectStateStore._empty()
    elif change == "rebuild":
        seed_build(tmp_path / "next_output", state)
    else:
        state["semantic"]["converter_version"] = "old"
    module.project().store.write(state)
    assert post_logs(client, saved["import_token"]).status_code == 409
    current = client.get(ROUTE).json()
    assert current["report_state"] == "historical" and current["report"] is None


def test_rejects_bad_inputs_and_empty_log_does_not_qualify(build, module):
    client, _ = build
    token = client.get(ROUTE).json()["import_token"]
    assert post_logs(client, token, ((LOG_NAME, b""), (LOG_NAME.upper(), b""))).status_code == 400
    assert post_logs(client, token, (("other.err", b""),)).status_code == 400
    assert post_logs(client, token, (("../" + LOG_NAME, b""),)).status_code == 400
    assert post_logs(client, token, ((LOG_NAME, b"x" * (module.MAX_LOG_BYTES + 1)),)).status_code == 413
    assert post_logs(client, token, tuple((LOG_NAME, b"") for _ in range(9))).status_code == 400
    assert post_logs(client, token, ((LOG_NAME, b"x" * (module.MAX_TOTAL_LOG_BYTES + 65536)),)).status_code == 413
    assert post_logs(client, token, ((LOG_NAME, b"x\n" * (module.MAX_RECORDS + 1)),)).status_code == 400
    assert post_logs(client, token, encoding="rot_13").status_code == 400
    assert post_logs(client, token, ((LOG_NAME, b"\xff"),)).status_code == 400
    encoded = post_logs(client, token, ((LOG_NAME, "Warning\tDéjà vu".encode("cp1252")),), encoding="cp1252")
    assert encoded.json()["report"]["findings"][0]["message"] == "Déjà vu"
    empty = post_logs(client, encoded.json()["import_token"], ((LOG_NAME, b""),),
                      observed_initialization="passed").json()
    assert empty["report"]["findings"] == [] and empty["operator_observation"] == "passed"
    assert all(empty["qualification"][f"q{stage}"] == "unassessed" for stage in (2, 3, 4))


def test_concurrent_imports_compare_and_swap(build, monkeypatch, module):
    client, _ = build
    token = client.get(ROUTE).json()["import_token"]
    original = module.collect_diagnostics_from_bytes
    both = Barrier(2)

    def collect(*args, **kwargs):
        both.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "collect_diagnostics_from_bytes", collect)
    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(lambda _: post_logs(client, token).status_code, range(2)))
    assert sorted(results) == [200, 409]


@pytest.mark.parametrize("lock", ["BUILD_LOCK", "SEMANTIC_LOCK"])
def test_job_running_at_publication_rejects_inflight_import(build, monkeypatch, lock, module):
    client, _ = build
    token = client.get(ROUTE).json()["import_token"]
    original = module.collect_diagnostics_from_bytes
    parsed, release = Event(), Event()

    def collect(*args, **kwargs):
        report = original(*args, **kwargs)
        parsed.set()
        assert release.wait(timeout=10)
        return report

    monkeypatch.setattr(module, "collect_diagnostics_from_bytes", collect)
    with ThreadPoolExecutor(1) as workers:
        request = workers.submit(post_logs, client, token)
        assert parsed.wait(timeout=10)
        with getattr(module, lock):
            release.set()
            assert request.result(timeout=10).status_code == 409
    assert client.get(ROUTE).json()["report_state"] == "none"


def test_native_desktop_picker_uses_same_guarded_private_import(build, monkeypatch, tmp_path, module):
    from types import SimpleNamespace
    import sys

    client, _ = build
    token = client.get(ROUTE).json()["import_token"]
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace())
    import ifc_relay.desktop.desktop as desktop

    monkeypatch.setattr(desktop, "webview", SimpleNamespace(FileDialog=SimpleNamespace(OPEN="open")))
    bridge = desktop.DesktopBridge()
    log = tmp_path / LOG_NAME
    log.write_bytes(PAYLOAD)

    def select(kind, *, allow_multiple, file_types):
        assert (kind, allow_multiple, file_types) == ("open", True, ("Viswalk logs (*.err)",))
        return [str(log)]

    bridge._window = SimpleNamespace(create_file_dialog=select)
    assert bridge.import_viswalk_logs(token, "auto", "failed")["status"] == 200
    restored = json.loads(bridge.request("GET", ROUTE)["body"])
    assert restored["report"]["finding_counts"] == {"error": 1, "unknown": 1}
    assert bridge.import_viswalk_logs(token, "auto", "unknown")["status"] == 409
    log.write_bytes(b"x" * (module.MAX_LOG_BYTES + 1))
    assert bridge.import_viswalk_logs(restored["import_token"], "auto", "unknown")["status"] == 413
    bridge._window.create_file_dialog = lambda *args, **kwargs: None
    assert bridge.import_viswalk_logs(restored["import_token"], "auto", "unknown") is None
