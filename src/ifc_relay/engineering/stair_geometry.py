"""Geometry shared by stair endpoint and railing conversion."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

import numpy as np
from shapely.affinity import affine_transform
from shapely.geometry import MultiPoint, Polygon
from shapely.ops import unary_union

from ifc_relay.engineering.connectivity_service import HEADROOM_CLEAR


# XY noise allowance for comparing reconstructed edges. It is not a joint allowance.
EDGE_NUMERIC_M = 0.00002
EXPORT_GRID_M = 0.0001
AREA_EPS = 1e-8


@dataclass(frozen=True)
class StairFrame:
    origin: np.ndarray
    run: np.ndarray
    cross: np.ndarray
    length: float
    width: float

    @classmethod
    def from_flight(cls, flight):
        bottom = np.asarray(flight["bottom_edge"], dtype=float)
        top = np.asarray(flight["top_edge"], dtype=float)
        run = top.mean(axis=0) - bottom.mean(axis=0)
        cross = bottom[1] - bottom[0]
        length, width = float(np.linalg.norm(run)), float(np.linalg.norm(cross))
        return cls(bottom[0], run / length, cross / width, length, width)

    def local(self, geom):
        return affine_transform(geom, [*self.run, *self.cross, -self.run @ self.origin, -self.cross @ self.origin])

    def world(self, geom):
        return affine_transform(geom, [self.run[0], self.cross[0], self.run[1], self.cross[1], *self.origin])

    def point(self, x, y):
        return (self.origin + x*self.run + y*self.cross).tolist()


def mesh_triangles(mesh):
    vertices = np.asarray(mesh["vertices"], dtype=float).reshape(-1, 3)
    return vertices[np.asarray(mesh["indices"], dtype=int).reshape(-1, 3)]


def clip_positive(points, signed_distance):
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


def walking_band_projection(triangles, plane, *, floor_tolerance=0.005, include_face_traces=False):
    """Project the part of each source triangle within a walking-height band."""
    projected = []
    for triangle in triangles:
        points = triangle.tolist()
        distances = [z - plane(x, y) for x, y, z in points]
        if max(distances) < -floor_tolerance or min(distances) >= HEADROOM_CLEAR:
            continue
        points = clip_positive(points, lambda x,y,z: z - plane(x, y) + floor_tolerance)
        points = clip_positive(points, lambda x,y,z: plane(x, y) + HEADROOM_CLEAR - z)
        if len(points) >= 3:
            polygon = Polygon([(x, y) for x, y, _ in points])
            if polygon.area > AREA_EPS:
                projected.append(polygon)
            elif include_face_traces:
                trace = MultiPoint([p[:2] for p in points]).convex_hull
                if trace.length > EDGE_NUMERIC_M:
                    projected.append(trace)
    return unary_union(projected)


def walkable_floors(areas, obstacles):
    """Final semantic areas with explicit holes removed."""
    by_level = defaultdict(list)
    voids = defaultdict(list)
    for area in areas:
        by_level[area["level_key"]].append(Polygon(area["polygon"]))
    for obstacle in obstacles:
        if obstacle.get("type") == "walkable_void_mask":
            voids[obstacle["level_key"]].append(Polygon(obstacle["polygon"]))
    return {key: unary_union(parts).difference(unary_union(voids[key])) for key, parts in by_level.items()}
