"""Real-browser selection, preview, confirmation and replay for an A5.2 endpoint."""
import os

import pytest

from tests.e2e.test_browser_workflow import _dock, _open, page, server
from tests.test_endpoint_bindings import endpoint_building


pytestmark = pytest.mark.skipif(os.environ.get("VBB_E2E") != "1", reason="set VBB_E2E=1")


def test_endpoint_binding_ui_survives_reload_and_inverse_actions(page, server, tmp_path):
    b, flight, lower, upper = endpoint_building(supported_start=True)
    _open(page, b.write(tmp_path / "endpoint-binding.ifc"))
    for source in (flight, lower, upper):
        response = page.request.post(server + "/api/selection", data={"global_id": source.GlobalId, "status": "include"})
        assert response.ok
    page.click("#generateSemanticBtn")
    page.wait_for_selector("#gateSection:not(.hidden)", state="attached", timeout=30000)
    _dock(page, "issues")
    row = page.locator('#gateList [data-item="stair_endpoint_review"]')
    row.locator("summary").click()
    row.locator('li', has_text="ปลายบน").locator(".gate-locate").click()
    inspector = page.locator("#engineeringIssueInspector")
    assert inspector.is_visible() and flight.GlobalId in inspector.inner_text()
    inspector.get_by_role("button", name="ดูบันไดต้นทางใน 3D").click()
    page.wait_for_selector("#sourceModeBtn.active")
    assert inspector.is_visible()
    candidate = inspector.locator("#endpointReceivingSurface option", has_text=upper.GlobalId).first
    inspector.locator("#endpointReceivingSurface").select_option(candidate.get_attribute("value"))
    assert "1.500" in inspector.inner_text()
    inspector.locator("#endpointPreviewBtn").click()
    page.wait_for_selector("#engineeringConfirmation:not(.hidden)")
    page.fill("#engineeringActor", "Fixture engineer")
    page.fill("#engineeringRationale", "Checked the upper edge and receiving elevation")
    page.fill("#engineeringEvidence", "Synthetic section E-12")
    page.click("#planConfirmBtn")
    applied = '#editsList [data-review="applied"][data-issue-state="resolved"]'
    page.wait_for_selector(applied, state="attached", timeout=60000)
    [binding] = page.request.get(server + "/api/edits").json()["edits"]
    assert binding["kind"] == "endpoint_bind" and binding["target"]["end"] == "end"
    assert binding["target"]["receiving"]["source_global_id"] == upper.GlobalId

    page.reload()
    page.wait_for_selector("#simulationModeBtn.active", timeout=60000)
    page.wait_for_function("!planUndoBtn.disabled")
    page.click("#planModeBtn")
    page.click("#planUndoBtn")
    page.wait_for_function("!preparing && !validateBtn.disabled && !planRedoBtn.disabled")
    assert page.request.get(server + "/api/edits").json()["edits"] == []

    page.click("#planRedoBtn")
    page.wait_for_selector(applied, state="attached", timeout=60000)
    [restored] = page.request.get(server + "/api/edits").json()["edits"]
    assert restored["uid"] != binding["uid"]
    assert restored["confirmation"]["binding_sha256"] == binding["confirmation"]["binding_sha256"]
    assert page.errors == []


def test_endpoint_inspector_clears_removed_source_after_regeneration(page, server, tmp_path):
    b, flight, lower, upper = endpoint_building(supported_start=True)
    _open(page, b.write(tmp_path / "removed-endpoint.ifc"))
    for source in (flight, lower, upper):
        assert page.request.post(server + "/api/selection",
                                  data={"global_id": source.GlobalId, "status": "include"}).ok
    page.click("#generateSemanticBtn")
    page.wait_for_selector("#gateSection:not(.hidden)", state="attached")
    _dock(page, "issues")
    row = page.locator('#gateList [data-item="stair_endpoint_review"]')
    row.locator("summary").click()
    row.locator('li', has_text="ปลายบน").locator(".gate-locate").click()
    inspector = page.locator("#engineeringIssueInspector")
    assert inspector.is_visible()
    assert page.request.post(server + "/api/selection",
                             data={"global_id": flight.GlobalId, "status": "exclude"}).ok
    page.click("#generateSemanticBtn")
    page.wait_for_function("!preparing && !validateBtn.disabled")
    assert not inspector.is_visible()
    assert not page.locator("#endpointPreviewBtn").count()
