"""Evidence-bound extensions of the existing project plan edits."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from shapely import from_wkb, normalize, to_wkb
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree

from ifc_relay.engineering.connectivity_service import walking_blockers
from ifc_relay.engineering.manual_edits import apply_manual_edits, polygon_fingerprint, validate_edit

AREA_EPS = 1e-8
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class StrictRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AreaPayload(StrictRecord):
    polygon: list[list[float]] = Field(min_length=3, max_length=200)
    shape_type: Literal["rectangle", "polygon"]


class Confirmation(StrictRecord):
    actor: Text
    rationale: Text
    evidence_refs: list[Text] = Field(min_length=1, max_length=20)


class EditContext(StrictRecord):
    expected_generation: Text
    expected_source_sha256: Digest
    target_fingerprint: Digest
    confirmation: Confirmation


class EngineeringEditCreate(EditContext):
    schema_version: Literal[1]
    kind: Literal["walkable"]
    request_id: Text
    issue_id: Digest
    payload: AreaPayload


class EndpointPayload(StrictRecord):
    receiving_surface_id: Digest


class EndpointBindCreate(EditContext):
    schema_version: Literal[1]
    kind: Literal["endpoint_bind"]
    request_id: Text
    issue_id: Digest
    payload: EndpointPayload


class CorridorPayload(StrictRecord):
    intervals_m: list[tuple[Annotated[float, Field(strict=True, allow_inf_nan=False)],
                            Annotated[float, Field(strict=True, allow_inf_nan=False)]]] = Field(min_length=1, max_length=20)


class CorridorSetCreate(EditContext):
    schema_version: Literal[1]
    kind: Literal["corridor_set"]
    request_id: Text
    issue_id: Digest
    payload: CorridorPayload


class BarrierClipCreate(EditContext):
    schema_version: Literal[1]
    kind: Literal["barrier_projection_clip"]
    request_id: Text
    issue_id: Digest
    payload: AreaPayload


EngineeringCreate = EngineeringEditCreate | EndpointBindCreate | CorridorSetCreate | BarrierClipCreate


def is_engineering(edit: dict[str, Any]) -> bool:
    return "schema_version" in edit


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def geometry_signature(geometry) -> str:
    return to_wkb(normalize(geometry), hex=True, byte_order=1, output_dimension=2)


def _binding(edit: dict[str, Any]) -> str:
    return digest([edit["schema_version"], edit["kind"], edit["issue_id"], edit["target"],
                   edit["authored_ifc_sha256"], edit["target_fingerprint"], edit["payload"]])


def bind_confirmation(edit: dict[str, Any], confirmation: Confirmation) -> dict[str, Any]:
    return {**confirmation.model_dump(), "confirmed_at": datetime.now(timezone.utc).isoformat(),
            "binding_sha256": _binding(edit)}


def binding_matches(edit: dict[str, Any], source_sha256: str | None) -> bool:
    return bool(source_sha256 and source_sha256 in (edit["authored_ifc_sha256"], edit.get("registered_ifc_sha256"))
                and _binding(edit) == edit["confirmation"].get("binding_sha256"))


def edit_problem(payload: dict[str, Any], target: dict[str, Any]) -> str | None:
    problem = validate_edit({"kind": "walkable", **payload})
    if problem:
        return problem
    # This matches the five-decimal polygon emitted by the shared plan editor.
    shape = Polygon([[round(x, 5), round(y, 5)] for x, y in payload["polygon"]])
    if not shape.is_valid or shape.area < 0.01:
        return "Polygon collapses at semantic precision."
    if shape.intersection(from_wkb(target["witness"])).area <= AREA_EPS:
        return "Draw the correction so it overlaps the affected walking zone."
    return None


def edits_conflict(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return left["issue_id"] == right["issue_id"] or (
        left["kind"] == right["kind"] == "walkable"
        and left["target"]["level_ref"] == right["target"]["level_ref"]
        and (left["target"]["witness"] == right["target"]["witness"]
             or Polygon(left["payload"]["polygon"]).intersection(Polygon(right["payload"]["polygon"])).area > AREA_EPS)
    )


class AreaEvidence:
    """Capture pre-correction evidence and resolve it independently of output keys."""

    def __init__(self, levels, areas, walls, columns, obstacles, anchors, defaults):
        self.levels = {level["key"]: level for level in levels}
        self.areas = defaultdict(list)
        self.features = defaultdict(list)
        self.barriers = {"walls": walls, "columns": columns, "obstacles": obstacles, "defaults": defaults}
        self.refs = {}
        self.signatures = {}
        for area in areas:
            self.areas[area["level_key"]].append(area)
        for collection in (walls, columns, obstacles, anchors):
            for item in collection:
                self.features[item["level_key"]].append(item)
        for key, level in self.levels.items():
            if level.get("generated"):
                refs = sorted({guid for area in self.areas[key] for guid in area.get("ifc_source_global_ids", [])})
                if refs:
                    self.refs[key] = [level.get("generated_from", "landing"), refs]
            elif level.get("ifc_global_id"):
                self.refs[key] = ["storey", [level["ifc_global_id"]]]
        self.ref_counts = Counter(digest(ref) for ref in self.refs.values())

    def stable_level_ref(self, key):
        ref = self.refs.get(key)
        return ref if ref is not None and self.ref_counts[digest(ref)] == 1 else None

    def fingerprint(self, key, target):
        if key not in self.signatures:
            parts = []
            for item in self.areas[key] + self.features[key]:
                shape = polygon_fingerprint(item.get("polygon"))
                if shape is None and item.get("start") is not None and item.get("end") is not None:
                    shape = digest(sorted([item["start"], item["end"]]))
                parts.append(digest([shape, item.get("type"), item.get("ifc_global_id"),
                                     sorted(item.get("ifc_source_global_ids", [])), item.get("manual_edit_id"),
                                     item.get("height"), item.get("z_offset")]))
            self.signatures[key] = digest([self.levels[key]["z"], sorted(parts)])
        return digest([target, self.signatures[key]])

    def issues(self, zones):
        """Report current isolated source zones, including ambiguous locate-only rows."""
        reached = defaultdict(list)
        for key, zone, reachable in zones:
            if reachable:
                reached[key].append(zone)
        rows = []
        indexed = {}
        for key, zone, reachable in zones:
            if reachable:
                continue
            if key not in indexed:
                sources = [(Polygon(area["polygon"]), area["ifc_source_global_ids"]) for area in self.areas[key]
                           if area.get("ifc_source_global_ids")]
                indexed[key] = (STRtree([shape for shape, _ in sources]), sources)
            tree, sources = indexed[key]
            hits = [sources[i] for i in tree.query(zone, predicate="intersects")]
            source_ids = sorted({guid for shape, guids in hits if zone.intersection(shape).area > AREA_EPS
                                 for guid in guids})
            ref = self.refs.get(key)
            # Remember the receiving network so an addition cannot "resolve" a
            # zone by growing it enough to become the new largest network.
            reference = min(reached[key], key=lambda floor: (floor.distance(zone), *floor.bounds), default=None)
            point = reference.representative_point() if reference is not None else None
            target = {"level_ref": ref, "source_global_ids": source_ids, "witness": geometry_signature(zone),
                      "reference_point": [point.x, point.y] if point is not None else None}
            center = zone.representative_point()
            legacy_id = digest(["isolated_zone", ref, source_ids])
            issue_id = digest(["isolated_zone", ref, source_ids, target["witness"]])
            rows.append({"id": issue_id, "legacy_id": legacy_id, "kind": "isolated_zone", "target": target,
                         "target_fingerprint": self.fingerprint(key, target) if ref else None,
                         "level_key": key, "point": [center.x, center.y], "area_m2": round(zone.area, 2),
                         "editable": bool(source_ids and ref and self.ref_counts[digest(ref)] == 1
                                          and point is not None)})
        counts = Counter(row["id"] for row in rows)
        for row in rows:
            row["editable"] = row["editable"] and counts[row["id"]] == 1
        return sorted(rows, key=lambda row: (row["id"], row["point"]))

    def apply(self, edits, source_sha256, *, areas, warnings):
        outcomes, ready = {}, []
        keys_by_ref = {digest(ref): key for key, ref in self.refs.items()
                       if self.ref_counts[digest(ref)] == 1}
        for edit in sorted(edits, key=lambda item: (item.get("issue_id", ""), item["uid"])):
            outcome = {"revision": edit["revision"], "state": "stale", "issue_state": "unverified"}
            outcomes[edit["uid"]] = outcome
            if edit["schema_version"] != 1 or edit.get("kind") != "walkable":
                outcome["detail"] = "Unsupported engineering edit."
                continue
            key = keys_by_ref.get(digest(edit["target"]["level_ref"]))
            outcome["level_key"] = key
            if (key is None or not binding_matches(edit, source_sha256)
                    or self.fingerprint(key, edit["target"]) != edit["target_fingerprint"]):
                outcome["detail"] = "IFC registration or target evidence changed. Review the correction."
                continue
            problem = edit_problem(edit["payload"], edit["target"])
            if problem:
                outcome["detail"] = problem
                continue
            ready.append((edit, outcome, key))

        floors = {}
        blockers = walking_blockers(self.barriers) if ready else {}
        for edit, outcome, key in ready:
            if any(edit["uid"] != other["uid"] and edits_conflict(edit, other) for other, _, _ in ready):
                outcome.update(state="conflict", detail="Another correction owns or overlaps this target.")
                continue
            if key not in floors:
                floors[key] = unary_union([Polygon(item["polygon"]) for item in self.areas[key]]
                                          + blockers.get(key, []))
            shape = Polygon([[round(x, 5), round(y, 5)] for x, y in edit["payload"]["polygon"]])
            if shape.difference(floors[key]).area <= AREA_EPS:
                outcome.update(state="no_effect", detail="The correction adds no free walking area.")
                continue
            apply_manual_edits([{"id": edit["id"], "kind": "walkable", "level_key": key, **edit["payload"]}],
                               areas=areas, walls=[], obstacles=[], level_z={key: self.levels[key]["z"]},
                               warnings=warnings)
            areas[-1].update(engineering_edit_uid=edit["uid"], engineering_edit_revision=edit["revision"])
            outcome["state"] = "applied"
        return outcomes


def update_issue_outcomes(edits, outcomes, zones):
    reached = defaultdict(list)
    for level, zone, reachable in zones:
        if reachable:
            reached[level].append(zone)
    reachable_by_level = {key: unary_union(parts) for key, parts in reached.items()}
    for edit in edits:
        outcome = outcomes[edit["uid"]]
        if outcome["state"] not in {"applied", "no_effect"}:
            continue
        witness = from_wkb(edit["target"]["witness"])
        reachable = reachable_by_level.get(outcome["level_key"])
        reference = edit["target"].get("reference_point")
        outcome["issue_state"] = ("resolved" if reachable is not None and reference
                                  and reachable.covers(Point(reference))
                                  and witness.difference(reachable).area <= AREA_EPS else "open")
