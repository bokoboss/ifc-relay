# Phase A6 — Qualification and Simulation Readiness

**Status:** [A6.7 closure review](A6_CLOSURE.md) prepared for draft PR #21. Viswalk 2025 SP15 reached Q2 on four models, Q3 on three and Q4 on two ambulatory routes in test copies. Independent acceptance remains pending.

Baseline: [main d572987](https://github.com/bokoboss/ifc-relay/commit/d57298773508d425d9ee335779b02f7aae92f7fc).
Evidence: [PR #20](https://github.com/bokoboss/ifc-relay/pull/20), [post-merge CI](https://github.com/bokoboss/ifc-relay/actions/runs/48250229116).

## A6.0 — historical A5.5 baseline

A5.5 reports no-edit parity with A4.2.1, 46/46 landings, 57 source flights, 59 emitted stairs and zero Geometry Engine errors. A verified correction reduced obstructed flights from four to three. Readback matched 26 levels, 48 areas, 642 obstacles and 59 stairs. These are reported model-specific results, not new measurements.

| Reference | Draft export | Full-building initialization | Movement |
| --- | --- | --- | --- |
| Viswalk 2025 SP15 | Qualified: readback and GUI opening | Blocked | Not run |
| Viswalk 2026 SP10 | Not qualified: COM startup failed before output | Not run | Not run |

Historical 2026 tests do not qualify the current service pack or model. Registration identifies a major release only. Keep explicit selection and existing fallback behavior; record actual build ProgID separately. Do not infer installed SP.

## Work breakdown

| Batch | Deliverable | Gate |
| --- | --- | --- |
| A6.0 | Baseline, evidence matrix and benchmark protocol | Pin source, engine, semantic and output identities; recover local A5.5 evidence |
| A6.1 | Compatibility and COM investigation | Accurate status; separate explicit 2025/2026 tests with compatible base templates, actual SP, failing stage and HRESULT |
| A6.2 | Initialization root-cause register | Reproduce exact network; distinguish converter defect, missing source evidence, physical conflict, PTV/model configuration and unknown |
| A6.3 | Diagnostic feedback | Bind fresh logs to build and object mapping; preserve unknowns; no automatic repairs |
| A6.4 | Targeted geometry corrections | Evidence-supported change, focused regression and A5 no-edit parity |
| A6.5 | Real-model qualification | Small architectural, multi-storey, large and structural models; IFC2x3/IFC4 when available |
| A6.6 | Movement smoke test | Observe same-floor and intended multi-level movement reaching destination; not merely simulation start |
| A6.7 | Independent review | Exact-head CI, local migration, residual blockers and qualified scope before merge |

Internal qualification vocabulary: Q1 = Geometry Engine validated; Q2 = draft build + matching readback + visible GUI opening (window title and process recorded); Q3 = observed initialization on exact network and scope; Q4 = observed intended movement; Q5 = engineer acceptance for study-specific demand, routing, geometry and assumptions. Not a PTV certification. Pre-build readiness is a prediction, not Q3. An empty log is not evidence of a pass.

## Windows evidence and benchmark protocol

1. Use an isolated checkout/runtime/project root and preserve the original A5 runtime. Use authorized IFC and a compatible locally licensed base_empty.inpx. Save and close existing Vissim sessions before testing.
2. Record exact product and Service Pack, Windows/Python environment, licence availability, base template version/hash. Run qualify_vissim.bat -Release 2025 and separately -Release 2026. Use -Ifc only on authorized local models. This script tests build and readback, not movement.
3. Preserve original local reports, source/semantic/engine/output hashes, manifest, validation, build log and INPX. Capture actual failing stage and HRESULT. Do not assign COM root cause without evidence.
4. Open the unmodified export in the target version; initialize and capture fresh error logs. If INPX is modified, keep the original and record both hashes and changed scope. A repaired copy does not verify the original.
5. Map findings to source objects using existing validation mapping and workbench. Never invent floors, openings or endpoints or remove physical barriers simply to make a model initialize.
6. Record minimal movement test origins, destinations, pedestrian type, settings/seed, path and observed completion. No claim of calibrated behavior, capacity or evacuation fitness.
7. Keep IFC, INPX, raw logs, screenshots and private reports local. Share only reviewed anonymized summaries. Existing -Redact is not a guarantee of anonymizing every diagnostic string or traceback.

Compare equal scope on the same IFC against manual preparation and, if licensed, native PTV BIM Importer. Measure cold/warm processing, engineer active time, omissions, corrections, initialization/movement, RAM and versions. Do not claim a productivity gain before measurements.

## Boundaries

No new solver, arbitrary global geometry tolerance changes, cloud upload, multi-IFC or CAD expansion. R2 and Issue #18 remain deferred unless proven dependencies. Linux CI cannot exercise licensed Windows COM. Do not merge before the qualified scope and review are recorded.

## A6.3 — local diagnostic collection (first increment)

After building with A6, use the unmodified INPX, its build manifest and its validation report. Save a fresh Viswalk initialization log; select it explicitly. From the repository root, for example (replace filenames with the actual local paths):

```powershell
.\.venv\Scripts\python.exe tools\cli\a6_diagnostics.py --manifest model_build_manifest.json --inpx model_viswalk.inpx --validation model_validation_v04.json --log model_viswalk.err --observed-initialization failed --output model_a6_diagnostics.json
```

Use a new output filename for each run; repeat --log for additional suffixed logs. The report checks INPX/validation hashes and actual COM target consistency, and maps parsed log messages to source objects with the existing parser. Unknown lines remain visible. Each finding starts unclassified and requires review; use the A6.2 categories above when investigating. The parser currently understands selected English messages; unsupported languages/formats remain unknown. UTF-8 and BOM-marked UTF-16 are auto-detected; use --encoding for a known legacy encoding.

This is a local CLI increment, not yet an in-app import or automatic feedback loop. An operator must prove the selected logs were captured from the intended initialization run: matching file stems and SHA-256 do not establish log origin, timestamp freshness, or actual service pack. Even a log with no findings and a reported pass never promotes qualification. Keep the report private; it may contain names, source identifiers, raw diagnostic messages and geometry references.

## A6.1 — qualification script evidence

The updated qualification script records a stage result for geometry validation, build, adapter verification and independent readback. It requires the adapter's actual COM target to match the requested target and both saved topology and adapter readback checks to pass. It records semantic/output hashes, base template/engine hashes in report metadata, and observed HRESULT strings on failure without assigning an unproven COM root cause. The script restores the previous environment selection. PASS is scoped to build/readback, not Q2 GUI opening or Q3/Q4; service pack is unknown until independently recorded. Use an explicitly selected release and its own compatible base template. All reports remain local.

## A6.4.1 — landing rail clearance

A rectangular stair can overlap a retained landing rail solely because the exported end extends beyond the IFC flight. For geometry-derived stairs without an existing corridor treatment, use the measured clear interval between side rails only where the generated strip has supported floor contact. Retain the original source edges and width, direction, run, extension depths and physical rails. The exported corridor can be narrower than the IFC flight. Do not interpret its width as a capacity assessment. An unresolved opposite endpoint stays unresolved.

Compare against a hash-verified no-edit build when the corrected A5.5 manifest and engineering edit history are unavailable. This comparison cannot establish parity with the edited A5.5 export. Keep input identities, edit records, object mappings and real-model results local.

The qualification report now retains the saved output identity, adapter checks and actual target when post-save verification fails, including a nonzero adapter exit. Independent readback remains unattempted in that case.

## A6.4.2 — receiving surface review

For missing-ground messages, use the diagnostics report’s missing_ground.source_endpoints list. Each row groups one mapped IFC flight GlobalId and one end. A divided flight can produce several stair_keys. Repeated messages remain traceable through zero-based finding_indices into findings. Inspect unmapped_finding_indices separately. Never infer a source identity from a stair number.

Review the source edge, flight direction, elevation, candidate floor or landing, approach clearance and saved level plus offset together. An overlap with the generated end extension alone does not establish source contact. A level used as a height reference does not establish walkability. Record unsupported ends explicitly and retain the original model when no correction is supported.
