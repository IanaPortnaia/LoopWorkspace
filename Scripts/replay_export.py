#!/usr/bin/env python3
"""Fail-closed Schema 7 overlay and simulator validation for upstream syncs."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
BUILD_HOOK = 'sh("python3", "#{GITHUB_WORKSPACE}/Scripts/replay_export.py", "validate-build")'
WORKFLOWS = ("build_loop.yml", "build_loop_auto.yml")
DOSE_MATH_CLASSES = ("RecommendTempBasalTests", "RecommendBolusTests")
# Command budgets, not XCTest timeouts. No failed session is retried.
XCODE_MINUTES = {
    "packages": 12, "stock-export-build": 25, "export-build": 25,
    "core-build": 20, "simulator-build": 12,
    "export": 8, "dose-math": 12, "persistence": 6, "loop-dosing": 12,
}
EXPORT_SCHEME = "NightscoutReplayValidation"
CORE_SCHEME = "ReplayCoreRegression"
PACKAGE_LOCK = "LoopWorkspace.xcworkspace/xcshareddata/swiftpm/Package.resolved"
LOOP_TESTS = (
    "testForecastFromLiveCaptureInputData", "testFlatAndStable", "testHighAndStable",
    "testHighAndFalling", "testHighAndRisingWithCOB", "testLowAndFallingWithCOB",
    "testLowWithLowTreatment", "testValidateMaxTempBasalDoesntCancelTempBasalIfHigher",
    "testValidateMaxTempBasalCancelsTempBasalIfLower", "testOpenLoopCancelsTempBasal",
    "testReceivedUnreliableCGMReadingCancelsTempBasal",
    "testLoopEnactsTempBasalWithoutManualBolusRecommendation",
    "testLoopRecommendsTempBasalWithoutEnactingIfOpenLoop",
    "testIsClosedLoopAvoidsTriggeringTempBasalCancelOnCreation",
    "testAutoBolusMaxIOBClamping", "testTempBasalMaxIOBClamping",
)


class ValidationError(RuntimeError):
    pass


def command(root, *args, check=True, timeout=60):
    result = subprocess.run(args, cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if check and result.returncode:
        raise ValidationError(f"Command failed: {' '.join(args)}\n{result.stdout}{result.stderr}")
    return result


def safe_path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValidationError(f"Path escapes workspace: {relative}")
    return path


def manifest(root):
    result = json.loads((root / "replay-export/manifest.json").read_text(encoding="utf-8"))
    if result.get("schema_version") != 7:
        raise ValidationError("Unreviewed replay schema")
    return result


def patch_bytes(root, config):
    path = safe_path(root, config["patch"])
    # Git may check out CRLF on Windows; patch identity is defined with LF.
    data = path.read_bytes().replace(b"\r\n", b"\n")
    if hashlib.sha256(data).hexdigest() != config["patch_sha256"]:
        raise ValidationError("Replay patch differs from the reviewed manifest")
    names = re.findall(rb"^diff --git a/(\S+) b/(\S+)$", data, re.MULTILINE)
    if (not names or any(a != b for a, b in names)
            or {b.decode() for _, b in names} != set(config["overlay_paths"])
            or len(names) != len(config["overlay_paths"])):
        raise ValidationError("Unexpected replay patch paths")
    for name in config["overlay_paths"]:
        safe_path(root, name)
    allowed = {path.name, "save_patches_here.md"}
    if {p.name for p in (root / "patches").iterdir()} != allowed:
        raise ValidationError("Unexpected patch files; legacy or extra patches require review")
    return path, data


def xcode_path(root):
    paths = []
    for name in WORKFLOWS:
        content = (root / ".github/workflows" / name).read_text(encoding="utf-8")
        found = re.findall(r"xcode-select --switch (/Applications/Xcode_\d+(?:\.\d+)+\.app/Contents/Developer)", content)
        if len(found) != 1:
            raise ValidationError(f"Cannot determine build Xcode from {name}; review upstream workflow")
        if "git apply ./patches/*" not in content:
            raise ValidationError(f"Upstream patch application hook changed in {name}")
        paths.extend(found)
    if len(set(paths)) != 1:
        raise ValidationError("Manual and automatic build Xcode versions differ")
    return paths[0]


def verify_build_hook(root):
    source = (root / "fastlane/Fastfile").read_text(encoding="utf-8")
    lane = source.split("lane :build_loop do", 1)
    if len(lane) != 2 or not lane[1].lstrip().startswith(BUILD_HOOK):
        raise ValidationError("Required pre-signing replay validation hook is missing")
    return xcode_path(root)


def verify_upstream(root, config):
    for module, url in config["upstream_modules"].items():
        actual_url = command(root, "git", "config", "-f", ".gitmodules", "--get", f"submodule.{module}.url").stdout.strip()
        if actual_url != url:
            raise ValidationError(f"{module} must use upstream, not a custom submodule fork")
        expected = command(root, "git", "rev-parse", f"HEAD:{module}").stdout.strip()
        actual = command(root / module, "git", "rev-parse", "HEAD").stdout.strip()
        if actual != expected:
            raise ValidationError(f"{module} checkout differs from the workspace gitlink")
    for relative, expected in config["protected_upstream_blobs"].items():
        module, path = relative.split("/", 1)
        actual = command(root / module, "git", "rev-parse", f"HEAD:{path}").stdout.strip()
        if actual != expected:
            raise ValidationError(f"Upstream core source changed: {relative}. Review before rebuilding.")


def overlay_state(root, path):
    forward = command(root, "git", "apply", "--check", str(path), check=False)
    if forward.returncode == 0:
        return "clean"
    reverse = command(root, "git", "apply", "--reverse", "--check", str(path), check=False)
    if reverse.returncode == 0:
        return "applied"
    raise ValidationError("Replay patch is incompatible or only partially applied. No fallback is allowed.\n"
                          + forward.stderr + reverse.stderr)


def canonical_changes(data):
    """Ignore upstream line numbers/blob IDs, never added/removed code or context."""
    return b"\n".join(line for line in data.splitlines()
                      if not line.startswith((b"index ", b"@@ ")))


def verify_diffs(root, config, state):
    expected = set(config["overlay_paths"]) if state == "applied" else set()
    actual = set()
    for module in config["upstream_modules"]:
        command(root / module, "git", "diff", "--check", "HEAD")
        changed = command(root / module, "git", "diff", "--name-only", "HEAD").stdout.splitlines()
        actual.update(f"{module}/{p}" for p in changed)
    if actual != expected:
        raise ValidationError("Submodule modifications differ from the reviewed overlay")
    if state == "applied":
        # Reverse applicability alone accepts extra edits in another hunk of the
        # same file. Compare complete normalized diffs with the reviewed patch.
        _, data = patch_bytes(root, config)
        actual_patch = b""
        for module in config["upstream_modules"]:
            result = command(root / module, "git", "diff", "HEAD", "--binary", "--full-index",
                             f"--src-prefix=a/{module}/", f"--dst-prefix=b/{module}/")
            actual_patch += result.stdout.replace("\r\n", "\n").encode()
        if canonical_changes(actual_patch) != canonical_changes(data):
            raise ValidationError("Applied changes differ from the reviewed replay overlay")


def prepare(root, apply=False, require_applied=False, require_clean=False):
    config = manifest(root)
    path, _ = patch_bytes(root, config)
    verify_build_hook(root)
    verify_upstream(root, config)
    state = overlay_state(root, path)
    verify_diffs(root, config, state)
    if require_clean:
        if state != "clean":
            raise ValidationError("Stock comparison requires unmodified upstream sources")
        for module in config["upstream_modules"]:
            if command(root / module, "git", "status", "--porcelain").stdout.strip():
                raise ValidationError(f"Unclean comparison source: {module}")
    if require_applied and state != "applied":
        raise ValidationError("Build workflow did not apply the required Schema 7 overlay")
    if apply and state == "clean":
        command(root, "git", "apply", str(path))
        state = overlay_state(root, path)
        if state != "applied":
            raise ValidationError("Replay overlay was not fully applied")
        verify_diffs(root, config, state)
    print(f"Replay Schema 7 overlay: {state}; core source and build hooks verified.", flush=True)
    return config


def assert_test_summary(summary, minimum):
    passed = summary.get("passedTests")
    failed = summary.get("failedTests")
    skipped = summary.get("skippedTests")
    if (type(passed) is not int or type(failed) is not int
            or type(skipped) is not int or passed < minimum or failed != 0 or skipped != 0):
        raise ValidationError(f"Missing, skipped, or failed required tests: {summary}")


def verify_dose_test_selectors(root):
    source = (root / "LoopKit/LoopKitTests/DoseMathTests.swift").read_text(encoding="utf-8")
    for name in DOSE_MATH_CLASSES:
        if not re.search(r"(?m)^class " + re.escape(name) + r"\s*:\s*XCTestCase\b", source):
            raise ValidationError(f"Required dose test class is missing: {name}")


def resources(result_dir):
    if sys.platform != "darwin":
        return {}
    try:
        return {"load_1m_5m_15m": [round(x, 2) for x in os.getloadavg()],
                "cpus": os.cpu_count(), "free_gib": round(shutil.disk_usage(result_dir).free / 2**30, 2)}
    except OSError:
        return {}


def log_progress(log):
    # pread leaves the child's shared write offset untouched. Never stream the
    # full command, test output or environment into a progress annotation.
    size = os.fstat(log.fileno()).st_size
    details = {"log_bytes": size}
    if size and hasattr(os, "pread"):
        tail = os.pread(log.fileno(), 16384, max(0, size - 16384))
        for line in reversed(tail.decode("utf-8", errors="replace").splitlines()):
            if re.match(r"^(Swift\w+|Compile\w+|Ld|CodeSign|LinkStoryboards|Copy\w*|"
                        r"Resolve Package Graph|Fetching|Checking out|Test (Suite|Case)|"
                        r"Testing started|CreateBuildDirectory|Building targets)\b", line):
                details["activity"] = line[:240]
                break
    return details


def record(result_dir, stage, status, **details):
    details.update(resources(result_dir))
    event = {"time": datetime.now(timezone.utc).isoformat(), "stage": stage, "status": status, **details}
    line = json.dumps(event)
    print("Replay: " + line, flush=True)
    with (result_dir / "progress.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(line + "\n")


@contextmanager
def phase(result_dir, stage, **details):
    started = time.monotonic()
    record(result_dir, stage, "started", **details)
    try:
        yield
    except Exception as exc:
        status = "timed_out" if isinstance(exc, subprocess.TimeoutExpired) else "failed"
        record(result_dir, stage, status, elapsed_s=round(time.monotonic() - started, 2),
               error_type=type(exc).__name__)
        raise
    else:
        record(result_dir, stage, "passed", elapsed_s=round(time.monotonic() - started, 2))


def stop_xcode(process):
    # Only signal the session created for this invocation. Do not kill other
    # simulators, Xcode services or runner processes.
    if os.name != "posix":  # Standalone subprocess tests on Windows, never native validation.
        process.kill()
        process.wait(timeout=10)
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=10)


def run_xcode(root, args, result_dir, stage, *, save_tail=False):
    timeout = XCODE_MINUTES[stage] * 60
    print("Running: " + " ".join(args), flush=True)
    with phase(result_dir, stage, timeout_s=timeout), tempfile.TemporaryFile() as log:
        # A regular file keeps the timeout independent of output and inherited
        # pipes. Only standalone validation (no signing secrets) saves a tail.
        started = time.monotonic()
        process = subprocess.Popen(args, cwd=root, start_new_session=os.name == "posix",
                                   stdout=log if save_tail else None, stderr=subprocess.STDOUT)
        try:
            while True:
                remaining = timeout - (time.monotonic() - started)
                try:
                    code = process.wait(timeout=max(0, min(30, remaining)))
                    break
                except subprocess.TimeoutExpired:
                    elapsed = time.monotonic() - started
                    if elapsed >= timeout:
                        raise subprocess.TimeoutExpired(args, timeout) from None
                    record(result_dir, stage, "running", elapsed_s=round(elapsed),
                           **(log_progress(log) if save_tail else {}))
        finally:
            try:
                if process.poll() is None:
                    stop_xcode(process)
            finally:
                if save_tail:
                    log.seek(max(0, log.seek(0, os.SEEK_END) - 128 * 1024))
                    (result_dir / f"{stage}.log").write_bytes(log.read(128 * 1024))
        if code:
            raise ValidationError(f"{stage}: simulator Xcode validation failed ({code})")


def simulator_build_options(device_id, result_dir, *, derived="DerivedData"):
    # The test host needs its Siri/HealthKit entitlements. Disabling signing
    # entirely strips them; ad-hoc simulator signing needs no Apple identity.
    return ["-workspace", "LoopWorkspace.xcworkspace", "-destination",
            f"platform=iOS Simulator,id={device_id}", "-derivedDataPath", str(result_dir / derived),
            "-clonedSourcePackagesDirPath", str(result_dir / "SourcePackages"),
            "-onlyUsePackageVersionsFromResolvedFile",
            "CODE_SIGNING_ALLOWED=YES", "CODE_SIGN_IDENTITY=-", "CODE_SIGN_STYLE=Manual",
            "DEVELOPMENT_TEAM=", "PROVISIONING_PROFILE_SPECIFIER=", "PROVISIONING_PROFILE="]


def simulator_template(devices):
    for runtime, group in devices["devices"].items():
        if not runtime.startswith("com.apple.CoreSimulator.SimRuntime.iOS-"):
            continue
        for device in group:
            if (device.get("isAvailable") and device["name"].startswith("iPhone")
                    and device.get("deviceTypeIdentifier")):
                return runtime, device["deviceTypeIdentifier"]
    raise ValidationError("No available iPhone simulator template")


@contextmanager
def validation_simulator(root, result_dir):
    with phase(result_dir, "simulator-list"):
        inventory = command(root, "xcrun", "simctl", "list", "devices", "available", "-j").stdout
        (result_dir / "simulators-before.json").write_text(inventory, encoding="utf-8")
        runtime, device_type = simulator_template(json.loads(inventory))
    # Keep the installed runtime/type, but never reuse a pre-existing device's
    # app data, test sessions, or boot state. Only this owned device is removed.
    with phase(result_dir, "simulator-create"):
        device_id = command(root, "xcrun", "simctl", "create", result_dir.name,
                            device_type, runtime, timeout=120).stdout.strip()
        if not re.fullmatch(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}", device_id):
            raise ValidationError("simctl create did not return a simulator UUID")
    try:
        metadata = {"device_id": device_id, "runtime": runtime, "device_type": device_type}
        (result_dir / "simulator.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        record(result_dir, "simulator-create", "selected", **metadata)
        yield device_id
    finally:
        for action in ("shutdown", "delete"):
            try:
                result = subprocess.run(["xcrun", "simctl", action, device_id], cwd=root,
                                        capture_output=True, text=True, timeout=60)
                if result.returncode:
                    print(f"Simulator cleanup warning ({action}): {result.stderr}", flush=True)
            except (OSError, subprocess.TimeoutExpired) as exc:
                print(f"Simulator cleanup warning ({action}): {exc}", flush=True)


def boot_simulator(root, result_dir, device_id):
    with phase(result_dir, "simulator-boot", timeout_s=300):
        with (result_dir / "simulator-boot.log").open("w", encoding="utf-8") as log:
            boot = subprocess.run(["xcrun", "simctl", "bootstatus", device_id, "-b"],
                                  cwd=root, stdout=log, stderr=subprocess.STDOUT, timeout=300)
        if boot.returncode:
            raise ValidationError(f"Validation simulator boot failed ({boot.returncode})")


def validate(root, build=False, *, compare_stock=False):
    if build and compare_stock:
        raise ValidationError("Stock comparison is only available in standalone validation")
    if sys.platform != "darwin":
        raise ValidationError("Simulator Xcode validation requires the GitHub macOS runner")
    out = root / "artifacts"
    out.mkdir(exist_ok=True)
    result_dir = Path(tempfile.mkdtemp(prefix="replay-validation-", dir=out))
    with phase(result_dir, "preflight"):
        config = prepare(root, apply=not (build or compare_stock), require_applied=build,
                         require_clean=compare_stock)
        verify_dose_test_selectors(root)
        expected_xcode = xcode_path(root)
        if command(root, "xcode-select", "-p").stdout.strip() != expected_xcode:
            raise ValidationError("Validation must use the same Xcode as the release build")
    with validation_simulator(root, result_dir) as device_id:
        validate_suites(root, config, expected_xcode, device_id, result_dir,
                        save_tail=not build, compare_stock=compare_stock)


def build_test_plan(root, result_dir, scheme, stage, common, *, save_tail):
    products = Path(common[common.index("-derivedDataPath") + 1]) / "Build/Products"
    existing = set(products.glob("*.xctestrun"))
    run_xcode(root, ["xcodebuild", "build-for-testing", "-scheme", scheme, *common],
              result_dir, stage, save_tail=save_tail)
    created = set(products.glob("*.xctestrun")) - existing
    if len(created) != 1 or not next(iter(created)).is_file():
        raise ValidationError(f"{stage}: expected one new xctestrun, found {len(created)}")
    plan = created.pop()
    record(result_dir, stage, "plan", scheme=scheme, file=plan.name)
    return plan


def compile_suites(root, config, device_id, result_dir, *, save_tail, compare_stock):
    common = simulator_build_options(device_id, result_dir)
    lock = root / PACKAGE_LOCK
    lock_hash = hashlib.sha256(lock.read_bytes()).hexdigest()
    record(result_dir, "packages", "pinned", sha256=lock_hash)
    run_xcode(root, ["xcodebuild", "-resolvePackageDependencies", "-scheme", EXPORT_SCHEME, *common],
              result_dir, "packages", save_tail=save_tail)
    if compare_stock:
        # Same packages, scheme and destination. The unpatched test products
        # are never passed to test-without-building or used by the app build.
        stock = simulator_build_options(device_id, result_dir, derived="StockDerivedData")
        build_test_plan(root, result_dir, EXPORT_SCHEME, "stock-export-build", stock, save_tail=save_tail)
        with phase(result_dir, "apply-overlay"):
            if prepare(root, apply=True, require_clean=True) != config:
                raise ValidationError("Replay manifest changed during stock comparison")
    plans = {
        EXPORT_SCHEME: build_test_plan(root, result_dir, EXPORT_SCHEME, "export-build", common, save_tail=save_tail),
        CORE_SCHEME: build_test_plan(root, result_dir, CORE_SCHEME, "core-build", common, save_tail=save_tail),
    }
    run_xcode(root, ["xcodebuild", "build", "-scheme", "Loop", *common], result_dir,
              "simulator-build", save_tail=save_tail)
    if hashlib.sha256(lock.read_bytes()).hexdigest() != lock_hash:
        raise ValidationError("Package.resolved changed during validation")
    return plans


def validate_suites(root, config, expected_xcode, device_id, result_dir, *, save_tail=False, compare_stock=False):
    plans = compile_suites(root, config, device_id, result_dir,
                           save_tail=save_tail, compare_stock=compare_stock)
    boot_simulator(root, result_dir, device_id)
    suites = [
        (EXPORT_SCHEME, "export", ["NightscoutServiceKitTests/ReplayCaptureTestCase"], 2),
        (CORE_SCHEME, "dose-math", ["LoopKitTests/" + name for name in DOSE_MATH_CLASSES], 57),
        (CORE_SCHEME, "persistence", ["LoopKitTests/StoredDosingDecisionCodableTests/testReplayPredictionEffectsCodable"], 1),
        (CORE_SCHEME, "loop-dosing", ["LoopTests/LoopDataManagerDosingTests/" + name for name in LOOP_TESTS], len(LOOP_TESTS)),
    ]
    summaries = {}
    for scheme, label, selected, minimum in suites:
        bundle = result_dir / f"{label}.xcresult"
        args = ["xcodebuild", "test-without-building", "-xctestrun", str(plans[scheme]),
                "-destination", f"platform=iOS Simulator,id={device_id}",
                "-parallel-testing-enabled", "NO", "-resultBundlePath", str(bundle)]
        args.extend("-only-testing:" + test for test in selected)
        run_xcode(root, args, result_dir, label, save_tail=save_tail)
        with phase(result_dir, f"{label}-summary", timeout_s=90):
            raw = command(root, "xcrun", "xcresulttool", "get", "test-results", "summary",
                          "--path", str(bundle), timeout=90).stdout
            (result_dir / f"{label}-summary.json").write_text(raw, encoding="utf-8")
            summary = json.loads(raw)
            if not isinstance(summary, dict):
                raise ValidationError(f"{label}: expected a test summary object")
            assert_test_summary(summary, minimum)
            record(result_dir, label, "verified", passed_tests=summary["passedTests"])
        summaries[label] = summary
    receipt = {"workspace_commit": command(root, "git", "rev-parse", "HEAD").stdout.strip(),
               "stock_export_compiled": compare_stock,
               "patch_sha256": config["patch_sha256"], "xcode": expected_xcode,
               "schema_version": 7, "suites": summaries, "simulator_build_passed": True,
               "signing_mode": "ad-hoc-simulator-only", "distribution_signing": False}
    (result_dir / "validation.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    print(f"Simulator replay validation passed: {result_dir / 'validation.json'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "apply", "verify-applied", "xcode-path", "validate", "validate-build"])
    parser.add_argument("--compare-stock", action="store_true", help="Compile unmodified export targets first")
    args = parser.parse_args()
    if args.compare_stock and args.action != "validate":
        parser.error("--compare-stock requires standalone validate")
    try:
        if args.action == "xcode-path":
            print(xcode_path(ROOT))
        elif args.action in ("validate", "validate-build"):
            validate(ROOT, build=args.action == "validate-build", compare_stock=args.compare_stock)
        else:
            prepare(ROOT, apply=args.action == "apply", require_applied=args.action == "verify-applied")
    except (ValidationError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"Replay validation stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
