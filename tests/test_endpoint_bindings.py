"""A5.2 synthetic IFC endpoint bindings through the production edit API."""
import pytest
from ifcopenshell.api import run
from shapely.geometry import box

from tests.ifc_factory import Building
from tests.test_engineering_edits import _issue_request
from tests.test_manual_edits import client


def endpoint_building(*, blocked=False, height=1.5, generated=False, upper_x=3, supported_start=False):
    b = Building([0, 3] if generated else [0, 1.5])
    stair = b.stair(b.storeys[0], "Source stair")
    other = b.stair(b.storeys[0], "Receiving stair")
    flight = b.flight(0, 3, 0, 2, 0, 1.5, parent=stair, NumberOfRisers=8)
    lower = b.slab([(-4, -1), (0, -1), (0, 3), (-4, 3)], 0, None,
                   predefined="LANDING", parent=stair if supported_start else other)
    upper = b.slab([(upper_x, -1), (7, -1), (7, 3), (upper_x, 3)], height, None,
                   predefined="LANDING", parent=other)
    if generated:
        b.slab([(10, -1), (15, -1), (15, 3), (10, 3)], 3, b.storeys[1])
    if blocked:
        b.box("IfcWall", 3.02, -.5, 3.14, 2.5, height, height + 2.5, b.storeys[1])
    return b, flight, lower, upper


def prepare_endpoints(client, building, path):
    b, flight, lower, upper = building
    b.write(path)
    with path.open("rb") as stream:
        client.post("/api/import", files={"file": (path.name, stream)}).raise_for_status()
    client.post("/api/analyze").raise_for_status()
    for source in (flight, lower, upper):
        client.post("/api/selection", json={"global_id": source.GlobalId, "status": "include"}).raise_for_status()
    client.post("/api/ifc/geometry", json={"mode": "simulation_relevant"}).raise_for_status()
    return client.post("/api/ifc/semantic").raise_for_status().json()["model"]


def request_for_endpoint(client, model, end, source_guid, request_id=None, dependency=None):
    issue = next(row for row in model["ifc_semantic"]["engineering_endpoint_issues"] if row["end"] == end)
    candidate = next(candidate for candidate in issue["surfaces"] if candidate["source_global_id"] == source_guid
                     and (dependency is None or candidate["dependency"][0] == dependency))
    gate = client.get("/api/gate").raise_for_status().json()
    return {"schema_version": 1, "kind": "endpoint_bind", "request_id": request_id or end,
            "expected_generation": gate["generation"], "expected_source_sha256": gate["source_sha256"],
            "issue_id": issue["id"], "target_fingerprint": candidate["target_fingerprint"],
            "payload": {"receiving_surface_id": candidate["id"]},
            "confirmation": {"actor": "Fixture engineer", "rationale": "Measured receiving floor at the source edge",
                             "evidence_refs": ["Survey E-12"]}}


@pytest.mark.parametrize("generated", [False, True])
def test_start_and_end_bind_to_surveyed_receiving_surfaces(client, tmp_path, generated):
    from ifc_relay.engineering.gate_service import evaluate_gate

    building = endpoint_building(generated=generated)
    before = prepare_endpoints(client, building, tmp_path / "endpoints.ifc")
    source = before["vertical_connections"][0]
    first = request_for_endpoint(client, before, "start", building[2].GlobalId)
    invalid = client.post("/api/edits", json={**first, "expected_generation": "old"})
    assert invalid.status_code == 409
    missing = client.post("/api/edits", json={**first, "payload": {"receiving_surface_id": "0" * 64}})
    assert missing.status_code == 409
    start = client.post("/api/edits", json=first).raise_for_status().json()["edit"]
    middle = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    middle_gate = evaluate_gate(middle, {"build_allowed": True, "readback": {"passed": True}})["verification"]
    assert middle_gate["export_ready"] and not middle_gate["initialization_ready"]
    assert "stair_endpoint_review" in middle_gate["initialization_blockers"]
    assert middle["ifc_semantic"]["engineering_edit_outcomes"][start["uid"]]["issue_state"] == "resolved"
    assert middle["ifc_semantic"]["connectivity"]["stairs_linked"] == 0
    second = request_for_endpoint(client, middle, "end", building[3].GlobalId)
    end = client.post("/api/edits", json=second).raise_for_status().json()["edit"]
    after = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert client.post("/api/edits", json=second).raise_for_status().json()["idempotent_replay"]
    assert client.post("/api/edits", json={**second, "request_id": "duplicate",
                       "expected_generation": client.get("/api/gate").json()["generation"]}).status_code == 409
    [output] = after["vertical_connections"]
    assert output["bottom_edge"] == source["bottom_edge"] and output["top_edge"] == source["top_edge"]
    assert output["start_z_offset"] == output["end_z_offset"] == 0
    assert output["endpoint_support"]["end"]["automatic_candidate"]["status"] == "unresolved"
    info = after["ifc_semantic"]
    assert info["stair_source_mapping"][0]["source_global_id"] == building[1].GlobalId
    assert info["connectivity"]["stairs_linked"] == 1
    assert all(info["engineering_edit_outcomes"][edit["uid"]]["issue_state"] == "resolved" for edit in (start, end))
    assert all(entry["outcome"] != "unresolved" for entry in info["landing_ledger"])
    if generated:
        assert next(level for level in after["levels"] if level["key"] == output["end_level"])["generated"]


@pytest.mark.parametrize("case,reason", [("wrong_height", "height_mismatch"), ("blocked", "approach_obstructed")])
def test_invalid_receiving_evidence_cannot_be_confirmed(client, tmp_path, case, reason):
    building = endpoint_building(blocked=case == "blocked", height=1.49 if case == "wrong_height" else 1.5)
    before = prepare_endpoints(client, building, tmp_path / "invalid.ifc")
    request = request_for_endpoint(client, before, "end", building[3].GlobalId)
    response = client.post("/api/edits", json=request)
    assert response.status_code == 400 and response.json()["detail"]["code"] == reason
    assert client.get("/api/edits").json()["edits"] == []


@pytest.mark.parametrize("width", [0, .4, 2])
def test_upper_binding_checks_obstruction_over_flight_and_keeps_clear_width(client, tmp_path, width):
    building = endpoint_building(supported_start=True)
    b, flight, lower, upper = building
    if width:
        b.box("IfcWall", 2.6, -.1, 2.95, width, 1.5, 4.0, b.storeys[1])
    before = prepare_endpoints(client, building, tmp_path / "overhang.ifc")
    request = request_for_endpoint(client, before, "end", upper.GlobalId)
    response = client.post("/api/edits", json=request)
    if width == 2:
        assert response.status_code == 400 and response.json()["detail"]["code"] == "approach_obstructed"
        assert before["vertical_connections"][0]["endpoint_support"]["end"]["status"] == "unresolved"
        return
    edit = response.raise_for_status().json()["edit"]
    semantic = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    [output] = semantic["vertical_connections"]
    assert output["width"] == pytest.approx(2 - width, abs=.035)
    assert semantic["ifc_semantic"]["engineering_edit_outcomes"][edit["uid"]]["issue_state"] == "resolved"


def test_approved_walkable_surface_is_pinned_to_the_edit_revision(client, tmp_path):
    building = endpoint_building(upper_x=5)
    b, flight, lower, upper = building
    run("georeference.add_georeferencing", b.f)
    b.slab([(-5, -2), (1.8, -2), (1.8, 4), (-5, 4)], 1.5, b.storeys[1])
    before = prepare_endpoints(client, building, tmp_path / "walkable-dependency.ifc")
    issue = next(item for item in before["ifc_semantic"]["engineering_issues"] if item["point"][0] > 5)
    draw = _issue_request(client, before, issue=issue, polygon=[[1.5, -.2], [5.5, -.2], [5.5, 2.4], [1.5, 2.4]])
    floor = client.post("/api/edits", json=draw).raise_for_status().json()["edit"]
    middle = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    request = request_for_endpoint(client, middle, "end", None, dependency=floor["uid"])
    binding = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    bound = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert bound["ifc_semantic"]["engineering_edit_outcomes"][binding["uid"]]["state"] == "applied"
    assert binding["target"]["receiving"]["dependency"] == [floor["uid"], floor["revision"]]

    b.project.Name = "Same evidence in a new revision"
    revision = b.write(tmp_path / "revised-dependency.ifc")
    with revision.open("rb") as stream:
        pending = client.post("/api/import", files={"file": (revision.name, stream)}).raise_for_status().json()
    client.post("/api/import/confirm", json={"pending_token": pending["pending_token"], "carry_manual_edits": True,
                                            "expected_sha256": pending["sha256"]}).raise_for_status()
    client.post("/api/analyze").raise_for_status()
    for source in (flight, lower, upper):
        client.post("/api/selection", json={"global_id": source.GlobalId, "status": "include"}).raise_for_status()
    client.post("/api/ifc/geometry", json={"mode": "simulation_relevant"}).raise_for_status()
    carried = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    outcomes = carried["ifc_semantic"]["engineering_edit_outcomes"]
    assert outcomes[floor["uid"]]["state"] == outcomes[binding["uid"]]["state"] == "applied"
    blocked_delete = {"expected_uid": floor["uid"], "expected_revision": floor["revision"],
                      "expected_source_sha256": request["expected_source_sha256"]}
    assert client.delete(f"/api/edits/{floor['id']}", params=blocked_delete).status_code == 409

    params = {"expected_uid": floor["uid"], "expected_revision": floor["revision"],
              "expected_source_sha256": pending["sha256"]}
    guarded = client.delete(f"/api/edits/{floor['id']}", params=params)
    assert guarded.status_code == 409 and guarded.json()["detail"]["dependent_edit_uids"] == [binding["uid"]]
    params["expected_dependents"] = [binding["uid"]]
    client.delete(f"/api/edits/{floor['id']}", params=params).raise_for_status()
    regenerated = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert regenerated["ifc_semantic"]["engineering_edit_outcomes"][binding["uid"]]["state"] == "stale"
    assert regenerated["vertical_connections"][0]["endpoint_support"]["end"]["status"] == "unresolved"
    assert regenerated["ifc_semantic"]["correction_impact"]["invalidated_edits"][0]["uid"] == binding["uid"]


def test_anchor_roots_cannot_stand_in_for_the_selected_end_component():
    from ifc_relay.engineering.connectivity_service import analyze_connectivity
    from ifc_relay.engineering.engineering_edits import geometry_signature

    def area(key, bounds):
        return {"level_key": key, "polygon": list(box(*bounds).exterior.coords)[:-1]}

    lower = area(1, (-2, -1, .1, 2))
    unrelated = area(2, (2.95, .65, 5, 2))
    selected = area(2, (3.2, -2, 5, .4))
    stair = {"key": 10, "start_level": 1, "end_level": 2, "polygon": [[0, 0], [0, 1], [3.1, 1], [3.1, 0]],
             "endpoint_support": {"end": {"status": "engineering_bound", "level_key": 2, "surface_z": 1.5,
                                          "engineering_edit_uid": "bind",
                                          "receiving_approach_wkb": geometry_signature(box(3.2, 0, 3.3, .4))}}}
    model = {"levels": [{"key": 1, "z": 0}, {"key": 2, "z": 1.5}], "areas": [lower, unrelated, selected],
             "vertical_connections": [stair], "anchors": [{**area(2, (4, 1, 4.5, 1.5)), "id": "a"},
                                                            {**area(2, (4, -1, 4.5, -.5)), "id": "b"}]}
    proof = {}
    connectivity = analyze_connectivity(model, bindings_out=proof)
    assert connectivity["basis"] == "anchors" and connectivity["networks_reached"] == 2
    assert proof["bind"] == [False]
    assert connectivity["stairs_not_linked"][0]["reasons"]["end"] == "selected_receiving_component_not_touched"

    model["areas"][-1] = area(2, (3, -2, 5, .4))
    stair["endpoint_support"]["end"]["receiving_approach_wkb"] = geometry_signature(box(3, 0, 3.1, .4))
    proof = {}
    connectivity = analyze_connectivity(model, bindings_out=proof)
    assert proof["bind"] == [True] and connectivity["stairs_linked"] == 1
    assert connectivity["networks_reached"] == 2


def test_receiving_parts_have_spatial_identity_and_duplicate_parts_are_ambiguous(client, tmp_path):
    from ifc_relay.engineering.engineering_edits import AreaEvidence
    from ifc_relay.engineering.stair_bindings import EndpointBindings
    from ifc_relay.engineering.stair_geometry import StairFrame
    from ifc_relay.engineering.stair_treatments import WalkingBands, _end_clearance

    building = endpoint_building()
    model = prepare_endpoints(client, building, tmp_path / "spatial-parts.ifc")
    area_evidence = AreaEvidence(*(model[name] for name in ("levels", "areas", "walls", "columns", "obstacles")),
                                 [], model["defaults"])
    flight = model["vertical_connections"][0]
    candidates = EndpointBindings([], area_evidence, None)
    part = {"global_id": building[3].GlobalId, "level_key": flight["end_level"], "z": 1.5, "bottom_z": 1.3,
            "polygon": box(3, -1, 7, 3)}
    second = {**part, "polygon": box(3, 1.9, 7, 3)}
    candidates.index(model, [part, second])
    frame = StairFrame.from_flight(flight)
    bands = WalkingBands(model, {}, [])
    candidates.refine(flight, flight, frame, {}, bands, _end_clearance)
    rows = next(issue["surfaces"] for issue in candidates.issues if issue["end"] == "end")
    assert len({row["id"] for row in rows}) == 2
    assert [row["editable"] for row in rows] == [True, False]

    candidates.issues.clear()
    candidates.index(model, [{**part, "z": 1.497}])
    candidates.refine(flight, flight, frame, {}, bands, _end_clearance)
    [row] = next(issue["surfaces"] for issue in candidates.issues if issue["end"] == "end")
    assert row["editable"] and row["offset"] == pytest.approx(-.003)

    candidates.issues.clear()
    candidates.index(model, [part, part])
    candidates.refine(flight, flight, frame, {}, bands, _end_clearance)
    rows = next(issue["surfaces"] for issue in candidates.issues if issue["end"] == "end")
    assert len({row["id"] for row in rows}) == 1
    assert all(not row["editable"] and row["reason"] == "ambiguous_source_or_surface" for row in rows)


@pytest.mark.parametrize("changed", [False, True])
def test_opt_in_revision_carry_checks_generated_landing_evidence(client, tmp_path, changed):
    building = endpoint_building(generated=True)
    b, flight, lower, upper = building
    run("georeference.add_georeferencing", b.f)
    before = prepare_endpoints(client, building, tmp_path / "first.ifc")
    request = request_for_endpoint(client, before, "end", upper.GlobalId)
    edit = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    client.post("/api/ifc/semantic").raise_for_status()

    # Inserting an unrelated lower landing reallocates generated level keys.
    other = b.stair(b.storeys[0], "Third stair")
    new = b.slab([(20, -1), (23, -1), (23, 3), (20, 3)], .7, None, predefined="LANDING", parent=other)
    if changed:
        b.box("IfcColumn", 3.03, .4, 3.15, .8, 1.5, 2.9, b.storeys[0])
    revision = b.write(tmp_path / "incoming.ifc")
    with revision.open("rb") as stream:
        pending = client.post("/api/import", files={"file": (revision.name, stream)}).raise_for_status().json()
    assert pending["identity"]["status"] == "verified"
    client.post("/api/import/confirm", json={"pending_token": pending["pending_token"],
                "expected_sha256": pending["sha256"], "carry_manual_edits": True}).raise_for_status()
    client.post("/api/analyze").raise_for_status()
    for source in (flight, lower, upper, new):
        client.post("/api/selection", json={"global_id": source.GlobalId, "status": "include"}).raise_for_status()
    client.post("/api/ifc/geometry", json={"mode": "simulation_relevant"}).raise_for_status()
    model = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    outcome = model["ifc_semantic"]["engineering_edit_outcomes"][edit["uid"]]
    if changed:
        assert outcome["state"] == "stale"
        impact = model["ifc_semantic"]["correction_impact"]
        assert impact["basis"] == "mixed_inputs"
        assert impact["intended"] == [] and impact["invalidated_edits"][0]["uid"] == edit["uid"]
    else:
        assert outcome["state"] == "applied" and outcome["level_key"] != edit["level_key"]
