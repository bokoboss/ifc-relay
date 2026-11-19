from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path
from functools import lru_cache
from typing import Any

from version import PROJECT_STATE_VERSION, SEMANTIC_CONVERTER_VERSION


@lru_cache(maxsize=8)
def _file_digest(path: Path, size: int, mtime_ns: int, ctime_ns: int) -> str:
    # The stat values invalidate the cache if the candidate is replaced.
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _recover_paths(state: dict[str, Any], runtime: Path) -> None:
    upload = state.get("upload") or {}
    if not upload.get("path"):
        return
    original = Path(upload["path"])
    if original.is_file() or original.parent.name != "uploads":
        return
    semantic = state.get("semantic")
    if semantic:
        semantic["stale"] = True
    # Only the corresponding managed upload may carry these engineering decisions.
    target = runtime / "uploads" / original.name
    try:
        if not upload.get("sha256") or not target.is_file():
            return
        stat = target.stat()
        if _file_digest(target, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != upload["sha256"]:
            return
    except OSError:
        return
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

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()

    def read(self) -> dict[str, Any]:
        # Windows readers must close the file before a writer replaces it.
        with self.lock:
            if not self.path.exists():
                return {
                    "schema_version": PROJECT_STATE_VERSION,
                    "upload": None,
                    "analysis": None,
                    "geometry": None,
                    "selection": {
                        "mode": "auto",
                        "overrides": {},
                    },
                    "semantic": None,
                    "build": {
                        "status": "not_ready",
                    },
                }

            state = json.loads(self.path.read_text(encoding="utf-8"))
            _recover_paths(state, self.path.parent)
            semantic = state.get("semantic")
            if semantic and semantic.get("converter_version") != SEMANTIC_CONVERTER_VERSION:
                semantic["stale"] = True
            return state

    def write(self, state: dict[str, Any]) -> None:
        with self.lock:
            # Write to a sibling temp file and atomically replace, so an
            # interrupted write never leaves a truncated project_state.json.
            # Unique per write: two threads sharing one temp name could replace the
            # file with the other's half-written content.
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(
                json.dumps(state, indent=2, ensure_ascii=False),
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
                self.path.unlink()
