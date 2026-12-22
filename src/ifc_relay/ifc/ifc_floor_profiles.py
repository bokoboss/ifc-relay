"""Recover plan geometry from supported, untessellated IFC slab profiles."""
from __future__ import annotations

import math
from typing import Any, NamedTuple

import ifcopenshell.geom
from ifcopenshell.ifcopenshell_wrapper import CURVES_SURFACES_AND_SOLIDS
from ifcopenshell.util.placement import get_axis2placement, get_local_placement
import numpy as np
from shapely.geometry import Polygon
from shapely.ops import linemerge

from ifc_relay.ifc.semantic_geometry import polygon_components


PROFILE_JOIN_TOLERANCE_M = 0.0001
CURVE_DEFLECTION_M = 0.00025


class FloorProfileError(ValueError):
    """Reason code for a source shape the fallback cannot safely represent."""


class FloorProfile(NamedTuple):
    components: list[Polygon]
    bottom_z: float
    top_z: float
    max_join_m: float


def _join_segments(segments, tolerance: float, *, closed: bool):
    """Join the declared endpoints within tolerance, recording the largest move's gap."""
    if not segments or any(len(s) < 2 for s in segments):
        raise FloorProfileError("invalid_profile_curve")
    largest_gap = 0.0
    for index in range(0 if closed else 1, len(segments)):
        previous, current = segments[index - 1], segments[index]
        gap = math.dist(previous[-1], current[0])
        if gap > tolerance:
            raise FloorProfileError("profile_discontinuity")
        largest_gap = max(largest_gap, gap)
        previous[-1] = current[0] = tuple((a + b) / 2 for a, b in zip(previous[-1], current[0]))
    return segments[0] + [p for segment in segments[1:] for p in segment[1:]], largest_gap


def _curve_path(curve: Any, settings, scale: float, join_tolerance: float, *, closed: bool):
    if curve.is_a("IfcCompositeCurve"):
        paths = []
        max_gap = 0.0
        for segment in curve.Segments:
            points, gap = _curve_path(segment.ParentCurve, settings, scale, join_tolerance, closed=False)
            paths.append(points if segment.SameSense else points[::-1])
            max_gap = max(max_gap, gap)
        points, gap = _join_segments(paths, join_tolerance, closed=closed)
        return points, max(gap, max_gap)
    if curve.is_a("IfcPolyline"):
        points = [tuple(float(v) * scale for v in point.Coordinates) for point in curve.Points]
        if any(len(p) != 2 or not all(map(math.isfinite, p)) for p in points):
            raise FloorProfileError("non_planar_profile")
    elif (curve.is_a("IfcCircle") or curve.is_a("IfcIndexedPolyCurve") or
          (curve.is_a("IfcTrimmedCurve") and curve.BasisCurve.is_a("IfcCircle"))):
        # Tessellate individual source curves in metres. This keeps IFC's
        # trim sense, angular units and placement handling in IfcOpenShell.
        try:
            shape = ifcopenshell.geom.create_shape(settings, curve)
        except RuntimeError as exc:
            raise FloorProfileError("curve_tessellation_failed") from exc
        vertices = np.asarray(shape.verts, dtype=float).reshape(-1, 3)
        if not len(vertices) or not np.isfinite(vertices).all() or np.any(vertices[:, 2] != 0):
            raise FloorProfileError("non_planar_profile")
        edges = np.asarray(shape.edges, dtype=int).reshape(-1, 2)
        path = linemerge(vertices[edges, :2].tolist(), directed=True) if len(edges) else None
        if path is None or path.geom_type != "LineString":
            raise FloorProfileError("invalid_profile_curve")
        points = list(path.coords)
    else:
        raise FloorProfileError("unsupported_profile_curve")
    return _join_segments([points], join_tolerance, closed=closed)


def _metric_placement(matrix, scale: float):
    matrix[:3, 3] *= scale
    return matrix


def _extrusion(product: Any, settings, scale: float, join_tolerance: float):
    reps = product.Representation.Representations if product.Representation else ()
    bodies = [rep for rep in reps if rep.RepresentationIdentifier == "Body"]
    if len(bodies) != 1 or len(bodies[0].Items) != 1:
        raise FloorProfileError("unsupported_body_representation")
    solid = bodies[0].Items[0]
    if solid.is_a() != "IfcExtrudedAreaSolid":
        raise FloorProfileError("unsupported_body_representation")
    placement = product.ObjectPlacement
    ancestor = placement
    visited = set()
    while ancestor is not None:
        if not ancestor.is_a("IfcLocalPlacement") or ancestor.id() in visited:
            raise FloorProfileError("unsupported_object_placement")
        visited.add(ancestor.id())
        ancestor = ancestor.PlacementRelTo
    frame = get_local_placement(placement)
    if solid.Position is not None:
        frame = frame @ get_axis2placement(solid.Position)
    frame = _metric_placement(frame, scale)
    direction = np.asarray(solid.ExtrudedDirection.DirectionRatios, dtype=float)
    depth = float(solid.Depth) * scale
    length = np.linalg.norm(direction)
    if not np.isfinite(frame).all() or not math.isfinite(length) or not length or not math.isfinite(depth) or depth <= 0:
        raise FloorProfileError("invalid_extrusion")
    axis = frame[:3, :3] @ (direction / length)
    if np.linalg.norm(frame[2, :2]) > 1e-9 or np.linalg.norm(axis[:2]) > 1e-9:
        raise FloorProfileError("non_vertical_extrusion")

    profile = solid.SweptArea
    if profile.ProfileType != "AREA":
        raise FloorProfileError("unsupported_swept_profile")
    paths = []
    max_gap = 0.0
    if profile.is_a("IfcArbitraryClosedProfileDef"):
        for curve in (profile.OuterCurve, *getattr(profile, "InnerCurves", ())):
            path, gap = _curve_path(curve, settings, scale, join_tolerance, closed=True)
            paths.append(path)
            max_gap = max(max_gap, gap)
    elif profile.is_a() == "IfcRectangleProfileDef":
        x, y = profile.XDim * scale / 2, profile.YDim * scale / 2
        if not x > 0 or not y > 0:
            raise FloorProfileError("invalid_profile_topology")
        paths.append([(-x, -y), (x, -y), (x, y), (-x, y)])
        if profile.Position is not None:
            frame = frame @ _metric_placement(get_axis2placement(profile.Position), scale)
    else:
        raise FloorProfileError("unsupported_swept_profile")
    world = [np.asarray(path) @ frame[:2, :2].T + frame[:2, 3] for path in paths]
    polygon = Polygon(world[0], world[1:])
    if not polygon.is_valid or not polygon_components(polygon):
        raise FloorProfileError("invalid_profile_topology")
    bottom, top = sorted((float(frame[2, 3]), float(frame[2, 3] + axis[2] * depth)))
    return polygon, bottom, top, max_gap


def recover_floor_profile(slab: Any, unit_scale: float, *,
                          join_tolerance: float = PROFILE_JOIN_TOLERANCE_M,
                          curve_deflection: float = CURVE_DEFLECTION_M) -> FloorProfile:
    """Read a horizontal swept profile and retain profile holes and through openings."""
    settings = ifcopenshell.geom.settings()
    settings.set("dimensionality", CURVES_SURFACES_AND_SOLIDS)
    settings.set("mesher-linear-deflection", curve_deflection)
    if getattr(slab, "HasProjections", ()):
        raise FloorProfileError("unsupported_slab_projection")
    polygon, bottom, top, max_gap = _extrusion(slab, settings, unit_scale, join_tolerance)
    for relation in slab.HasOpenings:
        try:
            cut, cut_bottom, cut_top, gap = _extrusion(
                relation.RelatedOpeningElement, settings, unit_scale, join_tolerance)
        except FloorProfileError as exc:
            raise FloorProfileError("unsupported_slab_opening") from exc
        if cut_top <= bottom or cut_bottom >= top or not cut.intersects(polygon):
            continue
        if cut_bottom > bottom + join_tolerance or cut_top < top - join_tolerance:
            raise FloorProfileError("partial_depth_slab_opening")
        polygon = polygon.difference(cut)
        max_gap = max(max_gap, gap)
    components = polygon_components(polygon)
    if not components or not polygon.is_valid:
        raise FloorProfileError("invalid_profile_topology")
    return FloorProfile(components, bottom, top, max_gap)
