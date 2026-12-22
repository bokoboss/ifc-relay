"""Apply source-supported endpoint and corridor treatments to assembled geometry."""
from __future__ import annotations

from collections import Counter, defaultdict

from shapely.geometry import LineString, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from ifc_relay.engineering.connectivity_service import HEADROOM_CLEAR, _footprint, _number
from ifc_relay.ifc.ifc_vertical_service import END_OVERLAP, SURFACE_MATCH_TOLERANCE
from ifc_relay.engineering.railing_diagnostics import _components
from ifc_relay.engineering.stair_endpoints import CORRECTION_REASON, MIN_EDGE_CONTACT, propose_upper_end
from ifc_relay.engineering.stair_geometry import (AREA_EPS, EDGE_NUMERIC_M, EXPORT_GRID_M, StairFrame, mesh_triangles,
                            walkable_floors, walking_band_projection)
from ifc_relay.engineering.stair_railings import IMPLICIT_STAIR_SIDE_M, corridor_layout, export_rail_continuations, rail_sources


class WalkingBands:
    def __init__(self, model, meshes, slabs):
        self.z = {level["key"]: level["z"] for level in model["levels"]}
        self.floors = walkable_floors(model["areas"], model["obstacles"])
        self.rails = rail_sources(model["obstacles"], meshes)
        self.slabs = slabs
        self.blockers = defaultdict(list)
        self.world_barriers = []
        for group, height_key, fallback in (("walls", "wall_height", 3.0), ("columns", "column_height", 3.0),
                                             ("obstacles", "obstacle_height", 1.2)):
            for item in model[group]:
                if (item.get("type") == "walkable_void_mask"
                        or (item.get("type") == "IfcRailing" and item.get("ifc_entity_id") in self.rails)):
                    continue
                z = _number(item, model["defaults"], "z_offset", "z_offset", 0)
                h = _number(item, model["defaults"], "height", height_key, fallback)
                level = item["level_key"]
                local_blocker = z < HEADROOM_CLEAR and z+h > 0
                identity = item.get("manual_edit_id") or item.get("ifc_global_id")
                geom = _footprint(item)
                if geom is not None and not geom.is_empty:
                    if local_blocker:
                        self.blockers[level].append((identity, geom))
                    self.world_barriers.append((self.z[level] + z, self.z[level] + z + h, identity,
                                                item.get("type", group), geom))
        self.world_barrier_index = None
        self.stair_meshes = []
        for flight in model.get("vertical_connections", []):
            entity = flight.get("ifc_entity_id")
            mesh = meshes.get(entity)
            if flight["type"] == "stairway" and mesh is not None:
                triangles = mesh_triangles(mesh)
                if triangles.size:
                    x0, y0, _ = triangles.min(axis=(0, 1))
                    x1, y1, _ = triangles.max(axis=(0, 1))
                    self.stair_meshes.append((entity, flight.get("ifc_global_id") or str(entity), triangles,
                                              box(x0, y0, x1, y1)))
        self.stair_mesh_index = STRtree([entry[-1] for entry in self.stair_meshes])

    def stair_obstructions(self, probe, plane, receiver):
        for index in self.stair_mesh_index.query(probe, predicate="intersects"):
            entity, identity, triangles, _ = self.stair_meshes[index]
            if entity == receiver:
                continue
            # Only material above the walking plane and below the existing
            # clearance band counts. Ignore coincident landing boundaries.
            contact = walking_band_projection(triangles, plane, floor_tolerance=-SURFACE_MATCH_TOLERANCE)
            contact = contact.intersection(probe)
            if contact.area > AREA_EPS:
                yield identity, contact

    def barriers_in(self, probe):
        if self.world_barrier_index is None:
            self.world_barrier_index = STRtree([barrier[-1] for barrier in self.world_barriers])
        return (self.world_barriers[i] for i in self.world_barrier_index.query(probe, predicate="intersects"))

    def blocking_geometry(self, level, probe, *, physical_levels=False, walking_z=None, receiver=None):
        z = self.z[level] if walking_z is None else walking_z
        if physical_levels:
            hits = [(identity, shape.intersection(probe)) for base, top, identity, _, shape in self.barriers_in(probe)
                    if base < z + HEADROOM_CLEAR and top > z]
            if receiver is not None:
                hits.extend(self.stair_obstructions(probe, lambda x, y: z, receiver))
        else:
            hits = [(guid, geom.intersection(probe)) for guid, geom in self.blockers[level] if geom.intersects(probe)]
        hits.extend((entity, rail.on_floor(z).intersection(probe))
                    for entity, rail in self.rails.items() if rail.bounds.intersects(probe))
        hits.extend((slab["global_id"], slab["polygon"].intersection(probe))
                    for slab in self.slabs
                    if slab["z"] > z+.005 and slab["bottom_z"] < z+HEADROOM_CLEAR
                    and slab["polygon"].intersects(probe))
        return hits


def _end_clearance(bands, flight, frame, side, bounds, *, limit_sides=False, physical_levels=False):
    """Inspect the true edge and landing-side probe at the endpoint elevation."""
    level = flight[f"{side}_level"]
    x = 0 if side == "start" else frame.length
    a, b = bounds
    if side == "start":
        x0, x1 = -END_OVERLAP, 0.
    elif limit_sides:
        # At the receiving level, also inspect any walls projecting over the
        # stair. Their physical height decides whether they block this exit.
        x0, x1 = 0., frame.length + END_OVERLAP
    else:
        x0, x1 = x, x + END_OVERLAP
    probe = frame.world(box(x0, a, x1, b))
    obstructions = []
    blocked = False
    lo, hi = a, b
    walking_z = bands.z[level] + flight.get(f"{side}_z_offset", 0) if physical_levels else None
    for identity, hit in bands.blocking_geometry(level, probe, physical_levels=physical_levels, walking_z=walking_z,
                                                 receiver=flight.get("ifc_entity_id")):
        for part in _components(frame.local(hit)):
            if part.area <= AREA_EPS and (part.geom_type != "LineString" or part.length <= EDGE_NUMERIC_M):
                continue
            _, c, _, d = part.bounds
            if d-a <= EDGE_NUMERIC_M or b-c <= EDGE_NUMERIC_M:
                continue
            if limit_sides and c <= a+EDGE_NUMERIC_M and d < b-EDGE_NUMERIC_M:
                position = "left"
                lo = max(lo, d)
            elif limit_sides and d >= b-EDGE_NUMERIC_M and c > a+EDGE_NUMERIC_M:
                position = "right"
                hi = min(hi, c)
            else:
                position = "full" if c <= a+EDGE_NUMERIC_M and d >= b-EDGE_NUMERIC_M else "interior"
                blocked = True
            obstructions.append({"source": identity, "position": position,
                                 "overlap_m2": part.area, "lateral_bounds_m": [c, d]})
    if blocked or hi-lo <= EDGE_NUMERIC_M:
        return None, obstructions
    edge = LineString([frame.point(x, lo), frame.point(x, hi)])
    floor = bands.floors.get(level, Polygon())
    if (floor.buffer(EDGE_NUMERIC_M).intersection(edge).length < MIN_EDGE_CONTACT * edge.length
            or floor.intersection(frame.world(box(x0, lo, x1, hi))).area <= AREA_EPS):
        return None, obstructions
    return (lo, hi), obstructions


def _corridor_piece(flight, frame, bounds, index, total, reason, rail_ids):
    lo, hi = bounds
    x0, _, x1, _ = frame.local(Polygon(flight["polygon"])).bounds
    piece = {**flight, "source_width_m": flight["width"], "corridor_index": index,
             "corridor_count": total, "corridor_reason": reason, "corridor_rail_entity_ids": rail_ids,
             "source_bottom_edge": flight["bottom_edge"], "source_top_edge": flight["top_edge"],
             "width": round(hi-lo, 5), "corridor_lateral_bounds_m": [lo, hi],
             "polygon": [frame.point(x, y) for x, y in ((x0, lo), (x0, hi), (x1, hi), (x1, lo))],
             "bottom_edge": [frame.point(0, lo), frame.point(0, hi)],
             "top_edge": [frame.point(frame.length, hi), frame.point(frame.length, lo)]}
    if total > 1:
        piece["name"] = f"{flight['name']} [corridor {index}/{total}]"
    return piece


def _landing_corridor(flight, rails, floors):
    """Fit a rectangular export corridor between retained landing side rails.

    Only the generated end strip may hit a rail, within one serialization
    grid cell of the source edge. Never infer support from the extension.
    """
    if (flight["type"] != "stairway" or flight.get("direction_status") != "derived_from_geometry"
            or "corridor_index" in flight or not isinstance(flight.get("end_overlap"), dict)):
        return flight
    frame = StairFrame.from_flight(flight)
    lo, hi = 0., frame.width
    ids = set()
    for side, label in (("start", "bottom"), ("end", "top")):
        level = flight[side + "_level"]
        depth = flight["end_overlap"][label]
        if not depth or not rails.get(level):
            continue
        start = side == "start"
        left, right = (-depth, 0.) if start else (frame.length, frame.length + depth)
        strip = box(left, 0., right, frame.width)
        for rail, shape in rails[level]:
            local = frame.local(shape)
            hit = local.intersection(strip)
            if hit.area <= AREA_EPS:
                continue
            # A real intrusion into the flight, interior divider or unsupported
            # approach requires review. Do not mask it by narrowing the stair.
            core = box(EXPORT_GRID_M, 0., frame.length - EXPORT_GRID_M, frame.width)
            if (local.intersection(core).area > AREA_EPS
                    or flight["endpoint_support"][side]["status"] == "unresolved"
                    or flight[side + "_z_offset"] != 0
                    or level not in floors
                    or not floors[level].buffer(EXPORT_GRID_M).covers(frame.world(strip))):
                return flight
            _, a, _, b = hit.bounds
            if a <= EXPORT_GRID_M and b <= IMPLICIT_STAIR_SIDE_M:
                lo = max(lo, b)
            elif frame.width - b <= EXPORT_GRID_M and frame.width - a <= IMPLICIT_STAIR_SIDE_M:
                hi = min(hi, a)
            else:
                return flight
            ids.add(rail["ifc_entity_id"])
    if not ids or hi - lo <= 2 * IMPLICIT_STAIR_SIDE_M:
        return flight
    return _corridor_piece(flight, frame, (lo, hi), 1, 1, "landing_side_rails", sorted(ids))


def refine_stairs(model, source, meshes, supports, unit_scale, *, endpoint_bindings=None, geometry_corrections=None):
    """Evaluate each flight and retain provenance for every output corridor."""
    if not any(flight["type"] == "stairway" for flight in model["vertical_connections"]):
        return model["vertical_connections"], model["obstacles"]
    bands = WalkingBands(model, meshes, supports)
    if endpoint_bindings is not None:
        endpoint_bindings.index(model, supports)
    first, extra = [], []
    flight_counts = Counter(flight.get("ifc_global_id") for flight in model["vertical_connections"]
                            if flight["type"] == "stairway")
    substitutions = defaultdict(lambda: defaultdict(list))
    for flight in model["vertical_connections"]:
        if flight["type"] != "stairway":
            first.append(flight)
            continue
        source_flight = flight
        frame = StairFrame.from_flight(flight)
        interval = (0., frame.width)
        support = flight["endpoint_support"]
        if support["end"]["status"] == "unresolved":
            entity_id = flight["ifc_entity_id"]
            evidence, hit = propose_upper_end(flight, source.by_id(entity_id), meshes[entity_id],
                                              supports, bands.floors, bands.z, unit_scale)
            if hit is not None:
                level = hit["level_key"]
                proposal = {**flight, "end_level": level, "end_z_offset": 0.}
                clear, obstructions = _end_clearance(bands, proposal, frame, "end", interval, limit_sides=True)
                evidence["exit_obstructions"] = obstructions
                if clear is None:
                    evidence["reason"] = "exit_blocked" if obstructions else "no_clear_receiving_approach"
                else:
                    interval = clear
                    evidence["clear_exit_bounds_m"] = list(clear)
                    flight = proposal
                    support = {**support, "end": {
                        "status": "riser_adjusted", "reason": CORRECTION_REASON,
                        "level_key": level, "source_z": flight["z_top"], "surface_z": bands.z[level],
                        "delta_z": bands.z[level]-flight["z_top"], "source_global_id": hit["global_id"],
                        "contact_length_m": hit["exported_contact_m"],
                    }}
                    flight.update(level_match={**flight["level_match"], "end": "riser_adjusted"}, endpoint_support=support)
            support["end"]["tread_fallback"] = evidence

        if endpoint_bindings is not None:
            flight, engineering_interval = endpoint_bindings.refine(
                flight, source_flight, frame, meshes[flight["ifc_entity_id"]], bands, _end_clearance,
            )
            support = flight["endpoint_support"]
            if engineering_interval is not None:
                interval = engineering_interval

        corridors, reason, rail_ids, slots = None, "no_continuous_rail", [], []
        if flight["direction_status"] == "derived_from_geometry" and bands.rails:
            start_z = bands.z[flight["start_level"]] + flight["start_z_offset"]
            end_z = bands.z[flight["end_level"]] + flight["end_z_offset"]
            corridors, reason, rail_ids, slots = corridor_layout(frame, start_z, end_z, bands.rails)
        if corridors:
            corridors = [(max(a, interval[0]), min(b, interval[1])) for a, b in corridors]
            if any(b-a <= EDGE_NUMERIC_M or any(
                    support[side]["status"] != "unresolved"
                    and _end_clearance(bands, flight, frame, side, (a, b))[0] is None
                    for side in ("start", "end")) for a, b in corridors):
                corridors, reason, rail_ids = None, "corridor_approach_unproven", []
        if reason != "no_continuous_rail":
            flight["railing_treatment"] = {"reason": reason, "source_rail_entity_ids": rail_ids,
                                           "unrepresented_divider_slots_m": slots}
        if corridors:
            mask = frame.world(box(0, 0, frame.length, frame.width))
            for entity in rail_ids:
                for level in {flight["start_level"], flight["end_level"]}:
                    substitutions[entity][level].append(mask)
        elif interval != (0., frame.width):
            corridors, reason = [interval], "clear_receiving_exit"

        if geometry_corrections is not None:
            edit = geometry_corrections.corridor(flight, frame, interval, bands, corridors,
                                                 flight_counts[flight["ifc_global_id"]] == 1)
            if edit is not None:
                flight = {**flight,
                          "automatic_corridor_candidate": {"intervals_m": corridors or [[0., frame.width]],
                                                           "reason": reason, "rail_entity_ids": rail_ids},
                          "engineering_corridor_uid": edit["uid"], "engineering_corridor_revision": edit["revision"]}
                corridors, reason = edit["payload"]["intervals_m"], "engineering_corridor_set"

        if corridors:
            pieces = [_corridor_piece(flight, frame, ab, index, len(corridors), reason, rail_ids)
                      for index, ab in enumerate(corridors, 1)]
            first.append(pieces[0])
            extra.extend(pieces[1:])
        else:
            first.append(flight)

    flights = first + extra
    obstacles = export_rail_continuations(model["obstacles"], bands.rails, substitutions, bands.floors, bands.z)
    rails = defaultdict(list)
    for obstacle in obstacles:
        if (obstacle.get("type") == "IfcRailing" and obstacle.get("railing_role") == "floor_continuation"
                and obstacle["z_offset"] < HEADROOM_CLEAR and obstacle["height"] + obstacle["z_offset"] > 0):
            rails[obstacle["level_key"]].append((obstacle, Polygon(obstacle["polygon"])))
    if rails:
        flights = [_landing_corridor(f, rails, bands.floors) for f in flights]
    return flights, obstacles


def stair_source_mapping(flights):
    """Persistent identity is the IFC GlobalId and corridor index. Keys are export-local."""
    groups = {}
    for flight in flights:
        if flight["type"] != "stairway":
            continue
        guid = flight["ifc_global_id"]
        index = flight.get("corridor_index", 1)
        identity = f"{guid or flight['ifc_entity_id']}:{index}"
        flight["stair_output_identity"] = identity
        group = groups.setdefault(guid or flight["ifc_entity_id"],
                                  {"source_global_id": guid, "source_entity_id": flight["ifc_entity_id"],
                                   "source_parent_global_id": flight["ifc_parent_global_id"], "outputs": []})
        group["outputs"].append({"key": flight["key"], "identity": identity, "corridor_index": index,
                                 "width_m": flight["width"]})
    return list(groups.values())
