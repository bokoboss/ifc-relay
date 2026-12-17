from __future__ import annotations

import math

import pytest
from shapely.geometry import Point, Polygon
from shapely.ops import unary_union

from ifc_relay.ifc.ifc_geometry_service import extract_ifc_geometry
from ifc_relay.ifc.ifc_semantic_service import build_semantic_model
from tests.ifc_factory import Building


def curved_slab(building, storey, *, gap=0.00007, top=1.25):
    f = building.f
    scale = building.scale

    def point(x, y):
        return f.create_entity("IfcCartesianPoint", (x / scale, y / scale))

    radius = 2.0
    circle = f.create_entity("IfcCircle", f.create_entity("IfcAxis2Placement2D", point(0, 0)), radius / scale)
    # This arc is stored from left to right and used in reverse by the composite curve.
    arc = f.create_entity("IfcTrimmedCurve", circle, [point(-radius, 0)], [point(radius, 0)], False, "CARTESIAN")
    line = f.create_entity("IfcPolyline", [point(-radius, 0), point(radius, gap)])
    outer = f.create_entity("IfcCompositeCurve", [
        f.create_entity("IfcCompositeCurveSegment", "CONTINUOUS", False, arc),
        f.create_entity("IfcCompositeCurveSegment", "CONTINUOUS", True, line),
    ], False)
    # A small explicit opening must survive the normal slab-joint filter.
    hole = f.create_entity("IfcPolyline", [point(x, y) for x, y in
                                           [(-0.1, 0.9), (0.1, 0.9), (0.1, 1.1), (-0.1, 1.1), (-0.1, 0.9)]])
    slab = building.slab([(-2, 0), (2, 0), (2, 2), (-2, 2)], top, storey)
    solid = slab.Representation.Representations[0].Items[0]
    solid.SweptArea = f.create_entity("IfcArbitraryProfileDefWithVoids", "AREA", None, outer, [hole])
    # The profile origin rotates in plan and the solid sweeps down from the top.
    solid.Position = f.create_entity("IfcAxis2Placement3D",
        f.create_entity("IfcCartesianPoint", (0.0, 0.0, float(solid.Depth))),
        f.create_entity("IfcDirection", (0.0, 0.0, 1.0)),
        f.create_entity("IfcDirection", (0.0, 1.0, 0.0)))
    solid.ExtrudedDirection = f.create_entity("IfcDirection", (0.0, 0.0, -1.0))
    slab.ObjectPlacement.RelativePlacement.Location.Coordinates = (10000.0, 20000.0, (top - 0.2) / scale)
    return slab


def source_fallback(path, slab, overrides=None):
    geometry = extract_ifc_geometry(path)
    # A tessellator can omit a shape silently or return an explicit failure.
    geometry["elements"] = [mesh for mesh in geometry["elements"] if mesh["entity_id"] != slab.id()]
    geometry["mesh_failures"] = [{"shape_id": slab.id(), "error": "test tessellation failure"}]
    return build_semantic_model(path, geometry, overrides)


def walkable_at(sem, key):
    areas = unary_union([Polygon(a["polygon"]) for a in sem["areas"] if a["level_key"] == key])
    masks = unary_union([Polygon(o["polygon"]) for o in sem["obstacles"]
                         if o["level_key"] == key and o["type"] == "walkable_void_mask"])
    return areas.difference(masks)


def test_curved_profile_recovers_world_geometry_and_keeps_openings(tmp_path):
    b = Building([0.0, 4.0])
    slab = curved_slab(b, b.storeys[1])
    opening = b.slab([(9.2, 20.45), (9.4, 20.45), (9.4, 20.65), (9.2, 20.65)],
                     1.35, None, depth=0.5)
    cutter = b._run("root.create_entity", ifc_class="IfcOpeningElement")
    b._place(cutter, opening.Representation.Representations[0], z=0.85)
    b.f.remove(opening)
    b._run("feature.add_feature", feature=cutter, element=slab)
    path = b.write(tmp_path / "curved.ifc")

    sem = source_fallback(path, slab, {slab.GlobalId: "include"})
    [entry] = sem["ifc_semantic"]["floor_profile_recoveries"]
    assert entry["top_z"] == pytest.approx(1.25)
    assert entry["bottom_z"] == pytest.approx(1.05)
    assert entry["source_storey_level_key"] == 2
    key = entry["physical_level_key"]
    level = next(level for level in sem["levels"] if level["key"] == key)
    assert level["z"] == pytest.approx(1.25)
    floor = walkable_at(sem, key)
    assert floor.is_valid and len(floor.interiors) == 2
    assert floor.bounds == pytest.approx((8.0, 18.0, 10.0, 22.0), abs=0.0003)
    assert floor.area == pytest.approx(math.pi * 2 - 0.08, abs=0.005)
    assert floor.covers(Point(8.1, 20.0))
    assert not floor.covers(Point(8.1, 21.6))
    assert not any(d["code"] == "mesh_failed" for d in sem["ifc_semantic"]["diagnostics"])


@pytest.mark.parametrize("nominal_floor", [True, False])
def test_physical_floor_routes_barriers_while_walkability_is_in_review(tmp_path, nominal_floor):
    b = Building([0.0, 4.0])
    if nominal_floor:
        b.slab([(0, 0), (25, 0), (25, 30), (0, 30)], 4.0, b.storeys[1])
    slab = curved_slab(b, b.storeys[1])
    # The plane is established from the slab. Barriers at its exact elevation
    # can belong to it even beyond the recovered slab's plan extent.
    wall = b.box("IfcWall", 16, 8, 19, 8.2, 1.25, 3.8, b.storeys[1])
    column = b.box("IfcColumn", 8.4, 20, 8.6, 20.2, 1.25, 3.95, None)
    barrier = b.box("IfcRailing", 9.5, 18.8, 9.7, 21.2, 1.25, 2.25, b.storeys[1])
    other = b.box("IfcWall", 16, 9, 19, 9.2, 1.0, 3.8, b.storeys[1])
    path = b.write(tmp_path / "review.ifc")
    sem = source_fallback(path, slab)
    [entry] = sem["ifc_semantic"]["floor_profile_recoveries"]
    key = entry["physical_level_key"]
    assert key != 2 and entry["walkability"] == "review"
    assert walkable_at(sem, key).is_empty

    for product, records, top in [(wall, sem["walls"], 3.8), (column, sem["columns"], 3.95),
                                   (barrier, sem["obstacles"], 2.25)]:
        [record] = [r for r in records if r.get("ifc_global_id") == product.GlobalId]
        assert record["level_key"] == key
        assert record["z_offset"] == pytest.approx(0.0)
        assert 1.25 + record["z_offset"] + record["height"] == pytest.approx(top)
    assert next(r for r in sem["walls"] if r["ifc_global_id"] == other.GlobalId)["level_key"] == 2


def test_large_profile_gap_stays_unresolved(tmp_path):
    b = Building([0.0, 4.0])
    slab = curved_slab(b, b.storeys[1], gap=0.0128)
    path = b.write(tmp_path / "disconnected.ifc")
    sem = source_fallback(path, slab, {slab.GlobalId: "include"})
    assert not sem["areas"]
    assert not any(level.get("generated") for level in sem["levels"])
    assert any(d["code"] == "floor_profile_recovery_failed" and d["reason"] == "profile_discontinuity"
               for d in sem["ifc_semantic"]["diagnostics"])


def test_miscontained_floor_matches_existing_physical_floor(tmp_path):
    b = Building([0.0, 4.0])
    square = [(0, 0), (10, 0), (10, 10), (0, 10)]
    b.slab(square, 0.0, b.storeys[0])
    b.slab(square, 4.0, b.storeys[1])
    extension = b.slab([(10, 0), (12, 0), (12, 10), (10, 10)], 0.0, b.storeys[1])
    uncontained = b.slab([(12, 0), (14, 0), (14, 10), (12, 10)], 0.0, None)
    path = b.write(tmp_path / "miscontained.ifc")
    sem = build_semantic_model(path, extract_ifc_geometry(path))
    [area] = [a for a in sem["areas"] if a["level_key"] == 1]
    assert {extension.GlobalId, uncontained.GlobalId} <= set(area["ifc_source_global_ids"])
    assert Polygon(area["polygon"]).area == pytest.approx(140.0)


def test_barriers_match_existing_floor_only_with_plan_support(tmp_path):
    b = Building([0.0, 4.0])
    square = [(0, 0), (10, 0), (10, 10), (0, 10)]
    b.slab(square, 0.0, b.storeys[0])
    b.slab(square, 4.0, b.storeys[1])
    wall = b.box("IfcWall", 1, 2, 6, 2.2, 0.0, 3.0, b.storeys[1])
    column = b.box("IfcColumn", 1, 3, 1.2, 3.2, 4.0, 6.0, b.storeys[0])
    unrelated = b.box("IfcWall", 11, 2, 16, 2.2, 0.0, 3.0, b.storeys[1])
    path = b.write(tmp_path / "barriers.ifc")
    sem = build_semantic_model(path, extract_ifc_geometry(path))
    by_guid = {rec["ifc_global_id"]: rec for rec in sem["walls"] + sem["columns"]}
    assert by_guid[wall.GlobalId]["level_key"] == 1
    assert by_guid[column.GlobalId]["level_key"] == 2
    assert by_guid[unrelated.GlobalId]["level_key"] == 2


def test_recovered_floor_keeps_source_height_and_tiny_opening(tmp_path):
    b = Building([0.0, 4.0])
    slab = curved_slab(b, b.storeys[0], top=0.15)
    path = b.write(tmp_path / "near-datum.ifc")
    sem = source_fallback(path, slab, {slab.GlobalId: "include"})
    [entry] = sem["ifc_semantic"]["floor_profile_recoveries"]
    level = next(lv for lv in sem["levels"] if lv["key"] == entry["physical_level_key"])
    assert level["z"] == pytest.approx(0.15)
    assert len(walkable_at(sem, level["key"]).interiors) == 1
