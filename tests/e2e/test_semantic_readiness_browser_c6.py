"""C6 real-browser readiness after a change made outside the active tab."""
from __future__ import annotations

import os
import pytest

from tests.e2e.test_browser_workflow import page, server, _open
from tests.ifc_factory import Building

pytestmark = pytest.mark.skipif(os.environ.get("VBB_E2E") != "1", reason="set VBB_E2E=1")


def test_build_uses_current_export_readiness_after_validate_and_build(page, server, tmp_path):
    b = Building([0.0])
    b.slab([(0, 0), (12, 0), (12, 8), (0, 8)], 0.0, b.storeys[0])
    _open(page, b.write(tmp_path / "export-ready.ifc"))
    page.click("#generateSemanticBtn")
    page.wait_for_function("!preparing && !validateBtn.disabled")
    readiness = False
    builds = []

    def gate(route):
        original = route.fetch()
        body = original.json()
        assert body["passed"]
        body["verification"]["export_ready"] = readiness and body["verification"]["export_ready"]
        route.fulfill(response=original, json=body)

    def build(route):
        builds.append(route.request.url)
        route.fulfill(status=500, json={"detail": "Unexpected build attempt"})

    page.route("**/api/gate", gate)
    page.route("**/api/build-vissim", build)
    page.click("#validateBtn")
    page.wait_for_function("!validationBusy && currentGate?.verification.export_ready === false")
    assert page.is_disabled("#buildViswalkBtn")

    readiness = True
    page.evaluate("refreshGate()")
    assert page.is_enabled("#buildViswalkBtn")

    readiness = False
    page.click("#buildViswalkBtn")
    page.wait_for_function("!buildBusy && currentGate?.verification.export_ready === false")
    assert page.is_disabled("#buildViswalkBtn")
    assert builds == []
    assert page.errors == []


def test_c6_server_stale_disables_validate_and_exports_until_regeneration(page, server, tmp_path):
    b = Building([0.0])
    slab = b.slab([(0, 0), (12, 0), (12, 8), (0, 8)], 0.0, b.storeys[0])
    _open(page, b.write(tmp_path / "c6.ifc"))
    page.click("#generateSemanticBtn")
    page.wait_for_function(
        "() => !document.getElementById('validateBtn').disabled "
        "&& !document.getElementById('downloadSemanticTopBtn').disabled",
        timeout=120000,
    )

    # Another tab writes a selection without calling this tab's local
    # markSemanticStale. Only the project API reports the true semantic state.
    changed = page.request.post(server + "/api/selection", data={
        "global_id": slab.GlobalId, "status": "exclude",
    })
    assert changed.status == 200, changed.text()
    state = page.request.get(server + "/api/project").json()
    assert state["semantic"]["stale"] is True

    page.evaluate("refreshWorkflowState()")
    page.wait_for_function("""() => {
        const ids = ['validateBtn', 'downloadSemanticTopBtn',
                     'downloadEngineTopBtn', 'exportEngineBtn', 'buildViswalkBtn'];
        return ids.every(id => document.getElementById(id).disabled)
          && !document.getElementById('staleBanner').classList.contains('hidden');
    }""", timeout=15000)

    # Regenerate after the external change: backend becomes authoritative
    # ready again and the browser unlocks only then.
    page.click("#generateSemanticBtn")
    page.wait_for_function("""() =>
        !document.getElementById('downloadSemanticTopBtn').disabled
        && !document.getElementById('validateBtn').disabled
        && document.getElementById('staleBanner').classList.contains('hidden')
    """, timeout=120000)
    assert page.request.get(server + "/api/project").json()["semantic"]["stale"] is False
    assert page.errors == []
