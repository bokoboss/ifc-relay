from __future__ import annotations

from decimal import Decimal

import pytest
from shapely import to_wkt
from shapely.geometry import MultiPolygon, Polygon, box

from tests.engine_contract import engine_validate


def _serialize(geometry):
    return to_wkt(geometry, rounding_precision=4, trim=False)


def test_serialization_removes_only_duplicate_grid_vertices_and_preserves_topology():
    from ifc_relay.viswalk.export_geometry import serialize_polygon

    first = Polygon([(0, 0), (0.00002, 0.00001), (4, 0), (4, 4), (0, 4)],
                    [[(1, 1), (2, 1), (2, 2), (1, 2)]])
    shape = MultiPolygon([first, box(5, 0, 6, 1)])
    result, change = serialize_polygon(shape, _serialize)
    assert result.is_valid and len(result.geoms) == 2
    assert len(result.geoms[0].interiors) == 1
    assert len(result.geoms[0].exterior.coords) == 5
    assert change["collapsed_edges"] == 1


@pytest.mark.parametrize("shape", [
    Polygon([(0, 0), (4, 0), (4, 4), (0, 4)],
            [[(1, 1), (1.00002, 1), (1.00002, 2), (1, 2)]]),
    MultiPolygon([box(0, 0, 1, 1), box(1.00003, 0, 2, 1)]),
    Polygon([(0, 0), (4, 0), (4, 4), (2.00003, 4), (2.00003, 1), (2, 1), (2, 4), (0, 4)]),
])
def test_export_rejects_collapsed_openings_and_touching_components(shape):
    from ifc_relay.viswalk.export_geometry import ExportTopologyError, serialize_polygon

    assert shape.is_valid
    with pytest.raises(ExportTopologyError):
        serialize_polygon(shape, _serialize)


def test_geometry_validity_is_separate_from_export_topology(tmp_path):
    data = {"levels": [{"key": 1, "z": 0}],
            "areas": [{"key": 101, "level_key": 1,
                       "polygon": [[0, 0], [4, 0], [4, 4], [2.00003, 4], [2.00003, 1], [2, 1], [2, 4], [0, 4]]}]}
    result = engine_validate(data, tmp_path)
    assert result["geometry_valid"] is True and result["build_allowed"] is False
    assert any(i["type"] == "export_topology_invalid" and i["key"] == 101 for i in result["issues"])


def test_export_does_not_join_independent_areas_across_a_subgrid_gap(tmp_path):
    data = {"levels": [{"key": 1, "z": 0}],
            "areas": [{"key": key, "level_key": 1, "polygon": list(shape.exterior.coords)[:-1]}
                      for key, shape in [(101, box(0, 0, 1, 1)), (102, box(1.00002, 0, 2, 1))]]}
    result = engine_validate(data, tmp_path)
    assert result["geometry_valid"] and not result["build_allowed"]
    assert any(i.get("reason") == "area_adjacency_changed_on_grid" for i in result["issues"])


def test_grid_adjustment_removes_new_contact_only_within_orthogonal_export_representation():
    from ifc_relay.viswalk.export_geometry import grid_aligned_stair, overlap_class

    source = box(.00004, 0., 1.00004, 3.)
    before = box(0, 0, 1., 3.)
    rail = box(-.2, 0, .00003, 3)
    assert overlap_class(source, before, rail, rail) == "serialization_boundary"
    adjusted = grid_aligned_stair(source, before, [rail], grid=.0001)
    assert adjusted.intersection(rail).area == 0
    assert adjusted.area == pytest.approx(before.area)
    points = [(Decimal(str(x)), Decimal(str(y))) for x, y in adjusted.exterior.coords[:4]]
    a, b, c, _ = points
    assert (b[0]-a[0]) * (c[0]-b[0]) + (b[1]-a[1]) * (c[1]-b[1]) == 0
    real = box(-.2, 0, .00008, 3)
    assert overlap_class(source, before, real, real) == "physical_overlap"


def test_log_parser_recovers_keys_suffix_fields_and_unknown_messages():
    from ifc_relay.viswalk.vissim_diagnostics import parse_log

    raw = (
        '﻿   Error\tThe obstacle "17: South: Glass" intersects with the bottom of ramp "55: Entry".'
        '\tNetwork object type: Ramp\tNetwork object keys: 55\n'
        '   Error\tThere must be walkable ground at the destination of ramp 56: Exit.\n'
        '﻿   Warning\tThe interaction of the length of ramp "55: Entry" and the size of pedestrians '
        'of 2D/3D model "3: Chair" can prevent them from crossing the ramp. Extend the ramp length to at least 1.919 m.\n'
        'critical error\tUnfamiliar message\tExtra value\n'
        'Unlabeled text'
    )
    refs = {"obstacles": {17: {"source_key": 8, "source_global_id": "glass"}},
            "ramps": {55: {"stair_output_identity": "entry:2"}}}
    collision, missing, access, unknown, unlabeled = parse_log(raw, refs)
    assert collision["kind"] == "obstacle_stair_collision"
    assert collision["pair"] == {"obstacle_key": 17, "stair_key": 55, "end": "start"}
    assert collision["objects"]["obstacle"]["source_global_id"] == "glass"
    assert collision["objects"]["stair"]["stair_output_identity"] == "entry:2"
    assert collision["metadata"]["Network object keys"] == "55"
    assert missing["kind"] == "missing_walkable_ground" and missing["end"] == "end" and missing["stair_key"] == 56
    assert access["kind"] == "accessibility" and access["pedestrian_model_key"] == 3
    assert access["minimum_run_m"] == 1.919
    assert unknown["raw"] == 'critical error\tUnfamiliar message\tExtra value'
    assert unlabeled["kind"] == "unknown" and unlabeled["message"] == "Unlabeled text"


def test_readback_uses_one_declared_unit_profile_and_checks_physical_stair_width(tmp_path):
    from ifc_relay.viswalk.vissim_readback import compare

    path = tmp_path / "stairs.inpx"
    ramp = ('<ramp no="{key}" form="STRAIGHTRUN" type="STAIRWAY" footLen="2.8" usableWid="0.6" '
            'steps="10" rise=".18" going=".3"><geometry><points><point x="0" y="0"/><point x="3" y="0"/>'
            '<point x="3" y="1.25"/><point x="0" y="1.25"/></points></geometry></ramp>')
    path.write_text('<network><netPara unitLenShort="METERS" unitLenVeryShort="MILLIMETERS"/><ramps>'
                    + ramp.format(key=10) + ramp.format(key=11) + '</ramps></network>', encoding="utf-8")
    report = {"vertical_connections": [{"key": key, "type": "STAIRWAY", "steps": 10} for key in (10, 11)]}
    row = {"Width": 1.25, "Length2D": 3, "UsableWid": 600, "Steps": 10, "Rise": .18, "Going": .3}
    received = {"ramps": [{"No": key, **row} for key in (10, 11)]}
    assert compare(report, received, inpx_path=path)["passed"]
    received["ramps"][1]["UsableWid"] = .6
    result = compare(report, received, inpx_path=path)
    assert [(f["kind"], f["key"], f["field"]) for f in result["findings"]] == [("mismatch", 11, "UsableWid")]
    received["ramps"][1]["UsableWid"] = 600
    received["ramps"][1]["Width"] = .6
    assert not compare(report, received, inpx_path=path)["passed"]


def test_saved_inpx_topology_and_readback_are_independent(tmp_path, monkeypatch):
    import json
    import ifc_relay.viswalk.vissim_readback as vissim_readback
    from ifc_relay.viswalk.vissim_build_adapter import _check_saved_network

    path = tmp_path / "model.inpx"
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"areas": [{"key": 7, "level_key": 1, "wkt": _serialize(box(0, 0, 1, 1))}]}),
                      encoding="utf-8")
    prefix = ('<network><netPara unitLenShort="METERS" unitLenVeryShort="MILLIMETERS"/>'
              '<areas><area no="7" level="1"><geometry><points>')
    suffix = "</points></geometry></area></areas></network>"
    def save(points):
        path.write_text(prefix + "".join(f'<point x="{x}" y="{y}"/>' for x, y in points) + suffix, encoding="utf-8")
    monkeypatch.setattr(vissim_readback, "read_network", lambda *_: {"areas": [{"No": 7, "Level": 2}]})
    valid = {"build_allowed": True, "object_mapping": {}, "issues": [], "severity_counts": {"error": 0}}
    save([(0, 0), (1, 0), (1, 1), (0, 1)])
    _check_saved_network(path, report, "Vissim.Mock", valid)
    assert valid["saved_topology"]["passed"] and valid["build_allowed"]
    assert not valid["readback"]["passed"]

    bad = {"build_allowed": True, "object_mapping": {}, "issues": [], "severity_counts": {"error": 0}}
    save([(0, 0), (1, 1), (1, 0), (0, 1)])
    _check_saved_network(path, report, "Vissim.Mock", bad)
    assert not bad["saved_topology"]["passed"] and not bad["build_allowed"]
    assert "readback" not in bad


def test_readiness_keeps_physical_conflicts_and_endpoints_visible_without_blocking_draft():
    from ifc_relay.engineering.gate_service import evaluate_gate

    sem = {"ifc_semantic": {"connectivity": {"zones": []},
                            "diagnostics": [{"code": "stair_endpoint_unresolved", "ids": ["flight"],
                                             "end": "start", "reason": "no_spatial_support"}]}}
    validation = {"geometry_valid": True, "build_allowed": True, "readback": {"passed": True},
                  "export_overlaps": [{"classification": "physical_overlap", "obstacle_key": 5,
                                       "stair_key": 12, "end": "end"}]}
    gate = evaluate_gate(sem, validation)
    checks = gate["verification"]
    assert gate["passed"] and checks["export_ready"] and checks["readback_verified"]
    assert not checks["initialization_ready"] and not checks["simulation_verified"]
    assert "stair_endpoint_review" in gate["to_check"] and "physical_export_overlap" in gate["to_check"]


def test_source_railing_blocks_initialization_independently_of_draft_export():
    from ifc_relay.engineering.gate_service import evaluate_gate

    row = {"source_global_id": "rail", "target_type": "flight", "target_key": 12,
           "overlap_class": "physical_walking_band", "disposition": "acknowledged"}
    sem = {"ifc_semantic": {"connectivity": {"zones": 2}, "railing_interference": [row]}}
    validation = {"geometry_valid": True, "build_allowed": True, "readback": {"passed": True}}
    gate = evaluate_gate(sem, validation)
    assert gate["verification"]["export_ready"]
    assert gate["verification"]["readback_verified"]
    assert not gate["verification"]["initialization_ready"]
    assert "physical_railing_interference" in gate["verification"]["initialization_blockers"]
    assert not gate["verification"]["simulation_verified"]

    for classification in ("exported_projection_only", "possible_numerical_grid_contact"):
        row["overlap_class"] = classification
        gate = evaluate_gate(sem, validation)
        assert "railing_interference" in gate["to_check"]
        assert gate["verification"]["initialization_ready"]


def test_source_issue_identity_survives_semantic_key_reallocation():
    from ifc_relay.engineering.gate_service import evaluate_gate

    railing = {"source_global_id": "rail", "target_type": "flight", "target_key": 91,
               "target_source_global_ids": ["flight"], "overlap_class": "physical_walking_band"}
    flight = {"ifc_global_id": "flight", "key": 91}
    diagnostics = [{"code": "stair_endpoint_unresolved", "end": "start", "ids": ["flight"], "reason": "no_support"}]
    model = {"vertical_connections": [flight], "ifc_semantic": {
        "connectivity": {"zones": 1}, "diagnostics": diagnostics, "railing_interference": [railing],
    }}
    first = {item["id"]: item for item in evaluate_gate(model, None)["items"]}
    railing["target_key"] = flight["key"] = 192
    second = {item["id"]: item for item in evaluate_gate(model, None)["items"]}
    for code in ("physical_railing_interference", "stair_endpoint_review"):
        assert first[code]["targets"][0]["id"] == second[code]["targets"][0]["id"]
        assert first[code]["fingerprint"] == second[code]["fingerprint"]


def test_unknown_viswalk_severity_requires_review():
    from ifc_relay.engineering.gate_service import evaluate_gate
    from ifc_relay.viswalk.vissim_diagnostics import parse_log

    validation = {"build_allowed": True, "readback": {"passed": True},
                  "vissim_diagnostics": parse_log("Unexpected severity\tUnclassified message")}
    gate = evaluate_gate({"ifc_semantic": {"connectivity": {"zones": []}}}, validation)
    assert "viswalk_logged_issues" in gate["to_check"]
    assert not gate["verification"]["initialization_ready"]


def test_missing_corridor_identities_stay_distinct_in_connectivity_and_gate():
    from ifc_relay.engineering.connectivity_service import analyze_connectivity
    from ifc_relay.engineering.gate_service import evaluate_gate

    flights = [{"key": key, "ifc_global_id": "flight", "corridor_count": 2, "corridor_index": index,
                "start_level": 1, "end_level": 2, "polygon": [[0, 0], [0, 1], [2, 1], [2, 0]]}
               for index, key in enumerate((12, 13), 1)]
    sem = {"levels": [{"key": k, "z": k} for k in (1, 2)], "vertical_connections": flights}
    sem["ifc_semantic"] = {"connectivity": analyze_connectivity(sem)}
    validation = {"build_allowed": True, "issues": [
        {"type": "vertical_connection_not_on_start_area", "key": v["key"]} for v in flights]}
    items = {i["id"]: i for i in evaluate_gate(sem, validation)["items"]}
    assert items["ramp_not_on_area"]["identities"] == ["flight:1:start", "flight:2:start"]
    assert items["stairs_not_linked"]["identities"] == ["flight:1:bottom", "flight:2:bottom"]


def test_engine_error_severity_blocks_export_even_with_valid_polygons(tmp_path, monkeypatch):
    from tests.test_engine_rectangles import _engine
    from ifc_relay.viswalk.vissim_build_adapter import _validation_and_plan

    engine = _engine()
    path = tmp_path / "semantic.json"
    path.write_text('{"levels":[{"key":1,"z":0}]}', encoding="utf-8")
    monkeypatch.setattr(engine, "validate_model", lambda *_: [{"type": "engine_error", "severity": "error"}])
    report, plan = _validation_and_plan(engine, path)
    assert report["severity_counts"]["error"] == 1
    assert report["export_topology"]["passed"] and not report["geometry_valid"]
    assert report["status"] == "fail" and not report["build_allowed"] and plan is None
