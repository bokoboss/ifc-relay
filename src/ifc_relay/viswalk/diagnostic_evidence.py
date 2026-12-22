"""Shared local diagnostic evidence collector for CLI and application callers.

Only trusted, server-selected build artifact paths belong here. Log payloads
are data, never filesystem paths. No writes, COM calls, or qualification
promotion. Keep raw reports private.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from ifc_relay.viswalk.vissim_diagnostics import parse_log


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


def collect_diagnostics_from_bytes(
    manifest_path: Path, inpx_path: Path, validation_path: Path,
    logs_input: list[tuple[str, bytes]], *, encoding: str = "auto",
    observed_initialization: str = "unknown",
    max_records: int | None = None,
) -> dict[str, Any]:
    """Read trusted build artifacts and parse explicitly supplied log bytes.

    This does not authenticate log origin/freshness or change project state.
    Callers own input-size limits and current-build/stale-state guards.
    """
    if observed_initialization not in {"unknown", "not_run", "failed", "passed"}:
        raise ValueError("Invalid operator observation")
    if not logs_input:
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
    seen_names = set()
    for name, raw in logs_input:
        if not isinstance(name, str) or not pattern.fullmatch(name):
            raise ValueError(f"Log name does not match the selected INPX: {name}")
        if name.casefold() in seen_names:
            raise ValueError("Duplicate log selection")
        seen_names.add(name.casefold())
        codec = encoding if encoding != "auto" else (
            "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        )
        # Do not silently replace undecodable characters; the operator can
        # select an explicit encoding for a legacy/localized log.
        log_sha = hashlib.sha256(raw).hexdigest()
        limit = None if max_records is None else max_records - len(findings)
        rows = parse_log(raw.decode(codec, errors="strict"), mapping, max_records=limit)
        logs.append({
            "file": name, "sha256": log_sha, "encoding": codec,
            "record_count": len(rows), "association": "operator_selected_unverified",
        })
        for row in rows:
            findings.append({
                **row, "file": name, "log_sha256": log_sha,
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

