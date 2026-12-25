# Sync-Friendly Replay Export

## Normal Updates

Merge the initial integration PR using **Create a merge commit**, not squash or
rebase. This preserves the upstream v3.14.8 ancestry so future fork syncs do not
try to merge the same upstream history again.

After this integration is merged, use the fork's **main** branch:

1. Use GitHub's **Sync fork / Update branch**, preserving local commits. Never
   choose a discard/reset option that removes the customization commits.
2. Let **Validate Replay Export** finish successfully for the updated commit.
3. Run **Build Loop** from **main**. Upstream now combines manual and scheduled
   builds in this workflow; the old **Phasing Out** workflow is not the normal
   entry point. The build retains the customization and mandatory validation gate.
4. After installing a new app, check that Schema 7 captures, source settings,
   carb statuses and prediction components continue to arrive in Nightscout.

Do not keep building the old `replay-export-schema6-local` branch: it is retained
as the pre-update reference, but does not receive updates when main is synced.
No changes to pump settings or the installed app are made by this integration.

Ordinary compatible updates need no recurring manual merges of three forked
submodules. This is not a promise that every future upstream release can update
without review. A patch conflict, changed protected algorithm file, changed build
hook, missing Xcode or failed/skipped tests deliberately stops the build. Do not
disable the guard or build without the export to bypass such a failure.

## Layout

- Workspace submodule URLs and gitlinks follow the official upstream release.
- `patches/replay-export-schema7.patch` contains the existing, source-merged
  diagnostic export and upload-size fix. Upstream's existing Customize Loop step
  applies it in both manual and automatic workflows.
- `replay-export/manifest.json` records the reviewed patch digest, allowed paths,
  protected upstream core-file blob IDs and the previous working workspace.
- `Scripts/replay_export.py` validates the overlay, upstream checkouts, build
  hooks and selected Xcode, and runs simulator regression tests without
  distribution credentials.
- One line at the start of `fastlane/Fastfile`'s `build_loop` lane runs mandatory
  validation before the lane's signing, App Store lookup and archive operations.
- `.github/workflows/validate_replay_export.yml` runs without distribution
  credentials on pull requests, pushes to main and manual validation dispatch.
- The obsolete Schema 5 patch is kept outside the active patch directory under
  `replay-export/archive/`. It is never applied on top of Schema 7.

The two build workflows share a single-Mac release sequence (see below).
Their Xcode path is read by validation, not copied into a separate pinned version.
Both must select the same Xcode. The original integration used Xcode 26.5;
the reviewed v3.14.13 update selects Xcode 27.1 on `xcode-27`. Standalone native
validation uses the same runner label. Guard tests reject runner-label drift.

## Single-Mac builds (3.14.15)

The normal Build Loop and legacy Phasing Out entry points retain their original
triggers. Linux checks access, handles optional sync and pins the run SHA (or
the local target commit after syncing new commits). Only a due build checks
private Match-Secrets storage and requests one Mac. The checkout must match the
pinned SHA. A re-run that performs another upstream sync may select a new SHA.

On that Mac the build verifies the workspace, applies and verifies the Schema 7
patch, installs dependencies and validates Fastlane secrets and certificates.
The same scripts are used by standalone maintenance. A read-only Match error
for an absent or expired identity may proceed to certificate setup. Other
validation errors stop the build. A fresh certificate status is mandatory;
a failed Match operation alone never enables revocation. Keep FORCE_NUKE_CERTS
off unless deliberately replacing distribution credentials for the entire team.
The existing ENABLE_NUKE_CERTS policy still governs required renewal.

Preflight uses a separate, non-default temporary keychain. Cleanup is required
before the unchanged Fastlane build lane, which runs the native tests and
simulator build before distribution signing and archiving. There is no fallback
or automatic retry. TestFlight upload depends on a successful archive.

Before merging a workflow change, run Validate Replay Export on the exact
branch (enable it first if disabled). Check all four suite summaries and the
simulator build receipt. This does not test Apple credentials or release upload:
the first separately authorized release is the end-to-end signing check.
Do not use a signed build as a substitute for standalone validation.

## v3.14.13 Compatibility Maintenance

Upstream Loop commit `691afb313b34fa40bc13b2aff26db6cc3f9721c5` increased ten
dosing-test timeouts from one to ten seconds. The previous replay patch tried
to increase those same one-second waits to five seconds, so applying it to the
updated source failed before compilation. The obsolete timeout hunks are now
removed. The two replay-persistence assertions remain, and upstream's ten-second
timeouts are preserved unchanged.

The patch has been regenerated against the v3.14.13 submodule pins. All eight
protected core-file blob IDs and the production export changes are unchanged.
No dose-math, delivery, profile, or safety behavior is modified by this repair.
The manifest retains the historical tested v3.14.8 baseline and separately
records the newly reviewed upstream target. Only a successful native workflow
receipt for this revision establishes validation of the new target; static
patch checks alone do not authorize a release build.

The first native run on this target (48765497768) applied the patch and reported
all 76 selected tests passing, but Xcode failed the Loop test session with
"The test runner timed out while preparing to run tests." The final standalone
simulator build was not reached. Earlier simulator service-hub connection errors
were also logged; they do not establish the timeout's root cause. This run is
failed validation, not a successful receipt.

Validation now creates and boots its own disposable simulator using an installed
iPhone runtime/type instead of reusing a runner-provided device. Cleanup touches
only that created UUID. No test timeout, assertion, selector, or failure gate is
relaxed. Result summaries and diagnostic logs are exported even after failure.
The optional manual workflow input `diagnostic_run_id` also retrieves an earlier
run's bundles for diagnosis on macOS, with those artifacts kept separate from
current-run receipts. This is runner isolation and observability, not a proven
fix for the timeout until native validation succeeds.

## Diagnosing a stalled native run

The 2026-12-24 validation of PR #7 (51513971106) acquired a Mac but hit
the two-hour job limit during validation. No native bundle was published.
Neither a particular hung suite nor an assertion failure could be identified.

The standalone workflow now uploads `replay-progress` **before** attempting
full diagnostics. Read `progress.jsonl` in order: the Xcode command and
summary check are separate stages. A command exit alone does not establish
test coverage. Look for a passed simulator build, each suite's `verified`
count and its summary JSON. Every 30 seconds the standalone validator reports
the Xcode log size and latest recognized activity if available. Events include
load averages, logical CPU count and free disk space on macOS. The standalone
validator saves the last 128 KiB of each Xcode command's output on exit.
The release lane does not create these log copies.

Run 51728553008 reached the old combined export command after boot, then
timed out. That command included compilation, so the timeout alone did not
establish that a test started. Now validation creates a fresh device but
defers explicit boot until package resolution, both test compilations and
the Loop simulator app build have succeeded. Each test scheme must produce
one fresh xctestrun in the patched build directory. All four selections run
with test-without-building, the same simulator UUID and parallel tests off.
The minimum passed counts remain 2 export, 57 dose math, 1 persistence and
16 Loop dosing. Skips, failures and missing summaries still fail validation.

A plain manual dispatch (`validate --compare-stock`) also compiles the export
scheme on clean upstream submodules before applying and verifying the patch.
It uses the same Mac, Xcode, locked packages, simulator and scheme with
separate DerivedData. The stock plan is never executed. This compares the
Swift overlay, not stock release CI or device behavior. A stall in the stock
build precedes patch application. A slowdown only after patching warrants
checking the specific compile activity, not inferring causation from one
timing pair: the second build can benefit from warmed caches. A stall after
boot is no longer confounded with the cold workspace build. Only standalone
validation can request this comparison; release still requires a fully
applied overlay at entry.

Command limits in minutes: packages 12, stock and patched export builds 25
each, core build 20, app build 12, export tests 8, dose math 12, persistence 6,
Loop dosing 12. Decoding each summary is capped at 90 seconds. Timeouts fail
the run without retries or a success receipt. These limits do not change
XCTest waits. The standalone step has a 155-minute limit inside a 205-minute job that
also budgets for checkout, optional prior-run analysis, cleanup and uploads.
Runner loss can still prevent artifact publication. The existing
`replay-validation` artifact remains the source for full bundle diagnosis.
Partial progress never substitutes for the matching `validation.json`.

## Separate runtime concern: capture latency

On the v3.14.15 baseline, LoopDataManager.loop calls update(for: .loop)
before enactRecommendedAutomaticDose and finishLoop. When a new prediction
is needed, the overlay adds normalized dose and carb status reads followed
by an unbounded updateGroup wait **before** the recommendation calculation.
An error callback leaves the group, but a delayed or missing callback could
delay the decision. The export unit tests use constructed decisions, not this
live path. Compilation timings cannot validate runtime behavior.

Treat isolation as separate work. Prefer taking immutable inputs already
available to the decision and enriching a separate export asynchronously
without delaying enactment or core persistence. Bind the snapshot and any
optional enrichment to that decision's identifier and cutoff. Mark unavailable
inputs explicitly rather than substituting later records. Do not just shorten
the wait: the current callbacks mutate shared manager properties and could
write stale data into a later cycle. Before changing the overlay, test delayed,
missing, failed, and out-of-order completions and compare recommendations,
enactment order, core storage and export provenance with unmodified Loop.

## Local Checks

```sh
python3 -m unittest discover -s Scripts/tests -v
python3 Scripts/replay_export.py check
python3 Scripts/replay_export.py apply
python3 Scripts/replay_export.py verify-applied
```

`apply` is idempotent only for the fully reviewed overlay. A partially applied
patch or unrelated tracked changes in the three affected submodules is an error.
It does not reset or clean the checkout.

On the GitHub macOS runner, after selecting the reported Xcode:

```sh
python3 Scripts/replay_export.py xcode-path
python3 Scripts/replay_export.py validate
```

`validate-build` additionally requires that the standard build workflow has
already applied the overlay. It refuses to silently repair a missing Customize
Loop step. Successful Xcode validation produces a simulator-build/test receipt
under `artifacts/replay-validation-*/validation.json`. Validation uses ad-hoc
simulator signing (identity `-`, no team or provisioning profile) to preserve
Siri/HealthKit entitlements in the test host. It does not use an Apple signing
certificate or upload a build. This receipt describes engineering tests, not
clinical validation or successful device installation.

## Review After an Incompatible Update

Inspect the upstream change and merge the diagnostic additions against the new
source. Review the resulting diff before replacing the patch and manifest.
Protected baseline hashes must never be automatically refreshed merely to turn
the check green. Re-run persistence, export, dose-math, selected Loop dosing
tests and a simulator app build. Revalidate sandbox source assumptions if core
prediction or dosing mechanisms changed.

The prior known-working workspace is
`2737c4d1d944ccf0bea14ec723918680e0b94a8a`; its existing branch is not deleted.
The first integration targets upstream v3.14.8. The overlay was generated from
clean three-way merges of the old custom Loop, LoopKit and NightscoutService
sources onto the submodule revisions selected by that release. No new dosing
algorithm or treatment-setting changes are part of the overlay migration.
