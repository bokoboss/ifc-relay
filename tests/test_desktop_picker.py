import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("kind,outcome", [
    ("open", "ok"), ("save", "ok"), ("open", "cancel"), ("open", "error"),
])
def test_windows_dialog_owned_and_disposed_on_sta(monkeypatch, kind, outcome):
    events = []
    owner = SimpleNamespace(InvokeRequired=True)

    def invoke(action):
        events.append("STA")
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

    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=SimpleNamespace(OPEN="open")))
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
    if outcome == "error":
        with pytest.raises(desktop["DesktopPickerError"]) as error:
            picker(SimpleNamespace(native=owner), kind, **args)
        assert "private file path" not in str(error.value)
    else:
        expected = None if outcome == "cancel" else (
            ("first.ifc", "second.ifc") if kind == "open" else ("result.ifc",)
        )
        assert picker(SimpleNamespace(native=owner), kind, **args) == expected
    assert events == ["STA", "show", "dispose"]
