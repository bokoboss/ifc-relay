"""A5.1 guarded edits against a pair of disconnected source slabs."""
import json

import pytest
from ifcopenshell.api import run

from tests.ifc_factory import Building
from tests.test_manual_edits import client


def _building():
    building = Building([0.0])
    level = building.storeys[0]
    building.slab([(0, 0), (10, 0), (10, 8), (0, 8)], 0.0, level)
    building.slab([(12, 0), (17, 0), (17, 5), (12, 5)], 0.0, level)
    return building


def _prepare(client, path):
    with path.open("rb") as stream:
        assert client.post("/api/import", files={"file": (path.name, stream)}).status_code == 200
    return _regenerate(client)


def _regenerate(client):
    client.post("/api/analyze").raise_for_status()
    client.post("/api/ifc/geometry", json={"mode": "simulation_relevant"}).raise_for_status()
    return client.post("/api/ifc/semantic").raise_for_status().json()["model"]


def _issue_request(client, semantic, *, request_id="test-request-1", polygon=None, issue=None):
    issue = issue or semantic["ifc_semantic"]["engineering_issues"][0]
    gate = client.get("/api/gate").raise_for_status().json()
    return {
        "schema_version": 1, "kind": "walkable", "request_id": request_id,
        "issue_id": issue["id"], "target_fingerprint": issue["target_fingerprint"],
        "expected_generation": gate["generation"], "expected_source_sha256": gate["source_sha256"],
        "payload": {"shape_type": "rectangle",
                    "polygon": polygon or [[9, 1], [13, 1], [13, 3], [9, 3]]},
        "confirmation": {"actor": "Fixture engineer", "rationale": "Surveyed floor connects both slabs",
                         "evidence_refs": ["Survey plan A-01"]},
    }


def test_guarded_area_edit_requires_confirmation_and_fresh_connectivity(client, tmp_path):
    before = _prepare(client, _building().write(tmp_path / "gap.ifc"))
    request = _issue_request(client, before)
    stale = client.post("/api/edits", json={**request, "expected_generation": "obsolete"})
    assert stale.status_code == 409
    invalid = client.post("/api/edits", json={**request, "kind": "endpoint_bind"})
    assert invalid.status_code == 422

    added = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    assert added["review"]["state"] == "pending"
    assert added["confirmation"]["binding_sha256"]
    retry = client.post("/api/edits", json=request).raise_for_status().json()
    assert retry["idempotent_replay"] and retry["edit"]["uid"] == added["uid"]
    assert client.post("/api/edits", json={**request, "payload": {**request["payload"],
                       "polygon": [[9, 1], [13, 1], [13, 4], [9, 4]]}}).status_code == 409
    assert client.get("/api/ifc/semantic/engine-download").status_code == 409

    after = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert not after["ifc_semantic"]["connectivity"]["isolated_zones"]
    outcome = after["ifc_semantic"]["engineering_edit_outcomes"][added["uid"]]
    assert outcome["state"] == "applied"
    assert outcome["issue_state"] == "resolved"
    exported = next(area for area in after["areas"] if area.get("engineering_edit_uid"))
    assert exported["engineering_edit_uid"] == added["uid"]
    assert client.post("/api/edits", json={**request, "request_id": "test-request-2",
                       "expected_generation": client.get("/api/gate").json()["generation"]}).status_code == 409
    path = "/api/edits/" + added["id"]
    assert client.delete(path).status_code == 409
    assert client.delete(path, params={"expected_uid": added["uid"], "expected_revision": 2}).status_code == 409
    patch = {"expected_uid": added["uid"], "expected_revision": 1,
             "polygon": [[9, 1], [13, 1], [13, 4], [9, 4]]}
    assert client.patch(path, json=patch).status_code == 409
    patch["engineering_context"] = {key: request[key] for key in ("expected_source_sha256", "target_fingerprint", "confirmation")}
    patch["engineering_context"]["expected_generation"] = client.get("/api/gate").json()["generation"]
    changed = client.patch(path, json=patch).raise_for_status().json()["edit"]
    assert changed["revision"] == 2 and changed["uid"] == added["uid"]
    assert changed["confirmation"]["binding_sha256"] != added["confirmation"]["binding_sha256"]
    assert client.patch(path, json=patch).status_code == 409


def test_applied_confirmation_can_leave_the_issue_open(client, tmp_path):
    before = _prepare(client, _building().write(tmp_path / "pending.ifc"))
    request = _issue_request(client, before, polygon=[[11, 1], [13, 1], [13, 3], [11, 3]])
    edit = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    after = client.post("/api/ifc/semantic").raise_for_status().json()["model"]["ifc_semantic"]
    assert after["connectivity"]["isolated_zones"]
    outcome = after["engineering_edit_outcomes"][edit["uid"]]
    assert outcome["state"] == "applied" and outcome["issue_state"] == "open"


def test_larger_disconnected_correction_cannot_switch_the_receiving_network(client, tmp_path):
    before = _prepare(client, _building().write(tmp_path / "larger.ifc"))
    request = _issue_request(client, before, polygon=[[12, 0], [45, 0], [45, 7], [12, 7]])
    edit = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    after = client.post("/api/ifc/semantic").raise_for_status().json()["model"]["ifc_semantic"]
    outcome = after["engineering_edit_outcomes"][edit["uid"]]
    assert outcome["state"] == "applied" and outcome["issue_state"] == "open"
    assert after["connectivity"]["isolated_zones"][0]["area_m2"] == 80.0


def test_no_added_free_floor_reports_no_effect_and_manifest_keeps_confirmation(client, tmp_path, monkeypatch):
    import ifc_relay.web.app as app

    before = _prepare(client, _building().write(tmp_path / "covered.ifc"))
    request = _issue_request(client, before, polygon=[[13, 1], [15, 1], [15, 3], [13, 3]])
    edit = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    sem = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert sem["areas"] == before["areas"]
    state = app.project().store.read()
    from pathlib import Path
    semantic_path = Path(state["semantic"]["path"])
    output = tmp_path / "draft.inpx"
    output.write_text("<network/>")
    monkeypatch.setattr(app, "vissim_describe", lambda: {})
    validation = {"build_allowed": True, "readback": {"passed": True}}
    state["build"] = {"status": "success", "semantic_path": str(tmp_path / "older.json"),
                      "validation": validation}
    app.project().store.write(state)
    gate = client.get("/api/gate").raise_for_status().json()
    assert gate["verification"]["readback_verified"] is None
    app.write_build_manifest({"output_path": str(output)}, gate, validation, state["upload"], semantic_path)
    [record] = json.loads((tmp_path / "draft_build_manifest.json").read_text(encoding="utf-8"))["engineering_edits"]
    assert record["uid"] == edit["uid"] and record["confirmation"] == edit["confirmation"]
    assert record["application"]["state"] == "no_effect"
    assert record["application"]["issue_state"] == "open"


def test_disconnected_zones_on_one_slab_have_distinct_spatial_identities(client, tmp_path):
    building = Building([0.0])
    level = building.storeys[0]
    building.slab([(0, 0), (30, 0), (30, 10), (0, 10)], 0.0, level)
    for x in (15, 22):
        building.box("IfcWall", x, -1, x + 0.2, 11, 0, 3, level)
    semantic = _prepare(client, building.write(tmp_path / "ambiguous.ifc"))
    left, right = semantic["ifc_semantic"]["engineering_issues"]
    assert left["legacy_id"] == right["legacy_id"] and left["id"] != right["id"]
    assert left["editable"] and right["editable"]
    next_model = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert [left["id"], right["id"]] == [issue["id"] for issue in next_model["ifc_semantic"]["engineering_issues"]]

    from shapely.geometry import box
    from ifc_relay.engineering.engineering_edits import AreaEvidence
    evidence = AreaEvidence(semantic["levels"], semantic["areas"], [], [], [], [], semantic["defaults"])
    duplicated = evidence.issues([(1, box(0, 0, 1, 1), True), (1, box(25, 1, 27, 2), False),
                                  (1, box(25, 1, 27, 2), False)])
    assert len({issue["id"] for issue in duplicated}) == 1 and all(not issue["editable"] for issue in duplicated)


def test_replay_is_deterministic_when_engineering_inputs_arrive_in_reverse_order(client, tmp_path):
    import ifc_relay.web.app as app
    from ifc_relay.ifc.ifc_geometry_service import extract_ifc_geometry
    from ifc_relay.ifc.ifc_semantic_service import build_semantic_model

    building = _building()
    building.slab([(-7, 0), (-2, 0), (-2, 5), (-7, 5)], 0.0, building.storeys[0])
    source = building.write(tmp_path / "two-gaps.ifc")
    semantic = _prepare(client, source)
    for direction, polygon in (("left", [[-3, 1], [1, 1], [1, 3], [-3, 3]]),
                               ("right", [[9, 1], [13, 1], [13, 3], [9, 3]])):
        issue = next(item for item in semantic["ifc_semantic"]["engineering_issues"]
                     if (item["point"][0] < 0) == (direction == "left"))
        request = _issue_request(client, semantic, issue=issue, request_id=direction, polygon=polygon)
        client.post("/api/edits", json=request).raise_for_status()
        semantic = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    state = app.project().store.read()
    replay = build_semantic_model(source, extract_ifc_geometry(source), manual_edits=list(reversed(state["manual_edits"])),
                                  source_sha256=state["upload"]["sha256"])
    assert replay["areas"] == semantic["areas"]
    assert replay["ifc_semantic"]["engineering_edit_outcomes"] == semantic["ifc_semantic"]["engineering_edit_outcomes"]
    assert all(outcome["issue_state"] == "resolved"
               for outcome in replay["ifc_semantic"]["engineering_edit_outcomes"].values())


@pytest.mark.parametrize("registration,change,carry,expected", [
    (True, False, True, "applied"),
    (True, True, True, "stale"),
    (False, False, True, "stale"),
    (True, False, False, None),
])
def test_revision_carry_replays_only_registered_matching_targets(client, tmp_path, registration, change, carry, expected):
    building = _building()
    if registration:
        run("georeference.add_georeferencing", building.f)
    before = _prepare(client, building.write(tmp_path / "first.ifc"))
    request = _issue_request(client, before)
    added = client.post("/api/edits", json=request).raise_for_status().json()["edit"]
    client.post("/api/ifc/semantic").raise_for_status()

    building.project.Name = "Revised"
    if change:
        building.box("IfcColumn", 5, 5, 6, 6, 0, 2, building.storeys[0])
    revision = building.write(tmp_path / "second.ifc")
    with revision.open("rb") as stream:
        pending = client.post("/api/import", files={"file": (revision.name, stream)}).raise_for_status().json()
    assert pending["identity"]["status"] == ("verified" if registration else "unverified")
    client.post("/api/import/confirm", json={"pending_token": pending["pending_token"],
                "expected_sha256": pending["sha256"], "carry_manual_edits": carry,
                "acknowledge_unverified": not registration}).raise_for_status()
    sem = _regenerate(client)
    outcome = sem["ifc_semantic"]["engineering_edit_outcomes"].get(added["uid"])
    if expected is None:
        assert outcome is None
    else:
        assert outcome["state"] == expected
        assert bool(sem["ifc_semantic"]["connectivity"]["isolated_zones"]) == (expected == "stale")
