import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("kind,outcome,stage,expected_events", [
    ("open", "ok", None, ["STA", "show", "dispose"]),
    ("save", "ok", None, ["STA", "show", "dispose"]),
    ("open", "cancel", None, ["STA", "show", "dispose"]),
    ("open", "error", "show", ["STA", "show", "dispose"]),
    ("open", "dispose-error", "dispose", ["STA", "show", "dispose"]),
    ("open", "missing", "owner", []),
    ("open", "disposed", "owner", []),
    ("open", "disposing", "owner", []),
    ("open", "no-handle", "owner", []),
    ("open", "race", "owner", ["STA"]),
    ("open", "invoke-error", "invoke", []),
])
def test_windows_dialog_owned_and_disposed_on_sta(monkeypatch, caplog, kind, outcome, stage, expected_events):
    events = []
    owner = SimpleNamespace(
        InvokeRequired=True, IsDisposed=outcome == "disposed",
        Disposing=outcome == "disposing", IsHandleCreated=outcome != "no-handle",
    )

    def invoke(action):
        if outcome == "invoke-error":
            raise OSError("private file path")
        events.append("STA")
        if outcome == "race":
            owner.IsDisposed = True
        action()

    owner.Invoke = invoke

    class Dialog:
        FileNames = ("first.ifc", "second.ifc")

        def ShowDialog(self, parent):
            assert parent is owner
            assert events == ["STA"]
            assert self.AutoUpgradeEnabled is False
            assert self.RestoreDirectory is True
            assert self.Filter == "Model files (*.ifc)|*.ifc"
            if kind == "open":
                assert self.Multiselect is True
            else:
                assert self.FileName == "result.ifc"
            events.append("show")
            if outcome == "error":
                raise OSError("private file path")
            return outcome

        def Dispose(self):
            events.append("dispose")
            if outcome == "dispose-error":
                raise OSError("private file path")

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(OPEN="open", SAVE="save")))
    monkeypatch.setitem(sys.modules, "webview.util", SimpleNamespace(
        parse_file_type=lambda value: ("Model files", "*.ifc"),
    ))
    monkeypatch.setitem(sys.modules, "System", SimpleNamespace(Action=lambda action: action, Threading=SimpleNamespace(
        Thread=SimpleNamespace(CurrentThread=SimpleNamespace(GetApartmentState=lambda: events[0])),
        ApartmentState=SimpleNamespace(STA="STA"),
    )))
    monkeypatch.setitem(sys.modules, "System.Windows.Forms", SimpleNamespace(
        DialogResult=SimpleNamespace(OK="ok"), OpenFileDialog=Dialog, SaveFileDialog=Dialog,
    ))
    desktop = runpy.run_path(str(Path(__file__).resolve().parents[1] / "desktop.py"))
    picker = desktop["windows_file_dialog"]
    args = dict(allow_multiple=True, save_filename="result.ifc", file_types=("Model files (*.ifc)",))
    window = SimpleNamespace(native=None if outcome == "missing" else owner)
    if stage:
        with pytest.raises(desktop["DesktopPickerError"]) as error:
            picker(window, kind, **args)
        assert "private file path" not in str(error.value)
        assert caplog.messages == [f"Desktop file picker failed at {stage}"]
    else:
        expected = None if outcome == "cancel" else (
            ("first.ifc", "second.ifc") if kind == "open" else ("result.ifc",)
        )
        assert picker(window, kind, **args) == expected
        assert not caplog.messages
    assert events == expected_events


def test_windows_dialog_rejects_unsupported_type_before_using_owner(monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(OPEN="open", SAVE="save")))
    desktop = runpy.run_path(str(Path(__file__).resolve().parents[1] / "desktop.py"))
    with pytest.raises(desktop["DesktopPickerError"]):
        desktop["windows_file_dialog"](object(), "folder")
    assert caplog.messages == ["Desktop file picker failed at unsupported-type"]
