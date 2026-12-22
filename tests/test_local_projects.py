"""Synthetic, private-library tests through the actual Web and Desktop entry points."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from threading import Event
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from ifc_relay.projects.local_projects import Library, DIAGNOSTICS, PROJECT_STATE_FILENAME, LEGACY_STATE_FILENAME
from ifc_relay.projects.state_store import file_sha256
from tests.test_build_diagnostics import seed_build, post_logs, ROUTE
from ifc_relay.version import SEMANTIC_CONVERTER_VERSION


@pytest.fixture
def local(tmp_path, monkeypatch):
    import ifc_relay.web.app as app
    library = Library(tmp_path / "runtime", tmp_path / "assets")
    monkeypatch.setattr(app, "library", library)
    client = TestClient(app.app)
    client.headers["X-Project-Session"] = client.get("/api/projects").json()["token"]
    return library, client


def change(client, action, **kwargs):
    result = client.post("/api/projects", json={"action": action, **kwargs})
    assert result.status_code == 200, result.text
    catalog = client.get("/api/projects", headers={"X-Project-Session": client.headers["X-Project-Session"]})
    if action != "backup":
        assert catalog.status_code == 409
        del client.headers["X-Project-Session"]
        client.headers["X-Project-Session"] = client.get("/api/projects").json()["token"]
    return result.json()["id"]


def seed(project, *, legacy=False):
    upload = project.uploads / "sample.ifc"
    upload.write_bytes(b"synthetic")
    semantic = project.semantic / "generation.json"
    semantic.write_text("{}")
    state = project.store.read()
    state.update(upload={"path": str(upload), "sha256": file_sha256(upload)},
                 semantic={"path": str(semantic), "status": "ready", "converter_version": SEMANTIC_CONVERTER_VERSION},
                 manual_edits=[{"id": "E1", "kind": "walkable", "level_key": 1,
                                "polygon": [[0, 0], [1, 0], [0, 1]]}])
    seed_build((project.store.legacy_assets if legacy else project.root) / "output", state)
    if legacy:
        (project.root / LEGACY_STATE_FILENAME).write_text(json.dumps(state))
    else:
        project.store.write(state)
    return upload


def test_migrate_in_place_switch_reopen_and_keep_a71(local):
    library, client = local
    library.assets.mkdir()
    source = seed(library.active, legacy=True)
    original = library.root / LEGACY_STATE_FILENAME
    before = original.read_bytes(), source.stat().st_ino
    assert client.get("/api/project").json()["manual_edits"][0]["uid"]
    assert post_logs(client, client.get(ROUTE).json()["import_token"]).is_success
    (library.active.cache / "private").touch()
    old = library.active.token
    library.active.pending = {"token": "old"}
    other = change(client, "new", name="B")
    assert not client.get("/api/project").json()["upload"]
    assert client.get(ROUTE).json()["report_state"] == "none"
    assert not list(library.active.cache.iterdir())
    assert library.active.pending is None
    assert client.get("/api/build/latest/download").status_code == 404
    assert client.post("/api/selection", json={"global_id": "G", "status": "include"}).is_success
    restart = Library(library.root, library.assets)
    assert restart.active.id == other and restart.active.token != library.active.token
    assert restart.active.store.read()["selection"]["overrides"] == {"G": "include"}
    change(client, "open", id="default")
    assert client.get(ROUTE).json()["report_state"] == "current"
    assert client.get("/api/build/latest/download").content == b"synthetic saved network"
    assert not client.get("/api/project").json()["selection"]["overrides"]
    assert (original.read_bytes(), source.stat().st_ino) == before
    assert len(list(library.root.rglob("*.ifc"))) == 1
    assert library.active.pending is None
    assert client.post("/api/project/reset", headers={"X-Project-Session": old}).status_code == 409
    del client.headers["X-Project-Session"]
    assert client.post("/api/project/reset").status_code == 409
    assert client.get("/api/build/latest/download?session=" + old).status_code == 409


def test_snapshot_restore_rebases_files_preserves_evidence_and_rejects_corruption(local):
    library, client = local
    change(client, "new", name="Original")
    original = library.active
    upload = seed(original)
    assert post_logs(client, client.get(ROUTE).json()["import_token"]).is_success
    before = original.store.path.read_bytes()
    backup = change(client, "backup")
    restored = change(client, "restore", name="Copy", id=backup)
    state = client.get("/api/project").json()
    assert Path(state["upload"]["path"]) == library.active.uploads / upload.name
    assert state["manual_edits"] == original.store.read()["manual_edits"]
    assert state["build"]["status"] == "historical"
    assert client.get(ROUTE).json()["report_state"] == "historical"
    assert (library.active.root / DIAGNOSTICS).read_bytes() == (original.root / DIAGNOSTICS).read_bytes()
    assert client.get("/api/build/latest/download").status_code == 404
    assert not list(library.active.cache.iterdir())
    (library.root / "backups" / backup / "uploads" / upload.name).write_bytes(b"changed")
    response = client.post("/api/projects", json={"action": "restore", "name": "Bad", "id": backup})
    assert response.status_code == 409 and "checksum" in response.text
    assert len(library.catalog()["projects"]) == 3 and library.active.id == restored
    assert original.store.path.read_bytes() == before and upload.read_bytes() == b"synthetic"
    assert client.post("/api/project/reset").is_success
    assert Library(library.root, library.assets).active.id == restored


def test_busy_request_blocks_switch_and_snapshot(local, monkeypatch):
    import ifc_relay.web.app as app
    library, client = local
    started, release = Event(), Event()
    original = library.active.store.read

    def delayed():
        started.set()
        assert release.wait(10)
        assert app.project() is library.active
        return original()

    monkeypatch.setattr(library.active.store, "read", delayed)
    with ThreadPoolExecutor(1) as pool:
        request = pool.submit(client.post, "/api/selection", json={"global_id": "old", "status": "include"})
        assert started.wait(10)
        try:
            for action in ("new", "backup"):
                assert client.post("/api/projects", json={"action": action, "name": "B"}).status_code == 409
        finally:
            release.set()
        assert request.result(timeout=10).is_success
    for lock in (app.BUILD_LOCK, app.SEMANTIC_LOCK):
        with lock:
            assert client.post("/api/projects", json={"action": "new", "name": "B"}).status_code == 409
    change(client, "new", name="B")
    assert not library.active.store.read()["selection"]["overrides"]


def test_native_picker_and_stale_bridge(local, monkeypatch):
    library, client = local
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace())
    import ifc_relay.desktop.desktop as desktop
    monkeypatch.setattr(desktop, "webview", SimpleNamespace(FileDialog=SimpleNamespace(OPEN="open")))
    bridge = desktop.DesktopBridge()
    token = library.active.token

    def pick(*args, **kwargs):
        assert client.post("/api/projects", json={"action": "new", "name": "B"}).status_code == 409
        return []

    bridge._window = SimpleNamespace(create_file_dialog=pick)
    assert bridge.import_ifc(False, token) is None
    assert bridge.request("POST", "/api/projects", json.dumps({"action": "new", "name": "B"}), token)["status"] == 200
    assert bridge.import_ifc(False, token)["status"] == 409
    assert bridge.save_output("manifest", token)["status"] == 409
    assert bridge.request("POST", "/api/project/reset", None, token)["status"] == 409


def test_unsafe_ids_links_and_recovery(local, monkeypatch):
    library, client = local
    for value in ("../outside", "C:/data", "x.zip", "a" * 32 + ":stream"):
        for action in ("open", "restore"):
            assert client.post("/api/projects", json={"action": action, "id": value, "name": "N"}).status_code == 409
    with library.owner(), pytest.raises(RuntimeError), Library(library.root, library.assets).owner():
        pass
    seed(library.active)
    backup = change(client, "backup")
    folder = library.root / "backups" / backup
    path = folder / PROJECT_STATE_FILENAME
    data = json.loads(path.read_text())
    data["upload"]["path"] = "uploads/..\\outside.ifc"
    path.write_text(json.dumps(data))
    manifest = folder / "snapshot.json"
    info = json.loads(manifest.read_text())
    info["files"][path.name] = file_sha256(path)
    manifest.write_text(json.dumps(info))
    assert client.post("/api/projects", json={"action": "restore", "id": backup, "name": "N"}).status_code == 409
    library.selection.write_text("{")
    broken = Library(library.root, library.assets)
    assert broken.catalog()["active"] is None
    import ifc_relay.web.app as app
    monkeypatch.setattr(app, "library", broken)
    client.headers["X-Project-Session"] = broken.active.token
    assert client.post("/api/project/reset").status_code == 409
    change(client, "open", id="default")
    assert client.get("/api/project").json()["upload"]


def test_foreign_references_and_failed_publication_do_not_replace_selection(local, monkeypatch):
    import ifc_relay.projects.local_projects as local_projects
    library, client = local
    change(client, "new", name="A")
    first = library.active
    source = seed(first)
    change(client, "new", name="B")
    second = library.active
    seed(second)
    state = second.store.read()
    state["build"]["result"]["output_path"] = first.store.read()["build"]["result"]["output_path"]
    second.store.write(state)
    assert client.get("/api/build/latest/download").status_code == 404
    state["upload"]["path"] = str(source)
    second.store.write(state)
    assert client.get("/api/project").status_code == 409
    before = library.selection.read_bytes()

    def fail(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(local_projects, "publish", fail)
    assert client.post("/api/projects", json={"action": "open", "id": first.id}).status_code == 409
    assert library.active is second and library.selection.read_bytes() == before
    assert source.read_bytes() == b"synthetic"


def test_project_operation_is_exclusive_and_rejects_stale_waiters(local, monkeypatch):
    library, client = local
    started, release = Event(), Event()
    original = library.change

    def pause(*args):
        started.set()
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(library, "change", pause)
    with ThreadPoolExecutor(1) as pool:
        switch = pool.submit(client.post, "/api/projects", json={"action": "new", "name": "First"})
        assert started.wait(10)
        try:
            assert client.post("/api/project/reset").status_code == 409
            assert client.post("/api/projects", json={"action": "new", "name": "Second"}).status_code == 409
        finally:
            release.set()
        assert switch.result(timeout=10).is_success
    assert client.post("/api/project/reset").status_code == 409
    assert library.active.name == "First"
