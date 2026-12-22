from __future__ import annotations

from ifc_relay.engineering.connectivity_service import analyze_connectivity
import pytest
from tests.test_engine_rectangles import _engine


def _model():
    return {"levels": [{"key": 1, "z": 0}, {"key": 2, "z": 3}],
            "areas": [{"key": 1, "level_key": 1, "polygon": [[3, 0], [6, 0], [6, 2], [3, 2]]},
                      {"key": 2, "level_key": 2, "polygon": [[9, 0], [12, 0], [12, 2], [9, 2]]}],
            "vertical_connections": [{"key": 3, "type": "stairway", "steps": 18,
                                      "start_level": 1, "end_level": 2,
                                      "polygon": [[0, 0], [0, 2], [10, 2], [10, 0]]}]}


def test_engine_checks_endpoint_strip_not_only_whole_ramp_overlap():
    engine = _engine()
    levels, areas, obstacles, vertical = engine.build_geometry_model(_model())
    warnings = engine.validate_model(levels, areas, obstacles, vertical)
    assert any(w["type"] == "vertical_connection_not_on_start_area" for w in warnings)


def test_engine_reports_end_on_level_without_any_area():
    engine = _engine()
    model = _model()
    model["areas"] = [a for a in model["areas"] if a["level_key"] == 1]
    warnings = engine.validate_model(*engine.build_geometry_model(model))
    assert any(w["type"] == "vertical_connection_not_on_end_area" for w in warnings)


def test_connectivity_does_not_bridge_a_nearby_gap():
    model = _model()
    model["areas"][0]["polygon"] = [[-.2, 0], [-.01, 0], [-.01, 10], [-.2, 10]]
    con = analyze_connectivity(model)
    assert con["stairs_linked"] == 0
    assert not con["stairs_not_linked"][0]["bottom_connected"]


def test_offset_end_does_not_connect_to_floor_at_another_height():
    engine = _engine()
    model = _model()
    model["vertical_connections"][0]["end_z_offset"] = -.5
    warnings = engine.validate_model(*engine.build_geometry_model(model))
    assert any(w["type"] == "vertical_connection_not_on_end_area"
               and w["reason"] == "endpoint_z_offset" for w in warnings)


@pytest.mark.parametrize("corner,offset,linked", [(False, 0, 1), (True, 0, 0), (False, -.50, 0)])
def test_free_space_requires_area_and_level_support(corner, offset, linked):
    model = _model()
    model["areas"][0]["polygon"] = ([[-1, -1], [0, -1], [0, 0], [-1, 0]] if corner
                                    else [[-1, 0], [2, 0], [2, 2], [-1, 2]])
    model["vertical_connections"][0]["start_z_offset"] = offset
    assert analyze_connectivity(model)["stairs_linked"] == linked


@pytest.mark.parametrize("base,height,linked", [(-2, .5, 1), (-.2, .5, 0), (0, .5, 0), (2.1, .5, 1)])
def test_only_blockers_in_the_walking_band_cut_an_endpoint(base, height, linked):
    model = _model()
    floor = [[-1, 0], [2, 0], [2, 2], [-1, 2]]
    model["areas"][0]["polygon"] = floor
    model["obstacles"] = [{"polygon": floor, "level_key": 1, "z_offset": base, "height": height}]
    assert analyze_connectivity(model)["stairs_linked"] == linked


@pytest.mark.parametrize("has_landing", [False, True])
def test_offset_reference_requires_free_space_on_the_evidenced_plane(has_landing):
    model = _model()
    model["areas"][0]["polygon"] = [[-1, 0], [2, 0], [2, 2], [-1, 2]]
    vc = model["vertical_connections"][0]
    vc["end_z_offset"] = -3
    vc["endpoint_support"] = {"end": {"status": "exact", "surface_z": 0, "level_key": 901}}
    model["levels"].append({"key": 901, "z": 0, "generated": True})
    if has_landing:
        model["areas"].append({**model["areas"][1], "level_key": 901, "landing_support": True})
    result = analyze_connectivity(model)
    assert result["stairs_linked"] == int(has_landing)
    if has_landing:
        assert result["main_network_levels"] == [1, 901]


@pytest.mark.parametrize("group,height_key", [("walls", "wall_height"), ("columns", "column_height"),
                                              ("obstacles", "obstacle_height")])
@pytest.mark.parametrize("height,linked", [(1., 1), (2., 1), (2.5, 0)])
def test_blocker_defaults_match_explicit_vertical_extent(group, height_key, height, linked):
    model = _model()
    floor = [[-1, 0], [2, 0], [2, 2], [-1, 2]]
    model["areas"][0]["polygon"] = floor
    model["defaults"] = {"z_offset": -2, height_key: height}
    blocker = {"level_key": 1, "polygon": floor}
    model[group] = [blocker]
    implicit = analyze_connectivity(model)
    blocker.update(z_offset=-2, height=height)
    assert implicit == analyze_connectivity(model)
    assert implicit["stairs_linked"] == linked
