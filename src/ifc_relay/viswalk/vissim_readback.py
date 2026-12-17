"""Read a built .inpx back through Vissim COM and compare it with what the
Geometry Engine says it created (its ``*_geometry_engine_report.json``).

Used by tools/cli/qualify_vissim.py to qualify a Vissim release: the file is
reopened in the same release, and every level, area, obstacle and ramp/stair
the engine reports must exist with the same level, height and z offsets.
Collections and attribute names are the ones the engine itself writes.

``compare`` is pure (no COM) so it is unit-tested on any platform; only
``read_network`` needs Windows and Vissim.
"""
from __future__ import annotations

from typing import Any
from ifc_relay.viswalk.inpx_readback import length_units, network_xml, stair_dimensions

# Collection -> (Vissim container, attributes read back)
ATTRS: dict[str, tuple[str, tuple[str, ...]]] = {
    "levels": ("Levels", ("No", "Name", "zCoord")),
    "areas": ("Areas", ("No", "Level")),
    "obstacles": ("Obstacles", ("No", "Level", "Height", "zOffsetB")),
    "ramps": ("Ramps", ("No", "StartLvl", "EndLvl", "StartZOffset", "EndZOffset",
                        "Width", "Length2D", "UsableWid", "Steps", "Rise", "Going")),
}

# Expected value per read-back attribute, from the engine report record.
# (collection in report, read-back collection, [(report field, Vissim attribute, numeric?)])
CHECKS: tuple[tuple[str, str, tuple[tuple[str, str, bool], ...]], ...] = (
    ("levels", "levels", (("z", "zCoord", True),)),
    ("areas", "areas", (("level_key", "Level", False),)),
    ("vissim_obstacles", "obstacles", (("level_key", "Level", False), ("height", "Height", True),
                                       ("z_offset", "zOffsetB", True))),
    ("vertical_connections", "ramps", (("start_level", "StartLvl", False), ("end_level", "EndLvl", False),
                                       ("start_z_offset", "StartZOffset", True),
                                       ("end_z_offset", "EndZOffset", True))),
)

TOLERANCE_M = 0.001
STAIR_DIMENSION_TOLERANCE_M = .00015
LENGTH_ATTRIBUTES = {"zCoord", "Height", "zOffsetB", "StartZOffset", "EndZOffset",
                     "Width", "Length2D", "UsableWid", "Rise", "Going"}
XML_CORE = {
    "levels": {"zCoord": "zCoord"}, "areas": {"Level": "level"},
    "obstacles": {"Level": "level", "Height": "height", "zOffsetB": "zOffsetB"},
    "ramps": {"StartLvl": "startLvl", "EndLvl": "endLvl", "StartZOffset": "startZOffset",
              "EndZOffset": "endZOffset"},
}


def _scale(attr, units):
    # A3 measured COM UsableWid in the very-short display unit. The physical
    # footprint and the remaining tested length fields use the short unit.
    return units["very_short" if attr == "UsableWid" else "short"]


def read_network(prog_id: str, inpx_path: str) -> dict[str, Any]:
    """Open ``inpx_path`` in the Vissim release ``prog_id`` and read the four collections."""
    import win32com.client as com  # Windows only

    vissim = com.gencache.EnsureDispatch(prog_id)
    try:
        vissim.LoadNet(str(inpx_path))
        out: dict[str, Any] = {"prog_id": prog_id, "inpx_path": str(inpx_path)}
        for name, (container, attrs) in ATTRS.items():
            coll = getattr(vissim.Net, container)
            rows = []
            for obj in coll.GetAll():
                row = {}
                for attr in attrs:
                    try:
                        row[attr] = obj.AttValue(attr)
                    except Exception as exc:  # noqa: BLE001 - recorded, compared as missing
                        row[attr] = f"<error: {exc}>"
                rows.append(row)
            out[name] = rows
        return out
    finally:
        try:
            vissim.Exit()
        except Exception:  # noqa: BLE001
            pass


def _key(value: Any) -> Any:
    """Level references come back as numbers or strings depending on the release."""
    try:
        f = float(value)
        return int(f) if f.is_integer() else f
    except (TypeError, ValueError):
        return str(value).strip()


def compare(engine_report: dict[str, Any], readback: dict[str, Any],
            tolerance: float = TOLERANCE_M, *, inpx_path=None, xml=None) -> dict[str, Any]:
    """Findings where the reopened file differs from the engine report.

    ``missing``: the engine created it, the file does not have it (fail).
    ``mismatch``: same key, different level / height / z offset (fail).
    ``extra``: in the file but not created by this build, e.g. objects already in
    the base network (info).
    """
    findings: list[dict[str, Any]] = []
    counts: dict[str, dict[str, int]] = {}
    units = {"short": 1., "very_short": 1.}
    saved = None
    inpx_path = inpx_path or readback.get("inpx_path")
    if xml is not None or inpx_path is not None:
        try:
            parameters, saved = xml if xml is not None else network_xml(inpx_path)
            units = length_units(parameters)
        except (OSError, SyntaxError, KeyError, ValueError) as exc:
            return {"passed": False, "counts": counts, "findings": [
                {"severity": "fail", "kind": "invalid_unit_or_inpx", "detail": str(exc)}]}

    dimensions_checked = 0
    for report_coll, rb_coll, fields in CHECKS:
        expected = {int(r["key"]): r for r in engine_report.get(report_coll) or []}
        actual = {}
        for row in readback.get(rb_coll) or []:
            key = _key(row.get("No"))
            if key in actual:
                findings.append({"severity": "fail", "kind": "duplicate", "collection": rb_coll, "key": key})
            actual[key] = row
        counts[rb_coll] = {"expected": len(expected), "found": sum(1 for k in expected if k in actual),
                           "in_file": len(actual)}
        for key, rec in sorted(expected.items()):
            got = actual.get(key)
            if got is None:
                findings.append({"severity": "fail", "kind": "missing", "collection": rb_coll, "key": key})
                continue
            xml_object = saved[rb_coll].get(key) if saved is not None else None
            if saved is not None and xml_object is None:
                findings.append({"severity": "fail", "kind": "missing_inpx", "collection": rb_coll, "key": key})
            for field, attr, numeric in fields:
                want, have = rec.get(field), got.get(attr)
                if want is None:
                    continue
                if numeric:
                    try:
                        ok = abs(float(want) - float(have)*_scale(attr, units)) <= tolerance
                    except (TypeError, ValueError):
                        ok = False
                else:
                    ok = _key(want) == _key(have)
                if not ok:
                    findings.append({"severity": "fail", "kind": "mismatch", "collection": rb_coll, "key": key,
                                     "field": attr, "expected": want, "actual": have})
                if xml_object is not None:
                    xml_value = xml_object.get(XML_CORE[rb_coll][attr])
                    # INPX omits some default zero length fields.
                    if numeric and xml_value is None:
                        xml_value = 0
                    try:
                        xml_matches = abs(float(want) - float(xml_value)) <= tolerance if numeric else _key(want) == _key(xml_value)
                    except (TypeError, ValueError):
                        xml_matches = False
                    if not xml_matches:
                        findings.append({"severity": "fail", "kind": "inpx_mismatch", "collection": rb_coll, "key": key,
                                         "field": attr, "expected": want, "actual": xml_value})
            if rb_coll == "ramps" and xml_object is not None:
                if rec.get("type") and rec["type"].upper() != xml_object.get("type"):
                    findings.append({"severity": "fail", "kind": "inpx_mismatch", "collection": rb_coll,
                                     "key": key, "field": "Type", "expected": rec["type"], "actual": xml_object.get("type")})
                try:
                    dimensions = stair_dimensions(xml_object)
                except (KeyError, ValueError) as exc:
                    findings.append({"severity": "fail", "kind": "invalid_stair_dimensions", "collection": rb_coll,
                                     "key": key, "detail": str(exc)})
                    dimensions = {}
                if dimensions:
                    dimensions_checked += 1
                    if rec.get("steps") is not None and dimensions["Steps"] != rec["steps"]:
                        findings.append({"severity": "fail", "kind": "inpx_mismatch", "collection": rb_coll,
                                         "key": key, "field": "Steps", "expected": rec["steps"], "actual": dimensions["Steps"]})
                for attr, want in dimensions.items():
                    have = got.get(attr)
                    scale = _scale(attr, units) if attr != "Steps" else 1.
                    try:
                        ok = abs(want-float(have)*scale) <= (STAIR_DIMENSION_TOLERANCE_M if attr != "Steps" else 0.)
                    except (TypeError, ValueError):
                        ok = False
                    if not ok:
                        findings.append({"severity": "fail", "kind": "mismatch", "collection": rb_coll, "key": key,
                                         "field": attr, "expected": want, "actual": have, "scale_to_m": scale})
        for key in sorted((k for k in actual if k not in expected), key=str):
            findings.append({"severity": "info", "kind": "extra", "collection": rb_coll, "key": key})
    return {
        "passed": not any(f["severity"] == "fail" for f in findings),
        "counts": counts,
        "unit_scale_to_m": units,
        "straight_stair_dimensions_checked": dimensions_checked,
        "findings": findings,
    }


def same_network(a: dict[str, Any], b: dict[str, Any], tolerance: float = TOLERANCE_M) -> list[str]:
    """Differences between two read-backs of the same build input (release A vs B)."""
    unit_scales = []
    for snapshot in (a, b):
        try:
            units = (length_units(network_xml(snapshot["inpx_path"])[0]) if snapshot.get("inpx_path")
                     else {"short": 1., "very_short": 1.})
        except (OSError, SyntaxError, KeyError, ValueError) as exc:
            return [f"Cannot compare length units: {exc}"]
        unit_scales.append(units)
    diffs: list[str] = []
    for name, (_, attrs) in ATTRS.items():
        rows_a = {_key(r.get("No")): r for r in a.get(name) or []}
        rows_b = {_key(r.get("No")): r for r in b.get(name) or []}
        for key in sorted(set(rows_a) ^ set(rows_b), key=str):
            diffs.append(f"{name} {key}: only in {'first' if key in rows_a else 'second'}")
        for key in sorted(set(rows_a) & set(rows_b), key=str):
            for attr in attrs:
                if attr in ("No", "Name"):
                    continue
                va, vb = rows_a[key].get(attr), rows_b[key].get(attr)
                try:
                    if attr in LENGTH_ATTRIBUTES:
                        same = abs(float(va)*_scale(attr, unit_scales[0])
                                   - float(vb)*_scale(attr, unit_scales[1])) <= tolerance
                    else:
                        same = _key(va) == _key(vb)
                except (TypeError, ValueError):
                    same = _key(va) == _key(vb)
                if not same:
                    diffs.append(f"{name} {key} {attr}: {va} vs {vb}")
    return diffs
