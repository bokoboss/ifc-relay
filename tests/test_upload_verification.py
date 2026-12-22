"""Verifying the selected IFC must not cost a full-file hash on every state read
(F1), without ever binding a project to, or consuming, a file whose content does
not match the SHA-256 the engineer imported."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

import ifc_relay.projects.state_store as state_store
from ifc_relay.projects.state_store import ProjectStateStore, clear_verification_cache, prove_upload, verify_file

SOURCE = b"synthetic ifc content #1"
SHA = hashlib.sha256(SOURCE).hexdigest()


@pytest.fixture(autouse=True)
def fresh_cache():
    clear_verification_cache()
    yield
    clear_verification_cache()


@pytest.fixture
def project(tmp_path):
    runtime = tmp_path / "runtime"
    (runtime / "uploads").mkdir(parents=True)
    source = runtime / "uploads" / "sample.ifc"
    source.write_bytes(SOURCE)
    state_file = runtime / "project_state.json"
    state_file.write_text(json.dumps({"upload": {"path": str(source), "sha256": SHA}, "analysis": None,
                                      "build": {"status": "not_ready"}}))
    return ProjectStateStore(state_file), source


@pytest.fixture
def hash_calls(monkeypatch):
    calls: list[str] = []
    real = state_store.file_sha256

    def counting(path):
        calls.append(str(path))
        return real(path)

    monkeypatch.setattr(state_store, "file_sha256", counting)
    return calls


def _replace_keeping_metadata(path: Path, content: bytes) -> None:
    """Same size, same timestamps: only the bytes differ."""
    stat = path.stat()
    path.write_bytes(content)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def test_cache_hit_reads_do_not_rehash(project, hash_calls):
    store, source = project
    for _ in range(5):
        assert Path(store.read()["upload"]["path"]) == source
    assert len(hash_calls) == 1


def test_changed_file_is_hashed_again_and_a_wrong_revision_is_rejected(project, hash_calls):
    store, source = project
    assert "recovery_error" not in store.read()
    source.write_bytes(b"synthetic ifc content #2")       # another revision, other size
    state = store.read()
    assert state["recovery_error"] and len(hash_calls) == 2
    source.write_bytes(SOURCE)                            # the right bytes again
    time.sleep(0.01)
    os.utime(source)                                      # a new mtime: the old verification is gone
    assert "recovery_error" not in store.read() and len(hash_calls) == 3


def test_same_size_edit_with_restored_timestamps_is_caught_by_proof_not_by_metadata(
    project, hash_calls, monkeypatch
):
    store, source = project
    real_signature = state_store.file_signature
    original_signature = real_signature(source)

    def unchanged_source_signature(path):
        return original_signature if path == source else real_signature(path)

    monkeypatch.setattr(state_store, "file_signature", unchanged_source_signature)
    assert "recovery_error" not in store.read()
    assert len(hash_calls) == 1

    modified = b"synthetic ifc content #9"
    assert len(modified) == len(SOURCE)
    source.write_bytes(modified)
    cached_state = store.read()
    assert "recovery_error" not in cached_state
    upload = cached_state["upload"]
    assert prove_upload(upload, store.path.parent, proof=False) is not None
    assert len(hash_calls) == 1

    assert prove_upload(upload, store.path.parent, proof=True) is None
    assert len(hash_calls) == 2
    assert "recovery_error" in store.read()
    assert len(hash_calls) == 3  # The failed proof evicted the cached verification.


def test_wrong_file_is_never_bound_even_when_it_has_the_right_name(project):
    store, source = project
    source.write_bytes(b"a different IFC revision")
    other = source.parent / "copy.ifc"
    other.write_bytes(SOURCE)                                           # right bytes, wrong name
    state = store.read()
    assert state["recovery_error"] and Path(state["upload"]["path"]) == source
    assert prove_upload(state["upload"], store.path.parent, proof=True) is None


def test_relocated_project_rebinds_only_to_the_verified_copy(tmp_path):
    new = tmp_path / "new"
    (new / "uploads").mkdir(parents=True)
    copy = new / "uploads" / "sample.ifc"
    copy.write_bytes(SOURCE)
    old_path = tmp_path / "old" / "uploads" / "sample.ifc"
    (new / "project_state.json").write_text(json.dumps({"upload": {"path": str(old_path), "sha256": SHA}}))
    state = ProjectStateStore(new / "project_state.json").read()
    assert Path(state["upload"]["path"]) == copy and "recovery_error" not in state
    copy.write_bytes(b"tampered bytes of another length")
    assert ProjectStateStore(new / "project_state.json").read()["recovery_error"]


def test_hashing_never_happens_under_the_state_lock(project, monkeypatch):
    store, _ = project
    hashing, release = threading.Event(), threading.Event()
    real = state_store.file_sha256

    def slow(path):
        hashing.set()
        assert release.wait(5)
        return real(path)

    monkeypatch.setattr(state_store, "file_sha256", slow)
    reader = threading.Thread(target=store.read)
    reader.start()
    try:
        assert hashing.wait(5)
        assert store.lock.acquire(timeout=1), "a cold verification held the state lock"
        store.lock.release()
    finally:
        release.set()
        reader.join()


def test_concurrent_cold_reads_share_one_hash(project, monkeypatch, hash_calls):
    store, _ = project
    real = state_store.file_sha256

    def slow(path):
        time.sleep(0.15)
        return real(path)

    monkeypatch.setattr(state_store, "file_sha256", slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(store.read())) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 4 and all("recovery_error" not in r for r in results)
    assert len(hash_calls) == 1


def test_a_file_changing_while_it_is_hashed_proves_nothing(project, monkeypatch):
    store, source = project
    real = state_store.file_sha256

    def edit_during(path):
        digest = real(path)
        os.utime(path, ns=(1, 2))                       # modified after the bytes were read
        return digest

    monkeypatch.setattr(state_store, "file_sha256", edit_during)
    assert verify_file(source, SHA) is None
    monkeypatch.setattr(state_store, "file_sha256", real)
    assert verify_file(source, SHA) is not None          # nothing was cached from the unstable attempt


def test_result_is_discarded_when_the_file_changes_between_proof_and_use(project, monkeypatch):
    import ifc_relay.web.app as app
    from fastapi import HTTPException

    store, source = project
    monkeypatch.setattr(app.project(), "store", store)
    proof = app.prove_current_upload()
    assert proof.path == source and proof.sha256 == SHA
    assert app.reread_state_for(source, proof)["upload"]["sha256"] == SHA
    _replace_keeping_metadata(source, b"synthetic ifc content #9")
    os.utime(source, ns=(proof.signature[1] + 10**9, proof.signature[1] + 10**9))     # edited while a job ran
    with pytest.raises(HTTPException) as exc:
        app.reread_state_for(source, proof)
    assert exc.value.status_code == 409


def test_current_upload_proof_rejects_wrong_bytes_even_if_the_state_read_trusted_metadata(project, monkeypatch):
    import ifc_relay.web.app as app
    from fastapi import HTTPException

    store, source = project
    monkeypatch.setattr(app.project(), "store", store)
    store.read()                                                   # verification cached
    _replace_keeping_metadata(source, b"synthetic ifc content #9")
    with pytest.raises(HTTPException) as exc:
        app.prove_current_upload()
    assert exc.value.status_code == 409 and "SHA-256" in exc.value.detail
