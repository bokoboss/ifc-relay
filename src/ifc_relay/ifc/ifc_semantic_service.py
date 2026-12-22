from __future__ import annotations

from ifc_relay.version import ENGINE_CONTRACT, SEMANTIC_SCHEMA_VERSION

import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from shapely.geometry import Polygon, mapping
from shapely.errors import GEOSException
from shapely.ops import unary_union

from ifc_relay.ifc.ifc_service import (
    _imports,
    entity_name,
    global_id,
    is_a,
    recommendation,
    resolve_storey,
    storey_lookup,
)
from ifc_relay.ifc.ifc_vertical_service import (
    INTERMEDIATE_LANDING_THRESHOLD,
    LANDING_LEVEL_KEY_START,
    PHYSICAL_LEVEL_TOLERANCE,
    assign_landing_levels,
    build_vertical_connections,
    children_map,
    collect_vertical_units,
)


# Storey elevation vs. floor-slab top difference that is reported as a datum warning.
STOREY_DATUM_WARNING = 0.05
# Non-landing floor slabs within this distance of the storey floor are merged into
# it with a warning (steps, sunken wet areas, finishes). Further away they are left
# out of the walkable floor until the engineer includes them (sunscreens, canopies,
# mezzanines) - IFC predefined type FLOOR alone is not proof that a slab is walkable.
OFF_LEVEL_MERGE_MAX = 0.40
# Base elevations corroborate an independently modeled floor plane.
FLOOR_BASE_MATCH_TOLERANCE_M = 0.001
# Interior rings of merged floor regions smaller than this are slab-joint
# precision gaps, not pedestrian-relevant voids; no void mask is generated.
MIN_VOID_MASK_AREA = 0.05

# Moved helpers, re-exported: other modules and tests import them from here.
from ifc_relay.ifc.semantic_geometry import (  # noqa: E402,F401
    EPS, WALKABLE_GAP_CLOSE, _farthest_pair, area_weighted_median, hole_polygons, largest_polygon,
    merge_walkable_components, mesh_bounds, mesh_footprint, polygon_components, polygon_points,
    precision_clean_polygon, split_out_holes,
)
from ifc_relay.ifc.semantic_obstacles import (  # noqa: E402,F401
    PLATE_MAX_BOTTOM, PLATE_MIN_TOP, build_columns_and_obstacles, merge_stacked_panels,
)
from ifc_relay.ifc.semantic_walls import (  # noqa: E402,F401
    PASSAGE_MAX_SILL, PASSAGE_MIN_HEIGHT, PASSAGE_MIN_WIDTH, STOREY_CONTINUATION_MIN, WALL_POLYGON_SOLIDITY,
    _door_relationships, _filled_opening_ids, _opening_shape, _opening_shape_polygon, axis_from_footprint,
    classify_unfilled_opening, opening_at_walking_height, project_point_to_axis, replicate_across_storeys,
    split_wall_axis, wall_footprint_solidity, wall_storey_bands,
)


# Default first keys per engine-facing collection. They are kept whenever the
# collection fits below the next default, so small models keep their keys.
# Applied by the Geometry Engine to any wall, column or obstacle that has no own
# height / z_offset; the connectivity diagnostic reads the same values.
MODEL_DEFAULTS: dict[str, float | int] = {
    "wall_height": 3.0,
    "column_height": 3.0,
    "obstacle_height": 1.2,
    "z_offset": 0.0,
    "level_key": 1,
}

DEFAULT_KEY_STARTS: tuple[tuple[str, int], ...] = (
    ("areas", 1001),
    ("walls", 1101),
    ("columns", 1301),
    ("obstacles", 1401),
    ("vertical_connections", 2001),
)
KEY_BLOCK = 1000


def assign_key_ranges(collections: dict[str, list[dict[str, Any]]]) -> dict[str, list[int]]:
    """Give every engine object a key that is unique across all collections.

    v0.4.1a used fixed starts (areas 1001, walls 1101, columns 1301,
    obstacles 1401, vertical 2001), so >100 areas or >200 wall segments
    overlapped the next range. Each collection now starts at its default when
    that is free, otherwise at the next free block of 1000 (x001). Order inside
    each collection is preserved. Returns ``{name: [first, last]}``.
    """
    ranges: dict[str, list[int]] = {}
    next_free = 0
    for name, default in DEFAULT_KEY_STARTS:
        items = collections.get(name) or []
        start = default
        if start < next_free:
            start = ((next_free - 1) // KEY_BLOCK + 1) * KEY_BLOCK + 1
        for i, item in enumerate(items):
            item["key"] = start + i
        if items:
            ranges[name] = [start, start + len(items) - 1]
            next_free = start + len(items)
        else:
            next_free = max(next_free, start)
    return ranges


def effective_status(entity: Any, overrides: dict[str, str]) -> str:
    guid = global_id(entity)
    if guid and guid in overrides:
        return overrides[guid]
    return recommendation(entity)[0]


def _roof_child_ids(model: Any) -> set[int]:
    ids: set[int] = set()
    for rel in model.by_type("IfcRelAggregates"):
        parent = getattr(rel, "RelatingObject", None)
        if parent is None or not is_a(parent, "IfcRoof"):
            continue
        for child in getattr(rel, "RelatedObjects", None) or []:
            try:
                ids.add(int(child.id()))
            except Exception:
                pass
    return ids


def _parent_map(model: Any) -> dict[int, Any]:
    result: dict[int, Any] = {}
    for rel in model.by_type("IfcRelAggregates"):
        parent = getattr(rel, "RelatingObject", None)
        for child in getattr(rel, "RelatedObjects", None) or []:
            try:
                result[int(child.id())] = parent
            except Exception:
                pass
    return result


def _mesh_item_map(geometry_payload: dict[str, Any]) -> dict[int, dict[str, Any]]:
    return {
        int(item["entity_id"]): item
        for item in geometry_payload.get("elements", [])
        if item.get("entity_id") is not None
    }


def trim_ramp_end_overlaps(vertical_connections: list[dict[str, Any]],
                           areas: list[dict[str, Any]], obstacles: list[dict[str, Any]] | None = None,
                           overlap: float = 0.10) -> int:
    """Extend a ramp beyond its true flight only at ends whose level area does not
    already lie under that end.

    The Engine needs each ramp end to overlap its level's walkable area. A flight
    starting on a floor already overlaps it (the floor continues under the stair);
    only an end meeting a slab edge (top of the stair, landing edge) needs the
    extension. Extending both ends made the Vissim run 0.20 m longer than the IFC
    flight. Returns the number of ends no longer extended.
    """
    from shapely.geometry import Polygon as _P

    by_level: dict[int, Any] = {}
    for a in areas:
        poly = _P(a["polygon"])
        by_level[int(a["level_key"])] = unary_union([by_level[int(a["level_key"])], poly]) \
            if int(a["level_key"]) in by_level else poly
    # Areas are exported without holes; floor openings (stair wells) are blocked by
    # generated void-mask obstacles instead, so they do not count as floor here.
    for o in obstacles or []:
        if o.get("type") == "walkable_void_mask" and int(o["level_key"]) in by_level and o.get("polygon"):
            by_level[int(o["level_key"])] = by_level[int(o["level_key"])].difference(_P(o["polygon"]))
    trimmed = 0
    for vc in vertical_connections:
        be, te = vc.get("bottom_edge"), vc.get("top_edge")
        if not be or not te or vc.get("polygon_order") != "bottom_edge_first":
            continue
        bc = ((be[0][0] + be[1][0]) / 2, (be[0][1] + be[1][1]) / 2)
        tc = ((te[0][0] + te[1][0]) / 2, (te[0][1] + te[1][1]) / 2)
        length = math.dist(bc, tc)
        if length <= 1e-6:
            continue
        ux, uy = (tc[0] - bc[0]) / length, (tc[1] - bc[1]) / length
        depth = min(overlap, length / 4)

        def covered(edge, sign, level):
            area = by_level.get(int(level))
            if area is None:
                return False
            a, b = edge
            strip = _P([a, b, (b[0] + sign * ux * depth, b[1] + sign * uy * depth),
                        (a[0] + sign * ux * depth, a[1] + sign * uy * depth)])
            return strip.area > 0 and strip.intersection(area).area >= 0.9 * strip.area

        ob = 0.0 if covered(be, +1, vc["start_level"]) else overlap
        ot = 0.0 if covered(te, -1, vc["end_level"]) else overlap
        trimmed += (ob == 0.0) + (ot == 0.0)
        vc["polygon"] = [
            [round(be[0][0] - ux * ob, 5), round(be[0][1] - uy * ob, 5)],
            [round(be[1][0] - ux * ob, 5), round(be[1][1] - uy * ob, 5)],
            [round(te[0][0] + ux * ot, 5), round(te[0][1] + uy * ot, 5)],
            [round(te[1][0] + ux * ot, 5), round(te[1][1] + uy * ot, 5)],
        ]
        vc["end_overlap"] = {"bottom": ob, "top": ot}
    return trimmed


def finalize_landing_ledger(entries: list[dict[str, Any]], candidates: list[dict[str, Any]],
                            areas: list[dict[str, Any]], obstacles: list[dict[str, Any]],
                            levels: list[dict[str, Any]]) -> None:
    """Reconcile source components against final, keyed output geometry, including voids."""
    candidates_by_id = {int(c["slab"].id()): c for c in candidates}
    levels_by_key = {int(lv["key"]): lv for lv in levels}
    masks: dict[int, list[Any]] = defaultdict(list)
    for obs in obstacles:
        if obs.get("type") == "walkable_void_mask":
            masks[int(obs["level_key"])].append(Polygon(obs["polygon"]))
    for entry in entries:
        entry["output_area_keys"] = []
        entry["components"] = []
        if entry["outcome"] == "excluded":
            continue
        cand = candidates_by_id.get(entry["source_entity_id"])
        key = cand.get("assigned_level_key") if cand else None
        if key is None:
            continue
        entry["assigned_level_key"] = key
        entry["assigned_z"] = float(levels_by_key[key]["z"])
        entry["delta_z"] = round(entry["assigned_z"] - entry["source_z"], 6)
        outputs = [(a, Polygon(a["polygon"])) for a in areas
                   if int(a["level_key"]) == key
                   and entry["source_entity_id"] in a.get("ifc_source_entity_ids", [])]
        void = unary_union(masks.get(key, []))
        for index, source in enumerate(cand["components"]):
            mappings = [{"area_key": a["key"], "level_key": key,
                         "intersection_area_m2": round(p.difference(void).intersection(source).area, 8)}
                        for a, p in outputs if p.difference(void).intersection(source).area > EPS]
            output = unary_union([p for a, p in outputs if any(m["area_key"] == a["key"] for m in mappings)])
            output = output.difference(void)
            covered = bool(mappings) and source.difference(output.buffer(1e-5)).area <= EPS
            entry["components"].append({"index": index, "source_polygon": polygon_points(source),
                                        "source_holes": [polygon_points(h) for h in hole_polygons(source)],
                                        "source_area_m2": round(source.area, 8), "covered": covered,
                                        "coverage_ratio": round(source.intersection(output).area / source.area, 8),
                                        "output_mapping": mappings})
        entry["output_area_keys"] = sorted({m["area_key"] for c in entry["components"] for m in c["output_mapping"]})
        if not all(c["covered"] for c in entry["components"]):
            entry.update(outcome="unresolved", reason="source_component_not_covered")
        elif abs(entry["delta_z"]) > PHYSICAL_LEVEL_TOLERANCE:
            entry.update(outcome="unresolved", reason="output_level_height_mismatch")
        else:
            entry.update(outcome="represented" if levels_by_key[key].get("generated")
                         else "contributed_to_existing_area", reason="source_geometry_covered")


def build_semantic_model(
    path: Path,
    geometry_payload: dict[str, Any],
    selection_overrides: dict[str, str] | None = None,
    manual_edits: list[dict[str, Any]] | None = None,
    *,
    source_sha256: str | None = None,
) -> dict[str, Any]:
    """Convert reviewed IFC geometry to Geometry Engine v0.3 input.

    The converter is intentionally deterministic. AI/review decides inclusion,
    while this function performs geometry conversion and validation-oriented
    simplification.
    """
    selection_overrides = dict(selection_overrides or {})
    ifcopenshell, util_element, util_unit = _imports()
    from ifc_relay.ifc.ifc_floor_profiles import FloorProfileError, recover_floor_profile

    model = ifcopenshell.open(str(path))
    unit_scale = float(util_unit.calculate_unit_scale(model))
    lookup = storey_lookup(model)
    mesh_by_id = _mesh_item_map(geometry_payload)
    roof_children = _roof_child_ids(model)
    parent_lookup = _parent_map(model)

    warnings: list[str] = []
    excluded_detail: list[dict[str, Any]] = []

    # ---------------------------------------------------------
    # Levels
    # ---------------------------------------------------------
    storeys = list(model.by_type("IfcBuildingStorey"))
    storeys.sort(
        key=lambda x: float(getattr(x, "Elevation", 0.0) or 0.0)
    )

    levels: list[dict[str, Any]] = []
    level_key_by_storey_id: dict[int, int] = {}
    level_z_by_key: dict[int, float] = {}

    for idx, storey in enumerate(storeys, start=1):
        elevation = float(getattr(storey, "Elevation", 0.0) or 0.0) * unit_scale
        level_key_by_storey_id[int(storey.id())] = idx
        level_z_by_key[idx] = elevation
        levels.append(
            {
                "key": idx,
                "name": entity_name(storey, f"Level {idx}"),
                "z": round(elevation, 6),
                "ifc_global_id": global_id(storey),
                "ifc_entity_id": int(storey.id()),
            }
        )

    level_name_by_key = {int(level["key"]): str(level["name"]) for level in levels}

    def resolve_level_key(entity: Any) -> int | None:
        storey = resolve_storey(entity, lookup, util_element)
        if storey is None:
            return None
        return level_key_by_storey_id.get(int(storey.id()))

    # ---------------------------------------------------------
    # Door openings and host-wall relationships
    # ---------------------------------------------------------
    door_to_opening, opening_to_host = _door_relationships(model)
    openings_by_wall_id: dict[int, list[dict[str, Any]]] = {}
    included_door_count = 0
    door_openings_applied = 0

    # Machine-readable findings for the checklist (ARCH-01): code + object ids +
    # metrics. The English warnings stay for people; nothing parses them.
    diagnostics: list[dict[str, Any]] = []

    def diag(code: str, ids: list[str] | None = None, **metrics: Any) -> None:
        diagnostics.append({"code": code, "ids": [str(i) for i in (ids or []) if i], **metrics})

    for door in model.by_type("IfcDoor"):
        if effective_status(door, selection_overrides) != "include":
            continue
        included_door_count += 1
        opening = door_to_opening.get(int(door.id()))
        if opening is None:
            warnings.append(
                f"Door {global_id(door) or door.id()} is included but has no IfcRelFillsElement opening relationship."
            )
            diag("door_not_converted", [global_id(door) or str(door.id())], reason="no_opening_relationship")
            continue
        host = opening_to_host.get(int(opening.id()))
        if host is None or not is_a(host, "IfcWall"):
            warnings.append(
                f"Door {global_id(door) or door.id()} opening is not hosted by an IfcWall."
            )
            diag("door_not_converted", [global_id(door) or str(door.id())], reason="host_not_wall")
            continue

        opening_shape = _opening_shape(model, opening)
        opening_poly = opening_shape[0] if opening_shape else None
        door_mesh = mesh_by_id.get(int(door.id()))
        if opening_shape:
            door_z = (opening_shape[1], opening_shape[2])
        elif door_mesh is not None:
            _dmin, _dmax = mesh_bounds(door_mesh)
            door_z = (_dmin[2], _dmax[2])
        else:
            door_z = (None, None)

        if opening_poly is not None:
            center = [float(opening_poly.centroid.x), float(opening_poly.centroid.y)]
            open_axis = axis_from_footprint(opening_poly)
            inferred_width = max(open_axis["length"], open_axis["thickness"])
        elif door_mesh is not None:
            bbmin, bbmax = mesh_bounds(door_mesh)
            center = [(bbmin[0] + bbmax[0]) / 2.0, (bbmin[1] + bbmax[1]) / 2.0]
            inferred_width = max(bbmax[0] - bbmin[0], bbmax[1] - bbmin[1])
        else:
            warnings.append(
                f"Door {global_id(door) or door.id()} has no usable opening or mesh geometry."
            )
            diag("door_not_converted", [global_id(door) or str(door.id())], reason="no_geometry")
            continue

        overall_width = getattr(door, "OverallWidth", None)
        if overall_width is not None:
            width = float(overall_width) * unit_scale
        else:
            width = float(inferred_width)

        if width <= 0.05:
            warnings.append(
                f"Door {global_id(door) or door.id()} has suspicious width {width:.3f} m; using inferred opening width."
            )
            width = float(inferred_width)

        openings_by_wall_id.setdefault(int(host.id()), []).append(
            {
                "name": entity_name(door, f"Door {door.id()}"),
                "door_global_id": global_id(door),
                "door_entity_id": int(door.id()),
                "opening_global_id": global_id(opening),
                "opening_entity_id": int(opening.id()),
                "center": center,
                "width": width,
                "polygon": opening_poly,
                "z_min": door_z[0],
                "z_max": door_z[1],
            }
        )

    # ---------------------------------------------------------
    # Wall openings without a door (IfcOpeningElement with no fill)
    # Never opened automatically: the engineer includes the opening by its
    # GlobalId. Openings that look walkable are reported for review.
    # ---------------------------------------------------------
    filled_ids = _filled_opening_ids(model)
    opening_candidates: list[dict[str, Any]] = []
    unfilled_applied = 0

    for rel in model.by_type("IfcRelVoidsElement"):
        host = getattr(rel, "RelatingBuildingElement", None)
        opening = getattr(rel, "RelatedOpeningElement", None)
        if host is None or opening is None or not is_a(host, "IfcWall"):
            continue
        if int(opening.id()) in filled_ids:
            continue
        if effective_status(host, selection_overrides) != "include":
            continue

        opening_guid = global_id(opening)
        decision = selection_overrides.get(opening_guid) if opening_guid else None
        host_mesh = mesh_by_id.get(int(host.id()))
        shape = _opening_shape(model, opening)
        if shape is None or host_mesh is None:
            warnings.append(
                f"Wall opening {opening_guid or opening.id()} without a door has no usable geometry; it stays closed."
            )
            continue

        opening_poly, z_min, z_max = shape
        wall_min, _ = mesh_bounds(host_mesh)
        open_axis = axis_from_footprint(opening_poly)
        width = float(open_axis["length"])
        height = float(z_max - z_min)
        sill = float(z_min - wall_min[2])
        classification = classify_unfilled_opening(width, height, sill)
        applied = decision == "include"

        opening_candidates.append({
            "global_id": opening_guid,
            "name": entity_name(opening, ""),
            "host_wall_global_id": global_id(host),
            "host_wall_name": entity_name(host, ""),
            "level_key": resolve_level_key(host),
            "width": round(width, 3),
            "height": round(height, 3),
            "sill": round(sill, 3),
            "classification": classification,
            "decision": decision or "auto",
            "applied": applied,
        })

        if applied:
            unfilled_applied += 1
            openings_by_wall_id.setdefault(int(host.id()), []).append(
                {
                    "name": entity_name(opening, f"Opening {opening.id()}"),
                    "door_global_id": None,
                    "door_entity_id": None,
                    "opening_global_id": opening_guid,
                    "opening_entity_id": int(opening.id()),
                    "center": [float(opening_poly.centroid.x), float(opening_poly.centroid.y)],
                    "width": width,
                    "polygon": opening_poly,
                    "unfilled": True,
                    "z_min": z_min,
                    "z_max": z_max,
                }
            )

    pending_passages = [
        c for c in opening_candidates
        if c["classification"] == "passage_candidate" and c["decision"] == "auto"
    ]
    if pending_passages:
        warnings.append(
            f"{len(pending_passages)} wall opening(s) without a door look walkable (sill <= {PASSAGE_MAX_SILL:.2f} m, "
            f"height >= {PASSAGE_MIN_HEIGHT:.2f} m, width >= {PASSAGE_MIN_WIDTH:.2f} m) but are kept closed. "
            "Review them under Opening candidates and include the ones that are real passages."
        )

    # ---------------------------------------------------------
    # Walkable surfaces from selected floor slabs
    # v0.4.1 consolidates many structural slab panels per storey before
    # creating Viswalk Areas. Interior rings become generated low-height
    # obstacles because Vissim Areas cannot contain enclaves/holes.
    # ---------------------------------------------------------
    areas: list[dict[str, Any]] = []
    area_key = 1001
    walkable_components_by_level: dict[int, list[Polygon]] = defaultdict(list)
    walkable_source_ids_by_level: dict[int, list[int]] = defaultdict(list)
    walkable_source_guids_by_level: dict[int, list[str]] = defaultdict(list)
    walkable_source_slab_count = 0

    # Pass 1: collect every included slab with its footprint and walking height.
    slab_candidates: list[dict[str, Any]] = []
    landing_ledger: list[dict[str, Any]] = []
    recovered_ids: set[int] = set()
    floor_profile_recoveries: list[dict[str, Any]] = []

    for slab in model.by_type("IfcSlab"):
        guid = global_id(slab)
        manual = selection_overrides.get(guid) if guid else None
        status = effective_status(slab, selection_overrides)
        predefined = str(getattr(slab, "PredefinedType", "") or "").upper()
        is_roof_child = int(slab.id()) in roof_children
        parent = parent_lookup.get(int(slab.id()))
        is_landing = predefined == "LANDING" or (
            parent is not None and (is_a(parent, "IfcStair") or is_a(parent, "IfcRamp")))

        if manual is None and is_roof_child:
            status = "exclude"
        elif manual is None and predefined not in {"FLOOR", "LANDING"}:
            # BASESLAB is intentionally review-only by default in Large Model Mode.
            status = "review"

        entry = None
        if is_landing:
            entry = {"source_global_id": guid, "source_entity_id": int(slab.id()),
                     "ifc_parent_global_id": global_id(parent) if parent is not None else None,
                     "source_geometry": {"entity_id": int(slab.id()),
                                         "source_sha256": geometry_payload.get("source_sha256"),
                                         "extractor": geometry_payload.get("extractor"),
                                         "coordinate_frame": "world_metres"},
                     "evidence_status": "Detected from IFC", "selection_status": status,
                     "outcome": "excluded" if status == "exclude" else "unresolved",
                     "reason": "explicit_exclude" if manual == "exclude" else
                               "selection_excluded" if status == "exclude" else
                               "selection_review" if status == "review" else "missing_mesh",
                     "source_z": float(mesh_bounds(mesh_by_id[int(slab.id())])[1][2])
                                 if int(slab.id()) in mesh_by_id else None,
                     "source_storey_level_key": resolve_level_key(slab)}
            landing_ledger.append(entry)

        if status != "include":
            excluded_detail.append({
                "global_id": guid,
                "ifc_type": str(slab.is_a()),
                "reason": f"slab type {predefined or 'UNDEFINED'} or selection status",
            })
            continue

        mesh = mesh_by_id.get(int(slab.id()))
        components = polygon_components(mesh_footprint(mesh.get("vertices", []), mesh.get("indices", []))) if mesh else []
        level_key = resolve_level_key(slab)
        recovery = None
        if not components:
            try:
                recovered = recover_floor_profile(slab, unit_scale)
            except (FloorProfileError, AttributeError, TypeError, ValueError, RuntimeError, GEOSException) as exc:
                reason = str(exc) if isinstance(exc, FloorProfileError) else "invalid_source_profile"
                diag("floor_profile_recovery_failed", [guid or str(slab.id())], reason=reason)
                if entry is not None and mesh:
                    entry["reason"] = "invalid_footprint"
                issue = "has no cached mesh" if mesh is None else "produced no valid 2D footprint"
                warnings.append(f"Included slab {guid or slab.id()} {issue}. Profile recovery: {reason}.")
                continue
            components, bottom_z, top_z, max_join = recovered
            recovered_ids.add(int(slab.id()))
            recovery = {"source_global_id": guid, "source_entity_id": int(slab.id()),
                        "source_storey_level_key": level_key, "bottom_z": round(bottom_z, 6),
                        "top_z": round(top_z, 6), "max_profile_join_m": round(max_join, 9),
                        "geometry": mapping(unary_union(components))}
            floor_profile_recoveries.append(recovery)
            if entry is not None:
                entry["source_geometry"]["method"] = "swept_profile"
        else:
            bbmin, bbmax = mesh_bounds(mesh)
            bottom_z, top_z = bbmin[2], bbmax[2]

        if entry is not None:
            entry.update(source_z=float(top_z), reason="awaiting_area_mapping")
        slab_candidates.append({
            "slab": slab,
            "guid": guid,
            "level_key": level_key,
            "components": components,
            "top_z": float(top_z),
            "bottom_z": float(bottom_z),
            "parent_guid": global_id(parent) if parent is not None else None,
            "is_landing": is_landing,
            "recovery": recovery,
        })

    failed_ids = []
    for failure in geometry_payload.get("mesh_failures") or []:
        shape_id = failure.get("shape_id")
        try:
            if int(shape_id) in recovered_ids:
                continue
            failed_ids.append(global_id(model.by_id(int(shape_id))) or str(shape_id))
        except (TypeError, ValueError, RuntimeError):
            failed_ids.append(str(shape_id))
    if failed_ids:
        warnings.append(f"{len(failed_ids)} element(s) could not be tessellated by IfcOpenShell and are missing from this model.")
        diag("mesh_failed", failed_ids, count=len(failed_ids))

    # Walking datum per storey: footprint-area-weighted median top of included
    # non-landing slabs. Weighting by area keeps many small FLOOR-typed pieces
    # (sunscreens, louvres, sunken wet areas) from outvoting the main floor plate.
    # Storey Elevation stays the output level z (regression-stable); the datum
    # is used to classify landings and to snap stair ends.
    floor_tops_by_level: dict[int, list[tuple[float, float]]] = defaultdict(list)
    unfiltered_tops_by_level: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for cand in slab_candidates:
        key = cand["level_key"]
        if cand["is_landing"] or key is None:
            continue
        top = cand["top_z"]
        measurement = (top, sum(c.area for c in cand["components"]))
        if abs(top - level_z_by_key[key]) <= OFF_LEVEL_MERGE_MAX:
            floor_tops_by_level[key].append(measurement)
        # An independently handled floor must not become the storey's datum
        # merely because the storey has no tessellated floor near its nominal Z.
        if not cand["recovery"] and selection_overrides.get(cand["guid"]) != "include":
            unfiltered_tops_by_level[key].append(measurement)

    level_datum_by_key: dict[int, float] = {}
    fallback_datum_keys: set[int] = set()
    for level in levels:
        key = int(level["key"])
        tops = floor_tops_by_level.get(key) or unfiltered_tops_by_level.get(key)
        if tops and key not in floor_tops_by_level:
            floor_tops_by_level[key] = tops
            fallback_datum_keys.add(key)
        if tops:
            datum = area_weighted_median(tops)
            shift = datum - level_z_by_key[key]
            if abs(shift) > STOREY_DATUM_WARNING:
                warnings.append(
                    f"Level {key} ({level['name']}): IfcBuildingStorey elevation {level_z_by_key[key]:.3f} m "
                    f"differs from floor-slab tops ({datum:.3f} m) by {shift:+.3f} m. Objects use the storey elevation; verify heights."
                )
        else:
            datum = level_z_by_key[key]
        level_datum_by_key[key] = datum

    # Pass 2: route storey floors vs. intermediate landings vs. off-level slabs.
    intermediate_landings: list[dict[str, Any]] = []
    independent_floors: list[dict[str, Any]] = []
    off_level_slabs: list[dict[str, Any]] = []
    flattened_steps: list[dict[str, Any]] = []
    for cand in slab_candidates:
        level_key = cand["level_key"]
        # Recovered floors keep their source elevation through area placement.
        # Existing tessellated floors keep the established storey datum policy.
        references = level_z_by_key if cand["recovery"] else level_datum_by_key
        offset_limit = (PHYSICAL_LEVEL_TOLERANCE if cand["recovery"] or level_key in fallback_datum_keys
                        else OFF_LEVEL_MERGE_MAX)
        datum = references.get(level_key)
        explicit = selection_overrides.get(cand["guid"]) == "include"
        if cand["is_landing"] or explicit or datum is None or abs(cand["top_z"] - datum) > offset_limit:
            matching = [k for k, z in references.items()
                        if abs(cand["top_z"] - z) <= PHYSICAL_LEVEL_TOLERANCE
                        and (cand["is_landing"] or explicit or k in floor_tops_by_level)]
            if matching:
                level_key = min(matching, key=lambda k: (abs(cand["top_z"] - references[k]),
                                                         k != level_key, k))
                datum = references[level_key]
        if explicit and not cand["is_landing"] and (datum is None or abs(cand["top_z"] - datum) > offset_limit):
            nominal_matches = [k for k, z in level_z_by_key.items() if abs(cand["top_z"] - z) <= PHYSICAL_LEVEL_TOLERANCE]
            if nominal_matches:
                level_key = min(nominal_matches, key=lambda k: (k != level_key, k))
                datum = level_z_by_key[level_key]
        if level_key != cand["level_key"]:
            diag("floor_level_remapped", [cand["guid"]], source_level_key=cand["level_key"], level_key=level_key)
        offset = cand["top_z"] - datum if datum is not None else None
        if cand["is_landing"] and (offset is None or abs(offset) > PHYSICAL_LEVEL_TOLERANCE):
            intermediate_landings.append(cand)
            continue
        if not cand["is_landing"] and (offset is None or abs(offset) > offset_limit):
            area = round(sum(c.area for c in cand["components"]), 3)
            off_level = {"global_id": cand["guid"], "level_key": level_key, "top_z": round(cand["top_z"], 3),
                         "offset_m": round(offset, 3) if offset is not None else None, "area_m2": area,
                         "name": entity_name(cand["slab"], f"IFC Slab {cand['slab'].id()}"),
                         "decision": "include" if explicit else "auto"}
            off_level_slabs.append(off_level)
            if explicit or cand["recovery"]:
                # Keep the physical plane for barrier mapping. Off-level floor
                # geometry enters the walkable model only after explicit inclusion.
                cand.update(walkable=explicit, off_level=off_level)
                independent_floors.append(cand)
            location = (f"is {offset:+.3f} m from its storey floor" if datum is not None
                        else "has no matching storey floor")
            outcome = ("included as its own level (mezzanine)" if explicit else
                       f"left out of level {level_key} (not walkable until included in review)" if level_key is not None
                       else "left out of walkable geometry until included in review")
            warnings.append(f"Floor slab {cand['guid'] or cand['slab'].id()} top ({cand['top_z']:.3f} m) {location}; {outcome}.")
            continue
        if not cand["is_landing"] and abs(offset) > INTERMEDIATE_LANDING_THRESHOLD:
            area = round(sum(c.area for c in cand["components"]), 3)
            warnings.append(
                f"Floor slab {cand['guid'] or cand['slab'].id()} top ({cand['top_z']:.3f} m) is "
                f"{offset:+.3f} m from its storey floor; merged into level {level_key}. Review whether it is a mezzanine or step."
            )
            # A real step people cannot walk over, flattened onto the floor (ENG-02).
            flattened_steps.append({"global_id": cand["guid"], "level_key": level_key,
                                    "offset_m": round(offset, 3), "area_m2": area})

        walkable_source_slab_count += 1
        cand["assigned_level_key"] = level_key
        walkable_components_by_level[level_key].extend(cand["components"])
        walkable_source_ids_by_level[level_key].append(int(cand["slab"].id()))
        if cand["guid"]:
            walkable_source_guids_by_level[level_key].append(cand["guid"])

    generated_void_masks: list[dict[str, Any]] = []
    walkable_region_count = 0
    walkable_void_count = 0
    ignored_void_count = 0

    gap_repairs: list[dict[str, Any]] = []
    for level_key in sorted(walkable_components_by_level):
        floor_members = [c for c in slab_candidates
                         if c.get("assigned_level_key") == level_key]
        source_components = [p for c in floor_members if not c["is_landing"] and not c["recovery"]
                             for p in c["components"]]
        preserved_components = [p for c in floor_members if c["is_landing"] or c["recovery"]
                                for p in c["components"]]
        gap_stats: dict[str, Any] = {}
        merged_regions = merge_walkable_components(source_components, grid_size=0.005, stats=gap_stats)
        preserved_holes = [h for p in polygon_components(unary_union(preserved_components))
                           for h in hole_polygons(p)]
        merged_regions = polygon_components(unary_union([*merged_regions, *preserved_components]).difference(
            unary_union(preserved_holes)))
        for piece in gap_stats.get("repairs", []):
            c = piece.centroid
            gap_repairs.append({"level_key": level_key, "centroid": [round(c.x, 2), round(c.y, 2)],
                                "area_m2": round(piece.area, 4),
                                "length_m": round(max(piece.length / 2, 0.0), 2)})
        if gap_stats.get("gaps_closed"):
            warnings.append(
                f"Level {level_key}: closed {gap_stats['gaps_closed']} gap(s) narrower than {WALKABLE_GAP_CLOSE * 1000:.0f} mm "
                "between floor slabs so the walking ground is continuous (Viswalk only connects touching/overlapping areas)."
            )

        if not merged_regions:
            warnings.append(
                f"Level {level_key}: {len(source_components)} floor component(s) could not be consolidated."
            )
            continue

        level_name = level_name_by_key.get(level_key, f"Level {level_key}")
        total_regions = len(merged_regions)

        for region_no, region in enumerate(merged_regions, start=1):
            if region.area <= EPS:
                continue

            name = f"Merged Walkable - {level_name}"
            if total_regions > 1:
                name += f" [region {region_no}/{total_regions}]"

            contributors = [c for c in floor_members
                            if any(p.intersection(region).area > EPS for p in c["components"])]
            areas.append({
                "key": area_key,
                "name": name,
                "level_key": level_key,
                "polygon": polygon_points(region),
                "ifc_source_entity_ids": [int(c["slab"].id()) for c in contributors],
                "ifc_source_global_ids": [c["guid"] for c in contributors if c["guid"]],
                "consolidated_from_slabs": len(contributors),
                "landing_support": any(c["is_landing"] for c in contributors),
            })
            area_key += 1
            walkable_region_count += 1

            holes = hole_polygons(region)
            small = [h for h in holes if h.area < MIN_VOID_MASK_AREA
                     and not any(h.intersection(lh).area > EPS for lh in preserved_holes)]
            ignored_void_count += len(small)
            holes = [h for h in holes if h not in small]
            for hole_no, hole in enumerate(holes, start=1):
                generated_void_masks.append({
                    "name": f"Walkable Void - {level_name} [{region_no}.{hole_no}]",
                    "type": "walkable_void_mask",
                    "level_key": level_key,
                    "height": 0.05,
                    "z_offset": 0.0,
                    "polygon": polygon_points(hole),
                    "generated": True,
                    "generated_from": "slab_union_interior_ring",
                })
                walkable_void_count += 1

    if ignored_void_count:
        warnings.append(
            f"{ignored_void_count} interior gap(s) smaller than {MIN_VOID_MASK_AREA:.2f} m2 in merged floor regions "
            "were treated as slab-joint gaps (no void mask)."
        )

    # ---------------------------------------------------------
    # Intermediate landings -> generated levels + areas
    # A landing between storeys cannot share the storey's walkable area: it
    # sits at a different height. Each landing height becomes a generated
    # level (keys 901+) so stair flights can connect level -> landing -> level.
    # ---------------------------------------------------------
    landing_levels, landing_assignments = assign_landing_levels(
        [c["top_z"] for c in intermediate_landings],
        [],
        key_start=max(LANDING_LEVEL_KEY_START, len(levels) + 1),
    )
    for candidate, assigned in zip(intermediate_landings, landing_assignments):
        candidate["assigned_level_key"] = assigned

    floor_levels, floor_assignments = assign_landing_levels(
        [c["top_z"] for c in independent_floors], levels + landing_levels,
        key_start=max(LANDING_LEVEL_KEY_START, len(levels) + 1) + len(landing_levels),
    )
    for candidate, assigned in zip(independent_floors, floor_assignments):
        candidate["physical_level_key"] = assigned
        candidate["off_level"]["physical_level_key"] = assigned
        if candidate["walkable"]:
            candidate["assigned_level_key"] = assigned

    surface_levels = [*landing_levels, *floor_levels]
    for level in floor_levels:
        level["name"] = level["name"].replace("Landing", "Mezzanine", 1)
        level["generated_from"] = "independent_floor_slab"
    physical_floor_keys = set(floor_assignments)
    landing_area_count = 0
    for level in surface_levels:
        sources = [c for c in intermediate_landings + independent_floors
                   if c.get("physical_level_key", c.get("assigned_level_key")) == level["key"]]
        level["source_storey_level_key"] = sources[0]["level_key"]
        members = [c for c in sources if "assigned_level_key" in c]
        if not members:
            continue

        components: list[Polygon] = []
        for member in members:
            components.extend(member["components"])
        # Landings carry actual walking surfaces; a gap alone is no evidence of floor.
        regions = merge_walkable_components(components, grid_size=0, close_gap=0)
        if not regions:
            warnings.append(
                f"{level['name']}: {len(members)} slab(s) could not be consolidated."
            )
            continue
        for region_no, region in enumerate(regions, start=1):
            name = f"{'Mezzanine' if level in floor_levels else 'Landing'} - {level['name']}"
            if len(regions) > 1:
                name += f" [region {region_no}/{len(regions)}]"
            if region.interiors:
                for hole in hole_polygons(region):
                    generated_void_masks.append({"name": f"Landing Void - {name}",
                                                 "type": "walkable_void_mask", "level_key": int(level["key"]),
                                                 "height": .05, "z_offset": 0., "polygon": polygon_points(hole),
                                                 "generated": True, "generated_from": "landing_union_interior_ring"})
                    walkable_void_count += 1
            contributors = [m for m in members
                            if any(p.intersection(region).area > EPS for p in m["components"])]
            areas.append({
                "key": area_key,
                "name": name,
                "level_key": int(level["key"]),
                "polygon": polygon_points(region),
                "ifc_source_entity_ids": [int(m["slab"].id()) for m in contributors],
                "ifc_source_global_ids": [m["guid"] for m in contributors if m["guid"]],
                "consolidated_from_slabs": len(contributors),
                "generated_level": True,
                "landing_support": any(m["is_landing"] for m in contributors),
            })
            area_key += 1
            landing_area_count += any(m["is_landing"] for m in contributors)
        walkable_source_slab_count += len(members)

    levels.extend(surface_levels)
    level_z_by_key.update({int(lv["key"]): float(lv["z"]) for lv in surface_levels})
    level_name_by_key.update({int(lv["key"]): str(lv["name"]) for lv in surface_levels})
    for cand in slab_candidates:
        if cand["recovery"]:
            cand["recovery"].update(
                physical_level_key=cand.get("physical_level_key", cand.get("assigned_level_key")),
                walkability="included" if "assigned_level_key" in cand else "review",
            )

    physical_storey_components: dict[int, list[Polygon]] = defaultdict(list)
    for cand in slab_candidates:
        key = cand.get("assigned_level_key")
        if (not cand["is_landing"] and key in level_datum_by_key
                and abs(cand["top_z"] - level_datum_by_key[key]) <= FLOOR_BASE_MATCH_TOLERANCE_M):
            physical_storey_components[key].extend(cand["components"])
    physical_storeys = {key: unary_union(parts) for key, parts in physical_storey_components.items()}
    barrier_level_changes = {}

    def resolve_barrier_level(entity: Any, bottom_z: float, footprint: Polygon) -> int | None:
        source_key = resolve_level_key(entity)
        if source_key is not None and abs(bottom_z - level_datum_by_key[source_key]) <= FLOOR_BASE_MATCH_TOLERANCE_M:
            return source_key
        matching = {key for key in physical_floor_keys
                    if abs(bottom_z - level_z_by_key[key]) <= FLOOR_BASE_MATCH_TOLERANCE_M}
        matching.update(key for key, ground in physical_storeys.items()
                        if abs(bottom_z - level_datum_by_key[key]) <= FLOOR_BASE_MATCH_TOLERANCE_M
                        and ground.intersects(footprint))
        if len(matching) == 1:
            [target_key] = matching
            if target_key != source_key:
                barrier_level_changes[int(entity.id())] = (source_key, target_key, bottom_z)
            return target_key
        return source_key

    # ---------------------------------------------------------
    # Physical wall segments (door openings split here)
    # ---------------------------------------------------------
    walls: list[dict[str, Any]] = []
    polygon_wall_obstacles: list[dict[str, Any]] = []
    polygon_wall_count = 0
    logical_wall_count = 0
    wall_key = 1101
    storey_z = sorted((level_z_by_key[int(lv["key"])], int(lv["key"]))
                      for lv in levels if not lv.get("generated") and int(lv["key"]) in level_z_by_key)

    for wall in model.by_type("IfcWall"):
        if effective_status(wall, selection_overrides) != "include":
            continue
        mesh = mesh_by_id.get(int(wall.id()))
        if mesh is None:
            warnings.append(f"Included wall {global_id(wall) or wall.id()} has no cached mesh.")
            continue

        footprint = largest_polygon(mesh_footprint(mesh.get("vertices", []), mesh.get("indices", [])))
        if footprint is None or footprint.area <= EPS:
            warnings.append(f"Included wall {global_id(wall) or wall.id()} produced no footprint.")
            continue

        axis = axis_from_footprint(footprint)
        bbmin, bbmax = mesh_bounds(mesh)
        height = max(bbmax[2] - bbmin[2], 0.05)
        level_key = resolve_barrier_level(wall, bbmin[2], footprint)
        if level_key is None:
            warnings.append(f"Wall {global_id(wall) or wall.id()} has no storey; skipped.")
            continue
        z_offset = bbmin[2] - level_z_by_key[level_key]
        if abs(z_offset) < 1e-5:
            z_offset = 0.0

        logical_wall_count += 1
        all_openings = openings_by_wall_id.get(int(wall.id()), [])

        # A wall modelled once over several storeys is exported per storey, each
        # storey cut only by the openings at its own walking height (a ground-floor
        # door must not open the wall upstairs).
        bands = wall_storey_bands(bbmin[2], bbmax[2], level_key, storey_z)
        for band_no, (band_level, band_bottom, band_top) in enumerate(bands):
            if len(bands) == 1:
                wall_openings = all_openings
                band_suffix = ""
            else:
                floor_z = level_z_by_key[band_level]
                wall_openings = [o for o in all_openings if opening_at_walking_height(o, floor_z, band_no == 0)]
                band_suffix = "" if band_no == 0 else f" [continues on {level_name_by_key.get(band_level, band_level)}]"
            level_key = band_level
            height = max(band_top - band_bottom, 0.05)
            z_offset = band_bottom - level_z_by_key[band_level]
            if abs(z_offset) < 1e-5:
                z_offset = 0.0

            solidity = wall_footprint_solidity(footprint)
            if solidity < WALL_POLYGON_SOLIDITY:
                # L/T/curved wall: a single centreline would block the corner.
                # Keep the true footprint and cut openings out of it.
                cut = [o["polygon"].buffer(0.001) for o in wall_openings if o.get("polygon") is not None]
                missing = [o for o in wall_openings if o.get("polygon") is None]
                if missing:
                    warnings.append(
                        f"Wall {global_id(wall) or wall.id()} is not straight and {len(missing)} of its openings have no footprint; those openings stay closed."
                    )
                geom = footprint.difference(unary_union(cut)) if cut else footprint
                parts = [
                    piece
                    for comp in polygon_components(geom if geom.is_valid else geom.buffer(0))
                    for piece in split_out_holes(comp)
                ]
                door_openings_applied += len({o["door_global_id"] for o in wall_openings if o.get("door_global_id") and o.get("polygon") is not None})
                name = entity_name(wall, f"IFC Wall {wall.id()}")
                for part_no, part in enumerate(parts, start=1):
                    polygon_wall_obstacles.append({
                        "name": (name if len(parts) == 1 else f"{name} [part {part_no}/{len(parts)}]") + band_suffix,
                        "storey_split": len(bands) > 1,
                        **({"replicated_from_level": bands[0][0]} if band_no else {}),
                        "type": "IfcWall",
                        "level_key": level_key,
                        "height": round(height, 5),
                        "z_offset": round(z_offset, 5),
                        "polygon": polygon_points(part),
                        "ifc_global_id": global_id(wall),
                        "ifc_entity_id": int(wall.id()),
                        "logical_wall_global_id": global_id(wall),
                        "wall_shape": "polygon",
                        "footprint_solidity": round(solidity, 4),
                    })
                if band_no == 0:
                    polygon_wall_count += 1
                continue

            physical_segments, normalized_openings = split_wall_axis(
                axis["start"], axis["end"], wall_openings
            )

            # Sanity-check opening centers against the inferred wall axis.
            valid_opening_guids = set()
            for opening_info in normalized_openings:
                label = opening_info.get("door_global_id") or opening_info.get("opening_global_id")
                if opening_info["perpendicular_distance"] > max(axis["thickness"] * 1.5, 0.35):
                    warnings.append(
                        f"{'Door' if opening_info.get('door_global_id') else 'Opening'} {label} is {opening_info['perpendicular_distance']:.3f} m from inferred wall axis; verify this opening in 3D review."
                    )
                valid_opening_guids.add(opening_info.get("door_global_id"))
            door_openings_applied += len([g for g in valid_opening_guids if g])

            if not physical_segments:
                warnings.append(
                    f"Wall {global_id(wall) or wall.id()} has no remaining physical segment after door splitting."
                )
                continue

            total_parts = len(physical_segments)
            for part_no, seg in enumerate(physical_segments, start=1):
                name = entity_name(wall, f"IFC Wall {wall.id()}")
                if total_parts > 1:
                    name = f"{name} [segment {part_no}/{total_parts}]"
                name += band_suffix

                walls.append(
                    {
                        "key": wall_key,
                        "name": name,
                        "level_key": level_key,
                        "start": [round(seg["start"][0], 5), round(seg["start"][1], 5)],
                        "end": [round(seg["end"][0], 5), round(seg["end"][1], 5)],
                        "thickness": round(axis["thickness"], 5),
                        "height": round(height, 5),
                        "z_offset": round(z_offset, 5),
                        "ifc_global_id": global_id(wall),
                        "ifc_entity_id": int(wall.id()),
                        "logical_wall_global_id": global_id(wall),
                        "physical_segment": True,
                        "storey_split": len(bands) > 1,
                        **({"replicated_from_level": bands[0][0]} if band_no else {}),
                    }
                )
                wall_key += 1

    # ---------------------------------------------------------
    # Columns and generic movement obstacles
    # ---------------------------------------------------------
    columns, obstacles = build_columns_and_obstacles(
        model, prepend=[*generated_void_masks, *polygon_wall_obstacles],
        is_included=lambda element: effective_status(element, selection_overrides) == "include",
        mesh_by_id=mesh_by_id, resolve_level_key=resolve_barrier_level,
        level_z_by_key=level_z_by_key, levels=levels, physical_floor_keys=physical_floor_keys,
        warnings=warnings,
    )
    emitted_base_levels = {b["ifc_entity_id"]: b for b in walls + columns + obstacles
                           if "ifc_entity_id" in b and "replicated_from_level" not in b}
    remapped_walls = {}
    for entity_id, (source_key, target_key, bottom_z) in barrier_level_changes.items():
        barrier = emitted_base_levels.get(entity_id)
        if barrier is not None and barrier["level_key"] == target_key:
            diag("barrier_level_remapped", [barrier.get("ifc_global_id") or str(entity_id)],
                 source_level_key=source_key, level_key=target_key, source_base_z=round(bottom_z, 6))
            if barrier.get("logical_wall_global_id"):
                remapped_walls[barrier["logical_wall_global_id"]] = target_key
    for opening in opening_candidates:
        if opening["host_wall_global_id"] in remapped_walls:
            opening["level_key"] = remapped_walls[opening["host_wall_global_id"]]

    # ---------------------------------------------------------
    # Vertical connections (geometry-aware, one record per flight)
    # ---------------------------------------------------------
    match_levels = [
        {"key": int(level["key"]), "z": level_datum_by_key.get(int(level["key"]), float(level["z"]))}
        for level in levels
        if not level.get("generated")
    ] + [
        {"key": int(lv["key"]), "z": float(lv["z"]), "generated": True}
        for lv in surface_levels if any(a["level_key"] == lv["key"] for a in areas)
    ]

    def _included(entity: Any) -> bool:
        return effective_status(entity, selection_overrides) == "include"

    def _explicitly_excluded(entity: Any) -> bool:
        guid = global_id(entity)
        return bool(guid) and selection_overrides.get(guid) == "exclude"

    vertical_units, unit_warnings = collect_vertical_units(
        model,
        is_included=_included,
        is_explicitly_excluded=_explicitly_excluded,
        children_of=children_map(model),
        parent_of=parent_lookup,
        has_mesh=lambda e: int(e.id()) in mesh_by_id,
    )
    warnings.extend(unit_warnings)

    support_surfaces = [{"level_key": c["assigned_level_key"], "z": c["top_z"],
                         "bottom_z": c["bottom_z"], "polygon": p,
                         "global_id": c["guid"], "parent_guid": c["parent_guid"]}
                        for c in slab_candidates if "assigned_level_key" in c
                        for p in c["components"]]
    vertical_connections, vertical_warnings = build_vertical_connections(
        vertical_units,
        mesh_for=lambda e: mesh_by_id.get(int(e.id())),
        footprint_for=lambda m: largest_polygon(mesh_footprint(m.get("vertices", []), m.get("indices", []))),
        all_levels=match_levels,
        support_surfaces=support_surfaces,
        unit_scale=unit_scale,
    )
    warnings.extend(vertical_warnings)

    for element in model.by_type("IfcTransportElement"):
        if _included(element):
            warnings.append(
                f"IfcTransportElement {global_id(element) or element.id()} (elevator/escalator) is included; "
                "it is exported only as an obstacle footprint. Model the elevator in Viswalk manually."
            )

    storey_levels = [lv for lv in levels if not lv.get("generated")]
    multi_replicated, multi_copies, multi_closed = replicate_across_storeys(
        walls, columns, obstacles, storey_levels, level_z_by_key)
    # Walls already exported per storey (with openings at each storey's height).
    split_walls = [w for w in walls + obstacles if w.get("storey_split")]
    multi_replicated += len({w.get("logical_wall_global_id") or w.get("ifc_global_id") for w in split_walls})
    multi_copies += sum(1 for w in split_walls if w.get("replicated_from_level"))
    if multi_replicated:
        warnings.append(
            f"{multi_replicated} wall/column/obstacle element(s) span several storeys; copied onto each storey "
            f"they cross ({multi_copies} copies) because Vissim obstacles act only on their own level. "
            "Walls are cut on each storey only by the openings at that storey's walking height."
        )
    if multi_closed:
        warnings.append(
            f"{multi_closed} multi-storey wall copies are exported without door gaps on the upper storeys "
            "(the lower storey's doors do not carry up). Review doors on those storeys."
        )
        diag("multi_storey_no_doors", [], count=int(multi_closed))

    # Engineer's manual plan edits (added floor / obstacles / passages).
    from ifc_relay.engineering.manual_edits import apply_manual_edits, edit_revision, edit_shape_type, polygon_fingerprint
    from ifc_relay.engineering.engineering_edits import AreaEvidence, is_engineering, update_issue_outcomes
    from ifc_relay.engineering.engineering_geometry import GeometryCorrections
    from ifc_relay.engineering.stair_bindings import EndpointBindings
    manual_status: dict[str, dict[str, Any]] = {}
    exit_anchors: list[dict[str, Any]] = []
    legacy_edits = [edit for edit in manual_edits or [] if not is_engineering(edit)]
    engineering_edits = sorted((edit for edit in manual_edits or [] if is_engineering(edit)),
                               key=lambda edit: (edit.get("issue_id", ""), edit["uid"]))
    manual_applied = apply_manual_edits(
        legacy_edits, areas=areas, walls=walls, obstacles=obstacles,
        level_z={int(lv["key"]): float(lv["z"]) for lv in levels}, warnings=warnings,
        status=manual_status, anchors=exit_anchors,
    )
    if any(manual_applied[k] for k in ("walkable", "obstacle", "passage")):
        warnings.append(
            f"Manual plan edits applied: {manual_applied['walkable']} walkable, {manual_applied['obstacle']} obstacle, "
            f"{manual_applied['passage']} passage (engineer-drawn, not from the IFC)."
        )

    area_evidence = AreaEvidence(levels, areas, walls, columns, obstacles, exit_anchors, MODEL_DEFAULTS)
    area_edits = [edit for edit in engineering_edits if edit.get("kind") == "walkable"]
    endpoint_edits = [edit for edit in engineering_edits if edit.get("kind") == "endpoint_bind"]
    geometry_edits = [edit for edit in engineering_edits if edit.get("kind") not in {"walkable", "endpoint_bind"}]
    engineering_outcomes = area_evidence.apply(area_edits, source_sha256, areas=areas, warnings=warnings)
    bindings = EndpointBindings(endpoint_edits, area_evidence, source_sha256)
    geometry_corrections = GeometryCorrections(geometry_edits, area_evidence, source_sha256)
    source_rails = {rail["ifc_entity_id"]: rail["ifc_global_id"] for rail in obstacles if rail.get("type") == "IfcRailing"}
    trim_ramp_end_overlaps(vertical_connections, areas, obstacles)
    from ifc_relay.engineering.stair_treatments import refine_stairs, stair_source_mapping
    vertical_connections, obstacles = refine_stairs(
        {"defaults": MODEL_DEFAULTS, "levels": levels, "areas": areas, "walls": walls, "columns": columns,
         "obstacles": obstacles, "vertical_connections": vertical_connections},
        model, mesh_by_id, support_surfaces, unit_scale, endpoint_bindings=bindings,
        geometry_corrections=geometry_corrections,
    )
    obstacles = geometry_corrections.clip_railings(obstacles, mesh_by_id)

    key_ranges = assign_key_ranges({
        "areas": areas,
        "walls": walls,
        "columns": columns,
        "obstacles": obstacles,
        "vertical_connections": vertical_connections,
    })
    stair_mapping = stair_source_mapping(vertical_connections)
    for flight in vertical_connections:
        if flight.get("corridor_index", 1) != 1:
            continue
        for end, support in flight["endpoint_support"].items():
            if support["status"] == "unresolved":
                reason = support.get("tread_fallback", {}).get("reason", support["reason"])
                identity = flight["ifc_global_id"] or str(flight["ifc_entity_id"])
                diag("stair_endpoint_unresolved", [identity], end=end, reason=reason, source_z=support["source_z"])
                which = "bottom" if end == "start" else "top"
                warnings.append(
                    f"Vertical element {identity}: {which} at z={support['source_z']:.3f} m matches no storey or "
                    f"landing level with spatial support ({reason}); z offset used. Verify connection in Vissim."
                )
    finalize_landing_ledger(landing_ledger, slab_candidates, areas, obstacles, levels)
    from ifc_relay.engineering.railing_diagnostics import railing_interference
    railing_error = None
    try:
        railing_review = railing_interference(levels, areas, vertical_connections, obstacles, mesh_by_id,
                                              source_rails=source_rails)
        for row in railing_review:
            for part in row["projection_overlap"]:
                part["level_ref"] = area_evidence.stable_level_ref(part["level_key"])
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not stop the pedestrian model, but must not vanish either
        railing_review, railing_error = [], f"{type(exc).__name__}: {exc}"
        warnings.append(f"วินิจฉัยราวที่ทับแนวบันไดหรือชานพักไม่สำเร็จ ({railing_error}) · ตรวจราวบนแปลนด้วยตนเอง")
    for entry in landing_ledger:
        if entry["outcome"] == "unresolved":
            diag("landing_unresolved", [entry["source_global_id"] or str(entry["source_entity_id"])],
                 reason=entry["reason"])

    # Pedestrian connectivity (graph of free walking space + stairs). Diagnostic only.
    from ifc_relay.engineering.connectivity_service import analyze_connectivity, connectivity_warnings
    zone_geometries: list = []
    engineering_issues: list = []
    linked_bindings: dict[str, list[bool]] = {}
    try:
        connectivity = analyze_connectivity({
            # The defaults the Geometry Engine will apply to records without their own
            # height/offset (the diagnostic must not assume different ones).
            "defaults": MODEL_DEFAULTS,
            "levels": levels,
            "areas": areas, "walls": walls, "columns": columns, "obstacles": obstacles,
            "vertical_connections": vertical_connections,
            "anchors": exit_anchors,
        }, zones_out=zone_geometries, bindings_out=linked_bindings)
        warnings.extend(connectivity_warnings(connectivity))
        for aid, hits in (connectivity.get("anchors") or {}).items():
            if aid in manual_status:
                manual_status[aid]["zones_touched"] = hits
    except Exception as exc:  # noqa: BLE001 - never block conversion on a diagnostic
        connectivity = {"error": f"{type(exc).__name__}: {exc}"}
    if not connectivity.get("error"):
        engineering_issues = area_evidence.issues(zone_geometries)
        update_issue_outcomes(area_edits, engineering_outcomes, zone_geometries)
    for edit in endpoint_edits:
        outcome = bindings.outcomes[edit["uid"]]
        if outcome["state"] != "applied":
            continue
        links = linked_bindings.get(edit["uid"], [])
        if not connectivity.get("error") and links and all(links):
            outcome.update(issue_state="resolved", detail="The bound end touches the selected receiving component.")
        else:
            target = edit["target"]
            outcome["detail"] = "Contact between the bound end and the selected receiving component is unverified."
            diag("stair_endpoint_unresolved", [target["flight_global_id"]], end=target["end"],
                 reason="selected_receiving_link_unverified", source_z=target["source_z"])
    engineering_outcomes.update(bindings.outcomes)
    interference_keys = {row["target_key"] for row in railing_review if row["target_type"] == "flight"
                         and row["overlap_class"] in {"physical_walking_band", "exported_projection_only"}}
    unresolved_keys = {row["key"] for row in connectivity.get("stairs_not_linked", [])} | interference_keys
    edited_outputs = defaultdict(set)
    edited_sources = {}
    for flight in vertical_connections:
        if uid := flight.get("engineering_corridor_uid"):
            edited_outputs[uid].add(flight["key"])
            edited_sources[uid] = flight["ifc_global_id"]
    obstructed = {row["flight_global_id"] for row in geometry_corrections.physical_obstructions}
    for uid, keys in edited_outputs.items():
        if not (keys & unresolved_keys or connectivity.get("error") or railing_error or edited_sources[uid] in obstructed):
            geometry_corrections.outcomes[uid].update(issue_state="resolved",
                                                     detail="Corrected corridors connect at both ends with no confirmed corridor or railing obstruction.")
    engineering_outcomes.update(geometry_corrections.outcomes)

    # ---------------------------------------------------------
    # Summary / audit metadata
    # ---------------------------------------------------------
    source_door_count = len(model.by_type("IfcDoor"))
    source_window_count = len(model.by_type("IfcWindow"))

    summary = {
        "levels": len([lv for lv in levels if not lv.get("generated")]),
        "walkable_source_slabs": walkable_source_slab_count,
        "walkable_areas": len(areas),
        "walkable_regions": walkable_region_count,
        "walkable_void_masks": walkable_void_count,
        "ignored_tiny_voids": ignored_void_count,
        "logical_walls": logical_wall_count,
        "physical_wall_segments": len(walls),
        "included_doors": included_door_count,
        "door_openings_applied": door_openings_applied,
        "unfilled_openings": len(opening_candidates),
        "unfilled_passage_candidates": sum(1 for c in opening_candidates if c["classification"] == "passage_candidate"),
        "unfilled_openings_applied": unfilled_applied,
        "polygon_walls": polygon_wall_count,
        "windows_used_as_openings": 0,
        "source_windows": source_window_count,
        "columns": len(columns),
        "obstacles": len(obstacles),
        "vertical_connections": len(vertical_connections),
        "vertical_ends_with_offset": sum(
            1 for v in vertical_connections for end in ("start", "end")
            if v["level_match"][end] == "offset" or abs(v.get(f"{end}_z_offset", 0)) > 1e-5
        ),
        "generated_landing_levels": len(landing_levels),
        "independent_floor_levels": len(floor_levels),
        "recovered_floor_profiles": len(floor_profile_recoveries),
        "off_level_slabs": len(off_level_slabs),
        "off_level_slabs_excluded": sum(1 for x in off_level_slabs if x["decision"] != "include"),
        "isolated_zones": len(connectivity.get("isolated_zones", [])) if isinstance(connectivity, dict) else 0,
        "stairs_not_linked": len(connectivity.get("stairs_not_linked", [])) if isinstance(connectivity, dict) else 0,
        "multi_storey_elements": multi_replicated,
        "multi_storey_copies": multi_copies,
        "landing_areas": landing_area_count,
        "source_landings": len(landing_ledger),
        "landings_represented": sum(e["outcome"] in {"represented", "contributed_to_existing_area"} for e in landing_ledger),
        "landings_contributed_to_existing": sum(e["outcome"] == "contributed_to_existing_area" for e in landing_ledger),
        "landings_excluded": sum(e["outcome"] == "excluded" for e in landing_ledger),
        "landings_review": sum(e["outcome"] == "unresolved" for e in landing_ledger),
        "landings_omitted": sum(e["outcome"] == "unresolved" for e in landing_ledger),
        "warnings": len(warnings),
    }

    project = next(iter(model.by_type("IfcProject")), None)

    return {
        "project": {
            "name": entity_name(project, path.stem) if project is not None else path.stem,
            "units": "m",
            "source": "IFC",
            "source_file": path.name,
        },
        "defaults": dict(MODEL_DEFAULTS),
        "transform": {
            "scale": 1.0,
            "rotation_deg": 0.0,
            "origin": [0.0, 0.0],
        },
        "levels": levels,
        "areas": areas,
        "walls": walls,
        "columns": columns,
        "obstacles": obstacles,
        "vertical_connections": vertical_connections,
        "ifc_semantic": {
            "schema_version": SEMANTIC_SCHEMA_VERSION,
            "engine_contract": ENGINE_CONTRACT,
            "ifc_schema": str(model.schema),
            "unit_scale_to_m": unit_scale,
            "key_ranges": key_ranges,
            "selection_overrides": selection_overrides,
            "summary": summary,
            "warnings": warnings,
            "excluded_detail_preview": excluded_detail[:100],
            # Full list: the Viswalk checklist is built from it. The UI pages it.
            "opening_candidates": opening_candidates,
            "off_level_slabs": off_level_slabs,
            "floor_profile_recoveries": floor_profile_recoveries,
            "flattened_steps": flattened_steps,
            "gap_repairs": gap_repairs,
            "diagnostics": diagnostics,
            "landing_ledger": landing_ledger,
            "stair_source_mapping": stair_mapping,
            "railing_interference": railing_review,
            "railing_interference_error": railing_error,
            "verification": {"geometry_valid": None,
                             "landing_geometry_valid": all(e["outcome"] != "unresolved" for e in landing_ledger),
                             "connectivity_valid": not connectivity.get("error") and "zones" in connectivity
                                                   and not connectivity.get("stairs_not_linked")
                                                   and not connectivity.get("isolated_zones"),
                             "viswalk_verified": False},
            "connectivity": connectivity,
            "manual_edits": legacy_edits,
            # Immutable record of inputs actually used by this semantic generation.
            # Keeping both UID and normalized geometry prevents a revised E1 from
            # inheriting the old E1's 'applied' review status after PATCH.
            "manual_edits_snapshot": [
                {
                    "id": e.get("id"),
                    "uid": e.get("uid") or e.get("created_at"),
                    "revision": edit_revision(e),
                    "shape_type": edit_shape_type(e),
                    "polygon_fingerprint": polygon_fingerprint(e.get("polygon")),
                }
                for e in legacy_edits
            ],
            "manual_edits_applied": manual_applied,
            "manual_edits_status": manual_status,
            "engineering_edits": engineering_edits,
            "source_sha256": source_sha256,
            "engineering_edit_outcomes": engineering_outcomes,
            "engineering_issues": engineering_issues,
            "engineering_endpoint_issues": bindings.issues,
            "engineering_corridor_issues": geometry_corrections.corridor_issues,
            "physical_corridor_obstructions": geometry_corrections.physical_obstructions,
            "engineering_barrier_issues": geometry_corrections.barrier_issues,
            "door_logic": {
                "source_doors": source_door_count,
                "included_doors": included_door_count,
                "door_openings_applied": door_openings_applied,
                "source_windows": source_window_count,
                "windows_used_as_openings": 0,
            },
            "notes": [
                "Walls in this file are physical segments; there is no hidden openings metadata in engine-facing wall records.",
                "Only included IfcDoor relationships split walls automatically. IfcWindow never creates a pedestrian opening. Unfilled IfcOpeningElements split a wall only when the engineer includes the opening GlobalId; walkable-looking ones are listed in opening_candidates.",
                "Walls whose footprint is not convex (L/T/curved) are exported as polygon obstacles with openings cut out, instead of a single centreline wall.",
                "Roof/base/non-floor slabs are not promoted automatically unless their IFC rule or manual selection includes them.",
                "IfcSlab floor panels are consolidated per storey before creating Viswalk Areas.",
                "Interior holes in consolidated floor regions become generated walkable-void obstacles because Vissim Areas cannot contain enclaves.",
                "Stairs/ramps are converted one record per flight, bottom edge first. Endpoint matching requires local source surface support; compensated and unresolved ends retain their evidence and reasons. An offset alone is not a connection.",
                "Intermediate landing slabs become generated levels (keys 901+) with their own areas instead of being merged into the storey floor.",
            ],
        },
    }


def write_semantic_model(path: Path, model: dict[str, Any]) -> None:
    import os
    import uuid

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(
        json.dumps(model, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, path)          # readers never see a half-written model


def build_semantic_to_file(path: Path, output_path: Path, overrides: dict[str, str],
                           manual_edits: list[dict[str, Any]] | None, *,
                           geometry_cache_path: Path | None, geometry_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Worker-process entry for "prepare pedestrian model": tessellate (or reuse
    cached geometry), build the semantic model and write it to ``output_path``.
    Returns only the summary and warnings; the server reads the file."""
    from ifc_relay.ifc.ifc_geometry_service import extract_ifc_geometry

    geometry = extract_ifc_geometry(path, cache_path=geometry_cache_path, **geometry_kwargs)
    model = build_semantic_model(path, geometry, overrides, manual_edits or [],
                                 source_sha256=geometry_kwargs.get("source_sha256"))
    write_semantic_model(output_path, model)
    info = model["ifc_semantic"]
    return {"summary": info["summary"], "warnings": info["warnings"],
            "outcome": "partial" if any(d["code"] in {"mesh_failed", "floor_profile_recovery_failed"}
                                        for d in info["diagnostics"]) else "success"}
