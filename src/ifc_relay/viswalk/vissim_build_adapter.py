from __future__ import annotations

import argparse
import builtins
import importlib.util
import json
import platform
import sys
import types
from pathlib import Path
from typing import Any

from ifc_relay.viswalk.export_geometry import INPX_GRID_M, overlap_class, prepare_export


def _ensure_validation_import_compatibility(validate_only: bool) -> None:
    if not validate_only:
        return
    try:
        import win32com.client  # noqa: F401
    except Exception:
        # Geometry validation does not use COM. This shim lets the proven engine
        # module load on non-Windows QA machines while keeping real builds Windows-only.
        win32com = types.ModuleType('win32com')
        client = types.ModuleType('win32com.client')
        win32com.client = client
        sys.modules['win32com'] = win32com
        sys.modules['win32com.client'] = client


# COM errors meaning "this Vissim release did not start / is not usable".
CANNOT_START = ('-2146959355', '-2147221005', '-2147221164')


def run_with_fallback(engine: Any, progs: list[str]) -> str:
    """Run the engine build against each ProgID in turn until one starts.
    Only start-up failures move on; any other error is raised as is."""
    for attempt, prog_id in enumerate(progs, start=1):
        engine.PROG_ID = prog_id
        print(f'Vissim COM ProgID: {prog_id} (attempt {attempt}/{len(progs)})', flush=True)
        try:
            engine.main()
            return prog_id
        except Exception as exc:
            text = repr(exc)
            if any(code in text for code in CANNOT_START) and attempt < len(progs):
                print(f'VISSIM_FALLBACK: {prog_id} did not start ({text[:200]}); trying {progs[attempt]}', flush=True)
                continue
            raise
    raise RuntimeError('No Vissim COM ProgID to try.')


def load_engine(engine_path: Path, validate_only: bool):
    _ensure_validation_import_compatibility(validate_only)
    spec = importlib.util.spec_from_file_location('viswalk_geometry_engine_v03_runtime', engine_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f'Cannot load engine module: {engine_path}')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def classify_issues(engine: Any, warnings: list[dict[str, Any]], levels, areas, obstacles, vertical):
    obstacle_by_key = {int(x['key']): x for x in obstacles}
    area_levels = {int(x['level_key']) for x in areas}
    obstacle_levels = {int(x['level_key']) for x in obstacles}
    vertical_levels = set()
    for x in vertical:
        vertical_levels.add(int(x['start_level']))
        vertical_levels.add(int(x['end_level']))

    issues = []
    for warning in warnings:
        issue = dict(warning)
        wtype = warning.get('type')
        severity = warning.get('severity') or 'warning'
        rationale = None

        if severity == 'error':
            issues.append(issue)
            continue
        if wtype == 'level_without_walkable_area':
            level_key = int(warning['level_key'])
            if level_key not in obstacle_levels and level_key not in vertical_levels:
                severity = 'info'
                rationale = 'Level has no active simulation geometry; commonly a roof/service-only storey.'

        elif wtype == 'obstacle_outside_walkable':
            record = obstacle_by_key.get(int(warning.get('key', -1)))
            if record:
                name = str(record.get('name', '')).lower()
                if record.get('type') == 'wall' and ('outside wall' in name or 'exterior' in name):
                    severity = 'info'
                    rationale = 'Exterior boundary wall outside the walkable floor envelope is expected.'

        elif wtype in {
            'vertical_connection_not_on_start_area',
            'vertical_connection_not_on_end_area',
            'obstacle_overlap',
        }:
            severity = 'warning'

        issue['severity'] = severity
        if rationale:
            issue['rationale'] = rationale
        issues.append(issue)

    counts = {'error': 0, 'warning': 0, 'info': 0}
    for issue in issues:
        sev = issue['severity']
        counts[sev] = counts.get(sev, 0) + 1

    return issues, counts


def _validation_and_plan(engine: Any, input_path: Path):
    data = engine.load_json(input_path)
    units = data.get('project', {}).get('units', 'm')
    if units != 'm':
        raise ValueError("Geometry Engine v0.3 requires project.units = 'm'.")

    try:
        levels, areas, obstacles, vertical = engine.build_geometry_model(data)
    except ValueError as exc:
        return {"status": "fail", "build_allowed": False, "geometry_valid": False,
                "severity_counts": {"error": 1, "warning": 0, "info": 0}, "summary": {},
                "issues": [{"type": "invalid_engine_geometry", "severity": "error", "reason": str(exc)}]}, None
    wire_areas, wire_semantic, wire_obstacles, wire_vertical, mapping, errors, changes, overlaps = prepare_export(
        engine, data, levels, areas, obstacles, vertical)
    exported = not errors
    checked_areas, checked_obstacles, checked_vertical = (
        (wire_areas, wire_semantic, wire_vertical) if exported else (areas, obstacles, vertical))
    raw_warnings = engine.validate_model(levels, checked_areas, checked_obstacles, checked_vertical)
    issues, severity_counts = classify_issues(
        engine, raw_warnings, levels, checked_areas, checked_obstacles, checked_vertical
    )
    if exported:
        raw_by_key = {r["key"]: r["geometry"] for r in obstacles}
        wire_by_key = {r["key"]: r["geometry"] for r in wire_semantic}
        for issue in issues:
            if issue["type"] == "obstacle_overlap":
                a, b = issue["objects"]
                issue["overlap_class"] = overlap_class(raw_by_key[a], wire_by_key[a], raw_by_key[b], wire_by_key[b])
                issue["pre_grid_overlap_m2"] = raw_by_key[a].intersection(raw_by_key[b]).area
    geometry_valid = severity_counts["error"] == 0
    issues.extend(errors)
    severity_counts["error"] += len(errors)
    build_allowed = severity_counts["error"] == 0

    validation = {
        'status': 'pass' if build_allowed else 'fail',
        'build_allowed': build_allowed,
        'geometry_valid': geometry_valid,
        'engine_version': getattr(engine, 'ENGINE_VERSION', '0.3'),
        'summary': {
            'levels': len(levels),
            'areas': len(areas),
            'semantic_obstacles': len(obstacles),
            'vissim_obstacles': len(wire_obstacles),
            'vertical_connections': len(vertical),
        },
        'severity_counts': severity_counts,
        'issues': issues,
        'raw_warning_count': len(raw_warnings),
        'export_topology': {'passed': exported, 'grid_m': INPX_GRID_M, 'changes': changes},
        'export_overlaps': overlaps,
        'object_mapping': mapping,
    }
    return validation, (levels, wire_areas, wire_semantic, wire_obstacles, wire_vertical) if build_allowed else None


def validate_geometry(engine: Any, input_path: Path) -> dict[str, Any]:
    return _validation_and_plan(engine, input_path)[0]


def _check_saved_network(output_path, report_path, prog_id, validation):
    from ifc_relay.viswalk.inpx_readback import network_xml, verify_saved_polygons
    from ifc_relay.viswalk.vissim_diagnostics import network_logs
    from ifc_relay.viswalk.vissim_readback import compare, read_network

    report = json.loads(report_path.read_text(encoding="utf-8"))
    xml = network_xml(output_path)
    saved = verify_saved_polygons(report, xml[1])
    validation["saved_topology"] = saved
    if not saved["passed"]:
        validation["build_allowed"] = False
        validation["status"] = "fail"
        for finding in saved["findings"]:
            validation["issues"].append({"type": "invalid_saved_geometry", "severity": "error", **finding})
        validation["severity_counts"]["error"] += len(saved["findings"])
        validation["vissim_diagnostics"] = network_logs(output_path, validation["object_mapping"])
        return
    try:
        validation["readback"] = compare(report, read_network(prog_id, str(output_path)), xml=xml)
    except Exception as exc:  # a saved draft still exists when COM readback fails
        validation["readback"] = {"passed": False, "findings": [
            {"severity": "fail", "kind": "readback_failed", "detail": f"{type(exc).__name__}: {exc}"}]}
    validation["vissim_diagnostics"] = network_logs(output_path, validation["object_mapping"])


def main() -> int:
    parser = argparse.ArgumentParser(description='Web-safe adapter for Geometry Engine v0.3')
    parser.add_argument('--project-root', required=True)
    parser.add_argument('--input', required=True)
    parser.add_argument('--output')
    parser.add_argument('--report')
    parser.add_argument('--validation-output', required=True)
    parser.add_argument('--validate-only', action='store_true')
    parser.add_argument('--engine', help='engine file (default: <project-root>/05_geometry_engine_v03.py)')
    parser.add_argument('--base-network', help='base .inpx (default: <project-root>/base_empty.inpx)')
    args = parser.parse_args()

    project_root = Path(args.project_root).resolve()
    input_path = Path(args.input).resolve()
    engine_path = Path(args.engine).resolve() if args.engine else project_root / '05_geometry_engine_v03.py'
    base_network = Path(args.base_network).resolve() if args.base_network else project_root / 'base_empty.inpx'
    validation_output = Path(args.validation_output).resolve()
    validation_output.parent.mkdir(parents=True, exist_ok=True)

    if not engine_path.exists():
        raise FileNotFoundError(f'Geometry Engine v0.3 not found: {engine_path}')
    if not input_path.exists():
        raise FileNotFoundError(f'Engine input not found: {input_path}')
    if not args.validate_only and not base_network.exists():
        # Validation does not open Vissim, so the base network is only
        # required for a real build.
        raise FileNotFoundError(f'Base Vissim network not found: {base_network}')

    engine = load_engine(engine_path, args.validate_only)
    validation, plan = _validation_and_plan(engine, input_path)
    validation_output.write_text(
        json.dumps(validation, indent=2, ensure_ascii=False), encoding='utf-8'
    )

    print('Validation summary:')
    print(json.dumps(validation['summary'], ensure_ascii=False))
    print('Severity counts:')
    print(json.dumps(validation['severity_counts'], ensure_ascii=False))

    if args.validate_only:
        print('VALIDATION_ONLY: PASS' if validation['build_allowed'] else 'VALIDATION_ONLY: BLOCKED')
        return 0
    if plan is None:
        print("INPX export blocked by geometry validation.", file=sys.stderr)
        return 2

    if platform.system().lower() != 'windows':
        raise RuntimeError('Vissim COM build requires Windows.')

    if not args.output or not args.report:
        raise ValueError('--output and --report are required for a Vissim build.')

    output_path = Path(args.output).resolve()
    report_path = Path(args.report).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.parent.mkdir(parents=True, exist_ok=True)

    # Repoint only runtime globals. The original engine file and geometry_v03.json
    # remain untouched.
    engine.SOURCE_FILE = base_network
    engine.JSON_FILE = input_path
    engine.OUTPUT_DIR = output_path.parent
    engine.OUTPUT_FILE = output_path
    engine.REPORT_FILE = report_path
    # Both the bundled engine and compatible local v0.3 engines use these
    # entry points from main. Give report and SendToVissim the same audited plan.
    levels, areas, semantic_obstacles, export_obstacles, vertical = plan
    engine.build_geometry_model = lambda _: (levels, areas, semantic_obstacles, vertical)
    engine.prepare_vissim_obstacles = lambda _: export_obstacles

    # Talk to whichever supported Vissim release is installed (2026, 2025 ...).
    # A release that is installed but will not start (licence, first-run dialog,
    # broken registration) is skipped for the next one, unless the engineer chose one.
    from ifc_relay.viswalk.vissim_com import build_provenance, candidates
    progs = candidates()
    if not progs:
        raise RuntimeError('No PTV Vissim COM server is registered on this computer (Vissim 2025/2026 not found).')

    original_input = builtins.input
    builtins.input = lambda prompt='': (print(f'{prompt}[auto-close]'), '')[1]
    try:
        prog_id = run_with_fallback(engine, progs)
    finally:
        builtins.input = original_input

    if not output_path.exists():
        raise RuntimeError(f'Vissim build returned without output file: {output_path}')
    if not report_path.exists():
        raise RuntimeError(f'Geometry Engine report missing: {report_path}')
    validation['vissim_build'] = build_provenance(prog_id, progs)
    _check_saved_network(output_path, report_path, prog_id, validation)
    validation_output.write_text(json.dumps(validation, indent=2, ensure_ascii=False), encoding="utf-8")
    if not validation["build_allowed"]:
        raise RuntimeError(f"Saved INPX geometry failed verification: {validation_output}")

    print('BUILD_OUTPUT:', output_path)
    print('BUILD_REPORT:', report_path)
    print('BUILD_ADAPTER: PASS')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
