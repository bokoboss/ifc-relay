from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ifc_relay.version import PROJECT_STATE_VERSION, SEMANTIC_CONVERTER_VERSION
from ifc_relay.projects.project_state_schema import ProjectStateError, normalize_project_state


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# IFC verification (kept apart from reading the project state)
#
# Reading the state must be cheap: it happens on every request and under the
# state lock. Proving that a file really is the IFC the engineer selected needs
# a full-file hash. Two levels therefore exist:
#
#   cached  - used by ``ProjectStateStore.read`` to bind a state to a file. A
#             positive result is remembered together with the file's metadata
#             signature and is dropped as soon as that signature differs, so a
#             replaced or edited file is always hashed again. Metadata can only
#             *skip* a re-hash of an unchanged file; it never proves content.
#   proof   - used before a job consumes the bytes (audit, geometry, semantic,
#             stairs, revision compare). Always hashes the whole file, never
#             trusts the cache, and returns an ``UploadProof`` that the caller
#             re-checks after the job (``still_valid``) so a file edited between
#             verification and use cannot contribute a result.
#
# Both hash outside the state lock. Concurrent verifications of one file share a
# per-file lock so the file is read once, not once per waiting request.
# ---------------------------------------------------------------------------

FileSignature = tuple[int, int, int, int, int]
_VERIFIED_MAX = 16
_verified: "OrderedDict[tuple[str, str], FileSignature]" = OrderedDict()
_verified_guard = threading.Lock()
_file_locks: dict[str, threading.Lock] = {}


def file_signature(path: Path) -> FileSignature:
    """Metadata that changes whenever a file is rewritten or replaced."""
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino, stat.st_dev)


def file_signature_or_none(path: Path) -> FileSignature | None:
    try:
        return file_signature(path)
    except OSError:
        return None


@dataclass(frozen=True)
class UploadProof:
    """A full-content verification of one file at one moment."""
    path: Path
    sha256: str
    signature: FileSignature

    def still_valid(self) -> bool:
        try:
            return file_signature(self.path) == self.signature
        except OSError:
            return False


def _verification_key(path: Path, sha256: str) -> tuple[str, str]:
    return os.path.normcase(os.path.abspath(path)), sha256


def clear_verification_cache() -> None:
    with _verified_guard:
        _verified.clear()


def verify_file(path: Path, sha256: str, *, proof: bool = False) -> UploadProof | None:
    """The file's proof when its content hashes to ``sha256``, otherwise ``None``.

    ``proof=False`` may reuse an earlier verification of this exact file while its
    metadata signature is unchanged. ``proof=True`` always re-reads the content.
    A file that changes while it is being hashed proves nothing.
    """
    key = _verification_key(path, sha256)
    try:
        signature = file_signature(path)
    except OSError:
        return None
    if not proof:
        with _verified_guard:
            if _verified.get(key) == signature:
                _verified.move_to_end(key)
                return UploadProof(path, sha256, signature)
    with _verified_guard:
        lock = _file_locks.setdefault(key[0], threading.Lock())
    with lock:
        if not proof:       # another request may have verified it while this one waited
            current = file_signature_or_none(path)
            with _verified_guard:
                if current is not None and _verified.get(key) == current:
                    _verified.move_to_end(key)
                    return UploadProof(path, sha256, current)
        try:
            before = file_signature(path)
            digest = file_sha256(path)
            after = file_signature(path)
        except OSError:
            return None
        with _verified_guard:
            if before != after or digest != sha256:
                _verified.pop(key, None)
                return None
            _verified[key] = after
            _verified.move_to_end(key)
            while len(_verified) > _VERIFIED_MAX:
                _verified.popitem(last=False)
    return UploadProof(path, sha256, after)


def _upload_candidates(upload: dict[str, Any], runtime: Path) -> list[Path]:
    original = Path(upload["path"])
    candidates = [original]
    if original.parent.name == "uploads":
        candidates.insert(0, runtime / "uploads" / original.name)
    return list(dict.fromkeys(candidates))


def prove_upload(upload: dict[str, Any], runtime: Path, *, proof: bool = False) -> UploadProof | None:
    if not upload.get("sha256") or not upload.get("path"):
        return None
    for candidate in _upload_candidates(upload, runtime):
        if candidate.is_file():
            result = verify_file(candidate, upload["sha256"], proof=proof)
            if result is not None:
                return result
    return None


def verified_upload_path(upload: dict[str, Any], runtime: Path, *, proof: bool = False) -> Path | None:
    result = prove_upload(upload, runtime, proof=proof)
    return result.path if result else None


def _recover_paths(state: dict[str, Any], runtime: Path) -> None:
    state.pop("recovery_error", None)
    upload = state.get("upload") or {}
    if not upload:
        return
    target = verified_upload_path(upload, runtime)
    if target is not None and target == Path(upload["path"]):
        return
    semantic = state.get("semantic")
    if semantic:
        semantic["stale"] = True
    if target is None:
        state["recovery_error"] = "ไม่พบไฟล์ IFC ที่ยืนยัน SHA-256 ได้ · กรุณาเลือกไฟล์ IFC ใหม่"
        return
    original = Path(upload["path"])
    upload["path"] = str(target)
    analysis = state.get("analysis") or {}
    if analysis.get("source_file") and Path(analysis["source_file"]) == original:
        analysis["source_file"] = str(target)
    if semantic and semantic.get("path"):
        previous = Path(semantic["path"])
        draft = runtime / "semantic" / previous.name
        if previous.parent == original.parent.parent / "semantic" and draft.is_file():
            semantic["path"] = str(draft)


class ProjectStateStore:
    """One local project, one operator (F-07).

    Requests run on a thread pool, so every read-modify-write of the state is
    done while holding ``lock`` (re-entrant); long jobs compute without it and
    take it only to re-read and commit their result.
    """

    def __init__(self, path: Path, *, legacy_path: Path | None = None):
        self.path = path
        self.legacy_path = legacy_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"schema_version": PROJECT_STATE_VERSION, "upload": None, "analysis": None,
                "geometry": None, "selection": {"mode": "auto", "overrides": {}},
                "semantic": None, "build": {"status": "not_ready"}, "manual_edits": []}

    @staticmethod
    def _load(path: Path) -> dict[str, Any]:
        def nonfinite(token):
            raise ProjectStateError(f"Project state contains an invalid number ({token}).")

        try:
            return normalize_project_state(json.loads(path.read_text(encoding="utf-8"), parse_constant=nonfinite))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ProjectStateError("Project state could not be read. Preserve the file before restoring a backup.") from exc

    def read(self) -> dict[str, Any]:
        # Windows readers must close the file before a writer replaces it.
        with self.lock:
            if not self.path.exists():
                if self.legacy_path is None or not self.legacy_path.exists():
                    return self._empty()
                state = self._load(self.legacy_path)
                self.write(state)
            else:
                state = self._load(self.path)

        # Binding the state to its IFC may hash the file (first read, or after the
        # file changed). That never happens while the state file is being read.
        _recover_paths(state, self.path.parent)
        semantic = state.get("semantic")
        if semantic and semantic.get("converter_version") != SEMANTIC_CONVERTER_VERSION:
            semantic["stale"] = True
        build = state.get("build") or {}
        if build.get("status") in ("validated", "success"):
            generation = (semantic or {}).get("path")
            if (not generation or semantic.get("stale") or build.get("semantic_path") != generation
                    or not Path(generation).is_file()):
                state["build"] = {"status": "historical", "previous": build}
        return state

    def write(self, state: dict[str, Any]) -> None:
        with self.lock:
            # Write to a sibling temp file and atomically replace, so an
            # interrupted write never leaves a truncated project_state.json.
            # Unique per write: two threads sharing one temp name could replace the
            # file with the other's half-written content.
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(
                json.dumps(normalize_project_state(state), indent=2, ensure_ascii=False, allow_nan=False),
                encoding="utf-8",
            )
            for attempt in range(3):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError as exc:
                    # Windows can briefly retain a handle even after our reader closes.
                    if getattr(exc, "winerror", None) not in (5, 32) or attempt == 2:
                        raise
                    time.sleep(0.01 * (attempt + 1))

    def reset(self) -> None:
        with self.lock:
            if self.path.exists():
                self._load(self.path)   # Never reset an unreadable or future project.
            elif self.legacy_path is not None and self.legacy_path.exists():
                self._load(self.legacy_path)
            if self.legacy_path is not None:
                self.write(self._empty())
            elif self.path.exists():
                self.path.unlink()
