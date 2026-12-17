"""Focused physical-clearance probes on unmodified automatic stair output."""
import pytest

from ifc_relay.engineering.gate_service import evaluate_gate
from tests.test_endpoint_bindings import prepare_endpoints
from tests.test_geometry_corrections import corridor_building, edit_request
from tests.test_manual_edits import client


def _verification(semantic):
    return evaluate_gate(semantic, {"build_allowed": True, "readback": {"passed": True}})["verification"]


def test_automatic_stair_keeps_geometry_and_blocks_initialization_when_obstructed(client, tmp_path):
    fixture = corridor_building()
    before = prepare_endpoints(client, fixture, tmp_path / "automatic.ifc")
    client.post("/api/edits", json={"kind": "obstacle", "level_key": 2,
        "polygon": [[1,.8],[1.5,.8],[1.5,1.2],[1,1.2]]}).raise_for_status()
    after = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert before["vertical_connections"] == after["vertical_connections"]
    [finding] = after["ifc_semantic"]["physical_corridor_obstructions"]
    assert finding["flight_global_id"] == fixture[1].GlobalId and "manual_obstacle" in finding["sources"][0]["kind"]
    status = _verification(after)
    assert status["export_ready"] and not status["initialization_ready"]
    assert "physical_corridor_obstruction" in status["initialization_blockers"]


@pytest.mark.parametrize("offset", [1.25, 3.5])
def test_overhead_flight_geometry_is_checked_at_the_lower_walking_plane(client, tmp_path, offset):
    b, lower_flight, lower, upper = corridor_building()
    overhead = b.flight(.7, 2.3, .2, 1.8, offset, offset + .8, storey=b.storeys[1], NumberOfRisers=4)
    model = prepare_endpoints(client, (b, lower_flight, lower, upper), tmp_path / "stacked.ifc")
    client.post("/api/selection", json={"global_id": overhead.GlobalId, "status": "include"}).raise_for_status()
    model = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    assert {flight["ifc_global_id"] for flight in model["vertical_connections"]} == {lower_flight.GlobalId, overhead.GlobalId}
    findings = model["ifc_semantic"]["physical_corridor_obstructions"]
    blocked = any(row["flight_global_id"] == lower_flight.GlobalId
                  and any(item.get("source_id") == overhead.GlobalId and item["kind"] == "source_stair_flight"
                          for item in row["sources"]) for row in findings)
    assert blocked is (offset < 2)
    if blocked:
        assert "physical_corridor_obstruction" in _verification(model)["initialization_blockers"]


def test_narrow_rectangle_reports_measured_width_without_capacity_claim(client, tmp_path):
    model = prepare_endpoints(client, corridor_building(), tmp_path / "narrow.ifc")
    [issue] = model["ifc_semantic"]["engineering_corridor_issues"]
    client.post("/api/edits", json=edit_request(client, issue, {"intervals_m": [[.8,.825]]})).raise_for_status()
    result = client.post("/api/ifc/semantic").raise_for_status().json()["model"]
    [issue] = result["ifc_semantic"]["engineering_corridor_issues"]
    assert issue["measured_widths_m"] == [.025]
    assert "capacity_verified" not in issue
