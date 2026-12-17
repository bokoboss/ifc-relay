"""Local project sessions. Only server-generated identifiers reach the filesystem."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
from threading import Lock
from uuid import uuid4

from fastapi import HTTPException

from ifc_relay.projects.project_state_schema import PROJECT_STATE_FILENAME, LEGACY_STATE_FILENAME, ProjectStateError
from ifc_relay.projects.state_store import ProjectStateStore, file_sha256


ID = re.compile("[0-9a-f]{32}")
DIAGNOSTICS = "viswalk_diagnostics.json"
DEFAULT = "default"


def checked(root, *parts):
    """No symlinks, junctions, ADS, device names or directory traversal."""
    path = root
    for part in parts:
        if (not part or part in (".", "..") or part.endswith((" ", "."))
                or re.search(r'[\\/:*?"<>|\x00-\x1f]', part) or PureWindowsPath(part).is_reserved()):
            raise ProjectStateError("Invalid project path.")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
            raise ProjectStateError("Unsafe project file or link.")
    return path


def read_json(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ProjectStateError("Invalid project metadata.")
    return data


def read_name(root):
    name = read_json(checked(root, "name.json"))["name"]
    if not isinstance(name, str) or not name.strip():
        raise ProjectStateError("Invalid project name.")
    return name


def publish(path, data):
    tmp = path.with_name(f".{uuid4().hex}.tmp")
    with tmp.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def references(state):
    """Only these fields are used as file capabilities by the app."""
    for section, folder in ((state.get("upload"), "uploads"),
                            ((state.get("revision") or {}).get("previous_upload"), "uploads"),
                            (state.get("semantic"), "semantic"),
                            (state.get("previous_correction_semantic"), "semantic")):
        if section and section.get("path"):
            yield section, "path", folder
    build = state.get("build") or {}
    if build.get("status") == "success":
        result = build.get("result") or {}
        for key in ("output_path", "manifest_path", "validation_path", "report_path", "log_path", "checklist_path"):
            if result.get(key):
                yield result, key, "output"


class ManagedStore(ProjectStateStore):
    def __init__(self, root, legacy_assets=None):
        super().__init__(root / PROJECT_STATE_FILENAME,
                         legacy_path=root / LEGACY_STATE_FILENAME if legacy_assets else None)
        self.legacy_assets = legacy_assets

    def reset(self):
        with self.lock:
            if self.path.exists():
                self._load(self.path)
            elif self.legacy_path and self.legacy_path.exists():
                self._load(self.legacy_path)
            self.write(self._empty())

    def _load(self, path):
        state = super()._load(checked(self.path.parent, path.name))
        root = self.path.parent
        for section, key, folder in references(state):
            source = Path(section[key])
            if folder == "output":
                bases = [root]
                if self.legacy_assets:
                    bases.append(self.legacy_assets)
                for base in bases:
                    if source.is_relative_to(base / "output"):
                        checked(base, *source.relative_to(base).parts)
                        break
                else:
                    state["build"] = {"status": "historical", "previous": state["build"]}
                    break
            else:
                local = checked(root, folder, source.name)
                if source != local:
                    if not self.legacy_assets or source.parent.name != folder:
                        raise ProjectStateError("File outside project.")
                    # Legacy relocation may only recover a local copy, never the old absolute path.
                    section[key] = str(local)
                    if state.get("semantic"):
                        state["semantic"]["stale"] = True
                    if section is state.get("upload") and state.get("analysis"):
                        state["analysis"]["source_file"] = str(local)
        return state


class Project:
    def __init__(self, root, identifier, name, assets=None):
        self.root, self.id, self.name = root, identifier, name
        self.token = uuid4().hex
        self.pending = None
        self.uploads = checked(root, "uploads")
        self.cache = checked(root, "cache")
        self.semantic = checked(root, "semantic")
        for folder in (self.uploads, self.cache, self.semantic):
            folder.mkdir(exist_ok=True)
        self.store = ManagedStore(root, assets)

    def check(self):
        if self.id != DEFAULT:
            checked(self.root.parent.parent, "projects", self.id)
            if not self.store.path.is_file():
                raise ProjectStateError("Missing project state.")
        for parts in (("uploads", ".pending"), ("cache",), ("semantic",), ("output", "webapp_v04"),
                      ("validation",), ("logs", "performance.jsonl"), (DIAGNOSTICS,),
                      (PROJECT_STATE_FILENAME,), (LEGACY_STATE_FILENAME,), ("geometry_ifc_v03.json",)):
            checked(self.root, *parts)


class Library:
    def __init__(self, runtime, assets):
        self.root = runtime.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.assets = assets
        self.selection = checked(self.root, "active_project.json")
        self.guard = Lock()
        self.readers = 0
        self.exclusive = False
        self.bound = ContextVar("project", default=None)
        self.recovery = False
        self.active = self.load(DEFAULT)
        self.guarded = self.selection.exists()
        if self.guarded:
            try:
                self.active = self.load(read_json(self.selection)["id"])
            except (OSError, ValueError, TypeError, KeyError):
                self.recovery = True

    @contextmanager
    def owner(self):
        """One Web or Desktop process per library. OS releases on crash."""
        with checked(self.root, ".owner").open("a+b") as handle:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("Close the other IFC Relay session for this runtime.") from exc
            yield

    def current(self):
        return self.bound.get() or self.active

    @contextmanager
    def lease(self, token, *, exclusive=False, catalog=False):
        with self.guard:
            project = self.active
            if self.exclusive or (exclusive and self.readers):
                raise HTTPException(409, "Project busy. Wait for active operations to finish.")
            if token != project.token and (token is not None or exclusive or
                                           (self.guarded and not catalog)):
                raise HTTPException(409, "Project changed. Reload this window.")
            if self.recovery and not (exclusive or catalog):
                raise HTTPException(409, "Open a project to recover the saved selection.")
            self.readers += 1
            self.exclusive = exclusive
        binding = self.bound.set(project)
        try:
            if not (catalog or exclusive):
                project.check()
            yield project
        finally:
            self.bound.reset(binding)
            with self.guard:
                self.readers -= 1
                self.exclusive = False

    def directory(self, kind, identifier):
        if not isinstance(identifier, str) or not ID.fullmatch(identifier):
            raise ProjectStateError("Invalid project or backup ID.")
        return checked(self.root, kind, identifier)

    def load(self, identifier):
        if identifier == DEFAULT:
            return Project(self.root, DEFAULT, "Default", self.assets)
        root = self.directory("projects", identifier)
        name = read_name(root)
        if not checked(root, PROJECT_STATE_FILENAME).is_file():
            raise ProjectStateError("Missing project state.")
        return Project(root, identifier, name)

    def entries(self, kind):
        parent = checked(self.root, kind)
        rows = []
        if parent.exists():
            for child in parent.iterdir():
                if ID.fullmatch(child.name):
                    try:
                        root = self.directory(kind, child.name)
                        name = read_name(root)
                        rows.append({"id": child.name, "name": name})
                    except (OSError, ValueError, KeyError):
                        continue
        return sorted(rows, key=lambda row: row["name"])

    def catalog(self):
        return {"active": None if self.recovery else self.active.id, "token": self.active.token,
                "projects": [{"id": DEFAULT, "name": "Default"}, *self.entries("projects")],
                "backups": self.entries("backups")}

    @contextmanager
    def stage(self, kind, name):
        identifier = uuid4().hex
        final = self.directory(kind, identifier)
        tmp = final.with_name("." + identifier)
        tmp.mkdir(parents=True)
        try:
            publish(tmp / "name.json", {"name": name})
            yield tmp, final
            tmp.rename(final)
        finally:
            if tmp.exists():
                shutil.rmtree(tmp, ignore_errors=True)

    def change(self, action, identifier, name):
        if action == "backup":
            if self.recovery:
                raise ProjectStateError("Select a project first.")
            project = self.active
            project.check()
            label = f"{project.name} · {datetime.now():%Y-%m-%d %H:%M:%S}"
            with self.stage("backups", label) as (tmp, final):
                snapshot(project, tmp)
            return {"id": final.name}
        if action in ("new", "restore"):
            name = name.strip()
            if not name or any(ord(c) < 32 for c in name):
                raise ProjectStateError("Enter a project name.")
            if any(row["name"].casefold() == name.casefold() for row in self.catalog()["projects"]):
                raise ProjectStateError("Choose a different project name.")
            with self.stage("projects", name) as (tmp, final):
                if action == "restore":
                    restore(self.directory("backups", identifier), tmp, final)
                else:
                    ManagedStore(tmp).write(ProjectStateStore._empty())
            identifier = final.name
        candidate = self.load(identifier)
        candidate.check()
        candidate.store.read()
        publish(self.selection, {"id": identifier})
        self.guarded = True
        self.active = candidate
        self.recovery = False
        return {"id": identifier}


def snapshot(project, tmp):
    state = project.store.read()
    if state.get("recovery_error"):
        raise ProjectStateError("Cannot back up an unverified source.")
    hashes = {}
    build = state.get("build") or {}
    semantic = state.get("semantic") or {}
    semantic.pop("engine_input_path", None)
    for section, key, folder in references(state):
        path = Path(section[key])
        relative = f"{folder}/{path.name}"
        destination = tmp / relative
        destination.parent.mkdir(exist_ok=True)
        if destination.exists():
            if hashes.get(relative) != file_sha256(path):
                raise ProjectStateError("Conflicting snapshot files.")
        else:
            shutil.copyfile(path, destination)
            hashes[relative] = file_sha256(destination)
            if hashes[relative] != file_sha256(path):
                raise ProjectStateError("File changed during backup.")
        if folder == "uploads" and hashes[relative] != section.get("sha256"):
            raise ProjectStateError("IFC checksum mismatch.")
        if section is semantic and build.get("semantic_path") == section[key]:
            build["semantic_path"] = relative
        section[key] = relative
    diagnostics = project.root / DIAGNOSTICS
    if diagnostics.exists():
        shutil.copyfile(diagnostics, tmp / DIAGNOSTICS)
        hashes[DIAGNOSTICS] = file_sha256(tmp / DIAGNOSTICS)
    publish(tmp / PROJECT_STATE_FILENAME, state)
    hashes[PROJECT_STATE_FILENAME] = file_sha256(tmp / PROJECT_STATE_FILENAME)
    publish(tmp / "snapshot.json", {"version": 1, "files": hashes})


def restore(source, tmp, final):
    manifest = read_json(checked(source, "snapshot.json"))
    hashes = manifest["files"]
    if manifest["version"] != 1 or not isinstance(hashes, dict):
        raise ProjectStateError("Unsupported backup.")

    def copy(relative):
        parts = relative.split("/")
        path = checked(source, *parts)
        destination = checked(tmp, *parts)
        if not destination.exists():
            destination.parent.mkdir(exist_ok=True)
            shutil.copyfile(path, destination)
        if file_sha256(destination) != hashes[relative]:
            raise ProjectStateError("Backup checksum mismatch.")
        return destination

    state = ProjectStateStore._load(copy(PROJECT_STATE_FILENAME))
    expected = {PROJECT_STATE_FILENAME}
    build = state.get("build") or {}
    semantic = state.get("semantic") or {}
    for section, key, folder in references(state):
        relative = section[key]
        parts = relative.split("/")
        if len(parts) != 2 or parts[0] != folder:
            raise ProjectStateError("Invalid backup reference.")
        expected.add(relative)
        copy(relative)
        if folder == "uploads" and hashes[relative] != section.get("sha256"):
            raise ProjectStateError("IFC checksum mismatch.")
        section[key] = str(final / relative)
        if section is semantic and build.get("semantic_path") == relative:
            build["semantic_path"] = section[key]
        if section is state.get("upload") and state.get("analysis"):
            state["analysis"]["source_file"] = section[key]
    if DIAGNOSTICS in hashes:
        expected.add(DIAGNOSTICS)
        copy(DIAGNOSTICS)
    if expected != set(hashes):
        raise ProjectStateError("Unexpected backup contents.")
    # A restored copy is a new location. Never certify old evidence against a new build.
    if build.get("status") in ("success", "validated"):
        state["build"] = {"status": "historical", "previous": build}
    ProjectStateStore(tmp / PROJECT_STATE_FILENAME).write(state)
