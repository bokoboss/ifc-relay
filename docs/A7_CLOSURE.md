# A7 practical acceptance · 15 December 2026

**Recommend supervised internal pilot only, subject to green final CI and independent review.** Keep [PR #22](https://github.com/bokoboss/ifc-relay/pull/22) draft. [A6 qualification](A6_CLOSURE.md) remains unchanged. Follow the [operator checklist](A7_WORKFLOW.md#supervised-operation-and-upgrade).

## Evidence and scope

Reviewed changes from A6 `01ed6b8` through A7.1 `dee9763` and `e3b4d8b`, and A7.2 `f46b1ff`. The A7.3 fixes in `7bb94cc` address two reproduced failures. A tab could validate while export owned the build record. Downloads could return HTTP 200 after replacement of the INPX, manifest or validation file had already invalidated diagnostics. Validation now shares the export lock. Downloads of digest-bound builds check the same artifact identities as diagnostics. Both failures now return 409. Legacy outputs without a stored digest retain the earlier access rules. Geometry, gate policy and approval requirements are unchanged.

## Windows measurements

One observation per client and IFC2x3 input on a 16 GB machine. Cold measures selection through first usable core 3D view in an empty project. Warm repeats the same view with cached core geometry. Neither includes application startup or a forced OS cache flush. Background review meshes may finish later. Preparation and validation run from the UI. Both clients found and inspected a source slab, prepared both models and passed validation with warnings.

| Client and input | Cold s | Warm s | Prepare s | Validate s | UI timer p95 / max ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Chromium, 6.75 MB | 7.34 | 1.13 | 4.73 | 2.81 | 56 / 222 |
| Chromium, 26.89 MB | 9.65 | 1.97 | 17.41 | 2.88 | 62 / 227 |
| Desktop WebView2, 6.75 MB | 4.36 | 0.62 | 3.69 | 2.55 | 59 / 171 |
| Desktop WebView2, 26.89 MB | 18.29 | 1.24 | 13.23 | 2.62 | 60 / 448 |

Desktop IFC workers peaked at **132 and 510 MiB** respectively, including semantic workers at 107 and 233 MiB. These are individual Windows peak working sets sampled via pywin32. The built-in counter returned null. Aggregate RAM and browser peaks were unavailable. UI figures are observed intervals for a 50 ms JavaScript timer. The larger Desktop run overlapped licensed work. Browser rendering used software WebGL. Desktop file choices were automated. These figures characterize the two cases only. No performance changes were justified.

## One licensed smoke and separate diagnostic replay

The large Web project used default selection. The build API rechecked the gate and exported 26 levels, 48 areas, 551 obstacles and **zero vertical connections**. Stair review and connectivity checks remained open. The adapter took 121.71 s. Saved topology, COM readback and byte comparison of the download passed. A fresh copy visibly opened in 2025 SP15 and advanced 0.1 s. The original and copy retained their hashes. No fresh error log appeared. An empty submission returned 415 and no report was stored. The app left Q2–Q4 unassessed.

The A6 export of the same source used 70 explicit inclusions, 641 obstacles and 59 vertical connections. Its nine missing-ground errors remain open. This smoke exercised no stair movement and provides no evidence of repair. No route test, accessibility, evacuation, Q5 or other release qualification was attempted.

Separately, the Desktop bridge replayed two original A6 logs against verified copies of their own matching artifacts. All 14 findings and seven grouped endpoints matched. Reload, duplicate submission rejection and historical hiding passed. Live import of a newly generated error log remains unobserved. No archived log was attached to the new export.

## Recovery and remaining risks

- Desktop reopened the Web build and saved a byte-identical INPX. Snapshot restore produced a separate historical copy. The old token failed and reopening the original retained its evidence. Native restart and switching between validated projects passed. One project creation attempt returned a generic error and one automated close during restore left the harness running. An idle restart, two switches and shutdown succeeded. Wait for background jobs before closing or switching.
- Synthetic tests cover legacy Default migration, future schema protection, converter staleness, edit retention, corrupted backups, isolation, busy requests, stale tabs, local API checks and private diagnostics. Existing Windows environments were used. Fresh installation and in-place upgrade of an operator library were not attempted.
- Windows regression in UTF-8 mode passed 468 tests with 63 opt-in browser tests skipped. The default CP874 run failed one test reading a UTF-8 performance log. Both focused A7 Chromium tests and all three static checks passed. Consult the PR for final commit checks and independent review. Private artifacts remain local.
