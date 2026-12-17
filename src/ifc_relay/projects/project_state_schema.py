"""Version checks and lossless edit quarantine for the local project state."""
import math
import re
import uuid

from shapely import from_wkb

from ifc_relay.engineering.engineering_edits import AreaPayload, Confirmation, CorridorPayload, EndpointPayload, binding_matches
from ifc_relay.engineering.manual_edits import validate_edit
from ifc_relay.version import PROJECT_STATE_VERSION


LEGACY_STATE_FILENAME = "project_state.json"
PROJECT_STATE_FILENAME = "project_state.a5.json"
_SHA = re.compile("[0-9a-f]{64}")
_EDIT_ID = re.compile("E[1-9][0-9]*")
_PAYLOADS = {"walkable": AreaPayload, "endpoint_bind": EndpointPayload,
             "corridor_set": CorridorPayload, "barrier_projection_clip": AreaPayload}


class ProjectStateError(ValueError):
    """The file cannot safely be loaded by this release."""


def _digest(value):
    return isinstance(value, str) and bool(_SHA.fullmatch(value))


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _level_ref(value):
    return (isinstance(value, list) and len(value) == 2 and _text(value[0])
            and isinstance(value[1], list) and bool(value[1]) and all(_text(guid) for guid in value[1]))


def _engineering_problem(edit):
    kind = edit["kind"]
    if type(edit["schema_version"]) is not int or edit["schema_version"] != 1 or kind not in _PAYLOADS:
        return "unsupported engineering edit type or version"
    if not all(_digest(edit.get(key)) for key in ("issue_id", "target_fingerprint", "authored_ifc_sha256")):
        return "missing or invalid engineering evidence identity"
    if "registered_ifc_sha256" in edit and not _digest(edit["registered_ifc_sha256"]):
        return "invalid registered IFC hash"
    target, confirmation = edit.get("target"), edit.get("confirmation")
    if not isinstance(target, dict) or not isinstance(confirmation, dict):
        return "missing target or confirmation"
    _PAYLOADS[kind].model_validate(edit["payload"])
    Confirmation.model_validate({key: confirmation.get(key) for key in ("actor", "rationale", "evidence_refs")})
    if not _text(confirmation.get("confirmed_at")) or not binding_matches(edit, edit["authored_ifc_sha256"]):
        return "invalid or mismatched engineering confirmation"
    if kind in {"walkable", "barrier_projection_clip"}:
        if not _level_ref(target.get("level_ref")):
            return "invalid level reference"
        if problem := validate_edit({"kind": "walkable", **edit["payload"]}):
            return problem
    if kind == "walkable":
        shape = from_wkb(target["witness"], on_invalid="ignore")
        if shape is None or shape.is_empty or not shape.is_valid or shape.geom_type != "Polygon":
            return "invalid walkable target witness"
    if kind in {"endpoint_bind", "corridor_set"} and not _text(target.get("flight_global_id")):
        return "invalid source flight reference"
    if kind == "endpoint_bind":
        receiving = target.get("receiving")
        if (target.get("end") not in {"start", "end"} or not isinstance(receiving, dict)
                or not _level_ref(receiving.get("level_ref")) or not _digest(receiving.get("surface_geometry"))):
            return "invalid receiving surface reference"
        dependency = receiving.get("dependency")
        if dependency is not None and (not isinstance(dependency, list) or len(dependency) != 2
                or not _text(dependency[0]) or type(dependency[1]) is not int or dependency[1] < 1):
            return "invalid walkable dependency"
    if kind == "corridor_set" and "endpoint_dependencies" in edit:
        pins = edit["endpoint_dependencies"]
        if not isinstance(pins, list) or not all(_text(uid) for uid in pins):
            return "invalid endpoint dependency list"
    if kind == "barrier_projection_clip" and not _text(target.get("barrier_global_id")):
        return "invalid source barrier reference"
    return None


def _normalize_edit(raw, namespace):
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not _EDIT_ID.fullmatch(raw["id"]):
        raise ValueError("invalid edit identifier")
    edit = dict(raw)
    typed = "schema_version" in edit
    if not typed:
        edit.setdefault("shape_type", "polygon")
        edit.setdefault("revision", 1)
        edit.setdefault("uid", uuid.uuid5(uuid.NAMESPACE_URL,
                         f"ifc-relay:{namespace}:{edit['id']}:{edit.get('created_at', '')}").hex)
    if not _text(edit.get("uid")) or type(edit.get("revision")) is not int or edit["revision"] < 1:
        raise ValueError("invalid edit UID or revision")
    if type(edit.get("level_key")) is not int:
        raise ValueError("invalid edit level")
    z = edit.get("level_z")
    if z is not None and (type(z) not in (int, float) or not math.isfinite(z)):
        raise ValueError("invalid edit elevation")
    problem = _engineering_problem(edit) if typed else validate_edit(edit)
    if problem:
        raise ValueError(problem)
    return edit


def normalize_project_state(state):
    if not isinstance(state, dict):
        raise ProjectStateError("Project state must be a JSON object.")
    version = state.get("schema_version")
    if version not in (None, "0.6", PROJECT_STATE_VERSION):
        raise ProjectStateError(f"Unsupported project-state version {version!r}. Use a compatible IFC Relay release.")
    if version is None and not any(key in state for key in ("upload", "manual_edits", "semantic")):
        return state
    state = {**state, "schema_version": PROJECT_STATE_VERSION}
    upload = state.get("upload") or {}
    if not isinstance(upload, dict):
        raise ProjectStateError("Invalid project upload reference.")
    namespace = upload.get("sha256") or "legacy"
    active, ids, uids = [], set(), set()
    inactive = state.get("inactive_manual_edits")
    if inactive is None:
        inactive = []
    if not isinstance(inactive, list):
        raise ProjectStateError("Invalid inactive edit list.")
    inactive = list(inactive)
    raws = state.get("manual_edits")
    if raws is None:
        raws = []
    if not isinstance(raws, list):
        raise ProjectStateError("Invalid project edit list.")
    for raw in raws:
        try:
            edit = _normalize_edit(raw, namespace)
            if edit["id"] in ids or edit["uid"] in uids:
                raise ValueError("duplicate edit ID or UID")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            inactive.append({"record": raw, "reason": str(exc)})
            continue
        active.append(edit)
        ids.add(edit["id"])
        uids.add(edit["uid"])
    state["manual_edits"] = active
    if inactive:
        state["inactive_manual_edits"] = inactive
    if len(active) != len(raws) and state.get("semantic"):
        state["semantic"] = {**state["semantic"], "stale": True}
    return state
