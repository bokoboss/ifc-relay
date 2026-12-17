"""Readiness and incompatible state notices in the deployed browser entry point."""
import json
import os
from pathlib import Path

import pytest

from ifc_relay.projects.project_state_schema import PROJECT_STATE_FILENAME
from tests.e2e.test_browser_workflow import _dock, _open, page, server
from tests.test_geometry_corrections import corridor_building


pytestmark = pytest.mark.skipif(os.environ.get("VBB_E2E") != "1", reason="set VBB_E2E=1")


def test_automatic_corridor_obstruction_remains_visible_after_validation(page, server, tmp_path):
    building, flight, lower, upper = corridor_building()
    _open(page, building.write(tmp_path / "automatic-obstruction.ifc"))
    for source in (flight, lower, upper):
        assert page.request.post(server + "/api/selection",
                                 data={"global_id": source.GlobalId, "status": "include"}).ok
    page.click("#generateSemanticBtn")
    page.wait_for_function("!preparing && !!currentGate")
    assert page.request.post(server + "/api/edits", data={"kind": "obstacle", "level_key": 2,
        "polygon": [[1,.8],[1.5,.8],[1.5,1.2],[1,1.2]]}).ok
    page.click("#generateSemanticBtn")
    page.wait_for_function("!preparing && !!currentGate")
    page.click("#validateBtn")
    page.wait_for_function("!validationBusy && currentGate?.verification?.export_ready === true")
    assert page.is_enabled("#buildViswalkBtn")
    assert not page.request.get(server + "/api/gate").json()["verification"]["initialization_ready"]
    _dock(page, "issues")
    row = page.locator('#gateList [data-item="physical_corridor_obstruction"]')
    row.locator("summary").click()
    row.locator(".gate-locate").first.click()
    assert "2.000" in page.locator("#engineeringIssueInspector").inner_text()
    assert "E1" in page.locator("#engineeringIssueInspector").inner_text()
    assert page.errors == []


def test_quarantined_record_visible_after_browser_reload(page, server):
    state = Path(os.environ["VBB_RUNTIME_DIR"]) / PROJECT_STATE_FILENAME
    original = state.read_bytes()
    try:
        fixture = json.loads(original)
        fixture["manual_edits"] = [{"id": "E9", "kind": "future_correction", "schema_version": 9,
                                    "revision": 1, "level_key": 1, "uid": "unsupported"}]
        state.write_text(json.dumps(fixture), encoding="utf-8")
        page.reload()
        page.wait_for_selector("#inactiveEditNotice:not(.hidden)")
        page.click("#inactiveEditSummary")
        assert "E9" in page.locator("#inactiveEditList").inner_text()
        assert page.request.get(server + "/api/edits").json()["edits"] == []
        assert page.errors == []
    finally:
        state.write_bytes(original)
