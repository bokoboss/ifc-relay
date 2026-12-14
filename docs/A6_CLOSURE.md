# A6.7 qualification review · 14 December 2026

**Recommendation — accept the limited supervised pilot evidence for Viswalk 2025 SP15.** Keep [PR #21](https://github.com/bokoboss/ifc-relay/pull/21) in draft for independent review. No Q5 engineering acceptance, general simulation readiness, calibration, capacity or evacuation claim follows from these tests.

## Results by tested input

All four passed Geometry Engine validation (Q1), including cases with warnings. Q2 required build, saved topology, adapter and independent readback, and visible GUI opening recorded by window title and process. This records opening without implying human sign-off. Q3 required an advancing step on the unchanged export and log review. Q4 required observed arrival on a separate route test copy.

| Input | Q2 draft and readback | Q3 original export | Q4 ambulatory observation |
| --- | --- | --- | --- |
| Small architectural IFC2x3 | Pass | Advanced 0.1 s | Same floor, arrived at 3.2 s |
| Multi-storey architectural IFC4 | Pass | Advanced 0.1 s | Two flights via landing, arrived upstairs at 10.2 s |
| Structural IFC4 | Pass | Advanced 0.1 s with zero demand | Untested, no doors or stairs and 14 isolated zones |
| Large IFC2x3 | Pass | Aborted | Blocked |

These are four draft exports, three initializations and two individual routes. The multi-storey model still has 1,450 geometry warnings, including ten stair-end offsets. Arrival on one path leaves the other paths and warnings open for engineering review.

## Evidence and limits

The [qualification snapshot](https://github.com/bokoboss/ifc-relay/commit/b09113de44685d3193b3888e1aef53affef0b8a6) passed [remote regression](https://github.com/bokoboss/ifc-relay/actions/runs/49229781703). Three exports used that snapshot. The large case reuses the A6.4.2 records. All 96 entries in the private register matched byte lengths and SHA-256. The closure changes affect migration and messaging only. No licensed tests were repeated. CI covers synthetic, static and browser checks. Two prior Windows screenshot differences also appeared on the earlier control.

For both routes the original export and the distinct saved test copy each matched their own before/after SHA-256. XML comparison preserved the original geometry and pedestrian definitions. Each copy added origin and destination areas and one static route, and shortened the period to 90 s. At seed 42 and 10 steps/s, COM placed one type 100 pedestrian at 0.1 s. Each trace showed one arrival, one removal and zero remaining. The multi-storey trace climbed to a 1.9 m landing and then to 3.8 m.

Each movement log contained one routing warning and no errors. The static decision lacked an ordinary pedestrian input. Viswalk explicitly included COM placement as applicable. Only that injection path was exercised. Neither original export was tested for movement. File identities, traces, source mappings and logs stay private.

## Open limits and upgrade action

- **Large model** — the measured rail fit removed the targeted overlap while retaining the rails. Nine missing-ground errors remain across seven source ends on six flights. Four lack receiving geometry, two remain unresolved and one has a physical conflict. Verify source surfaces and clearances before changing endpoints.
- **Accessibility** — four separate model 301 warnings concern short stair runs and the inherited wheelchair model. No accessible route was qualified. Study-specific routing requires engineering review.
- **2026 SP10** — explicit COM startup crashed before template load. Cause and entitlement remain unresolved. Investigate startup separately. Registration, fallback and historical tests cannot establish installed service-pack compatibility.
- **History** — the corrected A5.5 manifest and edit history were unavailable. The comparison used the verified 641-obstacle no-edit baseline. Parity with the edited 642-obstacle export is unknown.
- **Diagnostics** — the local CLI binds artifacts by hash. Log freshness and association require operator verification. In-app import and feedback remain incomplete.
- **Existing projects** — A6.4.1 changed stair export geometry. The converter version now marks older drafts stale and their successful builds historical. Preserve the prior project, regenerate the semantic draft, review edits, validate and rebuild before use. No automatic geometry repair is applied during migration.

See the [qualification protocol](A6_QUALIFICATION.md) for stage definitions and local evidence handling.
