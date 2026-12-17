from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import time
import threading
import uuid
from contextlib import contextmanager, asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import UploadFile as MultipartFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.concurrency import run_in_threadpool

from ifc_relay.viswalk.build_diagnostics import (ENCODINGS, MAX_LOG_BYTES, MAX_LOGS, MAX_RECORDS, MAX_TOTAL_LOG_BYTES,
                               qualification, verify_diagnostic_build)
from ifc_relay.viswalk.diagnostic_evidence import collect_diagnostics_from_bytes

from ifc_relay.engineering.engineering_edits import (EditContext, EndpointBindCreate, EngineeringCreate, bind_confirmation, digest,
                               edit_problem, edits_conflict, is_engineering)

from ifc_relay.ifc.ifc_geometry_service import EXTRACTOR_VERSION, VIEW_MAX_TRIANGLES, GeometryFailed
import ifc_relay.model_jobs as model_jobs
from ifc_relay.model_jobs import JobFailed
from ifc_relay.ifc.ifc_service import ifcopenshell_version
from ifc_relay.ifc.revision_service import compare_project_identity, inspect_project_identity, report_messages
from ifc_relay.project_paths import CHECKOUT_ROOT, STATIC_DIR, base_network_path, engine_path, project_root, runtime_path
from ifc_relay.projects.project_state_schema import ProjectStateError
from ifc_relay.projects.local_projects import Library, checked
from ifc_relay.projects.state_store import ProjectStateStore, UploadProof, file_sha256, prove_upload
from ifc_relay.viswalk.vissim_com import describe as vissim_describe
from ifc_relay.version import APP_VERSION, PROJECT_STATE_VERSION, SEMANTIC_CONVERTER_VERSION, versions
from ifc_relay.engineering.gate_service import checklist_markdown, evaluate_gate, gate_message_th
from ifc_relay.viswalk.vissim_build_service import (adapter_available, build_preflight, build_progress, build_vissim_model, progress_finish,
                                  progress_start, reset_progress, validate_engine_input)


PROJECT_ROOT = project_root()
PROJECT_ROOT.mkdir(parents=True, exist_ok=True)
RUNTIME_DIR = runtime_path()
library = Library(RUNTIME_DIR, PROJECT_ROOT)


def project():
    return library.current()


@asynccontextmanager
async def lifespan(_app):
    with library.owner():
        yield


app = FastAPI(
    lifespan=lifespan,
    title="IFC Relay",
    version=APP_VERSION,
    description=(
        "IFC → INPX Model Builder: review IFC geometry, refine pedestrian areas and build "
        "an INPX network for PTV Viswalk through Vissim COM (independent tool, not a PTV product)."
    ),
)


@app.exception_handler(ProjectStateError)
async def project_state_error(_request, exc):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


# ---- Local API hardening (SEC-01) --------------------------------------------
# The app listens on 127.0.0.1, but any web page open in the same browser can
# still send requests to it. Accept only requests addressed to this machine
# (blocks DNS rebinding) and refuse state changes coming from another site.
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1", "testserver"} | {
    h.strip() for h in os.environ.get("VBB_ALLOWED_HOSTS", "").split(",") if h.strip()}
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _host_only(value: str) -> str:
    value = value.strip().lower()
    if value.startswith("["):
        return value.split("]")[0] + "]"
    return value.rsplit(":", 1)[0] if value.count(":") == 1 else value


@app.middleware("http")
async def revalidate_static(request, call_next):
    """The UI files change with every update of the app: the browser must check
    them (cheap 304 when unchanged) instead of running a cached older viewer."""
    response = await call_next(request)
    if request.url.path.startswith("/static/") or request.url.path == "/":
        response.headers["Cache-Control"] = "no-cache"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def local_only(request, call_next):
    from fastapi.responses import JSONResponse
    from urllib.parse import urlsplit

    host = _host_only(request.headers.get("host", ""))
    if host not in _LOCAL_HOSTS:
        return JSONResponse({"detail": "IFC Relay accepts requests to this computer only."}, status_code=403)
    if request.method not in _SAFE_METHODS:
        origin = request.headers.get("origin")
        if origin and origin != "null" and _host_only(urlsplit(origin).netloc) not in _LOCAL_HOSTS:
            return JSONResponse({"detail": "Request from another site refused."}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Request from another site refused."}, status_code=403)
    return await call_next(request)


class ProjectGuard:
    """Keep the lease through FileResponse, including the final ASGI send."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)
        request = Request(scope)
        management = scope["path"] == "/api/projects"
        exclusive = management and request.method == "POST"
        token = request.headers.get("x-project-session")
        if request.method == "GET":
            token = token or request.query_params.get("session")
        try:
            with library.lease(token, exclusive=exclusive, catalog=management):
                await self.app(scope, receive, send)
                return
        except (HTTPException, ProjectStateError) as exc:
            response = JSONResponse({"detail": getattr(exc, "detail", str(exc))}, 409,
                                    headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)


app.add_middleware(ProjectGuard)


class ProjectAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["new", "open", "backup", "restore"]
    id: str = ""
    name: str = Field(default="", max_length=80)


@app.get("/api/projects")
def projects():
    return library.catalog()


@app.post("/api/projects")
def manage_project(command: ProjectAction):
    if BUILD_LOCK.locked() or SEMANTIC_LOCK.locked():
        raise HTTPException(409, "Project busy.")
    try:
        result = library.change(command.action, command.id, command.name)
        if command.action != "backup":
            reset_progress()
        return result
    except ProjectStateError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        raise HTTPException(409, "Project or backup unavailable or invalid.") from exc


def state_transaction(func):
    """Run a short state-changing endpoint as one read-modify-write (F-07)."""
    import functools

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with project().store.lock:
            return func(*args, **kwargs)
    return wrapper


# One Vissim build at a time: two COM builds would fight over the same Vissim.
BUILD_LOCK = threading.Lock()
SEMANTIC_LOCK = threading.Lock()


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")




class GeometryRequest(BaseModel):
    mode: Literal["simulation_relevant", "full"] = "simulation_relevant"
    storey_ids: list[int] = Field(default_factory=list)
    append: bool = False
    # "core" = everything except review-rule elements (proxies, furniture...), which
    # the browser loads afterwards with "review"; "all" = both at once.
    tier: Literal["all", "core", "review"] = "all"

class ManualEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["walkable", "obstacle", "passage", "exit"]
    level_key: int
    polygon: list[list[float]]
    shape_type: Literal["rectangle", "polygon"] = "polygon"
    note: str = ""


class ImportConfirmation(BaseModel):
    pending_token: str = Field(min_length=1)
    expected_sha256: str = Field(min_length=64, max_length=64)
    carry_manual_edits: bool = False
    acknowledge_unverified: bool = False


class ManualEditPatch(BaseModel):
    expected_uid: str = Field(min_length=1)
    expected_revision: int = Field(ge=1, strict=True)
    polygon: list[list[float]]
    # Geometry updates preserve the type. B5 permits an explicit, guarded
    # reverse conversion for Undo; never reinterpret polygons implicitly.
    shape_type: Literal["rectangle", "polygon"] | None = None
    restore_rectangle: bool = False
    engineering_context: EditContext | None = None
    expected_dependents: list[str] = Field(default_factory=list)


class SelectionUpdate(BaseModel):
    global_id: str
    status: Literal["auto", "include", "exclude", "review"]


class BulkSelectionUpdate(BaseModel):
    global_ids: list[str]
    status: Literal["auto", "include", "exclude", "review"]


def safe_filename(filename: str) -> str:
    name = Path(filename or "upload").name
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .")
    return name or "upload"


def current_upload_or_404(state: dict[str, Any] | None = None) -> Path:
    if state is None:
        state = project().store.read()
    if state.get("recovery_error"):
        raise HTTPException(status_code=409, detail=state["recovery_error"])
    upload = state.get("upload")
    if not upload:
        raise HTTPException(status_code=404, detail="ยังไม่ได้นำเข้าไฟล์")

    path = Path(upload["path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Imported file is missing: {path}")
    return path


UPLOAD_CHANGED_DETAIL = "ไฟล์ IFC ไม่ตรงกับ SHA-256 ที่ยืนยันไว้หรือถูกแก้ไข · กรุณาเลือกไฟล์ IFC ใหม่"


def prove_current_upload(state: dict[str, Any] | None = None) -> UploadProof:
    """The current IFC after a full-content check, for work that consumes its bytes.

    ``current_upload_or_404`` only locates the file; this hashes it (outside the
    state lock) so a wrong or edited revision is never audited, meshed or converted
    under the SHA-256 of another. The caller hands the proof to ``reread_state_for``
    after the job so a file changed in between discards the result."""
    if state is None:
        state = project().store.read()
    path = current_upload_or_404(state)
    proof = prove_upload({**state["upload"], "path": str(path)}, project().store.path.parent, proof=True)
    if proof is None or proof.path != path:
        raise HTTPException(status_code=409, detail=UPLOAD_CHANGED_DETAIL)
    return proof


# Heavy IFC work (audit, tessellation, pedestrian model, stairs) runs as jobs in
# fresh worker processes scheduled against the computer's memory (model_jobs.py):
# the server process never holds a large IFC, and a job that dies is reported.
_perf_log = os.environ.get("VBB_PERF_LOG")          # "" turns the log off (tests)
model_jobs.LOG_PATH = (Path(_perf_log) if _perf_log else None) if _perf_log is not None \
    else lambda: project().root / "logs" / "performance.jsonl"


# The 12,000-element guard protects the browser, which receives every mesh.
# Preparing the pedestrian model runs in a worker process and never sends the
# meshes to the browser, so it gets a much higher, configurable ceiling (PERF-01).
SEMANTIC_MAX_ELEMENTS = int(os.environ.get("VBB_SEMANTIC_MAX_ELEMENTS", "80000"))
# Per request to the 3D view. One storey of a large test model has ~17k
# simulation-relevant elements (818k triangles): 0.9 s to parse and 0.4 s to build
# in the browser, so 12,000 refused a storey the browser handles. Frame rate on a
# real GPU with that many meshes is still to be measured (batching is next).
VIEW_MAX_ELEMENTS = int(os.environ.get("VBB_VIEW_MAX_ELEMENTS", "25000"))

# Cached geometry is keyed by file content, so it is kept across re-imports;
# the oldest files go when the folder grows past this.
CACHE_MAX_MB = int(float(os.environ.get("VBB_CACHE_MAX_GB", "4")) * 1024)


def job_error_detail(exc: Exception, what: str) -> str:
    """Message for a failed heavy job: plain for known causes, technical otherwise."""
    if isinstance(exc, (JobFailed, GeometryFailed)):
        return f"{what}: {exc}"
    return f"{what}: {type(exc).__name__}: {exc}"


def prune_geometry_cache(keep: Path | None = None) -> None:
    """Drop the least recently used cached geometry beyond CACHE_MAX_MB."""
    try:
        files = sorted(project().cache.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    total = 0
    for p in files:
        try:
            total += p.stat().st_size
        except OSError:
            continue
        if total > CACHE_MAX_MB * 1024 * 1024 and p != keep:
            p.unlink(missing_ok=True)


def ifc_cache_path(
    sha: str,
    mode: str = "simulation_relevant",
    storey_ids: list[int] | None = None,
    tier: str = "all",
    extra_guids: list[str] | None = None,
) -> Path:
    """Cached geometry for one request, keyed by the IFC's content (not the
    upload name), the extractor version and every request condition."""
    storey_token = "all" if not storey_ids else "s" + "-".join(str(int(v)) for v in sorted(set(storey_ids)))
    mode_token = "sim" if mode == "simulation_relevant" else "full"
    tier_token = "" if tier == "all" else f"_{tier}"
    if extra_guids:
        tier_token += "_x" + hashlib.sha1("|".join(sorted(extra_guids)).encode()).hexdigest()[:8]
    return checked(project().cache, f"geo_{sha[:24]}_{EXTRACTOR_VERSION}_{mode_token}_{storey_token}{tier_token}.json")


def ifc_semantic_path(path: Path) -> Path:
    """A new file per generation (ENG-03): a validation or build that started on
    one generation can never be recorded for, or hash, a later one - the
    state's semantic path changes and commit_build_status refuses."""
    token = re.sub(r"[^A-Za-z0-9._-]+", "_", path.stem)
    return project().semantic / f"{token}_geometry_v03.{uuid.uuid4().hex[:12]}.json"


SEMANTIC_GENERATIONS_KEPT = 4


def prune_semantic_generations(current: Path) -> None:
    """Keep the newest few generations of this IFC (a build may still read one)."""
    stem = current.name.split("_geometry_v03.")[0]
    older = sorted((p for p in current.parent.glob(f"{stem}_geometry_v03.*.json") if p != current),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    for p in older[SEMANTIC_GENERATIONS_KEPT - 1:]:
        p.unlink(missing_ok=True)


def semantic_download_name(path: Path) -> str:
    return path.name.split("_geometry_v03.")[0] + "_geometry_v03.json"


def current_semantic_path_or_404(state: dict[str, Any] | None = None) -> Path:
    if state is None:
        state = project().store.read()
    semantic = state.get("semantic") or {}
    path_text = semantic.get("path")
    if not path_text:
        raise HTTPException(status_code=404, detail="ยังไม่ได้เตรียมโมเดลคนเดิน")
    path = Path(path_text)
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Semantic model file is missing: {path}")
    return path


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


# ---- Vissim release choice (engineer's, kept across projects) -----------------
SETTINGS_FILE = RUNTIME_DIR / "settings.json"
_LAUNCH_PROGID = os.environ.get("VBB_VISSIM_PROGID", "").strip()   # set outside the app wins


def _read_settings() -> dict[str, Any]:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _apply_vissim_choice(release: int | None) -> None:
    """The adapter reads VBB_VISSIM_PROGID; the build subprocess inherits it."""
    if _LAUNCH_PROGID:
        return
    if release:
        os.environ["VBB_VISSIM_PROGID"] = f"Vissim.Vissim.{int(release)}"
    else:
        os.environ.pop("VBB_VISSIM_PROGID", None)


_apply_vissim_choice(_read_settings().get("vissim_release"))


class VissimChoice(BaseModel):
    release: int | None = None


@app.get("/api/vissim")
def get_vissim() -> dict[str, Any]:
    from ifc_relay.viswalk.vissim_com import registered_releases

    return {**vissim_describe(), "choice": _read_settings().get("vissim_release"),
            "registered": registered_releases(), "fixed_by_environment": bool(_LAUNCH_PROGID)}


@app.post("/api/vissim")
def set_vissim(choice: VissimChoice) -> dict[str, Any]:
    from ifc_relay.viswalk.vissim_com import registered_releases

    if _LAUNCH_PROGID:
        raise HTTPException(status_code=409, detail=f"รุ่น Vissim ถูกกำหนดไว้ตอนเปิดแอป (VBB_VISSIM_PROGID={_LAUNCH_PROGID})")
    if choice.release is not None and choice.release not in registered_releases():
        raise HTTPException(status_code=400, detail=f"ไม่พบ Vissim {choice.release} ที่ลงทะเบียน COM ในเครื่องนี้")
    settings = _read_settings()
    settings["vissim_release"] = choice.release
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    _apply_vissim_choice(choice.release)
    return get_vissim()


@app.get("/api/health")
def health() -> dict[str, Any]:
    vendor_three = STATIC_DIR / "vendor" / "three.module.js"
    vendor_core = STATIC_DIR / "vendor" / "three.core.js"
    vendor_orbit = STATIC_DIR / "vendor" / "jsm" / "controls" / "OrbitControls.js"

    return {
        "status": "ok",
        **versions(),
        **vissim_describe(),
        "python": sys.version.split()[0],
        "ifcopenshell": ifcopenshell_version(),
        "three_vendor_ready": (
            vendor_three.exists() and vendor_core.exists() and vendor_orbit.exists()
        ),
        "project_root": str(PROJECT_ROOT),
        "vissim_engine_found": engine_path().exists(),
        "vissim_engine_path": str(engine_path()),
        "base_network_found": base_network_path().exists(),
        "build_adapter_found": adapter_available(),
    }


@app.get("/api/project")
def get_project() -> dict[str, Any]:
    return project().store.read()


@app.post("/api/project/reset")
@state_transaction
def reset_project() -> dict[str, Any]:
    _clear_pending_import()
    project().store.reset()
    return {"status": "ok", "message": "Local project state reset."}


# C3 pending IFC is separate from the committed project state. A second upload
# supersedes the pending token; a server restart loses tokens but does NOT change
# the current project. Expired files are removed on the next import/confirmation.
PENDING_IMPORT_TTL_SECONDS = 30 * 60
# Keep interrupted, long-running uploads safe from cleanup for at least a day;
# on the next import a staged file with no live token can be garbage-collected.
PENDING_IMPORT_ORPHAN_GRACE_SECONDS = 24 * 60 * 60


def _staging_dir() -> Path:
    directory = project().uploads / ".pending"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _cleanup_orphan_staging_files() -> None:
    """Recover disk space after a crash/restart without deleting current IFCs.

    Committed uploads never live in .pending. Fresh uploads could still be in
    progress, so cleanup is intentionally conservative (24h mtime grace).
    """
    active = str((project().pending or {}).get("target") or "")
    older_than = time.time() - PENDING_IMPORT_ORPHAN_GRACE_SECONDS
    for staged in _staging_dir().iterdir():
        if str(staged) == active or not staged.is_file():
            continue
        try:
            if staged.stat().st_mtime < older_than:
                staged.unlink(missing_ok=True)
        except OSError:
            pass  # Files still held open by Windows remain for a later cleanup.


def _promote_pending_upload(source: Path, upload: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    """Move a verified IFC to the committed upload directory on the same volume."""
    destination = project().uploads / source.name
    if destination.exists():
        raise HTTPException(status_code=409, detail="ชื่อไฟล์ที่รอยืนยันซ้ำกับไฟล์โครงการที่มีอยู่")
    source.replace(destination)
    return destination, {**upload, "path": str(destination)}


def _clear_pending_import() -> None:
    previous, project().pending = project().pending, None
    if previous:
        Path(previous["target"]).unlink(missing_ok=True)


def _upload_signature(state: dict[str, Any]) -> tuple[str | None, str | None]:
    current = state.get("upload") or {}
    return current.get("path"), current.get("sha256")


def _commit_import_state(
    previous: dict[str, Any], upload: dict[str, Any], *,
    carry_selection: bool, carry_manual_edits: bool, verified_registration: bool = False,
) -> dict[str, Any]:
    old_upload = previous.get("upload") or {}
    overrides = dict(((previous.get("selection") or {}).get("overrides")) or {})
    carry = bool(carry_selection and old_upload.get("extension") == ".ifc" and overrides)
    edits = list(previous.get("manual_edits") or []) if carry_manual_edits else []
    if verified_registration and any(is_engineering(edit) for edit in edits):
        reviews = {edit["uid"]: edit["review"]["state"] for edit in edits_with_review(previous)
                   if is_engineering(edit)}
        edits = [{**edit, "registered_ifc_sha256": upload["sha256"]}
                 if is_engineering(edit) and reviews.get(edit["uid"]) in {"applied", "no_effect"}
                 else edit for edit in edits]
    previous_semantic = previous.get("semantic") or {}
    comparison = ({"path": previous_semantic["path"], "source_sha256": old_upload["sha256"],
                   "converter_version": previous_semantic.get("converter_version"),
                   "has_correction_history": True}
                  if verified_registration and carry_manual_edits and previous_semantic.get("path")
                  and not previous_semantic.get("superseded") and any(is_engineering(edit) for edit in edits) else None)
    return {
        "schema_version": PROJECT_STATE_VERSION,
        "upload": upload,
        "analysis": None,
        "geometry": None,
        "selection": {"mode": "auto", "overrides": overrides if carry else {}},
        "revision": ({
            "status": "pending",
            "previous_upload": old_upload,
            "previous_decisions": len(overrides),
        } if carry else None),
        "semantic": None,
        "build": {"status": "not_ready"},
        "manual_edits": edits,
        **({"inactive_manual_edits": previous["inactive_manual_edits"]}
           if carry_manual_edits and previous.get("inactive_manual_edits") else {}),
        "previous_correction_semantic": comparison,
    }


@app.post("/api/import")
async def import_file(
    file: UploadFile = File(...),
    carry_selection: bool = Form(True),
) -> dict[str, Any]:
    """Upload only once. Replacing an open IFC requires a second, explicit action."""
    original = safe_filename(file.filename or "upload")
    if Path(original).suffix.lower() != ".ifc":
        raise HTTPException(status_code=400, detail="รองรับเฉพาะไฟล์ .ifc ในเวอร์ชันนี้")

    token = uuid.uuid4().hex
    _cleanup_orphan_staging_files()
    target = _staging_dir() / f"{token[:12]}_{original}"
    limit = int(float(os.environ.get("VBB_MAX_UPLOAD_MB", "2048")) * 1024 * 1024)
    size = 0
    digest = hashlib.sha256()
    try:
        with open(target, "wb") as fh:
            while chunk := await file.read(4 * 1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(status_code=413,
                                        detail=f"ไฟล์ใหญ่เกิน {limit // (1024 * 1024)} MB (ตั้งค่า VBB_MAX_UPLOAD_MB ได้)")
                digest.update(chunk)
                fh.write(chunk)
        if size == 0:
            raise HTTPException(status_code=400, detail="ไฟล์ที่นำเข้าว่างเปล่า")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    upload = {
        "original_name": original, "path": str(target), "extension": ".ifc",
        "size_bytes": size, "sha256": digest.hexdigest(),
    }

    # Parsing IFC metadata is done before the short state lock. If the new IFC
    # is corrupt, the existing project and any previous pending token survive.
    with project().store.lock:
        initial_state = project().store.read()
        has_current = bool(initial_state.get("upload"))
    identity = None
    if has_current:
        try:
            incoming_identity = inspect_project_identity(target)
        except Exception as exc:
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"อ่านข้อมูลโครงการ IFC ใหม่ไม่ได้: {type(exc).__name__}: {exc}")
        prior_path = None if initial_state.get("recovery_error") else initial_state["upload"]["path"]
        try:
            old_identity = inspect_project_identity(Path(prior_path)) if prior_path else None
        except Exception:
            old_identity = None
        identity = compare_project_identity(old_identity, incoming_identity)

    with project().store.lock:
        current = project().store.read()
        recover_same_source = (current.get("recovery_error")
                               and current["upload"].get("sha256") == upload["sha256"])
        if not current.get("upload") or recover_same_source:
            _clear_pending_import()
            destination, committed_upload = _promote_pending_upload(target, upload)
            if recover_same_source:
                state = current
                state["upload"] = committed_upload
                state.pop("recovery_error")
                if state.get("analysis"):
                    state["analysis"]["source_file"] = str(destination)
            else:
                state = _commit_import_state(current, committed_upload, carry_selection=False, carry_manual_edits=False)
            try:
                project().store.write(state)
            except Exception:
                destination.replace(target)
                raise
            return {"status": "ok", "upload": committed_upload, "carried_decisions_pending": 0}
        if (_upload_signature(current) != _upload_signature(initial_state)
                or bool(current.get("upload")) != has_current):
            target.unlink(missing_ok=True)
            raise HTTPException(status_code=409, detail="โครงการถูกเปลี่ยนระหว่างอัปโหลด · กรุณาเลือกไฟล์ใหม่")
        _clear_pending_import()
        edits = list(current.get("manual_edits") or [])
        project().pending = {
            "token": token, "target": str(target), "upload": upload, "expires_at": time.time() + PENDING_IMPORT_TTL_SECONDS,
            "base_upload": _upload_signature(current),
            "base_edits": edits, "base_selection": dict(((current.get("selection") or {}).get("overrides")) or {}),
            "carry_selection": bool(carry_selection and not current.get("recovery_error")), "identity": identity,
        }
        return {
            "status": "pending", "pending_token": token,
            "sha256": digest.hexdigest(), "expires_in_seconds": PENDING_IMPORT_TTL_SECONDS,
            "source_file": (current.get("upload") or {}).get("original_name"),
            "destination_file": original,
            "manual_edit_count": len(edits),
            "engineering_edit_count": sum(is_engineering(edit) for edit in edits),
            "affected_levels": sorted({str(e.get("level_name") or e.get("level_key")) for e in edits}),
            "identity": identity,
            "carry_selection": project().pending["carry_selection"],
            "carry_manual_edits": False,
        }


@app.post("/api/import/confirm")
@state_transaction
def confirm_import(request: ImportConfirmation) -> dict[str, Any]:
    pending = project().pending
    if pending is None or pending["token"] != request.pending_token:
        raise HTTPException(status_code=409, detail="คำขอนำเข้านี้ไม่ใช่รายการล่าสุด หรือถูกยกเลิกแล้ว")
    if time.time() > pending["expires_at"]:
        _clear_pending_import()
        raise HTTPException(status_code=410, detail="คำขอนำเข้าหมดอายุ · เลือกไฟล์ใหม่")
    if request.expected_sha256 != pending["upload"]["sha256"]:
        raise HTTPException(status_code=409, detail="ไฟล์ที่ยืนยันไม่ตรงกับไฟล์ที่อัปโหลด")
    target = Path(pending["target"])
    if not target.is_file() or target.stat().st_size != pending["upload"]["size_bytes"]:
        raise HTTPException(status_code=409, detail="ไฟล์รอยืนยันสูญหายหรือขนาดไม่ตรง")
    # The client-supplied digest is not proof of the file currently on disk:
    # verify bytes again before committing (local file tampering / partial writes).
    try:
        actual = file_sha256(target)
    except OSError:
        raise HTTPException(status_code=409, detail="ไม่สามารถอ่านไฟล์รอยืนยันได้")
    if actual != pending["upload"]["sha256"]:
        raise HTTPException(status_code=409, detail="เนื้อหาไฟล์รอยืนยันถูกเปลี่ยน · นำเข้าใหม่")
    current = project().store.read()
    if current.get("recovery_error") and (request.carry_manual_edits or pending["carry_selection"]):
        raise HTTPException(status_code=409, detail=current["recovery_error"])
    if (_upload_signature(current) != tuple(pending["base_upload"])
            or list(current.get("manual_edits") or []) != pending["base_edits"]
            or dict(((current.get("selection") or {}).get("overrides")) or {}) != pending["base_selection"]):
        raise HTTPException(status_code=409, detail="โครงการต้นทางเปลี่ยนระหว่างรอยืนยัน · ต้องตรวจการนำเข้าใหม่")
    if request.carry_manual_edits and pending["base_edits"]:
        status = pending["identity"]["status"]
        if status == "mismatch":
            raise HTTPException(status_code=409, detail="IFC Identity/พิกัดต่างกัน ไม่อนุญาตให้นำรูปทรงเดิมมาใช้")
        if status != "verified" and not request.acknowledge_unverified:
            raise HTTPException(status_code=409, detail="ข้อมูลพิกัดยังยืนยันไม่ได้ · ต้องยอมรับความเสี่ยงแยกต่างหาก")
    destination, committed_upload = _promote_pending_upload(target, pending["upload"])
    state = _commit_import_state(
        current, committed_upload, carry_selection=pending["carry_selection"],
        carry_manual_edits=request.carry_manual_edits,
        verified_registration=pending["identity"]["status"] == "verified",
    )
    try:
        project().store.write(state)  # atomic; old project remains on failed confirmation
    except Exception:
        destination.replace(target)
        raise
    project().pending = None
    return {"status": "ok", "upload": state["upload"],
            "carried_decisions_pending": len((state.get("selection") or {}).get("overrides") or {}),
            "manual_edits_carried": len(state["manual_edits"])}


@app.post("/api/import/cancel")
@state_transaction
def cancel_import(request: ImportConfirmation) -> dict[str, Any]:
    pending = project().pending
    if pending is None or pending["token"] != request.pending_token:
        raise HTTPException(status_code=409, detail="คำขอนำเข้านี้ไม่ใช่รายการล่าสุด")
    _clear_pending_import()
    return {"status": "cancelled"}


@app.post("/api/analyze")
def analyze() -> dict[str, Any]:
    state = project().store.read()
    proof = prove_current_upload(state)
    path = proof.path
    suffix = path.suffix.lower()

    if suffix == ".ifc":
        try:
            # The audit of the same file content is reused (re-imports, revisions).
            audit_cache = checked(project().cache, f"audit_{state['upload']['sha256'][:24]}_{APP_VERSION}.json")
            if audit_cache.exists():
                result = json.loads(audit_cache.read_text(encoding="utf-8"))
                result["source_file"] = str(path)
            else:
                result = model_jobs.run("audit", "ifc_relay.ifc.ifc_service:audit_ifc", path, files=[path], kind="open")
                project().cache.mkdir(parents=True, exist_ok=True)
                audit_cache.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        except ImportError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"IfcOpenShell is not installed. Run install.bat first. Details: {exc}",
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=job_error_detail(exc, "IFC audit failed"))

        revision = state.get("revision") or {}
        previous_proof = None
        if revision.get("status") == "pending":
            try:
                previous_proof = prove_upload(revision.get("previous_upload") or {}, project().store.path.parent, proof=True)
                previous_path = previous_proof.path if previous_proof else None
                carried, report = model_jobs.run(
                    "revision", "ifc_relay.ifc.revision_service:compare_revisions",
                    previous_path, path, (state.get("selection") or {}).get("overrides", {}),
                    files=[p for p in (previous_path, path) if p is not None], kind="open",
                )
            except Exception as exc:
                raise HTTPException(
                    status_code=500,
                    detail=job_error_detail(exc, "Revision carry-over failed"),
                )
            state.setdefault("selection", {"mode": "auto"})["overrides"] = carried
            state["revision"] = report
        if (state.get("revision") or {}).get("status") == "applied":
            result = dict(result)
            result["revision"] = state["revision"]
            result["warnings"] = report_messages(state["revision"]) + list(result.get("warnings") or [])

        with project().store.lock:
            fresh = reread_state_for(path, proof, previous_proof)
            if revision.get("status") == "pending":       # carry-over computed above
                fresh["revision"] = state["revision"]
                fresh.setdefault("selection", {"mode": "auto"})["overrides"] = state["selection"]["overrides"]
            fresh["analysis"] = result
            fresh["build"] = {
                "status": "ifc_audited",
                "message": "IFC audit complete. Load 3D geometry and review selection.",
            }
            project().store.write(fresh)
        return result

    result = {
        "kind": suffix.replace(".", ""),
        "status": "adapter_reserved",
        "message": (
            "PDF/DXF are not converted in this version; only IFC is supported. "
            "Existing POC parsers remain unchanged."
        ),
    }
    state["analysis"] = result
    project().store.write(state)
    return result


@app.post("/api/ifc/geometry")
def load_ifc_geometry(request: GeometryRequest) -> dict[str, Any]:
    state = project().store.read()
    path = current_upload_or_404(state)
    if path.suffix.lower() != ".ifc":
        raise HTTPException(status_code=400, detail="Current input is not IFC.")

    if not state.get("analysis"):
        raise HTTPException(status_code=400, detail="ต้องตรวจ IFC ก่อนโหลดโมเดล 3D")
    proof = prove_current_upload(state)

    sha = state["upload"]["sha256"]
    cache_path = ifc_cache_path(sha, request.mode, request.storey_ids, request.tier)
    # The browser gets a lighter copy (heavy meshes as footprint prisms); the full
    # meshes stay in cache_path for the pedestrian model.
    view_path = checked(project().cache, cache_path.stem + f"_view{VIEW_MAX_TRIANGLES}.json")
    try:
        result = model_jobs.run(
            "geometry", "ifc_relay.ifc.ifc_geometry_service:extract_to_cache", path, cache_path, view_path,
            files=[path], kind="geometry",
            mode=request.mode, storey_ids=request.storey_ids, tier=request.tier,
            source_sha256=sha, max_elements=VIEW_MAX_ELEMENTS,
        )
    except ValueError as exc:
        if "safety limit" not in str(exc):
            raise HTTPException(status_code=500, detail=job_error_detail(exc, "IFC geometry extraction failed"))
        count = re.search(r"contains (\d+)", str(exc))
        raise HTTPException(status_code=413, detail=(
            f"ส่วนที่ขอเปิดมีชิ้นส่วน {count.group(1) if count else 'เกิน'} ชิ้น เกินที่จอ 3D รับได้ต่อครั้ง "
            f"({VIEW_MAX_ELEMENTS:,} ชิ้น) · เลือกเปิดทีละชั้น หรือตั้ง VBB_VIEW_MAX_ELEMENTS ให้สูงขึ้นถ้าเครื่องแรงพอ · "
            "การเตรียมโมเดลคนเดินไม่ได้ใช้ขีดจำกัดนี้"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=job_error_detail(exc, "IFC geometry extraction failed"))
    prune_geometry_cache(keep=view_path)

    with project().store.lock:
        state = reread_state_for(path, proof)
        previous_loaded = set((state.get("geometry") or {}).get("loaded_storey_ids", []))
        requested = {int(v) for v in request.storey_ids}
        loaded_storeys = sorted(previous_loaded | requested) if request.append else sorted(requested)

        state["geometry"] = {
            "status": "loaded",
            "mode": request.mode,
            "append": request.append,
            "loaded_storey_ids": loaded_storeys,
            "element_count": result["element_count"],
            "triangle_count": result.get("triangle_count", 0),
            "mesh_failures": len(result["mesh_failures"]),
        }
        # Loading or adding storeys to the 3D view is viewing only: keep an existing
        # pedestrian model, its validation and any build result (e.g. after a page reload).
        if (state.get("semantic") or {}).get("status") != "ready":
            state["build"] = {
                "status": "ifc_3d_review",
                "message": "Filtered 3D IFC loaded. Review selection before semantic extraction.",
            }
        project().store.write(state)
    # The meshes go to the browser straight from the cache file: the server
    # process never parses them (a 371 MB IFC gives about 140 MB of meshes).
    return FileResponse(view_path, media_type="application/json")


@app.get("/api/revision")
def get_revision() -> dict[str, Any]:
    state = project().store.read()
    revision = state.get("revision")
    if not revision:
        raise HTTPException(status_code=404, detail="No revision carry-over for the current import.")
    return revision


@app.get("/api/selection")
def get_selection() -> dict[str, Any]:
    state = project().store.read()
    return state.get("selection") or {"mode": "auto", "overrides": {}}


@app.post("/api/selection")
@state_transaction
def update_selection(update: SelectionUpdate) -> dict[str, Any]:
    state = project().store.read()
    selection = state.setdefault("selection", {"mode": "auto", "overrides": {}})
    overrides = selection.setdefault("overrides", {})

    if update.status == "auto":
        overrides.pop(update.global_id, None)
    else:
        overrides[update.global_id] = update.status

    # Any semantic model generated before this edit is now stale.
    if state.get("semantic"):
        state["semantic"]["stale"] = True
        state["build"] = {
            "status": "selection_changed",
            "message": "Selection changed. Regenerate semantic model before build.",
        }

    project().store.write(state)
    return {"status": "ok", "selection": selection}


@app.post("/api/selection/bulk")
@state_transaction
def bulk_update_selection(update: BulkSelectionUpdate) -> dict[str, Any]:
    state = project().store.read()
    selection = state.setdefault("selection", {"mode": "auto", "overrides": {}})
    overrides = selection.setdefault("overrides", {})

    for guid in update.global_ids:
        if update.status == "auto":
            overrides.pop(guid, None)
        else:
            overrides[guid] = update.status

    if state.get("semantic"):
        state["semantic"]["stale"] = True
        state["build"] = {
            "status": "selection_changed",
            "message": "Selection changed. Regenerate semantic model before build.",
        }

    project().store.write(state)
    return {"status": "ok", "selection": selection}


class StairBulkUpdate(BaseModel):
    status: Literal["include", "auto"]


def _stair_overview_for(path: Path, sha: str, overrides: dict[str, str]) -> dict[str, Any]:
    try:
        return _cached_stair_overview(str(path), sha, tuple(sorted(overrides.items())))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=job_error_detail(exc, "Stair overview failed"))


@lru_cache(maxsize=8)
def _cached_stair_overview(path: str, source_sha256: str,
                           overrides: tuple[tuple[str, str], ...]) -> dict[str, Any]:
    # Keep only small summaries; a changed IFC or selection cannot reuse an old decision.
    # Runs only on a cache miss (the cache key is the verified content hash), so the
    # full-content check costs nothing on a hit and an exception is never cached.
    proof = prove_upload({"path": path, "sha256": source_sha256}, project().store.path.parent, proof=True)
    if proof is None:
        raise HTTPException(status_code=409, detail=UPLOAD_CHANGED_DETAIL)
    source = proof.path
    result = model_jobs.run("stairs", "ifc_relay.ifc.ifc_vertical_service:stair_overview_for_file", source, dict(overrides),
                            files=[source], kind="open")
    if not proof.still_valid():
        raise HTTPException(status_code=409, detail=UPLOAD_CHANGED_DETAIL)
    return result


@app.get("/api/stairs")
def get_stairs() -> dict[str, Any]:
    """Stair/ramp units (parent stairs and stand-alone flights) and their review state."""
    state = project().store.read()
    path = current_upload_or_404(state)
    if path.suffix.lower() != ".ifc":
        raise HTTPException(status_code=400, detail="Current input is not IFC.")
    overrides = (state.get("selection") or {}).get("overrides", {})
    return _stair_overview_for(path, state["upload"]["sha256"], overrides)


@app.post("/api/stairs/bulk")
@state_transaction
def bulk_update_stairs(update: StairBulkUpdate) -> dict[str, Any]:
    """Include all stair/ramp units, or return them to review (auto).

    Units are parent IfcStair/IfcRamp (with their flights) and flights without
    a parent. The semantic builder decomposes a parent into its flights once,
    so a stair is never converted twice. A flight that was excluded
    explicitly stays excluded.
    """
    state = project().store.read()
    path = current_upload_or_404(state)
    if path.suffix.lower() != ".ifc":
        raise HTTPException(status_code=400, detail="Current input is not IFC.")
    selection = state.setdefault("selection", {"mode": "auto", "overrides": {}})
    overrides = selection.setdefault("overrides", {})
    overview = _stair_overview_for(path, state["upload"]["sha256"], overrides)
    changed = 0
    for unit in overview["units"]:
        guid = unit.get("global_id")
        if not guid or unit["state"] == "exclude":
            continue
        if update.status == "include":
            # Driver plus its flights, so the 3D view and selection summary show
            # them as included. Explicitly excluded flights stay excluded; the
            # semantic builder decomposes a parent once, so nothing is duplicated.
            for g in [guid, *unit.get("flight_global_ids", [])]:
                if overrides.get(g) not in ("include", "exclude"):
                    overrides[g] = "include"
                    changed += 1
        elif update.status == "auto":
            for g in [guid, *unit.get("flight_global_ids", [])]:
                if overrides.get(g) == "include":
                    overrides.pop(g, None)
                    changed += 1
    if changed and state.get("semantic"):
        state["semantic"]["stale"] = True
        state["build"] = {
            "status": "selection_changed",
            "message": "Selection changed. Regenerate semantic model before build.",
        }
    project().store.write(state)
    return {
        "status": "ok",
        "changed": changed,
        "selection": selection,
        "overview": _stair_overview_for(path, state["upload"]["sha256"], overrides),
    }


@app.post("/api/ifc/semantic")
def generate_ifc_semantic() -> dict[str, Any]:
    if not SEMANTIC_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Pedestrian model generation is already running.")
    try:
        return _generate_ifc_semantic()
    finally:
        SEMANTIC_LOCK.release()


def _generate_ifc_semantic() -> dict[str, Any]:
    state = project().store.read()
    path = current_upload_or_404(state)
    if path.suffix.lower() != ".ifc":
        raise HTTPException(status_code=400, detail="Current input is not IFC.")

    if (state.get("geometry") or {}).get("status") != "loaded":
        raise HTTPException(status_code=400, detail="ต้องโหลดโมเดล 3D ก่อนเตรียมโมเดลคนเดิน")
    proof = prove_current_upload(state)

    overrides = (state.get("selection") or {}).get("overrides", {})

    try:
        # Semantic generation is authoritative and independent from the browser's
        # lazy-loaded storey subset. Build/cache all simulation-relevant geometry.
        # Review-rule elements (proxies, furniture...) are slow to tessellate and
        # only matter when the engineer included them, so mesh just those.
        included = sorted(g for g, status in overrides.items() if status == "include")
        output_path = ifc_semantic_path(path)
        sha = state["upload"]["sha256"]
        geometry_cache = ifc_cache_path(sha, "simulation_relevant", [], "core", included)
        model_jobs.run(
            "semantic", "ifc_relay.ifc.ifc_semantic_service:build_semantic_to_file",
            path, output_path, overrides, state.get("manual_edits") or [],
            files=[path], kind="geometry",
            geometry_cache_path=geometry_cache,
            geometry_kwargs={"mode": "simulation_relevant", "storey_ids": [], "tier": "core",
                             "extra_guids": included, "max_elements": SEMANTIC_MAX_ELEMENTS,
                             "source_sha256": sha},
        )
        semantic = json.loads(output_path.read_text(encoding="utf-8"))
        registered_previous = state.get("previous_correction_semantic")
        previous = (state.get("semantic") or registered_previous or {})
        info = semantic["ifc_semantic"]
        if (previous.get("converter_version") == SEMANTIC_CONVERTER_VERSION and previous.get("path")
                and not previous.get("superseded")
                and (previous.get("has_correction_history") or info.get("engineering_edits"))):
            from ifc_relay.engineering.correction_impact import correction_impact
            from ifc_relay.ifc.ifc_semantic_service import write_semantic_model

            try:
                before = json.loads(Path(previous["path"]).read_text(encoding="utf-8"))["ifc_semantic"]
            except (OSError, ValueError, KeyError):
                before = {}
            if before:
                registered = previous is registered_previous and before.get("source_sha256") == previous["source_sha256"]
                if impact := correction_impact(before, info, registered_revision=registered):
                    info["correction_impact"] = impact
                    write_semantic_model(output_path, semantic)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=job_error_detail(exc, "IFC semantic extraction failed"))
    prune_geometry_cache(keep=geometry_cache)

    summary = semantic["ifc_semantic"]["summary"]
    warnings = semantic["ifc_semantic"]["warnings"]

    with project().store.lock:
        used_overrides, used_edits = dict(overrides), list(state.get("manual_edits") or [])
        state = reread_state_for(path, proof)
        changed_meanwhile = (dict((state.get("selection") or {}).get("overrides", {})) != used_overrides
                             or list(state.get("manual_edits") or []) != used_edits)

        state["semantic"] = {
            "status": "ready",
            "converter_version": SEMANTIC_CONVERTER_VERSION,
            # Selection or plan edits changed while this model was being generated.
            "stale": changed_meanwhile,
            "path": str(output_path),
            "summary": summary,
            "warnings": warnings,
            "has_correction_history": bool(info.get("engineering_edits") or info.get("correction_impact")),
            "superseded": changed_meanwhile,
        }
        if not changed_meanwhile:
            state.pop("previous_correction_semantic", None)
        state["build"] = ({
            "status": "selection_changed",
            "message": "Inputs changed during semantic generation. Regenerate before export or validate.",
        } if changed_meanwhile else {
            "status": "semantic_ready",
            "message": "Semantic model ready. Validate, then Build Viswalk through Vissim COM.",
        })
        project().store.write(state)
        prune_semantic_generations(output_path)

    return {
        # Return the committed truth; never imply that a preview is export-ready
        # when inputs changed while the background geometry job was running.
        "status": "stale" if changed_meanwhile else "ok",
        "stale": changed_meanwhile,
        "semantic_state": {"status": "ready", "stale": changed_meanwhile},
        "summary": summary,
        "warnings": warnings,
        "download_url": None if changed_meanwhile else "/api/ifc/semantic/download",
        "engine_export_url": None if changed_meanwhile else "/api/ifc/semantic/export-engine-input",
        "model": semantic,
    }


def current_semantic_path_not_stale(state: dict[str, Any] | None = None) -> Path:
    """Engine-facing exports never hand out a model that no longer matches the
    selection or plan edits (F-03)."""
    if state is None:
        state = project().store.read()
    path = current_semantic_path_or_404(state)
    if (state.get("semantic") or {}).get("stale", False):
        raise HTTPException(
            status_code=409,
            detail="โมเดลคนเดินไม่ตรงกับการเลือก/การแก้ไขล่าสุด · กด \"เตรียมโมเดลคนเดิน\" อีกครั้งก่อนดาวน์โหลดหรือส่งออก",
        )
    return path


@app.get("/api/ifc/semantic")
def get_ifc_semantic(draft: bool = False) -> dict[str, Any]:
    """The current pedestrian model. A stale model is returned only with
    ``draft=1`` (the UI showing what is on screen) and is then marked stale."""
    state = project().store.read()
    path = current_semantic_path_or_404(state) if draft else current_semantic_path_not_stale(state)
    model = json.loads(path.read_text(encoding="utf-8"))
    if draft and (state.get("semantic") or {}).get("stale", False):
        model["stale"] = True
    return model


@app.get("/api/ifc/semantic/download")
def download_ifc_semantic() -> FileResponse:
    path = current_semantic_path_not_stale()
    return FileResponse(
        path,
        media_type="application/json",
        filename=semantic_download_name(path),
    )


@app.get("/api/ifc/semantic/engine-download")
def download_engine_input() -> FileResponse:
    source = current_semantic_path_not_stale()
    return FileResponse(
        source,
        media_type="application/json",
        filename="geometry_ifc_v03.json",
    )


@app.post("/api/ifc/semantic/export-engine-input")
@state_transaction
def export_engine_input() -> dict[str, Any]:
    source = current_semantic_path_not_stale()
    target = project().root / "geometry_ifc_v03.json"
    shutil.copyfile(source, target)

    state = project().store.read()
    semantic = state.setdefault("semantic", {})
    semantic["engine_input_path"] = str(target)
    project().store.write(state)

    return {
        "status": "ok",
        "path": str(target),
        "note": (
            "Existing geometry_v03.json was not overwritten. "
            "This file is ready for validation / Vissim integration in the next milestone."
        ),
    }




def current_build_result_or_404(state: dict[str, Any] | None = None) -> dict[str, Any]:
    if state is None:
        state = project().store.read()
    build = state.get("build") or {}
    result = build.get("result") or {}
    if build.get("status") != "success" or not result:
        raise HTTPException(status_code=404, detail="ยังไม่มีไฟล์ Viswalk ที่สร้างสำเร็จ")
    # A7 records the manifest digest. Use the same binding for downloads and
    # diagnostics, preserving access to older builds without that digest.
    if "manifest_sha256" in result:
        _, problem = _diagnostic_snapshot(state)
        if problem:
            raise HTTPException(409, problem)
    return result


@app.post("/api/validate")
def validate_current_semantic() -> dict[str, Any]:
    # Validation and export both replace the same generation's build record.
    if not BUILD_LOCK.acquire(blocking=False):
        raise HTTPException(409, "Wait for validation or Viswalk export to finish.")
    try:
        return _validate_current_semantic()
    finally:
        BUILD_LOCK.release()


def _validate_current_semantic() -> dict[str, Any]:
    state = project().store.read()
    semantic_path = current_semantic_path_or_404(state)
    semantic = state.get("semantic") or {}
    if semantic.get("stale", False):
        raise HTTPException(
            status_code=400,
            detail="โมเดลคนเดินไม่ตรงกับการเลือกล่าสุด · กด \"เตรียมโมเดลคนเดิน\" อีกครั้งก่อนตรวจหรือสร้างไฟล์",
        )

    try:
        result = validate_engine_input(CHECKOUT_ROOT, project().root, semantic_path)
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Geometry Engine validation failed: {type(exc).__name__}: {exc}",
        )

    commit_build_status(semantic_path, {
        "status": "validated",
        "validation": result,
        "message": "Geometry Engine validation complete.",
    })
    return result


def reread_state_for(path: Path, *proofs: UploadProof | None) -> dict[str, Any]:
    """Fresh project state after a long job, refusing to write results for a file
    that is no longer the current upload (another import happened meanwhile) or
    whose bytes changed after they were verified and before the job finished."""
    state = project().store.read()
    if (state.get("recovery_error") or str((state.get("upload") or {}).get("path")) != str(path)
            or not all(proof.still_valid() for proof in proofs if proof is not None)):
        raise HTTPException(status_code=409, detail="ไฟล์ IFC ถูกเปลี่ยนระหว่างประมวลผล · ผลนี้ถูกยกเลิก")
    return state


def state_for_semantic_generation(semantic_path: Path) -> dict[str, Any]:
    state = project().store.read()
    semantic = state.get("semantic") or {}
    if semantic.get("path") != str(semantic_path) or semantic.get("stale") or not semantic_path.is_file():
        raise HTTPException(status_code=409,
                            detail="โมเดลคนเดินถูกเปลี่ยนระหว่างตรวจ/สร้างไฟล์ · ตรวจหรือสร้างใหม่อีกครั้ง")
    return state


def commit_build_status(semantic_path: Path, build: dict[str, Any]) -> None:
    """Record a validation/build result on a fresh state, only if it is still about
    the current, non-stale pedestrian model (F-07: no lost update, no result for a
    model that changed while Vissim / the engine ran)."""
    with project().store.lock:
        state = state_for_semantic_generation(semantic_path)
        state["build"] = {**build, "semantic_path": str(semantic_path)}
        project().store.write(state)


def _mark_semantic_stale(state: dict[str, Any], message: str) -> None:
    if state.get("semantic"):
        state["semantic"]["stale"] = True
        state["build"] = {"status": "selection_changed", "message": message}


def _edit_api_view(edit: dict[str, Any]) -> dict[str, Any]:
    """Expose defaults for older state without rewriting its project file."""
    from ifc_relay.engineering.manual_edits import edit_revision, edit_shape_type

    if is_engineering(edit):
        return {**edit, **edit["payload"]}

    return {**edit, "revision": edit_revision(edit), "shape_type": edit_shape_type(edit)}


def _check_edit_preconditions(
    edit: dict[str, Any], expected_uid: str | None, expected_revision: int | None,
) -> None:
    """Called inside the state lock, just before a PATCH or DELETE write."""
    from ifc_relay.engineering.manual_edits import edit_revision

    if ((expected_uid is not None and expected_uid != str(edit.get("uid") or ""))
            or (expected_revision is not None and expected_revision != edit_revision(edit))):
        raise HTTPException(
            status_code=409,
            detail={
                "message": "รายการแก้ไขถูกเปลี่ยนแล้ว · โหลดข้อมูลล่าสุดก่อนแก้ไขอีกครั้ง",
                "current_edit": _edit_api_view(edit),
            },
        )


def edits_with_review(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Per-edit status is bound to UID, geometry, and shape, not only reusable ID."""
    from ifc_relay.engineering.manual_edits import edit_review_state, edit_shape_type, polygon_fingerprint

    edits = state.get("manual_edits") or []
    semantic = state.get("semantic") or {}
    status: dict[str, Any] = {}
    snapshots: dict[str, dict[str, Any]] = {}
    engineering_outcomes: dict[str, dict[str, Any]] = {}
    if semantic.get("path") and Path(semantic["path"]).exists():
        try:
            info = json.loads(Path(semantic["path"]).read_text(encoding="utf-8")).get("ifc_semantic") or {}
            if not semantic.get("stale"):
                engineering_outcomes = info.get("engineering_edit_outcomes") or {}
            status = info.get("manual_edits_status") or {}
            # Old semantic JSON has the raw edit list, not the explicit snapshot.
            entries = info.get("manual_edits_snapshot")
            if entries is None:
                entries = [
                    {
                        "id": e.get("id"),
                        "uid": e.get("uid") or e.get("created_at"),
                        "shape_type": edit_shape_type(e),
                        "polygon_fingerprint": polygon_fingerprint(e.get("polygon")),
                    }
                    for e in info.get("manual_edits") or []
                ]
            snapshots = {str(e["id"]): e for e in entries if e.get("id") is not None}
        except (OSError, ValueError, TypeError, KeyError):
            status = {}
            snapshots = {}
    out = []
    for edit in edits:
        eid = str(edit.get("id"))
        current = _edit_api_view(edit)
        if is_engineering(edit):
            outcome = engineering_outcomes.get(edit["uid"]) or {}
            if outcome.get("revision") != edit["revision"]:
                outcome = {"state": "pending", "issue_state": "unverified"}
            source_sha256 = (state.get("upload") or {}).get("sha256")
            fallback_level = current["level_key"] if source_sha256 == edit["authored_ifc_sha256"] else None
            out.append({**current, "level_key": outcome.get("level_key", fallback_level),
                        "current_source_sha256": source_sha256, "review": outcome,
                        "dependent_edit_uids": _dependent_uids(edits, edit["uid"])})
            continue
        snapshot = snapshots.get(eid)
        uid = str(edit.get("uid") or edit.get("created_at") or "")
        same_identity = bool(uid and snapshot and uid == str(snapshot.get("uid") or ""))
        same_geometry = bool(
            same_identity
            and snapshot.get("polygon_fingerprint") is not None
            and snapshot["polygon_fingerprint"] == polygon_fingerprint(edit.get("polygon"))
            and snapshot.get("shape_type", "polygon") == edit_shape_type(edit)
        )
        review = edit_review_state(edit, status.get(eid) if same_geometry else None)
        if same_identity and not same_geometry:
            review = {
                "state": "pending",
                "detail": 'รูปทรงหรือชนิดพื้นที่เปลี่ยนแล้ว · กด "เตรียมโมเดลคนเดิน" อีกครั้ง',
            }
        out.append({**current, "review": review})
    return out


@app.get("/api/edits")
def list_manual_edits() -> dict[str, Any]:
    return {"edits": edits_with_review(project().store.read())}


@app.post("/api/edits")
@state_transaction
def add_manual_edit(edit: ManualEdit | EngineeringCreate) -> dict[str, Any]:
    from datetime import datetime as _dt

    from ifc_relay.engineering.manual_edits import validate_edit

    if not isinstance(edit, ManualEdit):
        return _add_engineering_edit(edit)

    data = edit.model_dump()
    problem = validate_edit(data)
    if problem:
        raise HTTPException(status_code=400, detail=f"แก้ไขบนแปลนไม่ได้: {problem}")
    state = project().store.read()
    try:
        levels = json.loads(current_semantic_path_or_404().read_text(encoding="utf-8")).get("levels", [])
    except HTTPException:
        levels = []
    level = next((lv for lv in levels if int(lv["key"]) == int(data["level_key"])), None)
    if level is None:
        raise HTTPException(status_code=400, detail="ไม่พบระดับนี้ในโมเดลคนเดินปัจจุบัน · เตรียมโมเดลคนเดินก่อน")
    data["level_z"] = float(level["z"])
    data["level_name"] = level.get("name")
    edits = state.setdefault("manual_edits", [])
    next_no = max([int(str(e.get("id", "E0"))[1:] or 0) for e in edits] + [0]) + 1
    data["id"] = f"E{next_no}"
    data["created_at"] = _dt.now().isoformat(timespec="seconds")
    data["uid"] = uuid.uuid4().hex     # ids are reused after a delete; uid is not
    data["revision"] = 1
    edits.append(data)
    _mark_semantic_stale(state, "Plan edit added. Regenerate the pedestrian model.")
    project().store.write(state)
    return {"edit": data, "edits": edits_with_review(state)}


def _edit_conflict(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=409, detail={"code": code, "message": message})


def _checked_edit_context(state: dict[str, Any], context: EditContext) -> dict[str, Any]:
    _check_request_source(state, context.expected_source_sha256)
    try:
        path = current_semantic_path_not_stale(state)
    except HTTPException as exc:
        if exc.status_code not in (404, 409):
            raise
        raise _edit_conflict("stale", "Prepare the current pedestrian model and reopen the issue.") from exc
    if context.expected_generation != path.name:
        raise _edit_conflict("stale", "The pedestrian model or source IFC changed. Reopen the issue.")
    return json.loads(path.read_text(encoding="utf-8")).get("ifc_semantic", {})


def _check_engineering_polygon(edit: dict[str, Any], existing: list[dict[str, Any]]) -> None:
    problem = edit_problem(edit["payload"], edit["target"])
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    if any(is_engineering(other) and other.get("schema_version") == 1
           and other["uid"] != edit["uid"] and edits_conflict(edit, other) for other in existing):
        raise _edit_conflict("conflict", "Another engineering correction owns or overlaps this target.")


def _add_engineering_edit(request: EngineeringCreate) -> dict[str, Any]:
    from datetime import datetime, timezone
    from ifc_relay.engineering.engineering_geometry import clip_problem, corridor_problem

    state = project().store.read()
    _check_request_source(state, request.expected_source_sha256)
    existing = state.setdefault("manual_edits", [])
    receipts = state.setdefault("engineering_edit_receipts", {})
    # Preserve idempotency across regeneration and a lost response, even if the
    # original request generation is now stale.
    try:
        request_hash = digest(request.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid coordinate in correction.") from exc
    receipt = receipts.get(request.request_id)
    if receipt:
        if receipt["hash"] != request_hash:
            raise _edit_conflict("conflict", "This request ID was already used for a different correction.")
        views = edits_with_review(state)
        original = next((edit for edit in views if edit["uid"] == receipt["uid"]), None)
        if original is None:
            raise _edit_conflict("conflict", "The correction from this request has been deleted.")
        return {"edit": original, "edits": views, "idempotent_replay": True}

    info = _checked_edit_context(state, request)
    if any(is_engineering(other) and other.get("issue_id") == request.issue_id for other in existing):
        raise _edit_conflict("conflict", "This issue already has an engineering correction.")
    key = {"walkable": "engineering_issues", "endpoint_bind": "engineering_endpoint_issues",
           "corridor_set": "engineering_corridor_issues", "barrier_projection_clip": "engineering_barrier_issues"}[request.kind]
    targets = [issue for issue in info.get(key, []) if issue["id"] == request.issue_id
               or (issue.get("legacy_id") == request.issue_id and issue["target_fingerprint"] == request.target_fingerprint)]
    if len(targets) != 1:
        raise _edit_conflict("conflict" if targets else "stale", "The issue is no longer uniquely editable.")
    issue = targets[0]
    issue_id = issue["id"]
    if isinstance(request, EndpointBindCreate):
        surfaces = [surface for surface in issue["surfaces"] if surface["id"] == request.payload.receiving_surface_id]
        if len(surfaces) != 1:
            raise _edit_conflict("conflict" if surfaces else "stale", "The receiving surface is no longer unique.")
        issue = surfaces[0]
        if not issue["editable"]:
            raise HTTPException(status_code=400, detail={"code": issue["reason"],
                                                        "message": "The selected surface cannot support this endpoint."})
    elif not issue["editable"]:
        raise _edit_conflict("conflict", "The issue is no longer uniquely editable.")
    if issue["target_fingerprint"] != request.target_fingerprint:
        raise _edit_conflict("stale", "Target evidence changed. Reopen the issue.")
    next_no = max([int(str(edit["id"])[1:]) for edit in existing] + [0]) + 1
    edit = {
        "id": f"E{next_no}", "uid": uuid.uuid4().hex, "revision": 1,
        "schema_version": request.schema_version, "kind": request.kind,
        "issue_id": issue_id, "target": issue["target"], "level_key": issue["level_key"],
        "target_fingerprint": request.target_fingerprint, "payload": request.payload.model_dump(mode="json"),
        "authored_ifc_sha256": request.expected_source_sha256,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if edit["kind"] == "walkable":
        _check_engineering_polygon(edit, existing)
    elif edit["kind"] in {"corridor_set", "barrier_projection_clip"}:
        validate = corridor_problem if edit["kind"] == "corridor_set" else clip_problem
        if problem := validate(edit["payload"], issue):
            raise HTTPException(status_code=400, detail=problem)
        if edit["kind"] == "corridor_set":
            edit["endpoint_dependencies"] = issue["endpoint_dependencies"]
    edit["confirmation"] = bind_confirmation(edit, request.confirmation)
    existing.append(edit)
    receipts[request.request_id] = {"hash": request_hash, "uid": edit["uid"]}
    _mark_semantic_stale(state, "Engineering correction saved. Regenerate the pedestrian model.")
    project().store.write(state)
    views = edits_with_review(state)
    return {"edit": next(item for item in views if item["uid"] == edit["uid"]), "edits": views}


def _check_request_source(state: dict[str, Any], expected: str | None) -> None:
    if state.get("recovery_error") or not expected or expected != (state.get("upload") or {}).get("sha256"):
        raise _edit_conflict("stale", "The active IFC changed. Reload the project.")


def _dependent_uids(edits, uid):
    parent = next((edit for edit in edits if edit.get("uid") == uid), {})
    flight = (parent.get("target") or {}).get("flight_global_id") if parent.get("kind") == "endpoint_bind" else None
    return sorted(edit["uid"] for edit in edits if (
        edit.get("kind") == "endpoint_bind"
        and (edit["target"]["receiving"].get("dependency") or [None])[0] == uid
    ) or (
        edit.get("kind") == "corridor_set" and (uid in edit.get("endpoint_dependencies", ())
        or ("endpoint_dependencies" not in edit and flight and edit["target"]["flight_global_id"] == flight))
    ))


def _check_dependents(edits, uid, expected):
    dependents = _dependent_uids(edits, uid)
    if sorted(expected or []) != dependents:
        raise HTTPException(status_code=409, detail={
            "code": "dependencies", "message": "This change affects dependent engineering corrections. Review them before continuing.",
            "dependent_edit_uids": dependents,
        })


@app.patch("/api/edits/{edit_id}")
@state_transaction
def patch_manual_edit(edit_id: str, patch: ManualEditPatch) -> dict[str, Any]:
    from datetime import datetime as _dt

    from ifc_relay.engineering.manual_edits import edit_revision, edit_shape_type, polygon_fingerprint, validate_edit

    state = project().store.read()
    edits = state.get("manual_edits") or []
    current = next((e for e in edits if e.get("id") == edit_id), None)
    if current is None:
        raise HTTPException(status_code=404, detail="ไม่พบรายการแก้ไขนี้")
    _check_edit_preconditions(current, patch.expected_uid, patch.expected_revision)

    if is_engineering(current) and current.get("kind") != "walkable":
        raise _edit_conflict("conflict", "Create and confirm a replacement correction.")
    engineering = is_engineering(current)
    old_payload = current["payload"] if engineering else current
    old_shape = edit_shape_type(old_payload)
    forward = old_shape == "rectangle" and patch.shape_type == "polygon"
    restore = (old_shape == "polygon" and patch.shape_type == "rectangle"
               and patch.restore_rectangle)
    if patch.restore_rectangle and not restore:
        raise HTTPException(status_code=400, detail="restore_rectangle ใช้ได้เฉพาะ Undo Polygon → Rectangle")
    if patch.shape_type is not None and not (forward or restore):
        raise HTTPException(status_code=400, detail="เปลี่ยนชนิดรูปทรงได้เฉพาะ Rectangle → Polygon หรือ Undo แบบ restore_rectangle")
    next_shape = patch.shape_type or old_shape
    data = {"kind": current["kind"], "polygon": patch.polygon, "shape_type": next_shape}
    problem = validate_edit(data)
    if problem:
        raise HTTPException(status_code=400, detail=f"แก้ไขบนแปลนไม่ได้: {problem}")

    changed = (polygon_fingerprint(old_payload.get("polygon")) != polygon_fingerprint(patch.polygon)
               or next_shape != old_shape)
    if engineering:
        context = patch.engineering_context
        if context is None:
            raise _edit_conflict("stale", "An engineering correction requires current evidence and confirmation.")
        info = _checked_edit_context(state, context)
        outcome = (info.get("engineering_edit_outcomes") or {}).get(current["uid"], {})
        if (context.target_fingerprint != current["target_fingerprint"]
                or outcome.get("state") not in {"applied", "no_effect"}
                or outcome.get("revision") != current["revision"]):
            raise _edit_conflict("stale", "The correction needs fresh target evidence before it can be updated.")
    if not changed:
        # A different starting corner/winding is not a geometry edit. Preserve
        # the original state, revision, applied review, and semantic readiness.
        views = edits_with_review(state)
        return {"edit": next(edit for edit in views if edit["uid"] == current["uid"]) if engineering
                else _edit_api_view(current), "edits": views}

    updated = {**current, "revision": edit_revision(current) + 1, "updated_at": _dt.now().isoformat(timespec="seconds")}
    if engineering:
        _check_dependents(edits, current["uid"], patch.expected_dependents)
        updated["payload"] = {"polygon": patch.polygon, "shape_type": next_shape}
        updated["authored_ifc_sha256"] = context.expected_source_sha256
        updated["level_key"] = outcome["level_key"]
        updated.pop("registered_ifc_sha256", None)
        _check_engineering_polygon(updated, edits)
        updated["confirmation"] = bind_confirmation(updated, context.confirmation)
    else:
        updated.update(polygon=patch.polygon, shape_type=next_shape)
    state["manual_edits"] = [updated if e.get("id") == edit_id else e for e in edits]
    _mark_semantic_stale(state, "Plan edit geometry changed. Regenerate the pedestrian model.")
    project().store.write(state)
    views = edits_with_review(state)
    return {"edit": next(edit for edit in views if edit["uid"] == updated["uid"]) if engineering else updated,
            "edits": views}


@app.delete("/api/edits/{edit_id}")
@state_transaction
def delete_manual_edit(
    edit_id: str,
    expected_uid: str | None = Query(default=None, min_length=1),
    expected_revision: int | None = Query(default=None, ge=1),
    expected_source_sha256: str | None = None,
    expected_dependents: list[str] | None = Query(default=None),
) -> dict[str, Any]:
    state = project().store.read()
    edits = state.get("manual_edits") or []
    current = next((e for e in edits if e.get("id") == edit_id), None)
    if current is None:
        raise HTTPException(status_code=404, detail="ไม่พบรายการแก้ไขนี้")
    _check_edit_preconditions(current, expected_uid, expected_revision)
    if is_engineering(current):
        if expected_uid is None or expected_revision is None:
            raise _edit_conflict("stale", "The edit UID and revision are required.")
        _check_request_source(state, expected_source_sha256)
        if current["kind"] in {"walkable", "endpoint_bind"}:
            _check_dependents(edits, current["uid"], expected_dependents)
    state["manual_edits"] = [e for e in edits if e.get("id") != edit_id]
    _mark_semantic_stale(state, "Plan edit removed. Regenerate the pedestrian model.")
    project().store.write(state)
    return {"edits": edits_with_review(state)}


class GateNotPassed(Exception):
    def __init__(self, gate: dict[str, Any]):
        super().__init__("engineering gate not passed")
        self.gate = gate


def write_build_manifest(result: dict[str, Any], gate: dict[str, Any], validation: dict[str, Any],
                         upload: dict[str, Any], semantic_file: Path) -> None:
    """Record what was built, under which gate decisions, next to the .inpx."""
    import hashlib
    from datetime import datetime as _dt

    out = Path(result["output_path"])
    source = Path(upload.get("path", ""))
    sha = hashlib.sha256(source.read_bytes()).hexdigest() if source.is_file() else None
    def _sha(p: Path | None) -> str | None:
        return hashlib.sha256(p.read_bytes()).hexdigest() if p is not None and p.is_file() else None

    semantic_model = json.loads(semantic_file.read_text(encoding="utf-8"))
    info = semantic_model.get("ifc_semantic", {})
    manifest = {
        "built_at": _dt.now().isoformat(timespec="seconds"),
        "semantic_model": {"file": semantic_file.name, "sha256": _sha(semantic_file),
                           "schema_version": info.get("schema_version") or semantic_model.get("schema_version")},
        "output_inpx_sha256": _sha(out),
        "geometry_engine": {"file": engine_path().name, "sha256": _sha(engine_path())},
        # Selection can differ from the successful adapter ProgID after fallback.
        "vissim": vissim_describe(),
        "vissim_build": validation.get("vissim_build"),
        "validation_report": {"file": Path(result["validation_path"]).name,
                              "sha256": _sha(Path(result["validation_path"]))} if result.get("validation_path") else None,
        "manual_edits": [{**e, "status": (info.get("manual_edits_status") or {}).get(str(e.get("id")))}
                         for e in info.get("manual_edits", [])],
        "engineering_edits": [
            {**edit, "application": (info.get("engineering_edit_outcomes") or {}).get(edit["uid"])}
            for edit in info.get("engineering_edits", [])
        ],
        "correction_impact": info.get("correction_impact"),
        **versions(),
        "source_ifc": {"name": upload.get("original_name"), "sha256": sha},
        "output_inpx": out.name,
        "engine_severity_counts": validation.get("severity_counts"),
        "engineering_gate": gate,
        "verification": gate["verification"],
        "check_in_viswalk": [{"id": i["id"], "title": i["title"], "count": i["count"]}
                             for i in gate["items"] if i["policy"] == "check"],
        "viswalk_verified": False,
        "note": "The converter built this file; items in check_in_viswalk were known at build time. "
                "The model is not verified until an engineer checks it in Viswalk.",
    }
    stem = out.stem.replace("_viswalk", "")
    path = out.with_name(stem + "_build_manifest.json")
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    result["manifest_path"] = str(path)
    result["manifest_sha256"] = file_sha256(path)
    checklist = out.with_name(stem + "_viswalk_checklist.md")
    checklist.write_text(checklist_markdown(gate, str(upload.get("original_name")), out.name, manifest["built_at"]),
                         encoding="utf-8")
    result["checklist_path"] = str(checklist)


def _gate_passed_quiet(state: dict[str, Any]) -> bool:
    try:
        return bool(_current_gate(state)["passed"])
    except Exception:
        return False


def _current_gate(state: dict[str, Any], validation: dict[str, Any] | None = None,
                  semantic_path: Path | None = None) -> dict[str, Any]:
    semantic_path = semantic_path or current_semantic_path_or_404(state)
    semantic_model = json.loads(semantic_path.read_text(encoding="utf-8"))
    if validation is None:
        build = state.get("build") or {}
        if build.get("semantic_path") == str(semantic_path) and build.get("status") in ("validated", "success"):
            validation = build.get("validation")
    upload = state.get("upload") or {}
    overrides = (semantic_model.get("ifc_semantic") or {}).get("selection_overrides")
    if overrides is None:
        overrides = (state.get("selection") or {}).get("overrides", {})
    overview = _stair_overview_for(current_upload_or_404(state), upload["sha256"], overrides) if upload else None
    return {**evaluate_gate(semantic_model, validation, overview),
            "generation": semantic_path.name, "source_sha256": upload.get("sha256"),
            "correction_impact": (semantic_model.get("ifc_semantic") or {}).get("correction_impact")}


@app.get("/api/gate")
def get_engineering_gate() -> dict[str, Any]:
    state = project().store.read()
    if (state.get("semantic") or {}).get("stale", False):
        raise HTTPException(status_code=400, detail="โมเดลคนเดินไม่ตรงกับการเลือกล่าสุด · เตรียมโมเดลคนเดินอีกครั้ง")
    return _current_gate(state)


@app.post("/api/build-vissim")
def build_current_semantic_in_vissim() -> dict[str, Any]:
    if not BUILD_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="กำลังสร้างไฟล์ Viswalk อยู่แล้ว · รอให้เสร็จก่อน")
    progress_start()
    try:
        result = _build_current_semantic_in_vissim()
        progress_finish(True)
        return result
    except HTTPException as exc:
        progress_finish(False, str(exc.detail))
        raise
    except Exception as exc:
        progress_finish(False, str(exc))
        raise
    finally:
        BUILD_LOCK.release()


@app.get("/api/build/progress")
def get_build_progress() -> dict[str, Any]:
    """Where a running build is (stage, items done / total, elapsed time)."""
    return build_progress()


def _build_current_semantic_in_vissim() -> dict[str, Any]:
    state = project().store.read()
    semantic_path = current_semantic_path_or_404(state)
    semantic = state.get("semantic") or {}
    if semantic.get("stale", False):
        raise HTTPException(
            status_code=400,
            detail="โมเดลคนเดินไม่ตรงกับการเลือกล่าสุด · กด \"เตรียมโมเดลคนเดิน\" อีกครั้งก่อนตรวจหรือสร้างไฟล์",
        )

    upload = state.get("upload") or {}
    source_name = upload.get("original_name", "model.ifc")

    problems = build_preflight(base_network_path())
    if problems:
        raise HTTPException(status_code=409, detail="ยังสร้างไฟล์ไม่ได้: " + " | ".join(problems))

    # Always validate immediately before build; do not trust an older validation state.
    try:
        validation = validate_engine_input(CHECKOUT_ROOT, project().root, semantic_path)
        gate = _current_gate(state_for_semantic_generation(semantic_path), validation, semantic_path)
        if not gate["passed"]:
            commit_build_status(semantic_path, {"status": "validated", "validation": validation,
                                                "message": "Engineering gate not passed."})
            raise GateNotPassed(gate)
        state_for_semantic_generation(semantic_path)
        result = build_vissim_model(CHECKOUT_ROOT, project().root, semantic_path, source_name)
        if result.get("validation") is not None:
            validation = result["validation"]
            gate = _current_gate(state_for_semantic_generation(semantic_path), validation, semantic_path)
        write_build_manifest(result, gate, validation, upload, semantic_path)
    except GateNotPassed as exc:
        raise HTTPException(status_code=409, detail="ยังสร้างไฟล์ไม่ได้ · " + gate_message_th(exc.gate))
    except HTTPException:
        raise
    except Exception as exc:
        try:
            commit_build_status(semantic_path, {"status": "failed", "message": str(exc)})
        except HTTPException:
            pass            # the model changed meanwhile; the error below still reports it
        raise HTTPException(
            status_code=500,
            detail=f"Vissim build failed: {type(exc).__name__}: {exc}",
        )

    commit_build_status(semantic_path, {
        "status": "success",
        "validation": validation,
        "result": result,
        "message": "Vissim/Viswalk .inpx build completed successfully.",
    })

    return {
        "status": "success",
        "validation": validation,
        "result": result,
        "download_url": "/api/build/latest/download",
        "report_url": "/api/build/latest/report",
        "validation_url": "/api/build/latest/validation",
        "log_url": "/api/build/latest/log",
    }


@contextmanager
def diagnostic_transaction():
    """Exclude active builds and generation during snapshots and publication."""
    # Both jobs must read the project under this lock before touching artifacts.
    with project().store.lock:
        if BUILD_LOCK.locked():
            raise HTTPException(409, "Wait for the Viswalk build to finish.")
        if SEMANTIC_LOCK.locked():
            raise HTTPException(409, "Wait for pedestrian model generation to finish.")
        yield


def _diagnostic_store() -> ProjectStateStore:
    return ProjectStateStore(project().store.path.with_name("viswalk_diagnostics.json"))


def _diagnostic_snapshot(state: dict):
    if (state.get("build") or {}).get("status") != "success":
        return None, None
    try:
        return verify_diagnostic_build(state), None
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return None, "A matching current Viswalk build and validation report are required."


def _diagnostic_token(build, saved: dict) -> str:
    # Compare-and-swap also rejects a second import from the same picker state.
    return digest([build.identity, saved.get("id")])


def _diagnostic_view(state: dict, build, saved: dict, problem: str | None = None) -> dict:
    build_state = state.get("build") or {}
    validation = (build.validation_data if build else
                  (build_state.get("validation") or {}) if build_state.get("status") == "validated" else {})
    report = None
    if build and saved.get("identity") == build.identity:
        candidate = saved.get("report")
        if candidate and saved.get("report_sha256") == digest(candidate):
            report = candidate
    return {
        "generation": Path(generation).name if (generation := (state.get("semantic") or {}).get("path")) else None,
        "network": build.inpx.name if build else None,
        "import_token": _diagnostic_token(build, saved) if build else None,
        "unavailable_reason": problem,
        "report_state": "current" if report else "historical" if saved.get("id") else "none",
        "qualification": qualification(validation, build is not None),
        "operator_observation": report["operator_observed_initialization"] if report else None,
        "report": report,
    }


@app.get("/api/build/diagnostics")
def get_build_diagnostics() -> dict[str, Any]:
    with diagnostic_transaction():
        state = project().store.read()
        build, problem = _diagnostic_snapshot(state)
        return _diagnostic_view(state, build, _diagnostic_store().read(), problem)


def import_viswalk_logs(token: str, encoding: str, observed_initialization: str,
                        logs: list[tuple[str, bytes]]) -> dict[str, Any]:
    if not 1 <= len(logs) <= MAX_LOGS:
        raise HTTPException(400, f"Select between 1 and {MAX_LOGS} Viswalk logs.")
    if (sum(len(raw) for _, raw in logs) > MAX_TOTAL_LOG_BYTES
            or any(len(raw) > MAX_LOG_BYTES for _, raw in logs)):
        raise HTTPException(413, "Viswalk logs may be up to 1 MiB each and 4 MiB in total.")
    if not isinstance(encoding, str) or encoding not in ENCODINGS:
        raise HTTPException(400, "Unsupported Viswalk log encoding.")
    if not isinstance(observed_initialization, str):
        raise HTTPException(400, "Invalid operator observation.")
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise HTTPException(409, "Refresh the current build before selecting logs.")
    if any(len(name) > 255 or "/" in name or "\\" in name for name, _ in logs):
        raise HTTPException(400, "Expected Viswalk log filenames.")

    def checked_snapshot():
        state = project().store.read()
        build, problem = _diagnostic_snapshot(state)
        if not build:
            raise HTTPException(409, problem or "A current Viswalk build is required.")
        if _diagnostic_token(build, _diagnostic_store().read()) != token:
            raise HTTPException(409, "Build or diagnostic evidence changed. Select the logs again.")
        return state, build

    with diagnostic_transaction():
        _, initial = checked_snapshot()
    try:
        report = collect_diagnostics_from_bytes(
            initial.manifest, initial.inpx, initial.validation, logs,
            encoding=encoding, observed_initialization=observed_initialization, max_records=MAX_RECORDS,
        )
        report_sha = digest(report)
    except UnicodeError as exc:
        raise HTTPException(400, "Could not decode a Viswalk log with the selected encoding.") from exc
    except ValueError as exc:
        # If parsing failed because artifacts changed, surface the stale build.
        with diagnostic_transaction():
            checked_snapshot()
        raise HTTPException(400, str(exc)) from exc
    except (OSError, KeyError, TypeError, AttributeError) as exc:
        raise HTTPException(409, "Build artifacts are missing or invalid.") from exc

    with diagnostic_transaction():
        state, current = checked_snapshot()
        if (not all(proof.still_valid() for proof in initial.proofs)
                or report["manifest_sha256"] != current.identity["manifest_sha256"]
                or report["inpx"]["sha256"] != current.identity["inpx_sha256"]
                or report["validation"]["sha256"] != current.identity["validation_sha256"]):
            raise HTTPException(409, "Build artifacts changed during log import.")
        saved = {"id": uuid.uuid4().hex, "identity": current.identity, "report": report,
                 "report_sha256": report_sha}
        _diagnostic_store().write(saved)
        return _diagnostic_view(state, current, saved)


@app.post("/api/build/diagnostics")
async def upload_viswalk_logs(request: Request) -> dict[str, Any]:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, "Select Viswalk logs as multipart files.")

    limit = MAX_TOTAL_LOG_BYTES + 64 * 1024  # Multipart headers and small form fields.
    oversized = False

    async def bounded_stream():
        nonlocal oversized
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > limit:
                oversized = True
                # The multipart parser closes partially uploaded temporary files.
                raise MultiPartException("Viswalk log upload is too large.")
            yield chunk

    try:
        form = await MultiPartParser(request.headers, bounded_stream(), max_files=MAX_LOGS,
                                     max_fields=3, max_part_size=1024).parse()
    except MultiPartException as exc:
        raise HTTPException(413 if oversized else 400, exc.message) from exc
    try:
        files = form.getlist("logs")
        if not files or any(not isinstance(file, MultipartFile) for file in files):
            raise HTTPException(400, "Select one or more Viswalk log files.")
        fields = [form.get("token", ""), form.get("encoding", "auto"),
                  form.get("observed_initialization", "unknown")]
        if any(not isinstance(field, str) for field in fields):
            raise HTTPException(400, "Invalid Viswalk import fields.")
        logs = [(file.filename or "", await file.read(MAX_LOG_BYTES + 1)) for file in files]
    finally:
        await form.close()
    return await run_in_threadpool(import_viswalk_logs, *fields, logs)


@app.get("/api/build/latest/download")
def download_latest_inpx() -> FileResponse:
    state = project().store.read()
    result = current_build_result_or_404(state)
    path = Path(result["output_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Build output is missing: {path}")
    source_name = (state.get("upload") or {}).get("original_name", "model.ifc")
    friendly = f"{Path(source_name).stem}_viswalk.inpx"
    return FileResponse(path, media_type="application/octet-stream", filename=friendly)


@app.get("/api/build/latest/report")
def download_latest_build_report() -> FileResponse:
    result = current_build_result_or_404()
    path = Path(result["report_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Build report is missing: {path}")
    return FileResponse(path, media_type="application/json", filename=path.name)


@app.get("/api/build/latest/validation")
def download_latest_validation() -> FileResponse:
    result = current_build_result_or_404()
    path = Path(result["validation_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Validation report is missing: {path}")
    return FileResponse(path, media_type="application/json", filename=path.name)


@app.get("/api/build/latest/log")
def download_latest_build_log() -> FileResponse:
    result = current_build_result_or_404()
    path = Path(result["log_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Build log is missing: {path}")
    return FileResponse(path, media_type="text/plain", filename=path.name)


@app.post("/api/build/latest/open-folder")
def open_latest_build_folder() -> dict[str, Any]:
    result = current_build_result_or_404()
    folder = Path(result["output_path"]).parent
    if os.name != "nt":
        raise HTTPException(status_code=400, detail="เปิดโฟลเดอร์ผลลัพธ์ได้เฉพาะบน Windows")
    try:
        os.startfile(str(folder))  # type: ignore[attr-defined]
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Could not open output folder: {exc}")
    return {"status": "ok", "folder": str(folder)}


@app.get("/api/build-readiness")
def build_readiness() -> dict[str, Any]:
    state = project().store.read()
    analysis = state.get("analysis") or {}
    geometry = state.get("geometry") or {}
    semantic = state.get("semantic") or {}
    overrides = (state.get("selection") or {}).get("overrides", {})

    semantic_file = Path(semantic["path"]) if semantic.get("path") else None
    semantic_ready = (
        semantic.get("status") == "ready" and not semantic.get("stale", False)
        and semantic_file is not None and semantic_file.is_file()
    )

    return {
        "semantic_status": semantic.get("status"),
        "semantic_stale": bool(semantic.get("stale", False)),
        "semantic_export_ready": semantic_ready,
        "current_input_kind": analysis.get("kind"),
        "ifc_audited": analysis.get("kind") == "ifc" and analysis.get("status") == "audited",
        "ifc_3d_loaded": geometry.get("status") == "loaded",
        "manual_overrides": len(overrides),
        "ifc_semantic_mapping_ready": semantic_ready,
        "semantic_summary": semantic.get("summary"),
        # Prerequisites only. Whether a build is allowed is decided by
        # engineering_gate_passed + build preflight at build time.
        "build_prerequisites_found": semantic_ready and engine_path().exists() and base_network_path().exists(),
        "validation_done": (state.get("build") or {}).get("status") in ("validated", "success"),
        "engineering_gate_passed": _gate_passed_quiet(state) if semantic_ready else False,
        "can_build_current_ifc": (semantic_ready and engine_path().exists() and base_network_path().exists()
                                  and _gate_passed_quiet(state)),
        "next_gate": (
            "Validate semantic geometry, then Build Viswalk through Vissim COM."
        ),
    }
