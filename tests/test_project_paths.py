"""Checkout paths and Windows launchers exercised without an operator library."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import venv

import pytest

import ifc_relay.project_paths as paths


def test_checkout_root_follows_source_not_working_directory(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    with pytest.raises(RuntimeError, match="checkout not found"):
        paths.checkout_root(outside / "project_paths.py")

    checkout = tmp_path / "IFC Relay checkout"
    module = checkout / "src" / "ifc_relay" / "project_paths.py"
    module.parent.mkdir(parents=True)
    for marker in ("start.bat", "requirements.txt"):
        (checkout / marker).touch()
    assert paths.checkout_root(module) == checkout
    assert paths.STATIC_DIR == paths.CHECKOUT_ROOT / "static"
    assert (paths.STATIC_DIR / "index.html").is_file()


def test_engine_and_licensed_asset_lookup_precedence(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout"
    bundled = checkout / "engine" / paths.ENGINE_FILE
    bundled.parent.mkdir(parents=True)
    local = checkout / "local"
    local.mkdir()
    monkeypatch.setattr(paths, "CHECKOUT_ROOT", checkout)
    monkeypatch.delenv("VBB_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("VBB_GEOMETRY_ENGINE", raising=False)
    assert paths.engine_path() == bundled
    assert paths.base_network_path() == local / paths.BASE_NETWORK_FILE

    parent_engine = tmp_path / paths.ENGINE_FILE
    parent_engine.touch()
    assert paths.engine_path() == parent_engine
    assert paths.base_network_path() == tmp_path / paths.BASE_NETWORK_FILE

    bundled.touch()
    assert paths.engine_path() == bundled
    (local / paths.ENGINE_FILE).touch()
    assert paths.engine_path() == local / paths.ENGINE_FILE
    assert paths.base_network_path() == local / paths.BASE_NETWORK_FILE

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VBB_PROJECT_ROOT", " private assets ")
    monkeypatch.setenv("VBB_GEOMETRY_ENGINE", " private engine.py ")
    assert paths.base_network_path() == tmp_path / "private assets" / paths.BASE_NETWORK_FILE
    assert paths.engine_path() == tmp_path / "private engine.py"


@pytest.mark.parametrize("override", [None, "existing library", "absolute"], ids=["default", "relative", "absolute"])
def test_web_start_reopens_existing_library_from_outside_checkout(tmp_path, override):
    checkout = tmp_path / "checkout"
    outside = tmp_path / "outside"
    outside.mkdir()
    absolute = tmp_path / "external library"
    runtime = checkout / "runtime" if override is None else (
        absolute if override == "absolute" else outside / override
    )
    identifier = "a" * 32
    project = runtime / "projects" / identifier
    project.mkdir(parents=True)
    (runtime / "active_project.json").write_text(json.dumps({"id": identifier}), encoding="utf-8")
    (project / "name.json").write_text('{"name": "Existing"}', encoding="utf-8")
    state = project / "project_state.a5.json"
    state.write_text("{}", encoding="utf-8")
    for root in (runtime, project):
        for folder in ("uploads", "cache", "semantic"):
            (root / folder).mkdir()
    before = {p.relative_to(tmp_path) for p in tmp_path.rglob("*")}

    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", R2_TEST_CHECKOUT=str(checkout),
               VBB_PROJECT_ROOT=str(outside))
    env.pop("VBB_RUNTIME_DIR", None)
    env.pop("PYTHONPATH", None)
    if override is not None:
        env["VBB_RUNTIME_DIR"] = str(absolute) if override == "absolute" else override
    result = subprocess.run(
        [sys.executable, "-c",
         "import json, os; from pathlib import Path; from ifc_relay import project_paths; "
         "project_paths.CHECKOUT_ROOT = Path(os.environ['R2_TEST_CHECKOUT']); "
         "import ifc_relay.web.app as app; p = app.project(); print(json.dumps([p.id, p.name, str(p.store.path)]))"],
        cwd=outside, env=env, capture_output=True, text=True, check=True, timeout=30,
    )
    assert json.loads(result.stdout) == [identifier, "Existing", str(state)]
    assert state.read_text(encoding="utf-8") == "{}"
    assert {p.relative_to(tmp_path) for p in tmp_path.rglob("*")} == before


@pytest.mark.skipif(os.name != "nt", reason="Windows launchers")
def test_windows_launchers_find_checkout_from_other_directory(tmp_path):
    checkout = tmp_path / "checkout with spaces"
    outside = tmp_path / "outside"
    outside.mkdir()
    scripts = checkout / "tools" / "windows"
    scripts.mkdir(parents=True)
    shutil.copyfile(paths.CHECKOUT_ROOT / "tools" / "windows" / "start.ps1", scripts / "start.ps1")
    shutil.copyfile(paths.CHECKOUT_ROOT / "start-desktop.bat", checkout / "start-desktop.bat")
    vendor = checkout / "static" / "vendor"
    (vendor / "jsm" / "controls").mkdir(parents=True)
    for name in ("three.module.js", "three.core.js", "jsm/controls/OrbitControls.js"):
        (vendor / name).touch()
    for folder in (".venv", ".venv-desktop"):
        venv.EnvBuilder(with_pip=False).create(checkout / folder)
    (checkout / "uvicorn.py").write_text(
        "from pathlib import Path\nimport os, sys\nprint(Path.cwd(), os.environ['PYTHONPATH'], *sys.argv[1:], sep='\\n')",
        encoding="utf-8",
    )
    desktop_module = checkout / "src" / "ifc_relay" / "desktop" / "desktop.py"
    desktop_module.parent.mkdir(parents=True)
    desktop_module.write_text(
        "from pathlib import Path\nprint(Path.cwd(), Path(__file__).resolve(), sep='\\n')",
        encoding="utf-8",
    )
    runtime = outside / "runtime override"
    env = dict(os.environ, VBB_RUNTIME_DIR=str(runtime), PYTHONDONTWRITEBYTECODE="1",
               R2_TEST_WEB=str(scripts / "start.ps1"),
               R2_TEST_DESKTOP=str(checkout / "start-desktop.bat"))
    env.pop("PYTHONPATH", None)
    web = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "function Start-Process {}; function Get-NetTCPConnection {}; & $env:R2_TEST_WEB -Port 18765"],
        cwd=outside, env=env, capture_output=True, text=True, check=True, timeout=30,
    )
    assert web.stdout.splitlines()[-7:] == [str(checkout), str(checkout / "src"), "ifc_relay.web.app:app", "--host", "127.0.0.1", "--port", "18765"]
    desktop = subprocess.run(
        f'"{os.environ["COMSPEC"]}" /d /c call "%R2_TEST_DESKTOP%"',
        cwd=outside, env=env, capture_output=True, text=True, check=True, timeout=30,
    )
    assert desktop.stdout.splitlines() == [str(outside), str(desktop_module)]
    assert "exit_code=0" in (runtime / "logs" / "desktop-exit.log").read_text(encoding="ascii")
