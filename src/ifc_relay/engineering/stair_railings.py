"""Use continuous source rails to bound straight stair corridors."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from shapely import set_precision
from shapely.geometry import MultiPoint, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree

from ifc_relay.engineering.connectivity_service import HEADROOM_CLEAR
from ifc_relay.engineering.railing_diagnostics import _clipped_vertices, _components
from ifc_relay.ifc.semantic_geometry import polygon_components, split_out_holes
from ifc_relay.engineering.stair_geometry import AREA_EPS, EDGE_NUMERIC_M, EXPORT_GRID_M, mesh_triangles, walking_band_projection


# Viswalk adds a 0.10 m obstacle along both sides of a rectangular ramp.
# This is a representation constraint on parallel objects.
IMPLICIT_STAIR_SIDE_M = .10


@dataclass
class RailSource:
    triangles: object
    bounds: Polygon
    z_min: float
    z_max: float
    floor_projections: dict = field(default_factory=dict)
    face_index: STRtree | None = None

    def on_floor(self, z):
        if z not in self.floor_projections:
            self.floor_projections[z] = walking_band_projection(self.triangles, lambda x, y: z, include_face_traces=True)
        return self.floor_projections[z]

    def extent_at(self, part, z):
        if self.face_index is None:
            self.face_index = STRtree([MultiPoint(tri[:, :2]).convex_hull for tri in self.triangles])
        local = []
        for index in self.face_index.query(part, predicate="intersects"):
            hull = self.face_index.geometries[index]
            for points in _clipped_vertices(self.triangles[index].tolist(), hull, part):
                low = min(p[2] for p in points)
                high = max(p[2] for p in points)
                if high >= z-.005 and low < z+HEADROOM_CLEAR:
                    local.extend((max(low, z-.005), min(high, z+HEADROOM_CLEAR)))
        return (min(local), max(local)) if local else (max(z-.005, self.z_min), min(z+HEADROOM_CLEAR, self.z_max))


def rail_sources(obstacles, meshes):
    ids = {o["ifc_entity_id"] for o in obstacles if o.get("type") == "IfcRailing"}
    sources = {}
    for entity_id in sorted(ids):
        if entity_id not in meshes:
            continue
        triangles = mesh_triangles(meshes[entity_id])
        if triangles.size:
            x0, y0, z0 = triangles.min(axis=(0, 1))
            x1, y1, z1 = triangles.max(axis=(0, 1))
            sources[entity_id] = RailSource(triangles, box(x0, y0, x1, y1), float(z0), float(z1))
    return sources


def corridor_layout(frame, start_z, end_z, sources):
    """Return rectangular clear intervals and the source rails supporting them."""
    run = box(0, 0, frame.length, frame.width)
    world_run = frame.world(run)
    slope = (end_z-start_z) / frame.length

    def plane(x, y):
        return start_z + slope * ((x-frame.origin[0])*frame.run[0] + (y-frame.origin[1])*frame.run[1])

    by_source = {key: frame.local(walking_band_projection(rail.triangles, plane)).intersection(run)
                 for key, rail in sources.items() if rail.bounds.intersects(world_run)}
    bands = sorted(
        (part for part in polygon_components(set_precision(unary_union(list(by_source.values())), 1e-6))
         if part.bounds[0] <= EDGE_NUMERIC_M and part.bounds[2] >= frame.length-EDGE_NUMERIC_M),
        key=lambda part: part.bounds[1],
    )
    if not bands:
        return None, "no_continuous_rail", [], []
    intervals = []
    for band in bands:
        _, lo, _, hi = band.bounds
        ids = {key for key, shape in by_source.items() if shape.intersection(band).area > AREA_EPS}
        if intervals and lo <= intervals[-1][1] + EDGE_NUMERIC_M:
            lo0, hi0, previous = intervals.pop()
            intervals.append((lo0, max(hi, hi0), previous | ids))
        else:
            intervals.append((lo, min(hi, frame.width), ids))

    # Two rails from the same divider can surround a void smaller than the
    # side strips of adjacent Viswalk stair objects. Keep that slot outside
    # the stair representation and report its measured extent.
    groups = []
    slots = []
    for lo, hi, ids in intervals:
        if (groups and EDGE_NUMERIC_M < groups[-1][0] and hi < frame.width-EDGE_NUMERIC_M
                and lo - groups[-1][1] <= 2*IMPLICIT_STAIR_SIDE_M and ids == groups[-1][2]):
            lo0, hi0, _ = groups.pop()
            slots.append([hi0, lo])
            groups.append((lo0, hi, ids))
        else:
            groups.append((lo, hi, ids))
    gaps = []
    left = 0.0
    for lo, hi, _ in groups:
        if lo > left + EDGE_NUMERIC_M:
            gaps.append((left, lo))
        left = hi
    if left < frame.width-EDGE_NUMERIC_M:
        gaps.append((left, frame.width))
    if not gaps or any(b[0]-a[1] <= 2*IMPLICIT_STAIR_SIDE_M for a, b in zip(gaps, gaps[1:])):
        return None, "insufficient_parallel_separation", [], slots
    shape = unary_union(list(by_source.values()))
    for a, b in gaps:
        core = box(0, a+EDGE_NUMERIC_M, frame.length, b-EDGE_NUMERIC_M)
        if b-a <= 2*EDGE_NUMERIC_M or shape.intersection(core).area > AREA_EPS:
            return None, "isolated_railing_in_corridor", [], slots
    ids = sorted(set().union(*(ids for _, _, ids in groups)))
    return gaps, "source_rail_boundaries", ids, slots


def _pieces(geometry):
    # New pieces share boundaries with engine rectangles. Snap the polygons as
    # geometries so sub-grid rings cannot become self-intersections in output.
    return [snapped for component in polygon_components(set_precision(geometry, EXPORT_GRID_M))
            for piece in split_out_holes(component)
            for snapped in polygon_components(set_precision(piece, EXPORT_GRID_M))]


def _points(polygon):
    return [list(xy) for xy in polygon.exterior.coords[:-1]]


def export_rail_continuations(obstacles, sources, substitutions, floors, heights):
    """Replace only proven on-run projection and keep source rail on affected floors."""
    records = []
    retained = defaultdict(list)
    originals = {}
    for obstacle in obstacles:
        entity = obstacle.get("ifc_entity_id") if obstacle.get("type") == "IfcRailing" else None
        if entity not in substitutions:
            records.append(obstacle)
            continue
        level = obstacle["level_key"]
        originals.setdefault(entity, obstacle)
        mask = unary_union(substitutions[entity].get(level, []))
        if mask.is_empty:
            records.append(obstacle)
            retained[entity, level].append(Polygon(obstacle["polygon"]))
            continue
        residue = Polygon(obstacle["polygon"]).difference(mask)
        for part in _pieces(residue):
            records.append({**obstacle, "polygon": _points(part), "railing_role": "off_run_remainder"})
            retained[entity, level].append(part)

    for entity, level_masks in substitutions.items():
        rail = sources[entity]
        template = originals[entity]
        for level in sorted(level_masks):
            if level not in floors:
                continue
            z = heights[level]
            # Restore source rails on the floor/landing, including anything
            # that intersects a neighboring stair. Leave its overlap visible.
            contact = unary_union([p for p in _components(rail.on_floor(z)) if p.geom_type == "Polygon"])
            contact = contact.intersection(floors[level])
            contact = contact.difference(unary_union(retained[entity, level]))
            for part in _pieces(contact):
                bottom, top = rail.extent_at(part, z)
                records.append({**template, "level_key": level, "polygon": _points(part),
                                "height": round(max(top-bottom, .005), 5), "z_offset": round(bottom-z, 5),
                                "railing_role": "floor_continuation",
                                "name": f"{template['name']} [floor continuation]"})
    return records
