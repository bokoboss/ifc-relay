"""Compare source railing triangles and exported extrusions at walking surfaces.

All coordinates are world metres. Flights use the inclined plane between the
exported endpoints. Contact with that plane is distinct from clear width,
individual stair treads, and the collision rules in Viswalk.
"""
from collections import defaultdict

from shapely import get_coordinates
from shapely.geometry import MultiPoint, Point, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from connectivity_service import HEADROOM_CLEAR
from ifc_vertical_service import SURFACE_MATCH_TOLERANCE


def _components(shape):
    if not shape.is_empty:
        if hasattr(shape, "geoms"):
            for child in shape.geoms:
                yield from _components(child)
        else:
            yield shape


def _clipped_vertices(vertices, region):
    """Extrema of an affine triangle over each connected part of its XY clip."""
    hull = MultiPoint([(x, y) for x, y, z in vertices]).convex_hull
    if not hull.intersects(region):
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
    a, b, c, d = target["polygon"]
    x, y = (a[0]+b[0])/2, (a[1]+b[1])/2
    dx, dy = (c[0]+d[0])/2-x, (c[1]+d[1])/2-y
    start = levels[target["start_level"]] + target["start_z_offset"]
    rise = levels[target["end_level"]] + target["end_z_offset"] - start
    slope = rise / (dx*dx + dy*dy)
    return x, y, start, slope*dx, slope*dy


def _clip_positive(points, signed_distance):
    """Clip a convex polygon at an affine half-space in world coordinates."""
    clipped = []
    for a, b in zip(points, points[1:] + points[:1]):
        da, db = signed_distance(*a), signed_distance(*b)
        if da >= 0:
            clipped.append(a)
        if (da < 0 < db) or (db < 0 < da):
            t = da / (da - db)
            clipped.append(tuple(u + t*(v-u) for u, v in zip(a, b)))
    return clipped


def _projection(points):
    return MultiPoint([p[:2] for p in points]).convex_hull


def railing_interference(levels, areas, flights, obstacles, meshes):
    heights = {level["key"]: level["z"] for level in levels}
    voids = defaultdict(list)
    rails = defaultdict(list)
    for obstacle in obstacles:
        if obstacle.get("type") == "walkable_void_mask":
            voids[obstacle["level_key"]].append(Polygon(obstacle["polygon"]))
        if obstacle.get("type") == "IfcRailing":
            rails[obstacle["ifc_entity_id"]].append(obstacle)
    if not rails:
        return []

    targets = flights + [a for a in areas if a.get("generated_level") and a.get("landing_support")]
    regions = []
    for target in targets:
        region = Polygon(target["polygon"])
        if voids.get(target.get("level_key")):
            region = region.difference(unary_union(voids[target["level_key"]]))
        regions.append(region)
    tree = STRtree(regions)
    rows = []
    for entity_id, parts in rails.items():
        mesh = meshes[entity_id]
        coords = mesh["vertices"]
        points = list(zip(coords[::3], coords[1::3], coords[2::3]))
        indices = mesh["indices"]
        faces = [[points[i] for i in indices[n:n+3]] for n in range(0, len(indices), 3)]
        # Storey copies share the source footprint and differ in level/Z extent.
        footprint = Polygon(parts[0]["polygon"])
        for index in sorted(tree.query(footprint, predicate="intersects")):
            target = targets[index]
            region = regions[index].intersection(footprint)
            if region.area == 0:
                continue
            x0, y0, z0, sx, sy = _surface_plane(target, heights)

            def surface_z(x, y):
                return z0 + sx*(x-x0) + sy*(y-y0)

            extrusions = []
            extrusion_contacts = []
            tol = SURFACE_MATCH_TOLERANCE
            corners = list(box(*region.bounds).exterior.coords)[:-1]
            for part in parts:
                base = heights[part["level_key"]] + part["z_offset"]
                top = base + part["height"]
                strip = _clip_positive(corners, lambda x, y: surface_z(x, y) - base + tol)
                strip = _clip_positive(strip, lambda x, y: top - surface_z(x, y) + tol)
                contact = _projection(strip).intersection(region)
                extrusion_contacts.append(contact)
                extrusions.append({"key": part["key"], "level_key": part["level_key"],
                                   "world_z": [base, top], "at_reference_plane": not contact.is_empty})
            source_z = []
            distances = []
            above, below = [], []
            at_plane = in_band = False
            for face in faces:
                intersects = False
                for clipped in _clipped_vertices(face, region):
                    intersects = True
                    source_z.extend(z for x, y, z in clipped)
                    clearance = [z - surface_z(x, y) for x, y, z in clipped]
                    lo, hi = min(clearance), max(clearance)
                    distances.extend((lo, hi))
                    at_plane |= lo <= tol and hi >= -tol
                    in_band |= lo < HEADROOM_CLEAR and hi >= 0
                if intersects:
                    above.append(_projection(_clip_positive(face, lambda x,y,z: z - surface_z(x,y) + tol)))
                    below.append(_projection(_clip_positive(face, lambda x,y,z: surface_z(x,y) - z + tol)))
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
            rows.append({"source_global_id": parts[0]["ifc_global_id"], "target_key": target["key"],
                         "target_type": "flight" if "start_level" in target else "generated_landing",
                         "target_source_global_ids": target.get("ifc_source_global_ids") or [target.get("ifc_global_id")],
                         "target_levels": [target["start_level"], target["end_level"]] if "start_level" in target
                                          else [target["level_key"]],
                         "xy_overlap_m2": region.area, "extrusions": extrusions,
                         "extrusion_plane_area_outside_source_z_bracket_m2": unsupported_area if source_z else None,
                         "source_world_z": [min(coords[2::3]), max(coords[2::3])],
                         "local_source_world_z": [min(source_z), max(source_z)] if source_z else None,
                         "source_minus_plane_m": [min(distances), max(distances)] if distances else None,
                         "source_face_in_walking_band": in_band if source_z else None,
                         "reason": reason, "disposition": "engineering_review"})
    return rows
