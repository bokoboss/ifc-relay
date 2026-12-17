"""Geometry evidence and application for corridor sets and railing projection clips."""
from collections import Counter, defaultdict
import math

from shapely import from_wkb
from shapely.geometry import LineString, MultiPoint, Polygon, box
from shapely.ops import unary_union

from ifc_relay.engineering.connectivity_service import HEADROOM_CLEAR
from ifc_relay.engineering.engineering_edits import binding_matches, digest, geometry_signature
from ifc_relay.ifc.ifc_vertical_service import END_OVERLAP, SURFACE_MATCH_TOLERANCE
from ifc_relay.engineering.manual_edits import validate_edit
from ifc_relay.ifc.semantic_geometry import polygon_components, split_out_holes
from ifc_relay.engineering.stair_geometry import AREA_EPS, EDGE_NUMERIC_M, EXPORT_GRID_M, mesh_triangles, walking_band_projection
from ifc_relay.engineering.stair_railings import IMPLICIT_STAIR_SIDE_M


def corridor_problem(payload, issue):
    intervals = payload["intervals_m"]
    previous = None
    for lo, hi in intervals:
        if not math.isfinite(lo) or not math.isfinite(hi) or lo < 0 or hi - lo <= 2 * EDGE_NUMERIC_M:
            return "Each corridor needs finite, increasing bounds and positive width."
        if previous is not None and lo - previous <= 2 * IMPLICIT_STAIR_SIDE_M:
            return "Corridors must be ordered and separated by more than 0.20 m for the engine side strips."
        if not any(a <= lo and hi <= b for a, b in issue["clear_intervals_m"]):
            return "A corridor exceeds the verified run or the clear approach at an endpoint."
        previous = hi
    return None


def clip_problem(payload, issue):
    problem = validate_edit({"kind": "obstacle", **payload})
    if problem:
        return problem
    mask = Polygon(payload["polygon"])
    scope = from_wkb(issue["emitted_wkb"])
    excess = from_wkb(issue["excess_wkb"])
    removed = scope.intersection(mask)
    if mask.difference(scope.envelope.buffer(EXPORT_GRID_M)).area > AREA_EPS:
        return "The mask must stay inside the selected export footprint bounds."
    if removed.area <= AREA_EPS:
        return "The mask must cover some excess export projection."
    if removed.difference(excess).area > AREA_EPS:
        return "The mask touches source-protected barrier coverage."
    return None


def _clear_bands(bounds, forbidden):
    lo, hi = bounds
    result = []
    for a, b in sorted(forbidden):
        if a >= hi:
            break
        if b <= lo:
            continue
        if a - lo > 2 * EDGE_NUMERIC_M:
            result.append([lo, a])
        lo = max(lo, b)
    if hi - lo > 2 * EDGE_NUMERIC_M:
        result.append([lo, hi])
    return result


def _slab_over_run(slab, flight, frame, elevations):
    """Exclude only the material in the proven local floor/flight joint."""
    shape = frame.local(slab["polygon"])
    guid = slab["global_id"]
    if not guid:
        return shape
    for index, end in enumerate(("start", "end")):
        support = flight["endpoint_support"][end]
        if (support.get("source_global_id") != guid or slab["level_key"] != flight[f"{end}_level"]
                or abs(slab["z"] - elevations[index]) > SURFACE_MATCH_TOLERANCE):
            continue
        x = 0 if end == "start" else frame.length
        outside = (x - END_OVERLAP, x) if end == "start" else (x, x + END_OVERLAP)
        edge = LineString([(x, 0), (x, frame.width)])
        joint = shape.intersection(box(x-END_OVERLAP, 0, x+END_OVERLAP, frame.width))
        parts = [part for part in polygon_components(joint) if part.intersection(edge).length > EDGE_NUMERIC_M
                 and part.intersection(box(outside[0], 0, outside[1], frame.width)).area > AREA_EPS]
        if parts:
            shape = shape.difference(unary_union(parts))
    return shape


def _corridor_clearance(flight, frame, bounds, bands):
    levels = [flight[f"{end}_level"] for end in ("start", "end")]
    elevations = [bands.z[level] + flight[f"{end}_z_offset"] for level, end in zip(levels, ("start", "end"))]
    start_z, end_z = elevations
    span = end_z - start_z
    ends = flight["endpoint_support"]
    if flight["direction_status"] != "derived_from_geometry" or span <= 0:
        return [], [], []

    run = frame.world(box(0, 0, frame.length, frame.width))
    slope = span / frame.length

    def plane(x, y):
        return start_z + slope * ((x-frame.origin[0])*frame.run[0] + (y-frame.origin[1])*frame.run[1])

    physical = []
    # Intersect footprints with the portion of the incline where the effective
    # obstacle height overlaps the walking band. Includes project plan edits.
    barriers = [(base, top, source, kind, frame.local(shape))
                for base, top, source, kind, shape in bands.barriers_in(run)]
    barriers.extend((slab["bottom_z"], slab["z"], slab["global_id"], "slab",
                     _slab_over_run(slab, flight, frame, elevations))
                    for slab in bands.slabs if slab["polygon"].intersects(run))
    for base, top, source, kind, shape in barriers:
        left = max(0., (base - HEADROOM_CLEAR - start_z) / slope)
        right = min(frame.length, (top - start_z) / slope)
        if right - left > EDGE_NUMERIC_M:
            contact = shape.intersection(box(left, 0, right, frame.width))
            if contact.area > AREA_EPS:
                physical.append((kind, source, contact))
    physical.extend(("source_stair_flight", source, frame.local(contact))
                    for source, contact in bands.stair_obstructions(run, plane, flight.get("ifc_entity_id")))
    # Rail findings are already reported independently from source meshes.
    blocked = [shape for _, _, shape in physical]
    blocked.extend(frame.local(walking_band_projection(rail.triangles, plane, include_face_traces=True))
                   .intersection(box(0, 0, frame.length, frame.width))
                   for rail in bands.rails.values() if rail.bounds.intersects(run))

    approvable = True
    for index, end in enumerate(("start", "end")):
        level, z = levels[index], elevations[index]
        if ends[end]["status"] == "unresolved" or abs(z - bands.z[level]) > SURFACE_MATCH_TOLERANCE:
            approvable = False
            continue
        left, right = (-END_OVERLAP, 0) if end == "start" else (frame.length, frame.length + END_OVERLAP)
        probe = frame.world(box(left, 0, right, frame.width))
        floor = bands.floors.get(level, Polygon())
        if ends[end].get("receiving_approach_wkb"):
            floor = floor.intersection(from_wkb(ends[end]["receiving_approach_wkb"]))
        blocked.append(frame.local(probe.difference(floor.buffer(EDGE_NUMERIC_M))))
        approach = [(source, frame.local(hit)) for source, hit in bands.blocking_geometry(
            level, probe, physical_levels=True, walking_z=z, receiver=flight.get("ifc_entity_id"))]
        blocked.extend(part for _, part in approach)
        physical.extend(("approach_obstruction", source, part) for source, part in approach if part.area > AREA_EPS)
    geometry = unary_union([part for part in blocked if not part.is_empty])
    from ifc_relay.engineering.railing_diagnostics import _components
    forbidden = [(part.bounds[1] - EDGE_NUMERIC_M, part.bounds[3] + EDGE_NUMERIC_M)
                 for part in _components(geometry)]
    return _clear_bands(bounds, forbidden) if approvable else [], geometry_signature(geometry), physical


class GeometryCorrections:
    def __init__(self, edits, evidence, source_sha256):
        self.edits = defaultdict(list)
        self.outcomes = {}
        self.corridor_issues = []
        self.barrier_issues = []
        self.physical_obstructions = []
        self.evidence = evidence
        self.source_sha256 = source_sha256
        for edit in edits:
            self.edits[edit["issue_id"]].append(edit)
            self.outcomes[edit["uid"]] = {
                "revision": edit["revision"], "state": "stale", "issue_state": "unverified",
                "detail": "The correction target or its geometry evidence changed.",
            }

    def _proven_edit(self, issue, problem):
        edits = self.edits[issue["id"]]
        if len(edits) > 1:
            for edit in edits:
                self.outcomes[edit["uid"]].update(state="conflict", detail="Multiple corrections own this target.")
            return None
        if not edits or not issue["editable"]:
            return None
        edit = edits[0]
        if (edit["schema_version"] == 1 and edit["target"] == issue["target"]
                and edit["target_fingerprint"] == issue["target_fingerprint"]
                and binding_matches(edit, self.source_sha256) and problem(edit["payload"], issue) is None):
            return edit
        return None

    def corridor(self, flight, frame, interval, bands, automatic, unique):
        guid = flight.get("ifc_global_id")
        refs = [self.evidence.stable_level_ref(flight[f"{end}_level"]) for end in ("start", "end")]
        clear, obstructions, physical = _corridor_clearance(flight, frame, interval, bands)
        can_bind = bool(guid and all(refs) and unique)
        target = {"flight_global_id": guid}
        endpoint_evidence = [
            [self.evidence.fingerprint(flight[f"{end}_level"], {"role": end}),
             flight[f"{end}_z_offset"], flight["endpoint_support"][end].get("receiving_surface_id"),
             flight["endpoint_support"][end].get("engineering_edit_uid"),
             flight["endpoint_support"][end].get("engineering_edit_revision")]
            for end in ("start", "end")
        ] if can_bind else []
        current = automatic or [list(interval)]
        issue = {
            "id": digest(["corridor_set", guid]), "kind": "corridor_set", "guid": guid, "target": target,
            "level_key": flight["start_level"], "point": frame.point(frame.length / 2, frame.width / 2),
            "origin": frame.origin.tolist(), "run": frame.run.tolist(), "cross": frame.cross.tolist(),
            "length_m": frame.length, "width_m": frame.width, "clear_intervals_m": clear,
            "endpoint_dependencies": [uid for end in ("start", "end")
                                      if (uid := flight["endpoint_support"][end].get("engineering_edit_uid"))],
            "automatic_intervals_m": current, "effective_intervals_m": current,
            "editable": bool(clear) and can_bind,
            "target_fingerprint": digest([target, refs, endpoint_evidence, flight["bottom_edge"], flight["top_edge"],
                                          flight.get("steps"), interval, clear, obstructions]),
        }
        issue["finding_open"] = bool(corridor_problem({"intervals_m": current}, issue))
        if guid:
            self.corridor_issues.append(issue)
        edit = self._proven_edit(issue, corridor_problem) if can_bind else None
        if edit is not None:
            issue["effective_intervals_m"] = edit["payload"]["intervals_m"]
            issue["finding_open"] = False
            self.outcomes[edit["uid"]].update(state="applied", issue_state="open", level_key=flight["start_level"],
                                               detail="Corridors emitted within the verified clearance.")
        intervals = issue["effective_intervals_m"]
        issue["measured_widths_m"] = [round(hi - lo, 5) for lo, hi in intervals]
        occupied = unary_union([box(-END_OVERLAP, lo, frame.length + END_OVERLAP, hi).buffer(-EXPORT_GRID_M)
                                for lo, hi in intervals])
        sources = defaultdict(list)
        for kind, source, shape in physical:
            overlap = shape.intersection(occupied)
            if overlap.area > AREA_EPS:
                sources[kind, source].append(overlap)
        if sources:
            self.physical_obstructions.append({
                "flight_global_id": guid, "flight_entity_id": flight.get("ifc_entity_id"),
                "sources": [{"kind": kind, "source_id": source, "overlap_m2": unary_union(parts).area}
                            for (kind, source), parts in sorted(sources.items(), key=lambda entry: str(entry[0]))],
            })
        return edit

    def clip_railings(self, obstacles, meshes):
        groups = defaultdict(list)
        for item in obstacles:
            if item.get("type") == "IfcRailing" and item.get("ifc_global_id"):
                groups[item["ifc_global_id"], item["level_key"]].append(item)
        refs = Counter((guid, digest(ref)) for guid, level in groups
                       if (ref := self.evidence.stable_level_ref(level)) is not None)
        replacements = {}
        mesh_evidence = {}
        for (guid, level), parts in sorted(groups.items()):
            ref = self.evidence.stable_level_ref(level)
            entities = {part["ifc_entity_id"] for part in parts}
            if ref is None or refs[guid, digest(ref)] != 1 or len(entities) != 1:
                continue
            entity = next(iter(entities))
            mesh = meshes.get(entity)
            if mesh is None:
                continue
            if entity not in mesh_evidence:
                triangles = mesh_triangles(mesh)
                plan = unary_union([MultiPoint(triangle[:, :2]).convex_hull for triangle in triangles])
                mesh_evidence[entity] = (plan.buffer(EXPORT_GRID_M), digest([mesh["vertices"], mesh["indices"]]))
            protected, mesh_hash = mesh_evidence[entity]
            if protected.is_empty:
                continue
            emitted = unary_union([Polygon(part["polygon"]) for part in parts])
            excess = emitted.difference(protected)
            if excess.area <= AREA_EPS:
                continue
            point = excess.representative_point()
            target = {"barrier_global_id": guid, "level_ref": ref}
            issue = {
                "id": digest(["barrier_projection_clip", target]), "kind": "barrier_projection_clip", "guid": guid,
                "target": target, "level_key": level, "point": [point.x, point.y], "editable": True,
                "target_fingerprint": digest([target, mesh_hash, self.evidence.levels[level]["z"],
                    sorted([geometry_signature(Polygon(part["polygon"])), part["height"], part["z_offset"]]
                           for part in parts)]),
                "emitted_wkb": geometry_signature(emitted), "excess_wkb": geometry_signature(excess),
                "protected_outlines": [_outline(piece) for piece in polygon_components(protected)],
                "excess_outlines": [_outline(piece) for piece in polygon_components(excess)],
                "excess_area_m2": excess.area, "finding_open": True,
            }
            self.barrier_issues.append(issue)
            edit = self._proven_edit(issue, clip_problem)
            if edit is None:
                continue
            mask = Polygon(edit["payload"]["polygon"])
            changed = {}
            for part in parts:
                shape = Polygon(part["polygon"])
                if shape.intersection(mask).area <= AREA_EPS:
                    continue
                residue = shape.difference(mask)
                pieces = [piece for component in polygon_components(residue) for piece in split_out_holes(component)]
                if (any(not piece.is_valid or piece.interiors for piece in pieces)
                        or residue.symmetric_difference(unary_union(pieces)).area > AREA_EPS):
                    changed = None
                    break
                changed[id(part)] = [{**part, "polygon": _outline(piece),
                                      "engineering_edit_uid": edit["uid"], "engineering_edit_revision": edit["revision"]}
                                     for piece in pieces]
            if changed is None:
                self.outcomes[edit["uid"]]["detail"] = "The clip cannot preserve the remaining export geometry."
                continue
            replacements.update(changed)
            issue["finding_open"] = excess.difference(mask).area > AREA_EPS
            self.outcomes[edit["uid"]].update(state="applied", level_key=level,
                issue_state="open" if issue["finding_open"] else "resolved",
                removed_projection_m2=emitted.intersection(mask).area,
                detail="Only excess projection was removed from the selected level.")
        return [piece for part in obstacles for piece in replacements.get(id(part), [part])]


def _outline(polygon):
    return [list(point) for point in polygon.exterior.coords[:-1]]
