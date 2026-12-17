"""Collect local, build-bound Viswalk initialization diagnostics (A6).

No COM, geometry mutations, or acceptance promotion. Matching the INPX and
validation hashes protects against accidental mixing of build artifacts; the
operator still has to establish that the selected logs belong to the actual
initialization run. Reports contain private model information.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ifc_relay.viswalk.diagnostic_evidence import collect_diagnostics_from_bytes, file_sha256


def collect_diagnostics(
    manifest_path: Path, inpx_path: Path, validation_path: Path,
    log_paths: list[Path], *, encoding: str = "auto",
    observed_initialization: str = "unknown",
) -> dict[str, Any]:
    """CLI file-selection wrapper around the shared evidence collector."""
    logs_input = []
    seen_paths = set()
    for path in log_paths:
        resolved = path.resolve()
        if resolved in seen_paths:
            raise ValueError("Duplicate log selection")
        seen_paths.add(resolved)
        logs_input.append((path.name, path.read_bytes()))
    return collect_diagnostics_from_bytes(
        manifest_path, inpx_path, validation_path, logs_input,
        encoding=encoding, observed_initialization=observed_initialization,
    )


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
