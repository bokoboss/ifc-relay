# Phase A7 — Practical engineering workflow

Baseline: [A6 merge 01ed6b8](https://github.com/bokoboss/ifc-relay/commit/01ed6b8784000a24ef19500f3468748c823efdf8), [post-merge CI](https://github.com/bokoboss/ifc-relay/actions/runs/49250215418), [A6 closure](A6_CLOSURE.md).

Goal: use IFC Relay in supervised engineering work, not replace Viswalk or certify arbitrary source geometry. One development branch and draft PR; three batches. A6's qualification scope remains unchanged.

## A7.1 — Engineering workflow (first priority)

Reuse the A6 evidence collector, existing object mapping, gate, 2D/3D picking and Engineering Correction Workbench. Do not create a second parser, automatic repair system or new solver.

- Import fresh user-selected Viswalk .err logs locally in Web and Desktop. Use the shared byte-based collector (no client-supplied filesystem paths); bound file count/size and handle supported encodings explicitly. Keep unknown messages and unmapped records visible.
- Bind the import/report to the current build manifest, INPX, validation mapping and semantic generation. Check identity again before publishing/storing results. Refuse mismatched/stale uploads; make prior evidence historical after regeneration, edit, new import, rebuild or incompatible converter version. Never silently attach evidence to a newer build. User must establish log freshness/origin.
- Show severity, affected object/source identity and grouped source endpoints. Offer existing source/semantic focus and Workbench entry points when exact mapping exists; avoid invented bindings. Preserve all A5 correction approval and stale guards.
- Show model-specific Q1/Q2 and operator observations separately. Reuse existing validation/readback data; visible GUI opening requires evidence. Do not infer Q3/Q4 from validation, readback, absence of errors or a user-selected log alone. Unassessed is distinct from failed. No Q5 claims.
- Persist a private build-bound report outside tracked/static files; restore it only when identity matches. Clear/hide historical UI selection safely. Provide local export if needed. No raw evidence in GitHub.
- Test the happy path and rejected mixed artifacts, duplicate/oversized files, unsupported encodings, unknown messages, stale/concurrent generation and reload, XSS-safe text rendering, Web/desktop interactions. Use synthetic fixtures first and one bounded Windows smoke test after CI; reuse A6 evidence, no mass rebuild.

## A7.2 — Project management

Local new/open/switch with isolated project state, source files, edits, evidence, cache and outputs; simple backup/restore. Preserve existing single-project runtime migration and local-only API security. Do not enable switching while jobs may write to the previous project; test stale references, concurrent requests and recovery. No accounts, network sharing, database redesign or cloud.

## A7.3 — Practical release

Pilot the real import→review→build→Viswalk feedback workflow. Profile small and large authorized models before optimizing. Fix demonstrated bottlenecks and release blockers only. Verify web/desktop, install/upgrade, backup/restore and final CI/review. Preserve private evidence. Stop adding features after the qualified internal pilot is usable.

## Boundaries

2025 SP15 is the qualified environment. No 2026 startup work, speculative YL_18 endpoint repairs, wheelchair/evacuation qualification, additional input formats or independent simulation engine. Advanced revision comparison, packaging redesign and major performance work are deferred unless actual use justifies them.

## Using A7.1

After building an INPX and running it in Viswalk, open the Build tab and expand the Viswalk results. Select the encoding, record the observed initialization outcome, and choose the matching `.err` files from that run. The filenames must match the INPX stem, with an optional numbered suffix. Web and Desktop accept up to eight logs, 1 MiB per file, 4 MiB total, and 20,000 records. The operator establishes the run and log provenance.

The panel lists severity, mapped source objects and grouped stair endpoints. An exact match to a current Workbench endpoint opens its existing 2D inspection and approval flow. Select a mapped source to inspect it in the IFC viewer. Q1 reports Geometry Engine validation. Q2 lists the saved draft, topology and adapter readback evidence and stays unassessed without evidence of visible GUI opening. The initialization observation remains separate from Q3 and Q4.

The app stores the latest imported report in `viswalk_diagnostics.json` alongside the local project state (normally under `runtime/`). Its binding covers the source, semantic generation, manifest, INPX and validation report. Changes to the current build make the previous report historical. The CLI still uses the same collector for local diagnostic exports.

## Using A7.2

In Web or Desktop, choose **เพิ่มเติม → จัดการโครงการ**. Enter a unique name and choose **สร้างโครงการใหม่**, or select an existing name and choose **เปิด / สลับโครงการ**. The app remembers the selection and continues to autosave. Reset clears the active project. It does not create another project.

- The existing runtime is **Default**. Its uploads, state, semantic generations, edits, cache and diagnostics stay in place. The existing state reader retains the old JSON when upgrading it. Default can still read its old builds under the licensed asset root. New Web and Desktop outputs go under the active project's own `output/`. Templates, the engine and the machine's Vissim choice remain shared.
- Named projects live in `runtime/projects/<id>/`. Set `VBB_RUNTIME_DIR` to relocate the library root before launch. Use one Web or Desktop process per local library. Close it before launching the other. A damaged selection prompts an explicit choice. Keep damaged files for recovery.
- Wait for requests and jobs to finish before switching. Switching reloads the window, discards unconfirmed import tokens and invalidates other tabs. Reload those tabs before continuing. API clients obtain a session from `GET /api/projects` and send `X-Project-Session` on every call. Older clients without a session work only before the first project change. A stale or busy request returns HTTP 409.
- **สำรองโครงการปัจจุบัน** creates a private local snapshot under `runtime/backups/<id>/`. It includes state, referenced IFCs, semantic files, current build artifacts and saved diagnostics. It omits caches, staging files, previous unreferenced files and licensed assets. Allow space for a full copy. Keep a separate offline copy of the library for disk failure.
- To restore, select a snapshot, enter an unused name and choose **กู้คืนเป็นโครงการใหม่**. Only local snapshot IDs are accepted. The app checks SHA-256 while staging a new copy. A failed check leaves the selection, source and backup intact. Checksums detect corruption and do not authenticate untrusted backups. Restored builds and diagnostic evidence are historical. Validate and rebuild before using new evidence.

## Supervised operation and upgrade

1. Close both apps and preserve an offline copy of the entire library, including Default, before upgrading. Keep the original installation and licensed assets separate. Install dependencies and local viewer files as described in the [Windows setup](../README.md#quick-start-on-windows-no-exe). Point the new installation at a **copy** of the library for the upgrade check. Preserve the folder layout. Named projects use absolute references. If a moved project refuses to load, restore from a trusted local snapshot under a new name. Never edit stored paths or checksums to force a match.
2. Open one client. Verify the selected project, source, edits and inactive history. The legacy Default JSON remains in place. Stop on a recovery warning. Preserve the files and reopen the known-good library with its original installation if necessary. Regenerate stale drafts and review corrections and approvals again before validation.
3. Use the engine menu to select **2025** explicitly or set `VBB_VISSIM_PROGID=Vissim.Vissim.2025` before launch. Confirm SP15 locally. Import the intended IFC, inspect the source in 3D and review each required stair, landing and floor. The default selection can omit all vertical connections. Check the prepared counts, exclusions, warnings and 2D connectivity against the engineering scope. Resolve blockers through the existing review and approval flow.
4. Validate, read the gate and record outstanding checks. Close other Vissim sessions before building. Wait for export and readback. Validation replaces the current build record, so back up a successful project before revalidating. Concurrent validation and export return a busy response. Wait and refresh before retrying. If the manifest, draft, INPX or validation no longer matches, preserve the files and rebuild. Older builds without a recorded manifest digest lack the new download check.
5. Preserve the original INPX. Use a byte-identical copy in a fresh private directory for the supervised run. Verify the actual build version, visible opening and observed outcome separately. Import only matching fresh logs as described above. If there are none, record that fact separately and leave the log report empty. Never substitute logs from another run. Back up before further edits and check that a restored copy opens.

Keep project names, screenshots, manifests, logs, caches, snapshots and exports private. Reset does not securely erase files. Use trusted local storage outside the static directory and any synced or shared folder. See the [A7 closure report](A7_CLOSURE.md) for the tested scope.
