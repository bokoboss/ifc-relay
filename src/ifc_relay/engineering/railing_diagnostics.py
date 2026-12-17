"""Compare source railing triangles and exported extrusions at walking surfaces.

All coordinates are world metres. Flights use the inclined plane between the
exported endpoints. Contact with that plane is distinct from clear width,
individual stair treads, and the collision rules in Viswalk.
"""
from collections import defaultdict

import numpy as np
from shapely import convex_hull, covers, get_coordinates, multipoints, prepare
from shapely.geometry import MultiPoint, Point, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from ifc_relay.engineering.connectivity_service import HEADROOM_CLEAR
from ifc_relay.engineering.engineering_edits import geometry_signature
from ifc_relay.ifc.ifc_vertical_service import SURFACE_MATCH_TOLERANCE
from ifc_relay.engineering.stair_geometry import AREA_EPS, EXPORT_GRID_M, clip_positive as _clip_positive, walking_band_projection


def _components(shape):
    if not shape.is_empty:
        if hasattr(shape, "geoms"):
            for child in shape.geoms:
                yield from _components(child)
        else:
            yield shape


def _clipped_vertices(vertices, hull, region):
    """Extrema of an affine triangle over each connected part of its XY clip."""
    if region.covers(hull):
        yield vertices
        return
    (x0, y0, z0), (x1, y1, z1), (x2, y2, z2) = vertices
    dx1, dy1, dx2, dy2 = x1-x0, y1-y0, x2-x0, y2-y0
    det = dx1 * dy2 - dx2 * dy1
    for part in _components(hull.intersection(region)):
        coords = get_coordinates(part).tolist()
        if det and hull.geom_type == "Polygon":
            dzdx = ((z1-z0)*dy2 - (z2-z0)*dy1) / det
            dzdy = (dx1*(z2-z0) - dx2*(z1-z0)) / det
            yield [(x, y, z0 + dzdx*(x-x0) + dzdy*(y-y0)) for x, y in coords]
        else:
            # A vertical face projects to a line or point. At a clipped end
            # its lowest and highest Z are on the edges of the source triangle.
            clipped = [p for p in vertices if part.covers(Point(p[:2]))]
            for a, b in zip(vertices, vertices[1:] + vertices[:1]):
                axis = 0 if abs(b[0]-a[0]) >= abs(b[1]-a[1]) else 1
                span = b[axis] - a[axis]
                if span:
                    for xy in coords:
                        t = (xy[axis] - a[axis]) / span
                        if 0 <= t <= 1:
                            clipped.append((*xy, a[2] + t*(b[2]-a[2])))
            if clipped:
                yield clipped


def _surface_plane(target, levels):
    if "start_level" not in target:
        return (0., 0., levels[target["level_key"]], 0., 0.)
    a, b = target.get("bottom_edge", target["polygon"][:2])
    c, d = target.get("top_edge", target["polygon"][2:])
    x, y = (a[0]+b[0])/2, (a[1]+b[1])/2
    dx, dy = (c[0]+d[0])/2-x, (c[1]+d[1])/2-y
    start = levels[target["start_level"]] + target["start_z_offset"]
    rise = levels[target["end_level"]] + target["end_z_offset"] - start
    slope = rise / (dx*dx + dy*dy)
    return x, y, start, slope*dx, slope*dy


def _projection(points):
    return MultiPoint([p[:2] for p in points]).convex_hull


def railing_interference(levels, areas, flights, obstacles, meshes, *, source_rails=None):
    heights = {level["key"]: level["z"] for level in levels}
    voids = defaultdict(list)
    rails = defaultdict(list)
    for obstacle in obstacles:
        if obstacle.get("type") == "walkable_void_mask":
            voids[obstacle["level_key"]].append(Polygon(obstacle["polygon"]))
        if obstacle.get("type") == "IfcRailing":
            rails[obstacle["ifc_entity_id"]].append(obstacle)
    identities = dict(source_rails or {})
    identities.update({entity: parts[0]["ifc_global_id"] for entity, parts in rails.items()})
    if not identities:
        return []

    targets = flights + [a for a in areas if a.get("generated_level") and a.get("landing_support")]
    regions = []
    for target in targets:
        region = Polygon(target["polygon"])
        if voids.get(target.get("level_key")):
            region = region.difference(unary_union(voids[target["level_key"]]))
        regions.append(region)
        prepare(region)
    tree = STRtree(regions)
    rows = []
    for entity_id, guid in identities.items():
        parts = rails[entity_id]
        mesh = meshes[entity_id]
        coords = mesh["vertices"]
        vertices = np.asarray(coords).reshape(-1, 3)
        triangles = vertices[np.asarray(mesh["indices"], dtype=int).reshape(-1, 3)]
        projections = convex_hull(multipoints(triangles[:, :, :2]))
        face_tree = STRtree(projections)
        faces = triangles.tolist()
        world_z = [min(coords[2::3]), max(coords[2::3])]
        part_footprints = [Polygon(part["polygon"]) for part in parts]
        footprint = unary_union(part_footprints)
        prepare(footprint)
        inside_footprint = covers(footprint, projections)
        bounds = box(vertices[:, 0].min(), vertices[:, 1].min(), vertices[:, 0].max(), vertices[:, 1].max())
        search_extent = bounds.union(footprint.envelope).envelope
        for index in sorted(tree.query(search_extent, predicate="intersects")):
            target = targets[index]
            region = regions[index]
            exported = region.intersection(footprint)
            face_ids = face_tree.query(region, predicate="intersects")
            if exported.area == 0 and len(face_ids) == 0:
                continue
            x0, y0, z0, sx, sy = _surface_plane(target, heights)

            def surface_z(x, y):
                return z0 + sx*(x-x0) + sy*(y-y0)

            extrusions = []
            extrusion_contacts = []
            tol = SURFACE_MATCH_TOLERANCE
            corners = list(box(*region.bounds).exterior.coords)[:-1]
            target_levels = ([target["start_level"], target["end_level"]] if "start_level" in target
                             else [target["level_key"]])
            same_level = []
            overlap_by_level = defaultdict(list)
            for part, part_footprint in zip(parts, part_footprints):
                base = heights[part["level_key"]] + part["z_offset"]
                top = base + part["height"]
                strip = _clip_positive(corners, lambda x, y: surface_z(x, y) - base + tol)
                strip = _clip_positive(strip, lambda x, y: top - surface_z(x, y) + tol)
                actual_overlap = part_footprint.intersection(region)
                if part["level_key"] in target_levels:
                    same_level.append(actual_overlap)
                    if actual_overlap.area > AREA_EPS:
                        overlap_by_level[part["level_key"]].append(actual_overlap)
                contact = _projection(strip).intersection(actual_overlap)
                extrusion_contacts.append(contact)
                extrusions.append({"key": part["key"], "level_key": part["level_key"],
                                   "world_z": [base, top], "at_reference_plane": not contact.is_empty})
            source_z = []
            distances = []
            above, below = [], []
            at_plane = in_band = outside_footprint = False
            for face_id in face_ids:
                face, hull = faces[face_id], projections[face_id]
                intersects = False
                for clipped in _clipped_vertices(face, hull, region):
                    intersects = True
                    source_z.extend(z for x, y, z in clipped)
                    clearance = [z - surface_z(x, y) for x, y, z in clipped]
                    lo, hi = min(clearance), max(clearance)
                    distances.extend((lo, hi))
                    at_plane |= lo <= tol and hi >= -tol
                    in_band |= lo < HEADROOM_CLEAR and hi >= 0
                if intersects:
                    clearance = [z - surface_z(x, y) for x, y, z in face]
                    lo, hi = min(clearance), max(clearance)
                    if lo >= -tol:
                        above.append(hull)
                    elif hi >= -tol:
                        above.append(_projection(_clip_positive(face, lambda x,y,z: z - surface_z(x,y) + tol)))
                    if hi <= tol:
                        below.append(hull)
                    elif lo <= tol:
                        below.append(_projection(_clip_positive(face, lambda x,y,z: surface_z(x,y) - z + tol)))
                    if not outside_footprint and not inside_footprint[face_id] and lo <= tol and hi >= -tol:
                        band = _clip_positive(face, lambda x,y,z: z - surface_z(x,y) + tol)
                        band = _clip_positive(band, lambda x,y,z: surface_z(x,y) - z + tol)
                        local_contact = _projection(band).intersection(region)
                        outside_footprint = not local_contact.difference(footprint).is_empty
            # Even a closed solid with no face ON the plane can enclose it.
            # Local Z bracketing bounds all possible occupied XY positions.
            # Projected vertical faces are lines and points. They contribute
            # to the face-contact test above but never to a square-metre total.
            upper_projection = unary_union([p for p in above if p.area > 0])
            lower_projection = unary_union([p for p in below if p.area > 0])
            bracket = upper_projection.intersection(lower_projection)
            contact_area = unary_union([piece for c in extrusion_contacts for piece in _components(c)
                                        if piece.area > 0])
            unsupported_area = contact_area.difference(bracket).area
            if not source_z:
                reason = "no_source_face_in_projected_overlap"
            elif at_plane:
                reason = "source_face_at_reference_plane"
            elif not bracket.is_empty and bracket.intersects(region):
                reason = "source_extents_bracket_reference_plane"
            elif any(p["at_reference_plane"] for p in extrusions):
                reason = "extrusion_only_at_reference_plane"
            else:
                reason = "xy_overlap_without_plane_contact"
            plan_overlap = unary_union(same_level)
            physical_overlap = (walking_band_projection(triangles[face_ids], surface_z).intersection(region)
                                if in_band else Polygon())
            side_noise = region.boundary.buffer(EXPORT_GRID_M)
            if plan_overlap.area > AREA_EPS and plan_overlap.difference(side_noise).area <= AREA_EPS and (
                    physical_overlap.difference(side_noise).area <= AREA_EPS):
                overlap_class = "possible_numerical_grid_contact"
            elif physical_overlap.area > AREA_EPS:
                overlap_class = "physical_walking_band"
            elif plan_overlap.area > AREA_EPS:
                overlap_class = "exported_projection_only"
            else:
                overlap_class = "no_positive_area_overlap"
            rows.append({"source_global_id": guid, "target_key": target["key"],
                         "target_type": "flight" if "start_level" in target else "generated_landing",
                         "target_source_global_ids": target.get("ifc_source_global_ids") or [target.get("ifc_global_id")],
                         "target_levels": target_levels,
                         "xy_overlap_m2": exported.area, "extrusions": extrusions,
                         "same_level_overlap_m2": plan_overlap.area,
                         "projection_overlap": [{"level_key": key, "wkb": geometry_signature(unary_union(parts))}
                                                for key, parts in sorted(overlap_by_level.items())],
                         "source_walking_band_overlap_m2": physical_overlap.area,
                         "overlap_class": overlap_class,
                         "source_face_at_plane_outside_exported_footprint": outside_footprint,
                         "extrusion_plane_area_outside_source_z_bracket_m2": unsupported_area if source_z else None,
                         "source_world_z": world_z,
                         "local_source_world_z": [min(source_z), max(source_z)] if source_z else None,
                         "source_minus_plane_m": [min(distances), max(distances)] if distances else None,
                         "source_face_in_walking_band": in_band if source_z else None,
                         "reason": reason, "disposition": "engineering_review"})
    return rows
