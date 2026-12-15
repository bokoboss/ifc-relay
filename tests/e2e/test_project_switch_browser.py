"""Two independent tabs and a delayed reply, without COM or project fixtures."""
import os

import pytest

from tests.e2e.test_browser_workflow import page, server

pytestmark = pytest.mark.skipif(os.environ.get("VBB_E2E") != "1", reason="set VBB_E2E=1")


@pytest.fixture(scope="module", autouse=True)
def own_library(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VBB_RUNTIME_DIR", str(tmp_path_factory.mktemp("library")))
        yield


def test_create_backup_restore_and_switch_reject_late_reply(page, server):
    with page.expect_popup() as popup:
        page.evaluate("window.open('/'); void 0")
    other = popup.value
    other.wait_for_load_state()
    other.evaluate("projectReady")
    other.evaluate("""() => {
        const original = window.fetch;
        window.fetch = async (...args) => {
            const result = await original(...args);
            if (args[0] === '/api/selection') await new Promise(resolve => window.releaseReply = resolve);
            return result;
        };
        window.late = api('/api/selection').then(() => 'accepted', () => 'discarded');
    }""")
    other.wait_for_function("!!window.releaseReply")

    def dialog():
        page.click(".tools-dropdown summary")
        page.click("#manageProjects")

    def switch(action, name):
        with page.expect_navigation():
            page.click(f'[data-project="{action}"]')
        page.wait_for_function("name => document.title.startsWith(name)", arg=name)

    dialog()
    page.fill("#newProjectName", "<A>")
    switch("new", "<A>")
    other.wait_for_function("projectClosed")
    other.evaluate("releaseReply()")
    assert other.evaluate("late") == "discarded"
    assert other.evaluate("""async () => (await fetch('/api/project/reset', {method: 'POST',
        headers: {'X-Project-Session': await projectReady}})).status""") == 409
    other.close()
    dialog()
    page.click('[data-project="backup"]')
    page.wait_for_function("backupList.options.length === 1")
    page.fill("#newProjectName", "Restored")
    switch("restore", "Restored")
    dialog()
    page.select_option("#projectList", "default")
    switch("open", "Default")
    assert page.errors == []
