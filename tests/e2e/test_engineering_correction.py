"""Issue-to-area correction with real plan drawing and guarded browser history."""
import os

import pytest

from tests.e2e.test_browser_workflow import _click_plan, _dock, _open, page, server
from tests.test_engineering_edits import _building


pytestmark = pytest.mark.skipif(os.environ.get("VBB_E2E") != "1", reason="set VBB_E2E=1")


def test_issue_to_walkable_area_survives_reload_and_undo_redo(page, server, tmp_path):
    _open(page, _building().write(tmp_path / "a51.ifc"))
    page.click("#generateSemanticBtn")
    page.wait_for_selector("#gateSection:not(.hidden)", state="attached", timeout=30000)
    _dock(page, "issues")
    page.click('#gateList [data-item="isolated_zones"] summary')
    page.click("#gateList .engineering-correct")
    assert page.is_visible("#engineeringIssueInspector")
    page.wait_for_function("window.IFCViewer.isPlan()")
    _click_plan(page, 9, 1)
    try:
        _click_plan(page, 13, 3)
    except AssertionError as exc:
        hit = page.evaluate("""() => {
          const p = window.IFCViewer.planScreenPoint(13, 3);
          const element = document.elementFromPoint(p.x, p.y);
          return { hit: element?.outerHTML.slice(0, 250), tool: planTool, pending: !!pendingShape };
        }""")
        raise AssertionError(f"{exc}; {hit}; page errors: {page.errors}") from exc
    page.wait_for_selector("#engineeringConfirmation:not(.hidden)")
    page.fill("#engineeringActor", "Fixture engineer")
    page.fill("#engineeringRationale", "Surveyed slab joins the walking areas")
    page.fill("#engineeringEvidence", "Survey A-01")
    page.click("#planConfirmBtn")
    row = "#editsList .edit-row"
    page.wait_for_selector(f'{row}[data-review="applied"][data-issue-state="resolved"]',
                           state="attached", timeout=90000)
    first = page.request.get(server + "/api/edits").json()["edits"][0]
    assert first["confirmation"]["evidence_refs"] == ["Survey A-01"]
    assert not page.locator('#gateList [data-item="isolated_zones"]').count()

    page.reload()
    page.wait_for_function("!document.getElementById('planUndoBtn').disabled", timeout=60000)
    page.wait_for_selector("#simulationModeBtn.active", timeout=60000)
    page.click("#planModeBtn")
    page.route("**/api/edits/E1?*", lambda route: route.fulfill(
        status=409, json={"detail": {"code": "conflict", "message": "Fixture conflict"}}), times=1)
    page.click("#planUndoBtn")
    page.wait_for_function("""!editTransactionBusy && editHistory.undo.length === 1
        && document.body.textContent.includes('Fixture conflict')""")
    assert page.request.get(server + "/api/edits").json()["edits"][0]["uid"] == first["uid"]
    page.click("#planUndoBtn")
    page.wait_for_selector('#gateList [data-item="isolated_zones"]', state="attached", timeout=90000)
    assert page.request.get(server + "/api/edits").json()["edits"] == []

    page.click("#planRedoBtn")
    page.wait_for_selector(f'{row}[data-review="applied"][data-issue-state="resolved"]',
                           state="attached", timeout=90000)
    restored = page.request.get(server + "/api/edits").json()["edits"][0]
    assert restored["uid"] != first["uid"]
    assert restored["issue_id"] == first["issue_id"]
    assert restored["confirmation"]["binding_sha256"] == first["confirmation"]["binding_sha256"]
    assert page.errors == []
