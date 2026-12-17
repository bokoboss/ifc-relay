"""Qualify the installed Vissim releases for IFC Relay builds (Windows).

Run through qualify_vissim.bat. For each Vissim release registered on this
machine (or the ones given with --release):

1. Build the synthetic verification model (the one verify_vissim.bat uses:
   straight stair, U-stair with landing, partial flight, door-less opening,
   L-shaped wall, closed wall loop) with that release only - no fallback.
2. Optionally build a real IFC too (--ifc; stairs included, other elements
   by the app's default rules).
3. Reopen each .inpx in the same release and read back every level, area,
   obstacle and ramp/stair; compare with what the Geometry Engine reported
   it created (level, height, z offsets within 1 mm).
4. With two or more releases, compare the read-backs with each other.

Report: <project root>/output/qualify_<timestamp>/report.md (+ report.json).
With --redact the real IFC's file name and folder paths are left out of the
report. Nothing in the repository or the source IFC is modified.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ifc_relay.project_paths import BASE_NETWORK_FILE, engine_path, project_root  # noqa: E402
from a6_diagnostics import file_sha256  # noqa: E402


def semantic_for_verification(out_dir: Path) -> Path:
    from ifc_relay.ifc.ifc_geometry_service import extract_ifc_geometry
    from ifc_relay.ifc.ifc_semantic_service import build_semantic_model, write_semantic_model
    from verify_vissim import build_verification_ifc

    ifc = out_dir / "verify_model.ifc"
    overrides = build_verification_ifc(ifc)
    sem = build_semantic_model(ifc, extract_ifc_geometry(ifc), overrides)
    path = out_dir / "verify_model_geometry.json"
    write_semantic_model(path, sem)
    return path


def semantic_for_ifc(ifc: Path, out_dir: Path) -> Path:
    import ifcopenshell

    from ifc_relay.ifc.ifc_geometry_service import extract_ifc_geometry
    from ifc_relay.ifc.ifc_semantic_service import build_semantic_model, write_semantic_model

    model = ifcopenshell.open(str(ifc))
    overrides = {e.GlobalId: "include" for cls in ("IfcStair", "IfcStairFlight", "IfcRamp", "IfcRampFlight")
                 for e in model.by_type(cls) if getattr(e, "GlobalId", None)}
    sem = build_semantic_model(ifc, extract_ifc_geometry(ifc), overrides)
    path = out_dir / "real_model_geometry.json"
    write_semantic_model(path, sem)
    return path


def qualify_one(prog_id: str, label: str, semantic_path: Path, root: Path) -> dict[str, Any]:
    """Build and read back one explicit COM target; never assess movement."""
    from ifc_relay.viswalk.vissim_build_service import AdapterVerificationError, build_vissim_model, validate_engine_input
    from ifc_relay.viswalk.vissim_readback import compare, read_network

    stages = dict.fromkeys(("geometry", "build", "adapter_verification", "readback"), "not_run")
    row: dict[str, Any] = {
        "prog_id": prog_id, "model": label, "scope": "build_readback_only",
        "stages": stages, "installed_service_pack": None,
        "gui_opening": "not_run", "initialization": "not_run", "movement": "not_run",
    }
    previous = os.environ.get("VBB_VISSIM_PROGID")
    os.environ["VBB_VISSIM_PROGID"] = prog_id
    stage = "geometry"
    try:
        row["semantic_sha256"] = file_sha256(semantic_path)
        validation = validate_engine_input(APP_DIR, root, semantic_path)
        row["engine_errors"] = (validation.get("severity_counts") or {}).get("error", 0)
        if not validation.get("build_allowed"):
            stages[stage] = "fail"
            row.update(status="FAIL", failure_stage=stage, detail="Geometry Engine does not allow the build")
            return row
        stages[stage] = "pass"

        stage = "build"
        started = time.monotonic()
        try:
            result = build_vissim_model(APP_DIR, root, semantic_path, f"qualify_{label}.ifc")
        except AdapterVerificationError as exc:
            result = {"output_path": str(exc.output), "validation": exc.validation}
            row["adapter_error"] = str(exc)
        row["build_sec"] = round(time.monotonic() - started, 1)
        row["output_path"] = result["output_path"]
        output = Path(result["output_path"])
        row["output_inpx_sha256"] = file_sha256(output)
        stages[stage] = "pass"

        stage = "adapter_verification"
        build_validation = result.get("validation") or {}
        row["adapter_checks"] = {key: build_validation[key] for key in ("saved_topology", "readback")
                                 if key in build_validation}
        provenance = build_validation.get("vissim_build") or {}
        row["actual_prog_id"] = provenance.get("actual_prog_id")
        if row["actual_prog_id"] != prog_id:
            raise ValueError("Actual adapter COM target does not match the requested target")
        if (build_validation.get("saved_topology") or {}).get("passed") is not True:
            raise ValueError("Saved topology is not verified")
        if (build_validation.get("readback") or {}).get("passed") is not True:
            raise ValueError("Adapter COM readback is not verified")
        if file_sha256(semantic_path) != row["semantic_sha256"]:
            raise ValueError("Semantic input changed during qualification")
        stages[stage] = "pass"

        stage = "readback"
        engine_report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
        started = time.monotonic()
        readback = read_network(prog_id, str(output))
        row["readback_sec"] = round(time.monotonic() - started, 1)
        row["readback"] = readback
        check = compare(engine_report, readback)
        row["counts"] = check["counts"]
        row["findings"] = check["findings"]
        if file_sha256(output) != row["output_inpx_sha256"]:
            raise ValueError("INPX changed during qualification readback")
        fails = [f for f in check["findings"] if f["severity"] == "fail"]
        stages[stage] = "pass" if check["passed"] else "fail"
        row["status"] = "PASS" if check["passed"] else "FAIL"
        if fails:
            row["failure_stage"] = stage
        row["detail"] = (f"{len(fails)} difference(s) after reopening" if fails
                         else "reopened file matches the engine report")
    except Exception as exc:  # keep one target failure isolated
        stages[stage] = "fail"
        error = row.get("adapter_error", str(exc))
        codes = sorted(set(re.findall(r"(?<!\d)-214[0-9]{7}(?!\d)", error)))
        row.update(status="FAIL", failure_stage=stage, exception_type=type(exc).__name__,
                   observed_hresult=codes, detail=f"{type(exc).__name__}: {error[-500:]}",
                   traceback=traceback.format_exc()[-4000:])
    finally:
        if previous is None:
            os.environ.pop("VBB_VISSIM_PROGID", None)
        else:
            os.environ["VBB_VISSIM_PROGID"] = previous
    return row


def write_report(out_dir: Path, rows: list[dict[str, Any]], cross: list[dict[str, Any]],
                 meta: dict[str, Any], redact: bool) -> Path:
    def where(path: str | None) -> str:
        return "(hidden)" if redact or not path else f"`{path}`"

    lines = ["# IFC Relay - Vissim release qualification", "",
             f"Run: {meta['run']}  ", f"App: {meta['app_version']}  ",
             f"Registered releases: {', '.join(meta['registered']) or 'none'}", "",
             "## Builds and read-back", "",
             "| Release | Model | Result | Build (s) | Levels | Areas | Obstacles | Ramps/stairs | Detail |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in rows:
        c = r.get("counts") or {}

        def cell(name: str, c: dict = c) -> str:
            x = c.get(name)
            return f"{x['found']}/{x['expected']}" if x else "-"
        lines.append(f"| {r['prog_id']} | {r['model']} | **{r['status']}** | {r.get('build_sec', '-')} | "
                     f"{cell('levels')} | {cell('areas')} | {cell('obstacles')} | {cell('ramps')} | "
                     f"{str(r.get('detail', '')).replace('|', '/')} |")
    lines += ["", "Counts are objects found in the reopened file / objects the engine reported creating.", ""]
    for r in rows:
        fails = [f for f in r.get("findings") or [] if f["severity"] == "fail"]
        extra = [f for f in r.get("findings") or [] if f["kind"] == "extra"]
        if fails or extra:
            lines += [f"### {r['prog_id']} · {r['model']}", ""]
            for f in fails[:40]:
                what = (f"{f.get('field')}: expected {f.get('expected')}, file has {f.get('actual')}"
                        if f.get("kind") == "mismatch" else f.get("detail", f.get("kind", "unknown")))
                lines.append(f"- {f.get('collection', 'network')} {f.get('key', '-')}: {what}")
            if len(fails) > 40:
                lines.append(f"- ... {len(fails) - 40} more (report.json)")
            if extra:
                lines.append(f"- info: {len(extra)} object(s) in the file that this build did not create "
                             "(usually already in base_empty.inpx)")
            lines.append("")
    if cross:
        lines += ["## Release against release", "", "| Model | Releases | Result | Differences |", "| --- | --- | --- | --- |"]
        for c in cross:
            lines.append(f"| {c['model']} | {c['a']} vs {c['b']} | **{'SAME' if not c['diffs'] else 'DIFFERENT'}** | "
                         f"{'; '.join(c['diffs'][:5]).replace('|', '/') or '-'} |")
        lines.append("")
    lines += ["## Output files", ""]
    for r in rows:
        lines.append(f"- {r['prog_id']} · {r['model']}: {where(r.get('output_path'))}")
    lines += ["", "A PASS means build and readback checks passed; GUI opening, initialization and "
              "pedestrian movement were not assessed. Service Pack is not inferred from the COM target.",
              "Reports are local; --redact does not guarantee all free-text diagnostics are anonymized.", ""]
    md = out_dir / "report.md"
    md.write_text("\n".join(lines), encoding="utf-8")
    slim = [{k: v for k, v in r.items() if k not in ("readback",) and not (redact and k in ("output_path", "adapter_error"))} for r in rows]
    (out_dir / "report.json").write_text(json.dumps({"meta": meta, "runs": slim, "cross_release": cross},
                                                    indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return md


def main() -> int:
    from ifc_relay.version import APP_VERSION
    from ifc_relay.viswalk.vissim_com import registered_releases
    from ifc_relay.viswalk.vissim_readback import same_network

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", action="append", type=int, choices=(2025, 2026),
                        help="Vissim release to qualify (repeatable); default: every registered one")
    parser.add_argument("--ifc", help="also build and check this real IFC (stairs included)")
    parser.add_argument("--redact", action="store_true", help="leave the IFC name and folder paths out of the report")
    parser.add_argument("--no-open", action="store_true", help="do not open the report folder at the end")
    args = parser.parse_args()

    root = project_root()
    registered = registered_releases()
    releases = args.release or registered
    out_dir = root / "output" / f"qualify_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:8]}"
    out_dir.mkdir(parents=True, exist_ok=False)
    print("IFC Relay - Vissim release qualification")
    print("=" * 64)
    problems = []
    if os.name != "nt":
        problems.append("needs Windows (Vissim COM)")
    if not engine_path().exists():
        problems.append(f"Geometry Engine not found: {engine_path()}")
    if not (root / BASE_NETWORK_FILE).exists():
        problems.append(f"{BASE_NETWORK_FILE} not found in {root}")
    if not releases:
        problems.append("no Vissim 2025/2026 COM server registered")
    if problems:
        for p in problems:
            print("[FAIL]", p)
        return 1

    models = [("verification", semantic_for_verification(out_dir))]
    if args.ifc:
        ifc = Path(args.ifc).expanduser().resolve()
        models.append(("real IFC" if args.redact else ifc.stem, semantic_for_ifc(ifc, out_dir)))

    rows = []
    for release in releases:
        prog_id = f"Vissim.Vissim.{release}"
        for label, sem in models:
            print(f"-> {prog_id} · {label}: build, reopen, read back (Vissim opens; this takes a while)...")
            row = qualify_one(prog_id, label, sem, root)
            print(f"[{row['status']}] {prog_id} · {label} - {row.get('detail', '')}")
            rows.append(row)

    cross = []
    for label, _ in models:
        done = [r for r in rows if r["model"] == label and r["status"] == "PASS" and r.get("readback")]
        for a, b in zip(done, done[1:]):
            cross.append({"model": label, "a": a["prog_id"], "b": b["prog_id"],
                          "diffs": same_network(a["readback"], b["readback"])})

    meta = {"run": f"{datetime.now():%Y-%m-%d %H:%M}", "app_version": APP_VERSION,
            "registered": [f"Vissim.Vissim.{r}" for r in registered],
            "requested": [f"Vissim.Vissim.{r}" for r in releases],
            "scope": "build_readback_only", "base_network_sha256": file_sha256(root / BASE_NETWORK_FILE),
            "engine_sha256": file_sha256(engine_path())}
    md = write_report(out_dir, rows, cross, meta, args.redact)
    failed = any(r["status"] != "PASS" for r in rows) or any(c["diffs"] for c in cross)
    print("=" * 64)
    print("RESULT:", "FAIL" if failed else "PASS")
    print("Report:", md)
    if not args.no_open and os.name == "nt":
        try:
            os.startfile(str(out_dir))  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
