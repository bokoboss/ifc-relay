"""Landing extensions must connect without replacing real barriers."""
from copy import deepcopy

import pytest
from shapely.geometry import Polygon, box

from ifc_relay.engineering.stair_treatments import _landing_corridor


def flight():
    return dict(type="stairway", direction_status="derived_from_geometry",
                bottom_edge=[[0, 0], [0, 2]], top_edge=[[3, 2], [3, 0]],
                polygon=[[-.1, 0], [-.1, 2], [3.1, 2], [3.1, 0]],
                width=2., run_length=3., start_level=1, end_level=2,
                start_z_offset=0., end_z_offset=0., end_overlap={"bottom": .1, "top": .1},
                endpoint_support={"start": {"status": "exact"}, "end": {"status": "exact"}})


FLOORS = {1: box(-2, -1, 0, 3), 2: box(3, -1, 5, 3)}


@pytest.mark.parametrize("side", ["start", "end"])
def test_extension_only_preserves_source_direction_and_landing(side):
    f = flight()
    x = (-1, 0) if side == "start" else (3, 4)
    shapes = [box(x[0], 0, x[1], .06), box(x[0], 1.93, x[1], 2)]
    rails = {f[side + "_level"]: [({"ifc_entity_id": i}, g) for i, g in enumerate(shapes, 1)]}
    original = deepcopy(rails)
    result = _landing_corridor(f, rails, FLOORS)
    poly = Polygon(result["polygon"])
    assert rails == original and f == flight()
    assert all(Polygon(f["polygon"]).intersection(g).area > 0 and poly.intersection(g).area == 0
               for g in shapes)
    assert result["source_width_m"] == 2 and result["width"] == 1.87
    assert result["source_bottom_edge"] == f["bottom_edge"] and result["source_top_edge"] == f["top_edge"]
    assert result["run_length"] == 3 and result["endpoint_support"] == f["endpoint_support"]
    assert result["polygon"][0][0] == pytest.approx(-.1)
    assert result["polygon"][2][0] == pytest.approx(3.1)
    assert all(poly.intersection(floor).area == pytest.approx(.187) for floor in FLOORS.values())


@pytest.mark.parametrize("case", ["physical", "interior", "unsupported", "missing_floor",
                                  "required_extension", "unaffected", "authored"])
def test_no_automatic_change_without_extension_only_evidence(case):
    f = flight()
    floor = FLOORS
    rail = box(-1, 0, 0, .06)
    if case == "physical":
        rail = box(-1, 0, .03, .06)
    elif case == "interior":
        rail = box(-1, .9, 0, 1)
    elif case == "unsupported":
        f["endpoint_support"]["start"]["status"] = "unresolved"
    elif case == "missing_floor":
        floor = {}
    elif case == "unaffected":
        rail = box(-1, 3, 0, 4)
    elif case == "authored":
        f["corridor_index"] = 1
    rails = {} if case == "required_extension" else {1: [({"ifc_entity_id": 1}, rail)]}
    assert _landing_corridor(f, rails, floor) is f
    assert Polygon(f["polygon"]).intersection(FLOORS[1]).area == pytest.approx(.2)
