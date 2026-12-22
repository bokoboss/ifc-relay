"""Identity and qualification for the application's current Viswalk build."""
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from ifc_relay.projects.state_store import UploadProof, file_signature, verify_file
from ifc_relay.version import SEMANTIC_CONVERTER_VERSION


MAX_LOGS = 8
MAX_LOG_BYTES = 1024 * 1024
MAX_TOTAL_LOG_BYTES = 4 * MAX_LOG_BYTES
MAX_RECORDS = 20_000
ENCODINGS = {"auto", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be", "cp1252", "cp874"}


@dataclass(frozen=True)
class DiagnosticBuild:
    manifest: Path
    inpx: Path
    validation: Path
    identity: dict
    proofs: tuple[UploadProof, ...]
    validation_data: dict


def verify_diagnostic_build(state: dict) -> DiagnosticBuild:
    semantic = state.get("semantic") or {}
    build = state.get("build") or {}
    if (state.get("recovery_error") or semantic.get("stale") or build.get("status") != "success"
            or semantic.get("converter_version") != SEMANTIC_CONVERTER_VERSION
            or not semantic.get("path") or semantic["path"] != build.get("semantic_path")):
        raise ValueError("A current Viswalk build is required.")

    semantic_path = Path(semantic["path"])
    result = build["result"]
    manifest, inpx, validation = (Path(result[key]) for key in
                                  ("manifest_path", "output_path", "validation_path"))
    if inpx.suffix.lower() != ".inpx":
        raise ValueError("Expected a Viswalk INPX.")
    before = file_signature(manifest)
    manifest_raw = manifest.read_bytes()
    manifest_hash = sha256(manifest_raw).hexdigest()
    if result.get("manifest_sha256", manifest_hash) != manifest_hash:
        raise ValueError("Build manifest SHA-256 mismatch.")
    manifest_proof = UploadProof(manifest, manifest_hash, before)
    data = json.loads(manifest_raw)
    source_sha = state["upload"]["sha256"]
    if (data["source_ifc"]["sha256"] != source_sha
            or data["semantic_model"]["file"] != semantic_path.name
            or data["output_inpx"] != inpx.name or data["validation_report"]["file"] != validation.name):
        raise ValueError("Build artifact identities do not match the current model.")

    proofs = [manifest_proof]
    for path, expected in (
        (semantic_path, data["semantic_model"]["sha256"]),
        (inpx, data["output_inpx_sha256"]),
        (validation, data["validation_report"]["sha256"]),
    ):
        proof = verify_file(path, expected) if isinstance(expected, str) else None
        if proof is None:
            raise ValueError(f"Build artifact SHA-256 mismatch: {path.name}")
        proofs.append(proof)

    validation_raw = validation.read_bytes()
    if sha256(validation_raw).hexdigest() != proofs[-1].sha256 or not all(p.still_valid() for p in proofs):
        raise ValueError("Build artifacts changed while being verified.")
    validation_data = json.loads(validation_raw)
    if validation_data != build.get("validation"):
        raise ValueError("Validation differs from the committed build record.")
    provenance = validation_data["vissim_build"]
    if not provenance.get("actual_prog_id") or provenance != data.get("vissim_build"):
        raise ValueError("Build COM provenance does not match.")
    if not isinstance(validation_data.get("object_mapping"), dict):
        raise ValueError("Build validation is missing its object mapping.")
    identity = {
        "converter": SEMANTIC_CONVERTER_VERSION, "source_sha256": source_sha,
        "generation": semantic_path.name, "generation_sha256": proofs[1].sha256,
        "manifest_sha256": manifest_hash, "inpx_sha256": proofs[2].sha256,
        "validation_sha256": proofs[3].sha256,
        # A rebuild with byte-identical exports is still a separate build.
        "build_path": str(manifest.resolve()),
    }
    return DiagnosticBuild(manifest, inpx, validation, identity, tuple(proofs), validation_data)


def qualification(validation: dict, built: bool) -> dict:
    allowed = validation.get("build_allowed")
    q1 = "passed" if allowed is True else "failed" if allowed is False else "unassessed"
    topology = validation.get("saved_topology", {}).get("passed") if built else None
    readback = validation.get("readback", {}).get("passed") if built else None
    return {
        "q1": q1,
        "q2": "failed" if topology is False or readback is False else "unassessed",
        "q2_evidence": {"draft_saved": built, "saved_topology": topology, "adapter_readback": readback,
                        "visible_gui_opening": None},
        "q3": "unassessed",
        "q4": "unassessed",
    }
