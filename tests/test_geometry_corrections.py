"""A5.3 corridor and barrier evidence through the converter and edit API."""
import pytest
from ifcopenshell.api import run
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from ifc_relay.engineering.engineering_edits import AreaEvidence, Confirmation, bind_confirmation
from ifc_relay.engineering.engineering_geometry import GeometryCorrections
from tests.ifc_factory import Building
from tests.test_endpoint_bindings import prepare_endpoints
from tests.test_engineering_edits import _regenerate
from tests.test_manual_edits import client


def corridor_building(start_overlap=0, end_overlap=0):
    b = Building([0, 1.5])
    flight = b.flight(0, 3, 0, 2, 0, 1.5, storey=b.storeys[0], NumberOfRisers=8)
    lower = b.slab([(-4,-1), (start_overlap,-1), (start_overlap,3), (-4,3)], 0, b.storeys[0])
    upper = b.slab([(3-end_overlap,-1), (7,-1), (7,3), (3-end_overlap,3)], 1.5, b.storeys[1])
    return b, flight, lower, upper


@pytest.mark.parametrize("start,end", [(0,0), (0,.05), (.05,0), (.05,.05)])
def test_local_receiving_slab_overlap_is_clear(client, tmp_path, start, end):
    b = corridor_building(start, end)
    result = prepare_endpoints(client, b, tmp_path / "local-support.ifc")
    assert result["vertical_connections"][0]["endpoint_support"]["end"]["status"] == "exact"
    assert result["ifc_semantic"]["engineering_corridor_issues"][0]["clear_intervals_m"] == [[0, 2]]


@pytest.mark.parametrize("case", ["overhead", "unrelated", "extended"])
def test_other_slab_intrusion_still_blocks_clearance(client, tmp_path, case):
    fixture = corridor_building(0, .5 if case == "extended" else 0)
    b = fixture[0]
    if case != "extended":
        z = 1.5 if case == "unrelated" else 1.8
        b.slab(_cover(1, -.4, 1.8, 2.4), z, b.storeys[1], predefined="LANDING")
    result = prepare_endpoints(client, fixture, tmp_path / "intruding-slab.ifc")
    assert result["ifc_semantic"]["engineering_corridor_issues"][0]["clear_intervals_m"] == []


@pytest.mark.parametrize("input_kind", ["legacy", "selection", "revision"])
def test_impact_reports_invalidation_without_edit_mutation(input_kind):
    from ifc_relay.engineering.correction_impact import correction_impact

    edit = {"uid": "corridor", "id": "E1", "kind": "corridor_set", "issue_id": "target",
            "target": {"flight_global_id": "flight"}}
    before = {"engineering_edits": [edit], "source_sha256": "first",
              "engineering_edit_outcomes": {"corridor": {"state": "applied"}}}
    after = {**before, "engineering_edit_outcomes": {"corridor": {"state": "stale"}}}
    after.update({"legacy": {"manual_edits": [{"kind": "obstacle"}]},
                  "selection": {"selection_overrides": {"rail": "include"}},
                  "revision": {"source_sha256": "second"}}[input_kind])
    if input_kind == "revision":
        assert correction_impact(before, after) is None
    impact = correction_impact(before, after, registered_revision=input_kind == "revision")
    assert impact["basis"] == "mixed_inputs"
    assert impact["intended"] == []
    assert [item["uid"] for item in impact["invalidated_edits"]] == ["corridor"]


def edit_request(client, issue, payload):
    gate = client.get("/api/gate").raise_for_status().json()
    return {"schema_version": 1, "kind": issue["kind"], "issue_id": issue["id"],
            "target_fingerprint": issue["target_fingerprint"], "request_id": "fixture-" + issue["kind"],
            "expected_generation": gate["generation"], "expected_source_sha256": gate["source_sha256"],
            "payload": payload, "confirmation": {"actor": "Engineer", "rationale": "Surveyed clearance",
                                                 "evidence_refs": ["Detail A5.3"]}}


def _cover(*bounds):
    return [list(point) for point in box(*bounds).exterior.coords[:-1]]


def cube_mesh(bounds, low, high):
    x0, y0, x1, y1 = bounds
    return [(x, y, z) for z in (low, high) for x, y in ((x0,y0),(x1,y0),(x1,y1),(x0,y1))]


FACE_QUADS = [(0,3,2,1),(4,5,6,7),(0,1,5,4),(1,2,6,5),(2,3,7,6),(3,0,4,7)]


def barrier_building():
    b = Building([0])
    floor = b.slab(_cover(0, 0, 16, 12), 0, b.storeys[0])
    vertices, faces = [], []
    for bounds in ((4,4,10,4.2), (4,9.8,10,10), (4,4.2,4.2,9.8), (9.8,4.2,10,9.8)):
        offset = len(vertices)
        vertices.extend(cube_mesh(bounds, 0, 1.1))
        faces.extend(tuple(offset + i for i in face) for face in FACE_QUADS)
    rail = b.mesh_element("IfcRailing", vertices, faces, storey=b.storeys[0])
    return b, floor, rail


def prepare_barrier(client, path, fixture=None):
    b, _, rail = fixture or barrier_building()
    b.write(path)
    with path.open("rb") as stream:
        client.post("/api/import", files={"file": (path.name, stream)}).raise_for_status()
    client.post("/api/analyze").raise_for_status()
    client.post("/api/selection", json={"global_id": rail.GlobalId, "status": "include"}).raise_for_status()
    client.post("/api/ifc/geometry", json={"mode": "simulation_relevant"}).raise_for_status()
    model = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    return model, rail


@pytest.mark.parametrize("intervals", [[[.25, 1.75]], [[.1, .8], [1.1, 1.9]]])
def test_guarded_corridor_narrowing_and_splitting(client, tmp_path, intervals):
    building = corridor_building()
    before = prepare_endpoints(client, building, tmp_path / "corridors.ifc")
    [issue] = before["ifc_semantic"]["engineering_corridor_issues"]
    assert issue["editable"] and issue["clear_intervals_m"] == [[0, 2]]
    request = edit_request(client, issue, {"intervals_m": intervals})
    for wrong in ([[.2, 2.01]], [[.1, 1], [.9, 1.8]], [[.1, .9], [1.05, 1.8]], [[.1,.1]], [[1.5, .5]]):
        response = client.post("/api/edits", json={**request, "payload": {"intervals_m": wrong}})
        assert response.status_code == 400, response.text
    assert client.post("/api/edits", json={**request, "target_fingerprint": "0"*64}).status_code == 409
    saved = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    after = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert len(after["vertical_connections"]) == len(intervals)
    for flight, interval in zip(after["vertical_connections"], intervals):
        assert flight["corridor_lateral_bounds_m"] == interval
        assert flight["automatic_corridor_candidate"]["intervals_m"] == [[0, 2]]
        assert flight["engineering_corridor_uid"] == saved["uid"]
        assert flight["rise"] == before["vertical_connections"][0]["rise"]
    info = after["ifc_semantic"]
    assert info["engineering_edit_outcomes"][saved["uid"]]["issue_state"] == "resolved"
    assert info["correction_impact"]["intended"][0]["issue_state"] == "resolved"
    assert len(info["stair_source_mapping"][0]["outputs"]) == len(intervals)
    gate = client.get("/api/gate").json()
    assert client.post("/api/edits", json={**request, "request_id": "new",
                       "expected_generation": gate["generation"]}).status_code == 409
    assert client.post("/api/edits", json=request).raise_for_status().json()["idempotent_replay"]
    again = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert again["vertical_connections"] == after["vertical_connections"]
    assert again["ifc_semantic"]["landing_ledger"] == before["ifc_semantic"]["landing_ledger"]


def test_clip_from_real_ifc_footprint_hole_preserves_source_and_manifests_impact(client, tmp_path, monkeypatch):
    import ifc_relay.web.app as app
    import json
    from pathlib import Path

    before, rail = prepare_barrier(client, tmp_path / "ring.ifc")
    [issue] = before["ifc_semantic"]["engineering_barrier_issues"]
    request = edit_request(client, issue, {"polygon": _cover(4.3,4.3,9.7,9.7), "shape_type": "rectangle"})
    protected = {**request, "payload": {"polygon": _cover(4,4,10,10), "shape_type": "rectangle"}}
    assert client.post("/api/edits", json=protected).status_code == 400
    edit = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    model = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    info = model["ifc_semantic"]
    outcome = info["engineering_edit_outcomes"][edit["uid"]]
    assert outcome["state"] == "applied" and outcome["removed_projection_m2"] == pytest.approx(29.16)
    assert any(row["kind"] == "isolated_zone" for row in info["correction_impact"]["introduced"])
    scope = unary_union([Polygon(part["polygon"]) for part in model["obstacles"]
                         if part.get("ifc_global_id") == rail.GlobalId])
    assert scope.covers(box(4, 4, 10, 4.2)) and not scope.covers(box(5, 5, 6, 6))
    state = app.project().store.read()
    output = tmp_path / "test.inpx"
    output.write_text("<network/>")
    monkeypatch.setattr(app, "vissim_describe", lambda: {})
    app.write_build_manifest({"output_path": str(output)}, client.get("/api/gate").json(),
                             {"severity_counts": {}}, state["upload"], Path(state["semantic"]["path"]))
    manifest = json.loads((tmp_path / "test_build_manifest.json").read_text(encoding="utf-8"))
    assert manifest["engineering_edits"][0]["application"] == outcome
    assert manifest["correction_impact"] == info["correction_impact"]


def test_source_physical_interference_survives_zero_emitted_pieces():
    from ifc_relay.engineering.gate_service import evaluate_gate
    from ifc_relay.engineering.railing_diagnostics import railing_interference

    levels = [{"key": 1, "z": 0, "ifc_global_id": "L1"}, {"key": 2, "z": 1.5, "ifc_global_id": "L2"}]
    part = {"type": "IfcRailing", "ifc_entity_id": 7, "ifc_global_id": "rail",
            "level_key": 1, "key": 7, "height": 1, "z_offset": 0, "polygon": _cover(7, 7, 8, 8)}
    continuation = {**part, "level_key": 2, "key": 8, "polygon": _cover(1, .3, 2, .6)}
    vertices = cube_mesh((1,.3,2,.6), 0, 1.9)
    triangles = [i for a,b,c,d in FACE_QUADS for i in (a,b,c,a,c,d)]
    meshes = {7: {"vertices": [v for xyz in vertices for v in xyz], "indices": triangles}}
    evidence = AreaEvidence(levels, [], [], [], [part, continuation], [], {})
    catalog = GeometryCorrections([], evidence, "sha")
    catalog.clip_railings([part, continuation], meshes)
    [issue] = catalog.barrier_issues
    edit = {"uid": "clip", "id": "E1", "revision": 1, "schema_version": 1, "kind": issue["kind"],
            "issue_id": issue["id"], "target": issue["target"], "target_fingerprint": issue["target_fingerprint"],
            "authored_ifc_sha256": "sha", "payload": {"polygon": part["polygon"], "shape_type": "rectangle"}}
    edit["confirmation"] = bind_confirmation(edit, Confirmation(actor="QA", rationale="Excess", evidence_refs=["Mesh"]))
    applied = GeometryCorrections([edit], evidence, "sha")
    assert applied.clip_railings([part, continuation], meshes) == [continuation]
    assert applied.clip_railings([part], meshes) == []
    flight = {"start_level": 1, "end_level": 2, "start_z_offset": 0, "end_z_offset": 0, "ifc_global_id": "flight",
              "key": 9, "polygon": [[0,0],[0,2],[3,2],[3,0]]}
    [row] = railing_interference(levels, [], [flight], [], meshes, source_rails={7: "rail"})
    assert row["overlap_class"] == "physical_walking_band" and not row["extrusions"]
    gate = evaluate_gate({"ifc_semantic": {"railing_interference": [row], "connectivity": {"zones": 2}}},
                         {"build_allowed": True, "readback": {"passed": True}})
    assert gate["verification"]["export_ready"]
    assert not gate["verification"]["initialization_ready"]


def test_cross_level_manual_obstacles_constrain_corridors_and_endpoints(client, tmp_path):
    from ifc_relay.engineering.stair_treatments import WalkingBands

    building = corridor_building()
    prepare_endpoints(client, building, tmp_path / "cross-level.ifc")
    obstacle = {"kind": "obstacle", "level_key": 2, "polygon": _cover(1.2, .8, 1.5, 1.2)}
    client.post("/api/edits", json=obstacle).raise_for_status()
    before = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    [issue] = before["ifc_semantic"]["engineering_corridor_issues"]
    assert len(issue["clear_intervals_m"]) == 2
    request = edit_request(client, issue, {"intervals_m": [[.3, 1.7]]})
    assert client.post("/api/edits", json=request).status_code == 400
    request["payload"]["intervals_m"] = [[0, .7], [1.3, 2]]
    client.post("/api/edits", json=request).raise_for_status()

    levels = [{"key": 1, "z": 0}, {"key": 2, "z": 1.5}, {"key": 3, "z": 4}]
    parts = [{"level_key": key, "polygon": _cover(2.6, 0, 2.95, 2), "height": height,
              "z_offset": 0, "manual_edit_id": uid} for key, height, uid in [(1, 2, "tall"), (1, 1.4, "short"), (3, 2, "above")]]
    bands = WalkingBands({"levels": levels, "areas": [], "walls": [], "columns": [], "obstacles": parts, "defaults": {}},
                         {}, [])
    hits = bands.blocking_geometry(2, box(2.5, 0, 3.1, 2), physical_levels=True)
    assert [uid for uid, _ in hits] == ["tall"]


def test_manual_overhang_blocks_endpoint_and_a_separated_obstacle_does_not(client, tmp_path):
    from tests.test_endpoint_bindings import endpoint_building, request_for_endpoint

    b, flight, lower, upper = endpoint_building(supported_start=True, generated=True)
    model = prepare_endpoints(client, (b, flight, lower, upper), tmp_path / "manual-approach.ifc")
    mask = _cover(2.6, 0, 2.95, 2)
    # The level at 3 m is within the 2 m headroom band at the 1.5 m landing.
    high = client.post("/api/edits", json={"kind": "obstacle", "level_key": 2, "polygon": mask}).raise_for_status().json()
    blocked = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    request = request_for_endpoint(client, blocked, "end", upper.GlobalId)
    assert client.post("/api/edits", json=request).status_code == 400
    client.delete(f"/api/edits/{high['edit']['id']}").raise_for_status()
    client.post("/api/edits", json={"kind": "obstacle", "level_key": 1,
                                   "polygon": _cover(-9, -9, -8, -8)}).raise_for_status()
    clear = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    client.post("/api/edits", json=request_for_endpoint(client, clear, "end", upper.GlobalId)).raise_for_status()


def test_corridor_obeys_each_approach_and_source_rail(client, tmp_path):
    b, flight, lower, upper = corridor_building()
    rail = b.box("IfcRailing", 1.2, .8, 1.5, 1.2, .7, 1.6, b.storeys[0])
    prepare_endpoints(client, (b, flight, lower, upper), tmp_path / "both-approaches.ifc")
    for level, mask in ((1, _cover(-.09, 0, -.02, .3)), (2, _cover(3.03, 1.6, 3.08, 2))):
        client.post("/api/edits", json={"kind": "obstacle", "level_key": level, "polygon": mask}).raise_for_status()
    sem = client.post("/api/ifc/semantic").raise_for_status().json()["model"]["ifc_semantic"]
    [issue] = sem["engineering_corridor_issues"]
    assert any(row["source_global_id"] == rail.GlobalId and row["overlap_class"] == "physical_walking_band"
               for row in sem["railing_interference"])
    assert len(issue["clear_intervals_m"]) == 2
    for interval in ([[0, .6]], [[1.3, 2]], [[.4, 1.5]]):
        assert client.post("/api/edits", json=edit_request(client, issue, {"intervals_m": interval})).status_code == 400
    response = client.post("/api/edits", json=edit_request(client, issue, {"intervals_m": [[.4,.7],[1.3,1.5]]}))
    response.raise_for_status()
    corrected = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert len(corrected["vertical_connections"]) == 2
    assert rail.GlobalId in {row.get("ifc_global_id") for row in corrected["obstacles"]}


@pytest.mark.parametrize("kind", ["corridor", "barrier"])
def test_new_corrections_carry_only_on_matching_registered_revision(client, tmp_path, kind):
    if kind == "barrier":
        fixture = barrier_building()
        b, *sources = fixture
        run("georeference.add_georeferencing", b.f)
        before, _ = prepare_barrier(client, tmp_path / "first.ifc", fixture)
        payload = {"polygon": _cover(4.3, 4.3, 9.7, 9.7), "shape_type": "rectangle"}
    else:
        fixture = corridor_building()
        b, *sources = fixture
        run("georeference.add_georeferencing", b.f)
        before = prepare_endpoints(client, fixture, tmp_path / "first.ifc")
        payload = {"intervals_m": [[.2, 1.8]]}
    [issue] = before["ifc_semantic"][f"engineering_{kind}_issues"]
    edit = client.post("/api/edits", json=edit_request(client, issue, payload)).raise_for_status().json()["edit"]
    client.post("/api/ifc/semantic").raise_for_status()
    b.project.Name = "Metadata revision"
    revision = b.write(tmp_path / "second.ifc")
    with revision.open("rb") as file:
        pending = client.post("/api/import", files={"file": (revision.name, file)}).raise_for_status().json()
    assert pending["identity"]["status"] == "verified"
    client.post("/api/import/confirm", json={"pending_token": pending["pending_token"],
                                            "expected_sha256": pending["sha256"],
                                            "carry_manual_edits": True}).raise_for_status()
    client.post("/api/analyze").raise_for_status()
    for source in sources:
        client.post("/api/selection", json={"global_id": source.GlobalId, "status": "include"}).raise_for_status()
    after = _regenerate(client)["ifc_semantic"]
    assert after["engineering_edit_outcomes"][edit["uid"]]["state"] == "applied"


def test_impact_separates_intended_resolution_from_other_diagnostic_changes():
    from ifc_relay.engineering.correction_impact import correction_impact

    intended = {"id": "chosen", "kind": "isolated_zone", "target": {"source_global_ids": ["one"]}}
    other = {"id": "other", "kind": "isolated_zone", "target": {"source_global_ids": ["two"]}}
    new = {"id": "new", "kind": "isolated_zone", "target": {"source_global_ids": ["three"]}}
    edit = {"id": "E1", "uid": "edit", "issue_id": "chosen", "kind": "walkable", "target": intended["target"]}
    baseline = {"source_sha256": "same", "engineering_issues": [intended, other]}
    after = {"source_sha256": "same", "engineering_issues": [new], "engineering_edits": [edit],
             "engineering_edit_outcomes": {"edit": {"state": "applied", "issue_state": "resolved"}}}
    report = correction_impact(baseline, after)
    assert report["basis"] == "engineering_edits_only"
    assert [item["issue_state"] for item in report["intended"]] == ["resolved"]
    assert [item["source_ids"] for item in report["additional_resolved"]] == [["two"]]
    assert [item["source_ids"] for item in report["introduced"]] == [["three"]]


def test_clip_and_corridor_claim_only_their_directly_addressed_findings():
    from ifc_relay.engineering.correction_impact import correction_impact
    from ifc_relay.engineering.engineering_edits import geometry_signature

    ref = ["storey", ["ground"]]
    projected = {"source_global_id": "rail", "target_type": "flight", "target_source_global_ids": ["flight"],
                 "overlap_class": "exported_projection_only",
                 "projection_overlap": [{"level_ref": ref, "wkb": geometry_signature(box(.1, .1, .9, .9))}]}
    physical = {**projected, "overlap_class": "physical_walking_band"}
    prior = {"railing_interference": [projected, physical],
             "connectivity": {"stairs_not_linked": [{"ifc_global_id": "flight", "bottom_connected": False,
                                                    "top_connected": True, "key": 500}]}}
    clip = {"uid": "clip", "id": "E1", "kind": "barrier_projection_clip", "issue_id": "scope",
            "target": {"barrier_global_id": "rail", "level_ref": ref}, "payload": {"polygon": _cover(0, 0, 1, 1)}}
    corridor = {"uid": "corridor", "id": "E2", "kind": "corridor_set", "issue_id": "run",
                "target": {"flight_global_id": "flight"}}
    later = {"engineering_edits": [clip, corridor], "engineering_edit_outcomes":
             {e["uid"]: {"state": "applied", "issue_state": "resolved"} for e in (clip, corridor)}}
    report = correction_impact(prior, later)
    assert [[row["kind"] for row in entry["resolved_findings"]] for entry in report["intended"]] == [
        ["exported_projection_only"], ["stairs_not_linked"]]
    assert [row["kind"] for row in report["additional_resolved"]] == ["physical_walking_band"]


def test_endpoint_delete_requires_acknowledging_corridor_dependent(client, tmp_path):
    from tests.test_endpoint_bindings import endpoint_building, request_for_endpoint

    fixture = endpoint_building(supported_start=True)
    model = prepare_endpoints(client, fixture, tmp_path / "dependency.ifc")
    request = request_for_endpoint(client, model, "end", fixture[3].GlobalId)
    endpoint = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    model = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    [issue] = model["ifc_semantic"]["engineering_corridor_issues"]
    corridor = client.post("/api/edits", json=edit_request(client, issue, {"intervals_m": [[.2, 1.8]]})
                           ).raise_for_status().json()["edit"]
    client.post("/api/ifc/semantic").raise_for_status()
    params = {"expected_uid": endpoint["uid"], "expected_revision": endpoint["revision"],
              "expected_source_sha256": request["expected_source_sha256"]}
    url = f"/api/edits/{endpoint['id']}"
    response = client.delete(url, params=params)
    assert response.status_code == 409 and response.json()["detail"]["dependent_edit_uids"] == [corridor["uid"]]
    client.delete(url, params={**params, "expected_dependents": corridor["uid"]}).raise_for_status()
    info = client.post("/api/ifc/semantic").raise_for_status().json()["model"]["ifc_semantic"]
    assert info["engineering_edit_outcomes"][corridor["uid"]]["state"] == "stale"
    assert info["correction_impact"]["invalidated_edits"][0]["uid"] == corridor["uid"]


def test_legacy_obstacle_regeneration_reports_corridor_invalidation(client, tmp_path):
    model = prepare_endpoints(client, corridor_building(), tmp_path / "legacy-invalidation.ifc")
    [issue] = model["ifc_semantic"]["engineering_corridor_issues"]
    corridor = client.post("/api/edits", json=edit_request(client, issue, {"intervals_m": [[.2, 1.8]]})
                           ).raise_for_status().json()["edit"]
    client.post("/api/ifc/semantic").raise_for_status()
    client.post("/api/edits", json={"kind": "obstacle", "level_key": 2, "polygon": _cover(1.2, .8, 1.5, 1.2)}
                ).raise_for_status()
    info = client.post("/api/ifc/semantic").raise_for_status().json()["model"]["ifc_semantic"]
    assert info["engineering_edit_outcomes"][corridor["uid"]]["state"] == "stale"
    assert info["correction_impact"]["basis"] == "mixed_inputs"
    assert info["correction_impact"]["invalidated_edits"][0]["uid"] == corridor["uid"]


def test_selection_regeneration_reports_corridor_invalidation(client, tmp_path):
    fixture = corridor_building()
    b = fixture[0]
    obstacle = b.box("IfcColumn", 1.2, .8, 1.5, 1.2, 1.5, 3, b.storeys[1])
    prepare_endpoints(client, fixture, tmp_path / "selection-invalidation.ifc")
    client.post("/api/selection", json={"global_id": obstacle.GlobalId, "status": "exclude"}).raise_for_status()
    model = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    [issue] = model["ifc_semantic"]["engineering_corridor_issues"]
    corridor = client.post("/api/edits", json=edit_request(client, issue, {"intervals_m": [[.2, 1.8]]})
                           ).raise_for_status().json()["edit"]
    client.post("/api/ifc/semantic").raise_for_status()
    client.post("/api/selection", json={"global_id": obstacle.GlobalId, "status": "include"}).raise_for_status()
    info = client.post("/api/ifc/semantic").raise_for_status().json()["model"]["ifc_semantic"]
    assert info["engineering_edit_outcomes"][corridor["uid"]]["state"] == "stale"
    assert info["correction_impact"]["basis"] == "mixed_inputs"
    assert info["correction_impact"]["invalidated_edits"][0]["uid"] == corridor["uid"]
