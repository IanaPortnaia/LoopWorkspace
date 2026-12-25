import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import replay_export as replay
import replay_validation_diagnostics as diagnostics


class ReplayGuardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        lock = self.root / replay.PACKAGE_LOCK
        lock.parent.mkdir(parents=True)
        lock.write_text("{}")
        (self.root / "patches").mkdir()
        (self.root / "fastlane").mkdir()
        (self.root / ".github/workflows").mkdir(parents=True)
        self.data = b"diff --git a/Loop/a.swift b/Loop/a.swift\n--- a/Loop/a.swift\n+++ b/Loop/a.swift\n@@ -1 +1 @@\n-old\n+new\n"
        (self.root / "patches/replay.patch").write_bytes(self.data)
        (self.root / "patches/save_patches_here.md").write_text("patches\n")
        self.config = {"patch": "patches/replay.patch", "patch_sha256": hashlib.sha256(self.data).hexdigest(),
                       "overlay_paths": ["Loop/a.swift"], "upstream_modules": {"Loop": "url"}}
        self.workflow = "sudo xcode-select --switch /Applications/Xcode_26.5.app/Contents/Developer\ngit apply ./patches/*\n"
        for name in replay.WORKFLOWS:
            (self.root / ".github/workflows" / name).write_text(self.workflow)
        (self.root / "fastlane/Fastfile").write_text("lane :build_loop do\n  " + replay.BUILD_HOOK + "\nend\n")

    def result(self, code=0, stdout="", stderr=""):
        return subprocess.CompletedProcess([], code, stdout, stderr)

    def test_reviewed_patch_and_crlf_have_same_identity(self):
        replay.patch_bytes(self.root, self.config)
        (self.root / self.config["patch"]).write_bytes(self.data.replace(b"\n", b"\r\n"))
        replay.patch_bytes(self.root, self.config)

    def test_changed_patch_is_rejected(self):
        (self.root / self.config["patch"]).write_bytes(self.data + b"+extra\n")
        with self.assertRaisesRegex(replay.ValidationError, "reviewed manifest"):
            replay.patch_bytes(self.root, self.config)

    def test_legacy_patch_next_to_new_patch_is_rejected(self):
        (self.root / "patches/old.patch").write_text("old")
        with self.assertRaisesRegex(replay.ValidationError, "Unexpected patch files"):
            replay.patch_bytes(self.root, self.config)

    def test_patch_path_mismatch_is_rejected(self):
        with self.assertRaisesRegex(replay.ValidationError, "Unexpected replay patch paths"):
            replay.patch_bytes(self.root, dict(self.config, overlay_paths=["Loop/b.swift"]))

    def test_escaping_path_is_rejected(self):
        with self.assertRaisesRegex(replay.ValidationError, "escapes workspace"):
            replay.safe_path(self.root, "../outside")

    def test_build_and_validation_follow_same_xcode(self):
        self.assertEqual(replay.verify_build_hook(self.root), "/Applications/Xcode_26.5.app/Contents/Developer")
        for name in replay.WORKFLOWS:
            (self.root / ".github/workflows" / name).write_text(self.workflow.replace("26.5", "27.1"))
        self.assertIn("27.1", replay.xcode_path(self.root))

    def test_conflicting_xcode_versions_are_rejected(self):
        (self.root / ".github/workflows/build_loop_auto.yml").write_text(self.workflow.replace("26.5", "27.1"))
        with self.assertRaisesRegex(replay.ValidationError, "versions differ"):
            replay.xcode_path(self.root)

    def test_missing_workflow_patch_hook_is_rejected(self):
        (self.root / ".github/workflows/build_loop_auto.yml").write_text(self.workflow.splitlines()[0])
        with self.assertRaisesRegex(replay.ValidationError, "patch application hook changed"):
            replay.xcode_path(self.root)

    def test_missing_or_late_release_guard_is_rejected(self):
        for text in ["lane :build_loop do\nend", "lane :build_loop do\n  setup_ci\n  " + replay.BUILD_HOOK]:
            (self.root / "fastlane/Fastfile").write_text(text)
            with self.assertRaisesRegex(replay.ValidationError, "pre-signing"):
                replay.verify_build_hook(self.root)

    def test_partial_patch_fails_without_attempting_apply(self):
        with patch.object(replay, "command", return_value=self.result(1, stderr="conflict")) as cmd:
            with self.assertRaisesRegex(replay.ValidationError, "partially applied"):
                replay.overlay_state(self.root, self.root / "patches/replay.patch")
        self.assertEqual(cmd.call_count, 2)
        self.assertTrue(all("--check" in call.args for call in cmd.call_args_list))

    def test_clean_and_applied_states(self):
        with patch.object(replay, "command", return_value=self.result()):
            self.assertEqual(replay.overlay_state(self.root, Path("a")), "clean")
        with patch.object(replay, "command", side_effect=[self.result(1), self.result()]):
            self.assertEqual(replay.overlay_state(self.root, Path("a")), "applied")

    def test_review_required_when_core_blob_changes(self):
        config = {"upstream_modules": {}, "protected_upstream_blobs": {"Loop/a.swift": "old"}}
        with patch.object(replay, "command", return_value=self.result(stdout="new\n")):
            with self.assertRaisesRegex(replay.ValidationError, "core source changed"):
                replay.verify_upstream(self.root, config)

    def test_wrong_submodule_head_is_rejected(self):
        config = {"upstream_modules": {"Loop": "official"}, "protected_upstream_blobs": {}}
        with patch.object(replay, "command", side_effect=[self.result(stdout=s) for s in ["official", "expected", "wrong"]]):
            with self.assertRaisesRegex(replay.ValidationError, "gitlink"):
                replay.verify_upstream(self.root, config)

    def test_fork_url_is_rejected(self):
        config = {"upstream_modules": {"Loop": "official"}, "protected_upstream_blobs": {}}
        with patch.object(replay, "command", return_value=self.result(stdout="custom-fork")):
            with self.assertRaisesRegex(replay.ValidationError, "upstream"):
                replay.verify_upstream(self.root, config)

    def test_extra_edit_in_same_file_fails_reviewed_diff(self):
        fake = self.data.replace(b"+new", b"+unexpected")
        with patch.object(replay, "command", side_effect=[self.result(), self.result(stdout="a.swift\n"), self.result(stdout=fake.decode())]):
            with self.assertRaisesRegex(replay.ValidationError, "Applied changes differ"):
                replay.verify_diffs(self.root, self.config, "applied")

    def test_canonical_diff_does_not_ignore_changed_context(self):
        shifted = self.data.replace(b"@@ -1 +1 @@", b"@@ -5 +5 @@")
        self.assertEqual(replay.canonical_changes(self.data), replay.canonical_changes(shifted))
        self.assertNotEqual(replay.canonical_changes(self.data), replay.canonical_changes(self.data.replace(b"+new", b"+other")))

    def test_absent_skipped_failed_or_zero_tests_cannot_pass(self):
        good = {"passedTests": 16, "failedTests": 0, "skippedTests": 0}
        replay.assert_test_summary(good, 16)
        for bad in [{}, dict(good, passedTests=0), dict(good, passedTests=15), dict(good, failedTests=1),
                    dict(good, skippedTests=1), dict(good, passedTests=True)]:
            with self.subTest(bad=bad), self.assertRaises(replay.ValidationError):
                replay.assert_test_summary(bad, 16)

    def test_release_cannot_silently_apply_a_missing_overlay(self):
        with patch.object(replay, "manifest", return_value=self.config), \
             patch.object(replay, "patch_bytes", return_value=(Path("a"), b"")), \
             patch.object(replay, "verify_build_hook"), patch.object(replay, "verify_upstream"), \
             patch.object(replay, "overlay_state", return_value="clean"), \
             patch.object(replay, "verify_diffs"), patch.object(replay, "command") as cmd:
            with self.assertRaisesRegex(replay.ValidationError, "did not apply"):
                replay.prepare(self.root, require_applied=True)
            cmd.assert_not_called()

    def test_already_applied_overlay_is_idempotent(self):
        with patch.object(replay, "manifest", return_value=self.config), \
             patch.object(replay, "patch_bytes", return_value=(Path("a"), b"")), \
             patch.object(replay, "verify_build_hook"), patch.object(replay, "verify_upstream"), \
             patch.object(replay, "overlay_state", return_value="applied"), \
             patch.object(replay, "verify_diffs"), patch.object(replay, "command") as cmd:
            replay.prepare(self.root, apply=True)
            cmd.assert_not_called()

    def test_non_macos_cannot_claim_xcode_validation(self):
        with patch.object(replay.sys, "platform", "win32"):
            with self.assertRaisesRegex(replay.ValidationError, "macOS runner"):
                replay.validate(self.root)

    def test_real_manifest_and_build_hooks_are_current(self):
        config = replay.manifest(replay.ROOT)
        replay.patch_bytes(replay.ROOT, config)
        replay.verify_build_hook(replay.ROOT)

    def test_real_validation_runner_matches_upstream_build_runners(self):
        def runner(filename, job):
            source = (replay.ROOT / ".github/workflows" / filename).read_text(encoding="utf-8")
            block = re.search(r"(?ms)^  " + re.escape(job) + r":\n(.*?)(?=^  [\w-]+:|\Z)", source)
            self.assertIsNotNone(block, f"Missing workflow job: {filename}/{job}")
            labels = re.findall(r"(?m)^    runs-on: (.+)$", block.group(1))
            self.assertEqual(len(labels), 1, f"Review runner configuration: {filename}/{job}")
            return labels[0]

        validation = runner("validate_replay_export.yml", "validate")
        for name in replay.WORKFLOWS:
            self.assertEqual(validation, runner(name, "build"), f"Validation runner differs from {name}")

    def test_real_dosing_test_overlay_preserves_upstream_timeouts(self):
        config = replay.manifest(replay.ROOT)
        _, data = replay.patch_bytes(replay.ROOT, config)
        blocks = re.split(rb"(?=^diff --git )", data, flags=re.MULTILINE)
        selected = [b for b in blocks if b.startswith(
            b"diff --git a/Loop/LoopTests/Managers/LoopDataManagerDosingTests.swift ")]
        self.assertEqual(len(selected), 1)
        changes = [line for line in selected[0].splitlines()
                   if line.startswith((b"+", b"-")) and not line.startswith((b"+++", b"---"))]
        self.assertEqual(changes, [
            b"+            XCTAssertNotNil(dosingDecisionStore.dosingDecisions[0].replayPredictionEffects)",
            b"+            XCTAssertNotNil(dosingDecisionStore.dosingDecisions[0].replayPredictionEffects?.prediction)",
        ])

    def test_real_dose_selectors_name_classes_not_the_source_file(self):
        replay.verify_dose_test_selectors(replay.ROOT)

    def test_missing_dose_test_class_fails_before_xcode(self):
        source = self.root / "LoopKit/LoopKitTests/DoseMathTests.swift"
        source.parent.mkdir(parents=True)
        source.write_text("class RecommendTempBasalTests: XCTestCase {}\n")
        with self.assertRaisesRegex(replay.ValidationError, "RecommendBolusTests"):
            replay.verify_dose_test_selectors(self.root)

    def test_simulator_signing_preserves_entitlements_without_distribution_identity(self):
        args = replay.simulator_build_options("simulator-id", self.root)
        self.assertEqual(args[args.index("-destination") + 1], "platform=iOS Simulator,id=simulator-id")
        for required in ("CODE_SIGNING_ALLOWED=YES", "CODE_SIGN_IDENTITY=-", "CODE_SIGN_STYLE=Manual",
                         "DEVELOPMENT_TEAM=", "PROVISIONING_PROFILE_SPECIFIER=", "PROVISIONING_PROFILE="):
            self.assertIn(required, args)
        self.assertNotIn("CODE_SIGNING_ALLOWED=NO", args)
        self.assertFalse(any(arg.startswith("CODE_SIGN_ENTITLEMENTS=") for arg in args))
        self.assertNotIn("-allowProvisioningUpdates", args)

    def simulator_inventory(self):
        return {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-27-0": [
            {"name": "iPhone 18 Pro", "isAvailable": True,
             "deviceTypeIdentifier": "com.apple.CoreSimulator.SimDeviceType.iPhone-18-Pro"}]}}

    def test_simulator_template_requires_available_ios_iphone_with_type(self):
        inventory = self.simulator_inventory()
        runtime, device_type = replay.simulator_template(inventory)
        self.assertTrue(runtime.endswith("iOS-27-0"))
        self.assertTrue(device_type.endswith("iPhone-18-Pro"))
        device = inventory["devices"][runtime][0]
        for field, value in [("isAvailable", False), ("name", "iPad"), ("deviceTypeIdentifier", "")]:
            invalid = {"devices": {runtime: [dict(device, **{field: value})]}}
            with self.subTest(field=field), self.assertRaises(replay.ValidationError):
                replay.simulator_template(invalid)
        with self.assertRaises(replay.ValidationError):
            replay.simulator_template({"devices": {"non-ios-runtime": [device]}})

    def test_owned_simulator_is_booted_and_cleaned_even_after_test_failure(self):
        device_id = "D8FA6D74-9CA6-4DC3-AB5E-2B26F8815A34"
        with patch.object(replay, "command", side_effect=[
                self.result(stdout=json.dumps(self.simulator_inventory())), self.result(stdout=device_id)]), \
             patch.object(replay.subprocess, "run", return_value=self.result()) as run:
            with self.assertRaisesRegex(replay.ValidationError, "test failure"):
                with replay.validation_simulator(self.root, self.root) as selected:
                    self.assertEqual(selected, device_id)
                    run.assert_not_called()
                    replay.boot_simulator(self.root, self.root, selected)
                    raise replay.ValidationError("test failure")
        self.assertEqual([call.args[0][2] for call in run.call_args_list], ["bootstatus", "shutdown", "delete"])
        self.assertTrue(all(device_id in call.args[0] for call in run.call_args_list))
        self.assertFalse((self.root / "validation.json").exists())

    def test_simulator_boot_failure_does_not_run_tests(self):
        device_id = "D8FA6D74-9CA6-4DC3-AB5E-2B26F8815A34"
        with patch.object(replay, "command", side_effect=[
                self.result(stdout=json.dumps(self.simulator_inventory())), self.result(stdout=device_id)]), \
             patch.object(replay.subprocess, "run", side_effect=[self.result(1), self.result(), self.result()]):
            with self.assertRaisesRegex(replay.ValidationError, "boot failed"):
                with replay.validation_simulator(self.root, self.root) as selected:
                    replay.boot_simulator(self.root, self.root, selected)
                    self.fail("Tests must not run after boot failure")

    def test_native_session_failure_cannot_create_validation_receipt(self):
        with patch.object(replay, "run_xcode", side_effect=replay.ValidationError("runner timeout")), \
             patch.object(replay, "command") as cmd:
            with self.assertRaisesRegex(replay.ValidationError, "runner timeout"):
                replay.validate_suites(self.root, self.config, "Xcode", "simulator", self.root)
        cmd.assert_not_called()
        self.assertFalse((self.root / "validation.json").exists())

    def progress(self):
        return [json.loads(line) for line in (self.root / "progress.jsonl").read_text().splitlines()]

    def test_stalled_subprocess_is_stopped_and_preserves_partial_output(self):
        args = [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(60)"]
        with patch.dict(replay.XCODE_MINUTES, {"export": 2 / 60}):
            with self.assertRaises(subprocess.TimeoutExpired):
                replay.run_xcode(self.root, args, self.root, "export", save_tail=True)
        self.assertIn("started", (self.root / "export.log").read_text())
        self.assertEqual([(e["stage"], e["status"]) for e in self.progress()],
                         [("export", "started"), ("export", "timed_out")])
        self.assertFalse((self.root / "validation.json").exists())

    def test_xcode_failure_stores_only_bounded_tail_and_stops(self):
        args = [sys.executable, "-c", "import sys; print('x' * 200000); print('end'); sys.exit(65)"]
        with self.assertRaisesRegex(replay.ValidationError, "dose-math.*65"):
            replay.run_xcode(self.root, args, self.root, "dose-math", save_tail=True)
        tail = (self.root / "dose-math.log").read_bytes()
        self.assertEqual(len(tail), 128 * 1024)
        self.assertTrue(tail.rstrip().endswith(b"end"))
        self.assertEqual(self.progress()[-1]["status"], "failed")

    def test_no_xcode_log_copy_by_default_in_release_lane(self):
        replay.run_xcode(self.root, [sys.executable, "-c", "pass"], self.root, "simulator-build")
        self.assertFalse((self.root / "simulator-build.log").exists())
        self.assertEqual(self.progress()[-1]["status"], "passed")

    def suite_results(self):
        return [self.result(stdout=json.dumps({"passedTests": count, "failedTests": 0, "skippedTests": 0}))
                for count in (2, 57, 1, 16)]

    def fake_xcode(self, root, args, result_dir, stage, *, save_tail):
        if args[1] == "build-for-testing":
            products = Path(args[args.index("-derivedDataPath") + 1]) / "Build/Products"
            products.mkdir(parents=True, exist_ok=True)
            (products / (args[args.index("-scheme") + 1] + ".xctestrun")).touch()

    def mock_compiled_tests(self):
        plans = {replay.EXPORT_SCHEME: "Export.xctestrun", replay.CORE_SCHEME: "Core.xctestrun"}
        self.enterContext(patch.object(replay, "compile_suites", return_value=plans))
        self.enterContext(patch.object(replay, "boot_simulator"))

    def test_hung_summary_stops_after_prior_suite_and_preserves_evidence(self):
        self.mock_compiled_tests()
        with patch.object(replay, "run_xcode") as xcode, patch.object(
                replay, "command", side_effect=[self.suite_results()[0], subprocess.TimeoutExpired("xcresulttool", 90)]) as cmd:
            with self.assertRaises(subprocess.TimeoutExpired):
                replay.validate_suites(self.root, self.config, "Xcode", "sim", self.root)
        self.assertEqual(xcode.call_count, 2)
        self.assertEqual(cmd.call_args.kwargs["timeout"], 90)
        self.assertEqual(self.progress()[-1]["stage"], "dose-math-summary")
        self.assertEqual(self.progress()[-1]["status"], "timed_out")
        self.assertTrue((self.root / "export-summary.json").exists())
        self.assertFalse((self.root / "validation.json").exists())

    def test_invalid_summary_is_recorded_but_not_accepted(self):
        self.mock_compiled_tests()
        for raw in ("not json", "null", '{"passedTests": 1, "failedTests": 0, "skippedTests": 0}'):
            with self.subTest(raw=raw), patch.object(replay, "run_xcode") as xcode, patch.object(
                    replay, "command", return_value=self.result(stdout=raw)):
                with self.assertRaises((ValueError, replay.ValidationError)):
                    replay.validate_suites(self.root, self.config, "Xcode", "sim", self.root)
                self.assertEqual(xcode.call_count, 1)
                self.assertEqual((self.root / "export-summary.json").read_text(), raw)
                self.assertEqual(self.progress()[-1]["status"], "failed")
                self.assertFalse((self.root / "validation.json").exists())

    def test_failed_simulator_build_before_boot_never_creates_receipt(self):
        def fail_build(*args, **kwargs):
            if args[3] == "simulator-build":
                raise subprocess.TimeoutExpired("xcodebuild", 720)
            self.fake_xcode(*args, **kwargs)

        with patch.object(replay, "boot_simulator") as boot, patch.object(
                replay, "run_xcode", side_effect=fail_build):
            with self.assertRaises(subprocess.TimeoutExpired):
                replay.validate_suites(self.root, self.config, "Xcode", "sim", self.root)
        boot.assert_not_called()
        self.assertFalse((self.root / "validation.json").exists())

    def test_missing_stale_or_ambiguous_test_plan_prevents_boot(self):
        products = self.root / "DerivedData/Build/Products"
        products.mkdir(parents=True)
        (products / "stale.xctestrun").touch()

        def ambiguous(*args, **kwargs):
            self.fake_xcode(*args, **kwargs)
            if args[1][1] == "build-for-testing":
                (products / "extra.xctestrun").touch()

        for action in (None, ambiguous):
            with patch.object(replay, "boot_simulator") as boot, patch.object(replay, "run_xcode", side_effect=action):
                with self.assertRaisesRegex(replay.ValidationError, "one new xctestrun"):
                    replay.validate_suites(self.root, self.config, "Xcode", "sim", self.root)
                boot.assert_not_called()
        self.assertFalse((self.root / "validation.json").exists())

    def test_modified_package_lock_prevents_testing(self):
        def change_lock(*args, **kwargs):
            self.fake_xcode(*args, **kwargs)
            (self.root / replay.PACKAGE_LOCK).write_text("different")

        with patch.object(replay, "boot_simulator") as boot, patch.object(
                replay, "run_xcode", side_effect=change_lock):
            with self.assertRaisesRegex(replay.ValidationError, "Package.resolved changed"):
                replay.validate_suites(self.root, self.config, "Xcode", "sim", self.root)
            boot.assert_not_called()

    def test_release_cannot_compare_stock(self):
        with self.assertRaisesRegex(replay.ValidationError, "only available in standalone"):
            replay.validate(self.root, build=True, compare_stock=True)

    def test_stock_overlay_failure_blocks_patched_build_and_boot(self):
        with patch.object(replay, "run_xcode", side_effect=self.fake_xcode) as xcode, \
             patch.object(replay, "boot_simulator") as boot, \
             patch.object(replay, "prepare", side_effect=replay.ValidationError("unclean")) as prepare:
            with self.assertRaisesRegex(replay.ValidationError, "unclean"):
                replay.validate_suites(self.root, self.config, "Xcode", "sim", self.root, compare_stock=True)
        self.assertEqual([c.args[3] for c in xcode.call_args_list], ["packages", "stock-export-build"])
        prepare.assert_called_once_with(self.root, apply=True, require_clean=True)
        boot.assert_not_called()
        self.assertFalse((self.root / "validation.json").exists())

    def test_all_suites_and_simulator_build_required_for_complete_receipt(self):
        stages = []

        def stage(*args, **kwargs):
            stages.append(args[3])
            self.fake_xcode(*args, **kwargs)

        with patch.object(replay, "command", side_effect=self.suite_results() + [self.result(stdout="head")]), \
             patch.object(replay, "prepare", return_value=self.config) as prepare, \
             patch.object(replay, "boot_simulator", side_effect=lambda *args: stages.append("boot")), \
             patch.object(replay, "run_xcode", side_effect=stage) as xcode:
            replay.validate_suites(self.root, self.config, "Xcode", "sim", self.root, save_tail=True, compare_stock=True)
        self.assertEqual(stages, ["packages", "stock-export-build", "export-build", "core-build",
                                  "simulator-build", "boot", "export", "dose-math", "persistence", "loop-dosing"])
        prepare.assert_called_once_with(self.root, apply=True, require_clean=True)
        commands = [c.args[1] for c in xcode.call_args_list]
        self.assertEqual([a.replace("StockDerivedData", "DerivedData") for a in commands[1]], commands[2])
        self.assertNotEqual(commands[1], commands[2])
        for args, scheme in zip(commands[5:], [replay.EXPORT_SCHEME] + [replay.CORE_SCHEME] * 3):
            self.assertEqual(args[1:3], ["test-without-building", "-xctestrun"])
            self.assertEqual(Path(args[3]), self.root / "DerivedData/Build/Products" / (scheme + ".xctestrun"))
            self.assertIn("platform=iOS Simulator,id=sim", args)
            self.assertNotIn("-workspace", args)
            self.assertTrue(any(a.startswith("-only-testing:") for a in args))
        self.assertTrue(all(call.kwargs["save_tail"] for call in xcode.call_args_list))
        receipt = json.loads((self.root / "validation.json").read_text())
        self.assertEqual(sum(s["passedTests"] for s in receipt["suites"].values()), 76)
        self.assertEqual(receipt["workspace_commit"], "head")
        self.assertTrue(receipt["simulator_build_passed"])
        self.assertTrue(receipt["stock_export_compiled"])
        self.assertFalse(receipt["distribution_signing"])

    def test_live_progress_does_not_read_environment_or_move_log_offset(self):
        data = b"SwiftCompile normal arm64 Replay.swift\n    SECRET=test\n"
        with tempfile.TemporaryFile() as log:
            log.write(data)
            log.flush()
            log.seek(2)
            with patch.object(replay.os, "pread", create=True, return_value=data):
                self.assertEqual(replay.log_progress(log), {"log_bytes": len(data),
                                 "activity": "SwiftCompile normal arm64 Replay.swift"})
            self.assertEqual(log.tell(), 2)

    def test_progress_upload_precedes_diagnostics_and_fits_job_budget(self):
        source = (replay.ROOT / ".github/workflows/validate_replay_export.yml").read_text()
        job = source.split("\n  validate:\n", 1)[1]
        upload = job.index("name: replay-progress")
        self.assertLess(job.index("Scripts/replay_export.py validate"), upload)
        self.assertLess(upload, job.index("Scripts/replay_validation_diagnostics.py artifacts"))
        self.assertIn("if: always()", job[job.index("Save progress"):upload])
        self.assertIn("progress.jsonl", job[upload:])
        limits = [int(s) for s in re.findall(r"(?m)^ +timeout-minutes: (\d+)$", job)]
        self.assertLess(sum(limits[1:]), limits[0])
        self.assertLess(sum(replay.XCODE_MINUTES.values()), max(limits[1:]))

    def test_diagnostics_record_failure_without_fabricating_success(self):
        output = self.root / "diagnostic.json"
        with patch.object(diagnostics.subprocess, "run", return_value=self.result(65, stderr="timeout")):
            diagnostics.capture(["xcrun", "xcresulttool"], output)
        self.assertEqual(json.loads(output.read_text())["returncode"], 65)
        with patch.object(diagnostics.subprocess, "run", side_effect=subprocess.TimeoutExpired("xcrun", 90)):
            diagnostics.capture(["xcrun"], output)
        self.assertIn("error", json.loads(output.read_text()))
        self.assertFalse((self.root / "validation.json").exists())


if __name__ == "__main__":
    unittest.main()
