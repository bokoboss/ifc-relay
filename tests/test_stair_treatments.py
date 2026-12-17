from __future__ import annotations

import pytest
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from ifc_relay.ifc.ifc_geometry_service import extract_ifc_geometry
from ifc_relay.ifc.ifc_semantic_service import build_semantic_model
from tests.ifc_factory import Building


def _slab(b, bounds, z, storey):
    return b.slab(list(box(*bounds).exterior.coords)[:-1], z, storey)


def _stepped_flight(b, direct_riser=None, property_unit=None, run=.855, direct_tread=None):
    section = [(0, 0), (run, 0), (run, .75), (.84, .75), (.84, .60),
               (.56, .60), (.56, .40), (.28, .40), (.28, .20), (0, .20)]
    n = len(section)
    vertices = [(x, y, z) for y in (0, 1.4) for x, z in section]
    faces = [tuple(range(n)), tuple(reversed(range(n, 2*n)))]
    for i in range(n):
        j = (i+1) % n
        faces.append((i, i+n, j+n, j))
    flight = b.mesh_element("IfcStairFlight", vertices, faces, storey=b.storeys[0], NumberOfRisers=4,
                            RiserHeight=direct_riser, TreadLength=direct_tread)
    pset = b._run("pset.add_pset", product=flight, name="Pset_StairFlightCommon")
    pset.HasProperties = [b.f.create_entity("IfcPropertySingleValue", name, None,
                           b.f.create_entity("IfcPositiveLengthMeasure", value/b.scale),
                           property_unit if name == "RiserHeight" else None)
                          for name, value in (("RiserHeight", .20), ("TreadLength", .28))]
    return flight, run


def _convert(b, tmp_path, flights, edits=(), overrides=None):
    path = b.write(tmp_path / "stairs.ifc")
    selected = {flight.GlobalId: "include" for flight in flights}
    return build_semantic_model(path, extract_ifc_geometry(path), {**selected, **(overrides or {})}, list(edits))


@pytest.mark.parametrize("case,reason", [
    ("supported", "last_full_tread_plus_ifc_riser"),
    ("attribute_metres", "last_full_tread_plus_ifc_riser"),
    ("attribute_feet", "last_full_tread_plus_ifc_riser"),
    ("conflicting_riser", "conflicting_ifc_dimensions"),
    ("conflicting_riser_matching_gap", "conflicting_ifc_dimensions"),
    ("mixed_attribute_units", "conflicting_ifc_dimensions"),
    ("conflicting_unit", "treads_disagree_with_ifc_dimensions"),
    ("missing_floor", "no_receiving_floor_at_target_elevation"),
    ("manual_floor_only", "no_receiving_floor_at_target_elevation"),
    ("joint", "insufficient_source_edge_contact"),
    ("notched_floor", "insufficient_source_edge_contact"),
    ("grid_floor_gap", "insufficient_exported_edge_contact"),
    ("exported_void_mask", "insufficient_exported_edge_contact"),
    ("full_block", "exit_blocked"),
    ("overhead_slab", "exit_blocked"),
    ("tall_rail", "exit_blocked"),
    ("interior_block", "exit_blocked"),
    ("side_block", "last_full_tread_plus_ifc_riser"),
])
def test_tread_correction_requires_corroboration_and_clear_exit(tmp_path, case, reason):
    b = Building([0, .80, 1.6] if case == "overhead_slab" else [0, .80])
    bad_unit = b.f.create_entity("IfcSIUnit", UnitType="LENGTHUNIT", Name="METRE") if case == "conflicting_unit" else None
    direct = {"conflicting_riser": 140., "conflicting_riser_matching_gap": 50., "attribute_metres": .20,
              "attribute_feet": .20/.3048, "mixed_attribute_units": .20}.get(case)
    going = {"attribute_metres": .28, "attribute_feet": .28/.3048, "mixed_attribute_units": 280.}.get(case)
    flight, run = _stepped_flight(b, direct, bad_unit, .8525 if case == "grid_floor_gap" else .855, going)
    _slab(b, (-3, -1, 0, 2.5), 0, b.storeys[0])
    if case == "notched_floor":
        b.slab([(run, -1), (4, -1), (4, 2.5), (run, 2.5), (run, .8),
                (run+.2, .8), (run+.2, .6), (run, .6)], .8, b.storeys[1])
    elif case not in {"missing_floor", "manual_floor_only"}:
        _slab(b, (run + (.0128 if case == "joint" else 0), -1, 4, 2.5), .8, b.storeys[1])
    if case == "exported_void_mask":
        landing = b.slab([(-.5, -1), (2, -1), (2, 2.5), (-.5, 2.5)], .8, b.storeys[1], predefined="LANDING")
        swept = landing.Representation.Representations[0].Items[0]
        hole = b.f.create_entity("IfcPolyline", [b.f.create_entity("IfcCartesianPoint", (x/b.scale, y/b.scale))
                                                  for x, y in box(.7, .5, 1, .9).exterior.coords])
        swept.SweptArea = b.f.create_entity("IfcArbitraryProfileDefWithVoids", "AREA", None,
                                            swept.SweptArea.OuterCurve, [hole])
    if case == "overhead_slab":
        _slab(b, (run, -.1, 2, 1.5), 1.6, b.storeys[2])
    if case == "tall_rail":
        b.box("IfcRailing", run+.035, -.1, run+.08, 1.5, .7, 3.3, b.storeys[1])
    lateral = {"full_block": (0, 1.4), "interior_block": (.5, .8), "side_block": (-.1, .2)}
    if case in lateral:
        y0, y1 = lateral[case]
        b.box("IfcWall", run, y0, run+.16, y1, .8, 1.9, b.storeys[1])
    edits = [{"id": "hand-drawn", "kind": "walkable", "level_key": 2,
              "polygon": list(box(run, -1, 4, 2.5).exterior.coords)[:-1]}] if case == "manual_floor_only" else []
    sem = _convert(b, tmp_path, [flight], edits)
    [stair] = sem["vertical_connections"]
    support = stair["endpoint_support"]["end"]
    evidence = support["tread_fallback"]
    assert evidence["reason"] == reason
    assert stair["z_top"] == pytest.approx(.75)
    assert stair["run_length"] == pytest.approx(run)
    assert stair["steps"] == 4
    if reason == "last_full_tread_plus_ifc_riser":
        assert support["status"] == "riser_adjusted" and stair["end_z_offset"] == 0
        assert evidence["last_full_tread_z_m"] == pytest.approx(.60)
        assert stair["width"] == pytest.approx(1.2 if case == "side_block" else 1.4)
        if case == "side_block":
            assert len(sem["walls"]) == 1
    else:
        assert support["status"] == "unresolved"


def _rail(b, profile, y0, y1):
    verts = [(x, y, z+h) for x, z in profile for y, h in ((y0, 0), (y1, 0), (y1, .9), (y0, .9))]
    faces = [(3, 2, 1, 0), tuple(range(len(verts)-4, len(verts)))]
    for i in range(0, len(verts)-4, 4):
        faces.extend((i+j, i+(j+1) % 4, i+4+(j+1) % 4, i+4+j) for j in range(4))
    return b.mesh_element("IfcRailing", verts, faces, storey=b.storeys[0])


def test_side_rails_narrow_source_run_and_keep_off_run_barrier(tmp_path):
    b = Building([0, 1.5])
    _slab(b, (-4, -1, 0, 3), 0, b.storeys[0])
    _slab(b, (3, -1, 7, 3), 1.5, b.storeys[1])
    flight = b.flight(0, 3, 0, 2, 0, 1.5, storey=b.storeys[0], NumberOfRisers=8)
    profile = [(-.6, 0), (0, 0), (3, 1.5), (3.6, 1.5)]
    left = _rail(b, profile, -.1, .12)
    right = _rail(b, profile, 1.85, 2.1)
    sem = _convert(b, tmp_path, [flight])
    [stair] = sem["vertical_connections"]
    assert stair["width"] == pytest.approx(1.73)
    assert stair["run_length"] == 3 and stair["steps"] == 8
    assert {o["level_key"] for o in sem["obstacles"] if o.get("ifc_global_id") == left.GlobalId} == {1, 2}
    for rail in (left, right):
        parts = unary_union([Polygon(o["polygon"]) for o in sem["obstacles"] if o.get("ifc_global_id") == rail.GlobalId])
        assert parts.intersects(box(3.3, -.2, 3.5, 2.2))
    assert sem["ifc_semantic"]["connectivity"]["stairs_linked"] == 1


def test_parallel_corridors_keep_landing_manual_edits_and_stable_mapping(tmp_path):
    b = Building([0, 1.5, 3.0])
    for bounds, z, storey in zip([(-4,-1,0,4), (3,-1,4,4), (7,-1,10,4)], [0,1.5,3], b.storeys):
        _slab(b, bounds, z, storey)
    lower = b.flight(0, 3, 0, 3, 0, 1.5, storey=b.storeys[0], NumberOfRisers=8)
    upper = b.flight(4, 7, 0, 3, 1.5, 3, storey=b.storeys[1], NumberOfRisers=8)
    divider = _rail(b, [(-.3,0), (0,0), (3,1.5), (4,1.5), (7,3), (7.3,3)], 1.35, 1.65)
    isolated = b.box("IfcRailing", 5, .2, 5.1, .35, 2.1, 2.7, b.storeys[1])
    edit = {"id": "manual-1", "kind": "obstacle", "level_key": 3,
            "polygon": [[8,3],[9,3],[9,3.5],[8,3.5]]}
    # Exclude the isolated post for the split case. Its own behavior is tested separately.
    sem = _convert(b, tmp_path, [lower, upper], edits=[edit], overrides={isolated.GlobalId: "exclude"})
    info = sem["ifc_semantic"]
    mapping = {m["source_global_id"]: m["outputs"] for m in info["stair_source_mapping"]}
    assert set(mapping) == {lower.GlobalId, upper.GlobalId}
    assert all([out["corridor_index"] for out in group] == [1, 2] for group in mapping.values())
    assert len({out["key"] for group in mapping.values() for out in group}) == 4
    assert all(v["run_length"] == 3 and v["steps"] == 8 for v in sem["vertical_connections"])
    assert info["connectivity"]["stairs_linked"] == 4
    assert any(o.get("manual_edit_id") == edit["id"] for o in sem["obstacles"])
    assert any(o.get("ifc_global_id") == divider.GlobalId and o["level_key"] == 2
               and Polygon(o["polygon"]).intersection(box(3.2, 1.35, 3.8, 1.65)).area > .05
               for o in sem["obstacles"])

    after_exclusion = _convert(b, tmp_path, [lower, upper], edits=[edit],
                               overrides={upper.GlobalId: "exclude", isolated.GlobalId: "exclude"})
    [remaining] = after_exclusion["ifc_semantic"]["stair_source_mapping"]
    assert remaining["source_global_id"] == lower.GlobalId
    assert [out["identity"] for out in remaining["outputs"]] == [out["identity"] for out in mapping[lower.GlobalId]]


def test_isolated_railing_does_not_define_a_corridor(tmp_path):
    b = Building([0, 1.5])
    _slab(b, (-4, -1, 0, 3), 0, b.storeys[0])
    _slab(b, (3, -1, 7, 3), 1.5, b.storeys[1])
    flight = b.flight(0, 3, 0, 2, 0, 1.5, storey=b.storeys[0], NumberOfRisers=8)
    rail = b.box("IfcRailing", 1, .4, 1.2, .5, .55, 1.4, b.storeys[0])
    sem = _convert(b, tmp_path, [flight])
    [stair] = sem["vertical_connections"]
    assert stair["width"] == 2
    assert any(o.get("ifc_global_id") == rail.GlobalId for o in sem["obstacles"])
    assert any(r.get("overlap_class") == "physical_walking_band"
               for r in sem["ifc_semantic"]["railing_interference"])
