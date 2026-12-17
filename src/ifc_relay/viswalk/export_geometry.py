"""Validate and reconcile the geometry passed to the INPX writer."""
from __future__ import annotations

from collections import defaultdict
from itertools import product
import math

from shapely import from_wkt
from shapely.affinity import translate
from shapely.geometry import LineString, MultiPolygon, Polygon
from shapely.ops import unary_union
from shapely.strtree import STRtree
from shapely.validation import explain_validity

from ifc_relay.engineering.connectivity_service import HEADROOM_CLEAR


INPX_GRID_M = .0001
AREA_NOISE = 1e-10


class ExportTopologyError(ValueError):
    pass


def _parts(geometry):
    return [geometry] if geometry.geom_type == "Polygon" else list(geometry.geoms)


def _clean_ring(ring):
    points = []
    for p in list(ring.coords)[:-1]:
        if not points or points[-1] != p:
            points.append(p)
    if len(points) > 1 and points[0] == points[-1]:
        points.pop()
    if len(points) < 3:
        raise ExportTopologyError("ring_collapses_on_grid")
    return points, len(ring.coords)-1-len(points)


def serialize_polygon(source, serialize):
    """Round with the real writer and remove only coincident adjacent vertices."""
    if source.is_empty or not source.is_valid or source.geom_type not in {"Polygon", "MultiPolygon"}:
        raise ExportTopologyError(f"invalid_source_polygon: {explain_validity(source)}")
    rounded = from_wkt(serialize(source))
    parts = []
    collapsed = 0
    for part in _parts(rounded):
        shell, count = _clean_ring(part.exterior)
        collapsed += count
        holes = []
        for ring in part.interiors:
            hole, count = _clean_ring(ring)
            holes.append(hole)
            collapsed += count
        p = Polygon(shell, holes)
        if not p.is_valid or p.area <= 0:
            raise ExportTopologyError(f"invalid_polygon_on_grid: {explain_validity(p)}")
        parts.append(p)
    result = MultiPolygon(parts) if rounded.geom_type == "MultiPolygon" else parts[0]
    if result.is_empty or not result.is_valid:
        raise ExportTopologyError(f"invalid_multipart_on_grid: {explain_validity(result)}")
    original = _parts(source)
    if len(parts) != len(original) or any(len(a.interiors) != len(b.interiors) for a, b in zip(parts, original)):
        raise ExportTopologyError("polygon_topology_changed")
    if len(parts) > 1:
        index = STRtree(parts)
        if any(int(j) > i and original[i].disjoint(original[int(j)])
               for i, part in enumerate(parts) for j in index.query(part, predicate="intersects")):
            raise ExportTopologyError("disconnected_parts_touch_on_grid")
    return result, {"collapsed_edges": collapsed, "max_displacement_m": source.hausdorff_distance(result),
                    "area_delta_m2": result.area-source.area}


def overlap_class(raw_stair, stair, raw_obstacle, obstacle, *, shared_side=False, grid=INPX_GRID_M):
    hit = stair.intersection(obstacle)
    raw = raw_stair.intersection(raw_obstacle)
    if raw.area > AREA_NOISE and (not shared_side or raw.difference(raw_stair.boundary.buffer(grid)).area > AREA_NOISE):
        return "physical_overlap" if hit.area > AREA_NOISE else "physical_overlap_before_rounding"
    if hit.area <= AREA_NOISE:
        return "clear"
    displacement = raw_stair.hausdorff_distance(stair) + raw_obstacle.hausdorff_distance(obstacle)
    if hit.difference(raw_stair.boundary.buffer(displacement + (grid if shared_side else 0))).area <= AREA_NOISE:
        return "serialization_boundary"
    return "physical_overlap"


def grid_aligned_stair(source, rounded, barriers, *, grid=INPX_GRID_M, acceptable=lambda _: True):
    """Try integer translations of the existing rectangle within its rounding error budget."""
    limit = source.hausdorff_distance(rounded) + math.sqrt(2)*grid
    # Translations cannot exceed both placements' distance to the original.
    steps = math.ceil((limit + source.hausdorff_distance(rounded))/grid)
    if not barriers or steps > 50:
        return rounded
    best = None
    for i, j in product(range(-steps, steps+1), repeat=2):
        if i == j == 0 or math.hypot(i, j)*grid > limit + source.hausdorff_distance(rounded):
            continue
        candidate = translate(rounded, xoff=i*grid, yoff=j*grid)
        distance = source.hausdorff_distance(candidate)
        score = (distance, i*i+j*j, i, j)
        if (distance <= limit and (best is None or score < best[0])
                and all(candidate.intersection(p).area <= AREA_NOISE for p in barriers)
                and acceptable(candidate)):
            best = score, candidate
    return best[1] if best else rounded


def _output_refs(data, exported_obstacles):
    obstacles = {o["key"]: o for group in ("walls", "columns", "obstacles") for o in data.get(group, [])}
    return {
        "areas": {a["key"]: {"source_key": a["key"], "source_global_ids": a.get("ifc_source_global_ids", []),
                             "manual_edit_id": a.get("manual_edit_id")} for a in data.get("areas", [])},
        "obstacles": {r["key"]: {"source_key": r["source_key"],
                                "source_global_id": obstacles[r["source_key"]].get("ifc_global_id"),
                                "manual_edit_id": obstacles[r["source_key"]].get("manual_edit_id"),
                                "source_type": obstacles[r["source_key"]].get("type", r["type"])}
                      for r in exported_obstacles},
        "ramps": {v["key"]: {"source_key": v["key"], "source_global_id": v.get("ifc_global_id"),
                            "corridor_index": v.get("corridor_index", 1),
                            "stair_output_identity": v.get("stair_output_identity")}
                  for v in data.get("vertical_connections", [])},
    }


def _validate_area_adjacency(original, rounded):
    """Separate area records can also lose a source gap on a common level."""
    levels = defaultdict(list)
    for raw, grid in zip(original, rounded, strict=True):
        levels[raw["level_key"]].append((raw, grid))
    issues = []
    for group in levels.values():
        index = STRtree([a["geometry"].union(b["geometry"]).envelope for a, b in group])
        for i, (raw, grid) in enumerate(group):
            search = raw["geometry"].union(grid["geometry"]).envelope
            for j in index.query(search, predicate="intersects"):
                if j <= i:
                    continue
                other_raw, other_grid = group[j]
                if raw["geometry"].intersects(other_raw["geometry"]) != grid["geometry"].intersects(other_grid["geometry"]):
                    issues.append({"type": "export_topology_invalid", "severity": "error", "collection": "areas",
                                   "key": raw["key"], "other_key": other_raw["key"],
                                   "reason": "area_adjacency_changed_on_grid"})
    return issues


def prepare_export(engine, data, levels, areas, semantic_obstacles, vertical):
    """Return the exact object geometry the adapter will hand to the engine."""
    serialize = engine.vissim_wkt
    issues, changes = [], []
    prepared_obstacles = engine.prepare_vissim_obstacles(semantic_obstacles)

    def prepare(records, label):
        result = []
        for record in records:
            key = record["key"]
            source = record["geometry"]
            try:
                geometry, diff = serialize_polygon(source, serialize)
            except ExportTopologyError as exc:
                issues.append({"type": "export_topology_invalid", "severity": "error", "collection": label,
                               "key": key, "source_key": record.get("source_key", key), "reason": str(exc)})
                continue
            if diff["collapsed_edges"]:
                changes.append({"kind": "coalesced_grid_vertices", "collection": label, "key": key, **diff})
            result.append({**record, "geometry": geometry})
        return result

    export_areas = prepare(areas, "areas")
    # Also check all fragments of one source together so rounding cannot
    # silently close an opening that the engine split across obstacle objects.
    export_semantic_obstacles = prepare(semantic_obstacles, "semantic_obstacles")
    export_obstacles = prepare(prepared_obstacles, "obstacles")
    export_vertical = prepare(vertical, "ramps")
    refs = _output_refs(data, prepared_obstacles)
    if not issues:
        issues.extend(_validate_area_adjacency(areas, export_areas))
    if issues:
        return export_areas, export_semantic_obstacles, export_obstacles, export_vertical, refs, issues, changes, []
    overlaps = _reconcile_stairs(engine, data, levels, export_areas, prepared_obstacles,
                                  export_obstacles, export_vertical, refs, changes)
    return export_areas, export_semantic_obstacles, export_obstacles, export_vertical, refs, issues, changes, overlaps


def _reconcile_stairs(engine, data, levels, areas, raw_obstacles, obstacles, flights, refs, changes):
    source_flights = {v["key"]: v for v in data.get("vertical_connections", [])}
    source_obs = {o["key"]: o for group in ("walls", "columns", "obstacles") for o in data.get(group, [])}
    hard_heights = {l["key"]: l["z"] for l in levels}
    shared = {(r["source_global_id"], r["target_key"])
              for r in data.get("ifc_semantic", {}).get("railing_interference", [])
              if r["target_type"] == "flight" and r.get("overlap_class") == "possible_numerical_grid_contact"}
    by_level, floors, voids = defaultdict(list), defaultdict(list), defaultdict(list)
    for r, original in zip(obstacles, raw_obstacles, strict=True):
        by_level[r["level_key"]].append((r, original["geometry"]))
        if source_obs[r["source_key"]].get("type") == "walkable_void_mask":
            voids[r["level_key"]].append(r["geometry"])
    for a in areas:
        floors[a["level_key"]].append(a["geometry"])
    foot = {level: unary_union(ps).difference(unary_union(voids[level])) for level, ps in floors.items()}
    index = {k: STRtree([r["geometry"].union(raw).envelope for r, raw in group]) for k, group in by_level.items()}
    groups = defaultdict(list)
    for f in flights:
        identity = refs["ramps"][f["key"]]["source_global_id"]
        if identity:
            groups[identity].append(f)
    overlaps = []
    for f in flights:
        key = f["key"]
        authored = source_flights[key]
        source = engine.apply_transform(Polygon(authored["polygon"]), data.get("transform", {}))
        original = before = _parts(f["geometry"])[0]
        if (move := source.hausdorff_distance(before)) > INPX_GRID_M/math.sqrt(2):
            changes.append({"kind": "rectangle_quantization", "collection": "ramps", "key": key,
                            "max_displacement_m": move, "area_delta_m2": before.area-source.area})
        extent = before.buffer(source.hausdorff_distance(before)*2 + math.sqrt(2)*INPX_GRID_M).envelope
        pairs = []
        for end in ("start", "end"):
            level = f[f"{end}_level"]
            if level not in index:
                continue
            for n in sorted(index[level].query(extent, predicate="intersects")):
                record, raw = by_level[level][n]
                reference = refs["obstacles"][record["key"]]
                verified_side = ((reference["source_global_id"], key) in shared
                                 and source_obs[record["source_key"]].get("ifc_entity_id")
                                 in authored.get("corridor_rail_entity_ids", []))
                case = overlap_class(source, before, raw, record["geometry"], shared_side=verified_side)
                pairs.append((record, raw, end, verified_side, case))

        barriers = [r["geometry"] for r, _, _, verified, case in pairs
                    if verified and case == "serialization_boundary"]
        if barriers and f.get("type") == "STAIRWAY":
            sibling_records = [g for g in groups[authored.get("ifc_global_id")] if g is not f]
            endpoint_checks = []
            for end, edge in (("start", (0, 1)), ("end", (2, 3))):
                floor = foot.get(f[f"{end}_level"])
                if floor is not None and authored.get("endpoint_support", {}).get(end, {}).get("status") != "unresolved":
                    endpoint_checks.append((edge, floor))

            def supported(rectangle, edge, floor):
                points = rectangle.exterior.coords
                end = LineString([points[i] for i in edge]).buffer(.1, cap_style=2).intersection(rectangle)
                return end.intersection(floor).area > 1e-6

            required = [(edge, floor) for edge, floor in endpoint_checks if supported(before, edge, floor)]
            collisions = [(r["geometry"], r["geometry"].intersection(before).area) for r, *_ in pairs]
            collisions += [(g["geometry"], g["geometry"].intersection(before).area) for g in sibling_records]

            def acceptable(rectangle):
                return (all(rectangle.intersection(g).area <= prior + AREA_NOISE for g, prior in collisions)
                        and all(supported(rectangle, edge, floor) for edge, floor in required))

            before = grid_aligned_stair(source, before, barriers, acceptable=acceptable)
            if before is not original:
                f["geometry"], _ = serialize_polygon(before, engine.vissim_wkt)
                before = _parts(f["geometry"])[0]
                changes.append({"kind": "aligned_serialization_boundary", "collection": "ramps", "key": key,
                                "max_displacement_m": source.hausdorff_distance(before),
                                "translation_m": [a-b for a, b in zip(before.exterior.coords[0],
                                                                       original.exterior.coords[0])]})
        for record, raw, end, verified_side, previous in pairs:
            geometry = record["geometry"]
            case = overlap_class(source, before, raw, geometry, shared_side=verified_side)
            if case == "clear" and previous != "serialization_boundary":
                continue
            base = hard_heights[record["level_key"]] + record["z_offset"]
            endpoint_z = hard_heights[f[f"{end}_level"]] + f[f"{end}_z_offset"]
            in_band = base < endpoint_z + HEADROOM_CLEAR and base+record["height"] > endpoint_z
            overlaps.append({"classification": "serialization_boundary_resolved" if case == "clear" else case,
                             "obstacle_key": record["key"], "stair_key": key, "end": end,
                             "level_key": record["level_key"], "walking_band": in_band,
                             "source_overlap_m2": source.intersection(raw).area,
                             "grid_overlap_before_m2": original.intersection(geometry).area,
                             "grid_overlap_m2": before.intersection(geometry).area,
                             "obstacle": refs["obstacles"][record["key"]], "stair": refs["ramps"][key]})
    return overlaps
