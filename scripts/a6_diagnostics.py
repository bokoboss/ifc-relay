"""Collect local, build-bound Viswalk initialization diagnostics (A6).

No COM, geometry mutations, or acceptance promotion. Matching the INPX and
validation hashes protects against accidental mixing of build artifacts; the
operator still has to establish that the selected logs belong to the actual
initialization run. Reports contain private model information.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vissim_diagnostics import parse_log


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json_object(raw: bytes, label: str) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{label} must contain a JSON object")
    return value


def _require_hash(expected: Any, actual: str, label: str) -> None:
    if not isinstance(expected, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", expected):
        raise ValueError(f"{label} hash is missing or invalid; use an A6 build manifest")
    if expected.lower() != actual:
        raise ValueError(f"{label} SHA-256 mismatch; do not mix build artifacts")


def _missing_ground_summary(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Count source ends separately from output corridors and repeated messages."""
    groups = {}
    unmapped = []
    for index, row in enumerate(findings):
        if row["kind"] != "missing_walkable_ground":
            continue
        guid = row["objects"]["stair"].get("source_global_id")
        if not isinstance(guid, str) or not guid.strip():
            unmapped.append(index)
            continue
        group = groups.setdefault((guid, row["end"]), {
            "source_global_id": guid, "end": row["end"], "stair_keys": set(), "finding_indices": [],
        })
        group["stair_keys"].add(row["stair_key"])
        group["finding_indices"].append(index)
    return {
        "source_endpoints": [{**g, "stair_keys": sorted(g["stair_keys"])} for g in groups.values()],
        "unmapped_finding_indices": unmapped,
    }


def collect_diagnostics(
    manifest_path: Path, inpx_path: Path, validation_path: Path,
    log_paths: list[Path], *, encoding: str = "auto",
    observed_initialization: str = "unknown",
) -> dict[str, Any]:
    if observed_initialization not in {"unknown", "not_run", "failed", "passed"}:
        raise ValueError("Invalid operator observation")
    if not log_paths:
        raise ValueError("Select at least one initialization log explicitly")
    manifest_raw = manifest_path.read_bytes()
    manifest = _json_object(manifest_raw, "Manifest")
    if inpx_path.suffix.lower() != ".inpx":
        raise ValueError("Expected an INPX file")
    inpx_sha = file_sha256(inpx_path)
    _require_hash(manifest.get("output_inpx_sha256"), inpx_sha, "INPX")

    validation_raw = validation_path.read_bytes()
    validation_sha = hashlib.sha256(validation_raw).hexdigest()
    report_ref = manifest.get("validation_report")
    if not isinstance(report_ref, dict):
        raise ValueError("Missing validation report identity; use an A6 build manifest")
    _require_hash(report_ref.get("sha256"), validation_sha, "Validation report")
    validation = _json_object(validation_raw, "Validation report")
    provenance = validation.get("vissim_build")
    if not isinstance(provenance, dict) or not provenance.get("actual_prog_id"):
        raise ValueError("Missing actual build COM target; use an A6 build")
    if manifest.get("vissim_build") != provenance:
        raise ValueError("Build COM provenance differs between manifest and validation")
    mapping = validation.get("object_mapping")
    if not isinstance(mapping, dict):
        raise ValueError("Missing validation object mapping")
    for collection in ("obstacles", "ramps"):
        if collection in mapping and not isinstance(mapping[collection], dict):
            raise ValueError(f"Invalid object mapping: {collection}")

    pattern = re.compile(re.escape(inpx_path.stem) + r"(?:_\d+)?\.err", re.I)
    logs, findings = [], []
    seen_paths = set()
    for path in log_paths:
        if path.resolve() in seen_paths:
            raise ValueError("Duplicate log selection")
        seen_paths.add(path.resolve())
        if not pattern.fullmatch(path.name):
            raise ValueError(f"Log name does not match the selected INPX: {path.name}")
        raw = path.read_bytes()
        codec = encoding if encoding != "auto" else (
            "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        )
        # Do not silently replace undecodable characters; the operator can
        # select an explicit encoding for a legacy/localized log.
        log_sha = hashlib.sha256(raw).hexdigest()
        rows = parse_log(raw.decode(codec, errors="strict"), mapping)
        logs.append({
            "file": path.name, "sha256": log_sha, "encoding": codec,
            "record_count": len(rows), "association": "operator_selected_unverified",
        })
        for row in rows:
            findings.append({
                **row, "file": path.name, "log_sha256": log_sha,
                "root_cause": "unclassified", "disposition": "review_required",
            })

    return {
        "schema": "a6.diagnostics.1",
        "manifest_sha256": hashlib.sha256(manifest_raw).hexdigest(),
        "inpx": {"file": inpx_path.name, "sha256": inpx_sha},
        "validation": {"file": validation_path.name, "sha256": validation_sha},
        "build_provenance": provenance,
        "source_ifc": manifest.get("source_ifc"),
        "semantic_model": manifest.get("semantic_model"),
        "geometry_engine": manifest.get("geometry_engine"),
        "logs": logs,
        "finding_counts": dict(Counter(row["severity"] for row in findings)),
        "findings": findings,
        "missing_ground": _missing_ground_summary(findings),
        "operator_observed_initialization": observed_initialization,
        "initialization_verified": False,
        "simulation_verified": False,
        "qualification": "not_assessed",
        "notice": ("Local private report. Hashes bind the selected build artifacts, "
                   "not the origin or freshness of the logs. An operator must establish "
                   "run provenance and review findings; an empty log is not a pass."),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--inpx", required=True, type=Path)
    parser.add_argument("--validation", required=True, type=Path)
    parser.add_argument("--log", required=True, action="append", type=Path,
                        help="Fresh log selected by operator; repeat for multiple logs")
    parser.add_argument("--encoding", default="auto", help="auto (BOM/UTF-8), or explicit Python codec")
    parser.add_argument("--observed-initialization", default="unknown",
                        choices=("unknown", "not_run", "failed", "passed"))
    parser.add_argument("--output", required=True, type=Path,
                        help="New local JSON report; existing files are never overwritten")
    args = parser.parse_args(argv)
    try:
        result = collect_diagnostics(
            args.manifest, args.inpx, args.validation, args.log,
            encoding=args.encoding, observed_initialization=args.observed_initialization,
        )
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
    except (OSError, ValueError, LookupError) as exc:
        print(f"Diagnostics not collected: {exc}", file=sys.stderr)
        return 2
    print(f"Collected {len(result['findings'])} records. Qualification not assessed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
