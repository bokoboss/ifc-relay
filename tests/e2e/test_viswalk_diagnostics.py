"""Local Viswalk file selection and diagnostic navigation in Chromium."""
import os
from pathlib import Path

import pytest

from ifc_relay.projects.project_state_schema import PROJECT_STATE_FILENAME
from ifc_relay.projects.state_store import ProjectStateStore
from tests.e2e.test_browser_workflow import _dock, _open, page, server
from tests.test_build_diagnostics import LOG_NAME, PAYLOAD, ROUTE, seed_build
from tests.test_endpoint_bindings import endpoint_building


pytestmark = pytest.mark.skipif(os.environ.get("VBB_E2E") != "1", reason="set VBB_E2E=1")


def test_diagnostics_import_restore_focus_and_stale_selection(page, server, tmp_path):
    building, flight, lower, upper = endpoint_building(supported_start=True)
    _open(page, building.write(tmp_path / "diagnostics.ifc"))
    for source in (flight, lower, upper):
        assert page.request.post(server + "/api/selection", data={
            "global_id": source.GlobalId, "status": "include",
        }).ok
    page.click("#generateSemanticBtn")
    page.wait_for_function("!preparing && !!currentGate")

    # Only COM output is synthetic. Import, persistence, gate and selections
    # all use the running application's real routes and components.
    state_store = ProjectStateStore(Path(os.environ["VBB_RUNTIME_DIR"]) / PROJECT_STATE_FILENAME)
    state = state_store.read()
    output = state_store.path.parent / "output"
    output.mkdir(exist_ok=True)
    seed_build(output / tmp_path.name, state, flight.GlobalId)
    state_store.write(state)
    page.reload()
    page.wait_for_selector("#simulationModeBtn.active", timeout=60000)
    _dock(page, "build")
    panel = page.locator("#viswalkDiagnostics")
    panel.locator(":scope > summary").click()
    assert "Q2 เปิดไฟล์ร่าง · ยังไม่ได้ประเมิน" in panel.inner_text()
    page.select_option("#diagnosticObservation", "failed")
    with page.expect_file_chooser() as chooser:
        page.click("#diagnosticPick")
    chooser.value.set_files({"name": LOG_NAME, "mimeType": "application/octet-stream", "buffer": PAYLOAD})
    report = page.locator("#diagnosticReport")
    report.get_by_text("error 1 · unknown 1", exact=True).wait_for()
    report.get_by_text("รายการจาก Viswalk", exact=False).click()
    report.get_by_text("<img src=x onerror=alert(1)>", exact=False).wait_for()
    assert report.locator("img").count() == 0
    report.get_by_text("กลุ่มปลายบันได", exact=False).click()
    grouped = report.locator("details").first
    grouped.get_by_text(flight.GlobalId, exact=False).wait_for()
    grouped.get_by_role("button", name="ดูต้นทางใน 3D").click()
    page.wait_for_selector("#sourceModeBtn.active")
    grouped.get_by_role("button", name="ตรวจใน Workbench (2D)").click()
    page.wait_for_function("window.IFCViewer.isPlan()")
    assert flight.GlobalId in page.locator("#engineeringIssueInspector").inner_text()
    assert page.request.get(server + "/api/edits").json()["edits"] == []

    page.reload()
    page.wait_for_selector("#simulationModeBtn.active", timeout=60000)
    _dock(page, "build")
    panel.locator(":scope > summary").click()
    report.get_by_text("error 1 · unknown 1", exact=True).wait_for()
    with page.expect_file_chooser() as chooser:
        page.click("#diagnosticPick")
    assert page.request.post(server + "/api/selection", data={
        "global_id": flight.GlobalId, "status": "exclude",
    }).ok
    with page.expect_response(lambda response: response.url.endswith(ROUTE) and response.request.method == "POST") as rejected:
        chooser.value.set_files({"name": LOG_NAME, "mimeType": "application/octet-stream", "buffer": PAYLOAD})
    assert rejected.value.status == 409
    page.wait_for_function("!diagnosticBusy && diagnosticReport.childElementCount === 0")
    assert not page.locator("#diagnosticPick").is_visible()
    assert page.errors == []
