"""A5.3 real-browser correction paths in the existing workbench."""
import os

import pytest

from tests.e2e.test_browser_workflow import _click_plan, _dock, _open, page, server
from tests.test_endpoint_bindings import endpoint_building
from tests.test_geometry_corrections import barrier_building, corridor_building


pytestmark = pytest.mark.skipif(os.environ.get("VBB_E2E") != "1", reason="set VBB_E2E=1")


def _open_correction(page, source, objects, group):
    _open(page, source)
    for entity in objects:
        assert page.request.post(page.url.rstrip("/") + "/api/selection",
                                 data={"global_id": entity.GlobalId, "status": "include"}).ok
    page.click("#generateSemanticBtn")
    page.wait_for_selector("#gateSection:not(.hidden)", state="attached", timeout=30000)
    _dock(page, "issues")
    row = page.locator(f'#gateList [data-item="engineering_{group}"]')
    row.locator("summary").click()
    row.locator(".gate-locate").first.click()
    assert page.locator("#engineeringIssueInspector").is_visible()


def _confirm(page):
    page.wait_for_selector("#engineeringConfirmation:not(.hidden)")
    page.fill("#engineeringActor", "Fixture engineer")
    page.fill("#engineeringRationale", "Measured source clearance")
    page.fill("#engineeringEvidence", "Survey A5-3")
    page.click("#planConfirmBtn")
    page.wait_for_selector('#editsList [data-review="applied"]', state="attached", timeout=60000)


def _verify_reload_and_inverse(page, server, kind):
    [saved] = page.request.get(server + "/api/edits").json()["edits"]
    assert saved["kind"] == kind
    page.reload()
    page.wait_for_selector("#simulationModeBtn.active", timeout=60000)
    page.wait_for_function("!planUndoBtn.disabled")
    page.click("#planModeBtn")
    page.click("#planUndoBtn")
    page.wait_for_function("!preparing && !validateBtn.disabled && !planRedoBtn.disabled && !!currentGate")
    assert page.request.get(server + "/api/edits").json()["edits"] == []
    page.click("#planRedoBtn")
    page.wait_for_selector('#editsList [data-review="applied"]', state="attached", timeout=60000)
    [restored] = page.request.get(server + "/api/edits").json()["edits"]
    assert restored["uid"] != saved["uid"] and restored["payload"] == saved["payload"]
    assert page.errors == []


def test_corridor_split_preview_confirmation_and_replay(page, server, tmp_path):
    b, *objects = corridor_building()
    _open_correction(page, b.write(tmp_path / "corridor-ui.ifc"), objects, "corridor")
    page.fill("#corridorIntervals", ".1,.8\n1.1,1.9")
    page.click("#corridorPreviewBtn")
    _confirm(page)
    page.wait_for_selector("#correctionImpact:not(.hidden)", state="attached")
    _verify_reload_and_inverse(page, server, "corridor_set")


def test_barrier_mask_preview_confirmation_and_replay(page, server, tmp_path):
    b, floor, rail = barrier_building()
    _open_correction(page, b.write(tmp_path / "barrier-ui.ifc"), [floor, rail], "barrier")
    page.click("#barrierDrawMaskBtn")
    _click_plan(page, 4.7, 4.7)
    _click_plan(page, 9.3, 9.3)
    _confirm(page)
    page.wait_for_selector("#correctionImpact:not(.hidden)", state="attached")
    _verify_reload_and_inverse(page, server, "barrier_projection_clip")


def test_walkable_delete_warns_about_live_endpoint_dependency(page, server, tmp_path):
    b, flight, lower, upper = endpoint_building(upper_x=5)
    b.slab([(-5, -2), (1.8, -2), (1.8, 4), (-5, 4)], 1.5, b.storeys[1])
    _open(page, b.write(tmp_path / "dependency-ui.ifc"))
    for source in (flight, lower, upper):
        assert page.request.post(server + "/api/selection", data={"global_id": source.GlobalId, "status": "include"}).ok
    page.click("#generateSemanticBtn")
    page.wait_for_function("!preparing && !!currentGate")

    def save(kind, issue, fingerprint, payload):
        gate = page.request.get(server + "/api/gate").json()
        result = page.request.post(server + "/api/edits", data={
            "schema_version": 1, "kind": kind, "issue_id": issue["id"], "target_fingerprint": fingerprint,
            "expected_generation": gate["generation"], "expected_source_sha256": gate["source_sha256"],
            "request_id": "dependency-" + kind, "payload": payload,
            "confirmation": {"actor": "QA", "rationale": "Verified geometry", "evidence_refs": ["Survey"]},
        })
        assert result.ok, result.text()
        page.click("#generateSemanticBtn")
        page.wait_for_function("!preparing && !!currentGate")
        return result.json()["edit"]

    info = page.request.get(server + "/api/ifc/semantic").json()["ifc_semantic"]
    target = next(issue for issue in info["engineering_issues"] if issue["point"][0] > 5)
    floor = save("walkable", target, target["target_fingerprint"],
                 {"polygon": [[1.5,-.2],[5.5,-.2],[5.5,2.4],[1.5,2.4]], "shape_type": "rectangle"})
    info = page.request.get(server + "/api/ifc/semantic").json()["ifc_semantic"]
    target = next(issue for issue in info["engineering_endpoint_issues"] if issue["end"] == "end")
    surface = next(surface for surface in target["surfaces"] if surface.get("dependency", [None])
                   and surface["dependency"][0] == floor["uid"])
    endpoint = save("endpoint_bind", target, surface["target_fingerprint"], {"receiving_surface_id": surface["id"]})

    _dock(page, "edits")
    delete = page.locator(f'#editsList [data-uid="{floor["uid"]}"]').get_by_role("button", name="ลบ", exact=True)
    messages = []

    def dismiss(dialog):
        messages.append(dialog.message)
        dialog.dismiss()

    page.once("dialog", dismiss)
    delete.click()
    assert messages and endpoint["id"] in messages[0]
    assert len(page.request.get(server + "/api/edits").json()["edits"]) == 2
    page.once("dialog", lambda dialog: dialog.accept())
    delete.click()
    page.wait_for_selector(f'#editsList [data-uid="{endpoint["uid"]}"][data-review="stale"]',
                           state="attached", timeout=60000)
    assert page.errors == []
