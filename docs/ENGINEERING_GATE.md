# Before the build: what stops it, what to check in Viswalk

This app converts IFC into a Viswalk model; it is **not a BIM checker**. Anything the engineer can fix in Viswalk after the build is listed, not enforced (`gate_service.py`, policy version 2026-10-22.1). The build endpoint re-validates and re-evaluates the list before starting Vissim.

| Item | Policy | Why |
| --- | --- | --- |
| Engine errors / build not allowed | **block** | The Engine cannot build the file |
| Landing inventory | info | Source counts and represented/review/excluded/incomplete outcomes are separate from Area/Level counts |
| Landing source component missing or at an unsupported output height | check | Source-to-output ledger identifies component, output keys, coverage and reason |
| Stair endpoint without spatial/height evidence | check | An offset preserves geometry for review; it does not establish a pedestrian connection |
| Stair/ramp end not on a walkable area (Engine) | check | Viswalk will error at that ramp; connect it to an Area in Viswalk |
| Connectivity diagnostic failed or missing | check | Listed, never read as "all connected"; does not affect the file |
| Manual plan edit that could not be applied | check | The file will not contain it; redraw it or fix in Viswalk |
| Stair end reaches no free walking space (connectivity) | check | Blocked by a wall or no floor; people cannot use it |
| Walking zones not reachable from the marked exits (or, with none marked, from the largest network) | check | Missing door/stair, or a closed room/shaft |
| Exit mark that touches no free walking space | check | Ignored by the connectivity check; redraw it over the floor |
| Stair up-direction not derivable from geometry | check | Check the direction in Vissim |
| Stair ends using a z offset | check | Check the connection in Vissim |
| Slabs 0.25–0.40 m off the floor merged into it (a step people may not walk over) | check | Add an obstacle or ramp in Viswalk if it is a real step |
| Far off-level slabs left out of the floor | check | Usually sunscreens/canopies; include them if walkable |
| Elements IfcOpenShell could not tessellate (missing from the model) | check | Check them in a BIM viewer; add them in Viswalk if they matter |
| Doors that could not become openings | check | The wall stays closed there |
| Walkable-looking openings still closed | check | Open real passages in the app or in Viswalk |
| Multi-storey wall copies without door gaps | check | Upper storeys may need doors |
| Obstacles with (almost) no floor under them | check | Wrong level or missing slab |
| Slab gaps < 50 mm closed automatically | info | Each repair is listed with its place; "ดูตำแหน่ง" shows it on the plan so an intended gap is not hidden |
| Obstacles across the floor edge | info | Walls/columns on the slab edge |
| Overlapping obstacles | info | Usually joined walls; many overlaps can mean duplicates - check in the plan |

With check items present, Build asks for one confirmation listing them; nothing has to be ticked. Items are built from structured diagnostics (`ifc_semantic.diagnostics`: code, object ids, metrics), never from the wording of warnings. Each item carries a **fingerprint** (policy version + the identities of the problems: IFC GlobalIds, zone level/location/area, edit ids), so the manifest records exactly which problems were known at build time.

The connectivity check is a geometry-only diagnostic (free walking space touching); it is not routing verification and says nothing about clear widths or route choice. Without exit marks it measures from the largest network; with the plan tool **ทางออก** the engineer marks exits/origins (any number, any level) and every zone that cannot reach one of them is listed. An exit mark changes no geometry and is not written to the `.inpx`.

Plan edits are listed with what the last pedestrian-model run did with each one: `ใช้แล้ว` (applied as drawn), `ย้ายระดับ` (its level was renumbered and it was re-bound by height), `ไม่มีผล` (a passage that crossed no wall, or an exit mark on no walking space), `ใช้ไม่ได้` (skipped; listed as a Viswalk check) and `รอเตรียมใหม่` (added since the last run). The list header counts the edits that need a look, so after an IFC revision the engineer works through it as a review queue.

Every successful build writes next to the `.inpx`:

- `<name>_viswalk_checklist.md` - the check items as a tick list (title, count, detail, object ids), for the review in Viswalk.
- `<name>_build_manifest.json` - source IFC name and SHA-256, pedestrian-model file SHA-256, output `.inpx` SHA-256, Geometry Engine file SHA-256, Vissim release used, manual edits with apply status, Engine severity counts, the full list with fingerprints (`engineering_gate`, `check_in_viswalk`) and `viswalk_verified: false` - the model is not verified until an engineer checks it in Viswalk.

## Manual plan edits

Edits drawn in the 2D plan (`manual_edits.py`: added walkable floor, added obstacle, passage through walls, exit mark for the connectivity check) are stored in the project state, never in the IFC, and re-applied every time the pedestrian model is generated. They appear in the list as an `info` item and in the build manifest via the semantic model (`ifc_semantic.manual_edits`). They carry over to a new IFC revision when "keep selections" is on.

An edit shows on the plan as soon as it is saved; a passage also marks the wall pieces it will remove (light bands over the walls). With the plan toolbar's auto button on (default, remembered per browser), the pedestrian model is prepared again about a second after drawing stops, and the authoritative model replaces the preview when that run finishes. Edits made during a run queue one more run. With it off, the stale banner asks for the run as before.

## Engineering editing workflow

Open a finding from the review dock and verify the source geometry and current pedestrian preview. Choose the correction for the affected scope, preview it, and record an operator name, rationale, and evidence reference. The workbench stores the exact approved payload and source fingerprints. Regenerate, then review the application outcome, diagnostic status, and change report. Use guarded undo or redo to replay an explicit correction against current evidence. A stale edit remains recorded for review and has no geometry effect.

## Engineering stair endpoint bindings

An endpoint review identifies the IFC flight and its lower or upper end. The inspector lists nearby receiving surfaces, their contact and elevation evidence, and reasons for rejecting a surface. Confirmation binds one surface component, its geometry evidence, and any approved walkable edit revision it depends on. The converter applies the binding before resolving corridors and checks the saved result against the same receiving component in the regenerated connectivity graph.

The workbench records confirmation, application, and diagnostic resolution independently. A current connection to some other exit-rooted network cannot verify the selected receiving surface. An unresolved binding remains an initialization check. Draft export keeps its own Geometry Engine readiness decision.

## Corridor and barrier corrections

Corridor sets use ordered lateral intervals in metres across the source flight. A preview exposes the verified clear bands. Each accepted interval respects the source width, stair side strips, both endpoint approaches, and obstructions in the inclined walking band. Effective obstacle heights are checked in world coordinates, including manual obstacles authored on other levels. The stair output keeps the automatic candidate and the applied engineering edit.

A railing projection clip applies to one railing and one stable level. The mask is bounded by the exported footprint and can remove only portions proven to lie outside the buffered source mesh projection. Rail coverage and continuations outside that mask are preserved. Physical railing diagnostics use the original source mesh inventory even if a clip removes every exported piece.

Regeneration compares findings against the previous comparable generation. The impact report identifies intended outcomes, other findings that cleared, new findings, and edits that became stale. Reports involving legacy edits, selections, or a registered IFC revision record observed changes. Dependencies require acknowledgment before changing or removing an approved walkable area or removing a bound stair endpoint. Dependent edits stay in the project and become inactive if their evidence changes.

Isolated areas on the same source slab use a canonical spatial witness in their issue identity. An exact duplicate or an ambiguous level binding remains inactive. Earlier area edits retain their evidence checks.

### Project-state compatibility

A5.4 stores schema `0.7` in `project_state.a5.json`. On first open it migrates a supported `project_state.json` snapshot and retains the original byte-for-byte. Valid edits keep their geometry and identities. Legacy records without a UID receive a deterministic UID, and missing revision and shape fields default to revision 1 and polygon. Malformed or unsupported edit records appear in the inactive-edit list with their original contents and a reason. The application refuses to load or reset a project with an unsupported top-level version. Reset starts a blank A5 project and leaves the legacy snapshot available for recovery.

Stop both versions and back up the entire runtime directory before downgrading. Run pinned A4 with a separate `VBB_RUNTIME_DIR` and reopen the original IFC or a known pre-A5 snapshot there. A4 uses `project_state.json` and does not enforce a forward schema check. Keep `project_state.a5.json` and its IFC and generation files together for A5 recovery. Downgrade provides no transfer of A5 engineering decisions, so review and re-enter any required decisions in A4. To resume A5, point A5 back at the preserved runtime.

R2 remains a conservative fingerprint policy. A source or dependency change can require an engineer to review and confirm the binding again.

### Engineering limits

- The Geometry Engine v0.3 and the installed-Viswalk export adapter enforce representable geometry. The reviewed contract supplies no pedestrian capacity threshold. The inspector reports geometric corridor width in metres. Capacity and any applicable design requirement need separate engineering review.
- The walking-band checks compare included model geometry against the existing clearance band. Intersections with another included source stair mesh are checked against the receiving flight's inclined plane. The check is limited by available geometry and the simplified walking surface.
- A confirmed obstruction in an automatic corridor stays in the initialization checks while the original automatic output remains available for review. A current, valid Engine result can still permit draft export. Readback and simulation verification remain separate.

### YL-18 acceptance after independent closure

1. Archive the A5 runtime and pin the reviewed commit and the YL-18 IFC hash. Run the initial conversion without engineering edits. Compare the landing ledger, source-to-output mapping, and physical findings with the accepted A4 reference.
2. Review the baseline of 46 preserved landings, 57 source flights, 59 stair objects, 9 supported endpoint corrections, 7 unresolved source endpoints, and 3 physical railing conflicts. Explain every difference with current model evidence. Record draft export eligibility, initialization blockers, and simulation verification separately.
3. Use the workbench for supported corrections. Verify regeneration, persistence, and undo/redo against the current generation. Keep findings open where the available evidence cannot support a correction.
4. Attach the final checklist, manifest, and applicable Engine and readback results to the acceptance record. Record the qualified Viswalk environment and verify initialization and simulation only through their respective checks.
