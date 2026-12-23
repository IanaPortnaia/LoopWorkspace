"""Exercise the release gates without using a GitHub token, Apple, or a Mac."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
BUILDS = ("build_loop.yml", "build_loop_auto.yml")


class WorkflowTests(unittest.TestCase):
    def test_build_paths_share_one_mac_and_do_not_bypass_preflight(self):
        access = (WORKFLOWS / "validate_signing_access.yml").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(?m)^    runs-on: (.+)$", access), ["ubuntu-26.04"])
        self.assertIn('[[ "$visibility" != "private" ]]', access)
        build_jobs = []
        for name in BUILDS:
            source = (WORKFLOWS / name).read_text(encoding="utf-8")
            self.assertEqual(source.count("runs-on: xcode-27"), 1)
            self.assertEqual(re.findall(r"(?m)^    uses: (.+)$", source),
                             ["./.github/workflows/validate_signing_access.yml"])
            job = source.split("\n  build:\n", 1)[1]
            build_jobs.append(job)
            self.assertIn("needs: [signing_access, check_status]", job)
            self.assertIn("ref: ${{ needs.check_status.outputs.BUILD_SHA }}", job)
            self.assertNotIn("continue-on-error", job)
            self.assertNotIn("if:", job.split("      # Upload Build artifacts")[0])
            sequence = [
                "python3 Scripts/replay_export.py check", "git apply ./patches/*",
                "python3 Scripts/replay_export.py verify-applied", "bundle install",
                "bash Scripts/signing_preflight.sh", "bundle exec fastlane build_loop",
                "bundle exec fastlane release",
            ]
            for marker in sequence:
                self.assertEqual(job.count(marker), 1, marker)
            self.assertEqual(sorted(sequence, key=job.index), sequence)
        self.assertEqual(*build_jobs)

    def test_commit_choice_at_dispatch_and_sync(self):
        for name in BUILDS:
            source = (WORKFLOWS / name).read_text(encoding="utf-8")
            block = source.split("id: revision\n", 1)[1].split("run: |\n", 1)[1].split("\n\n", 1)[0]
            script = textwrap.dedent(block)
            for sync, expected in [("", "a"), ("false", "a"), ("true", "b")]:
                mock = 'git() { echo "' + "b" * 40 + '"; }\n'
                with tempfile.TemporaryDirectory() as folder:
                    result = subprocess.run(["bash", "-ec", mock + script], cwd=folder, text=True,
                                            capture_output=True, env={**os.environ, "GITHUB_SHA": "a" * 40,
                                                "SYNCED": sync, "TARGET_BRANCH": "main", "GITHUB_OUTPUT": "out"})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual((Path(folder) / "out").read_text().strip(), "BUILD_SHA=" + expected * 40)


# No real Fastlane, keychain, network or signing commands in these tests.
BUNDLE = """
[[ "$1 $2" == "exec fastlane" ]] || exit 99
echo "$3" >> calls
touch "$HOME/Library/Keychains/$FL_SETUP_CI_KEYCHAIN_NAME-db"
case "$3" in
  validate_secrets)
    if [[ -n "$PROBLEM" ]]; then echo "$PROBLEM"; exit 1; fi ;;
  certs)
    if [[ -f renewed ]]; then exit "$RECREATE_EXIT"; fi
    exit "$MATCH_EXIT" ;;
  check_and_renew_certificates)
    if [[ "$STATUS" != missing ]]; then printf '%s' "$STATUS" > fastlane/new_certificate_needed.txt; fi
    exit "$CHECK_EXIT" ;;
  nuke_certs)
    touch renewed
    exit "$REVOKE_EXIT" ;;
  *) exit 98 ;;
esac
"""
SECURITY = """
[[ "$1" == delete-keychain && "$2" == "$HOME/Library/Keychains/loop_preflight_35_1-db" ]] || exit 99
if [[ "$CLEANUP_EXIT" == final ]] && grep -q check_and_renew_certificates calls; then exit 1; fi
if [[ "$CLEANUP_EXIT" == 1 ]]; then exit 1; fi
rm "$2"
"""


class SigningTests(unittest.TestCase):
    def preflight(self, ok, expected, **settings):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "Scripts").mkdir()
            (root / "fastlane").mkdir()
            (root / "Library/Keychains").mkdir(parents=True)
            if settings.pop("stale", False):
                (root / "fastlane/new_certificate_needed.txt").write_text("true")
            standalone = settings.pop("standalone", False)
            for name in ["signing_preflight", "validate_fastlane_secrets", "check_certificates"]:
                file = Path("Scripts") / (name + ".sh")
                (root / file).write_text((ROOT / file).read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
            for name, body in [("bundle", BUNDLE), ("security", SECURITY), ("openssl", "cat >/dev/null")]:
                path = root / name
                path.write_text("#!/bin/bash\n" + body, newline="\n")
                path.chmod(0o700)
            env = dict(TEAMID="A" * 10, FASTLANE_KEY_ID="B" * 10, FASTLANE_KEY="fake",
                       FASTLANE_ISSUER_ID="abcd1234-1234-1234-1234-123456789abc", MATCH_PASSWORD="fake",
                       GITHUB_RUN_ID="35", GITHUB_RUN_ATTEMPT="1", ENABLE_NUKE_CERTS="true",
                       FORCE_NUKE_CERTS="", STATUS="false", MATCH_EXIT="0", CHECK_EXIT="0",
                       REVOKE_EXIT="0", RECREATE_EXIT="0", CLEANUP_EXIT="0", PROBLEM="")
            env.update(settings)
            # Exclude inherited CI credentials and only allow the local test binaries and shell utilities.
            env.update({k: os.environ[k] for k in ("PATH", "SystemRoot", "TEMP", "TMP") if k in os.environ})
            command = "bash Scripts/signing_preflight.sh"
            if standalone:
                env.update(GITHUB_OUTPUT="out", FL_SETUP_CI_KEYCHAIN_NAME="test")
                command = "bash Scripts/check_certificates.sh"
            result = subprocess.run(["bash", "-c", 'export PATH="$PWD:/usr/bin:/bin" HOME="$PWD"; ' + command], cwd=root,
                                    text=True, capture_output=True, env=env)
            calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else []
            self.assertEqual(calls, expected, result.stdout + result.stderr)
            self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
            if standalone:
                self.assertEqual((root / "out").read_text().strip(), "new_certificate_needed=" + env["STATUS"])
            elif env["CLEANUP_EXIT"] == "0":
                self.assertFalse(list((root / "Library/Keychains").iterdir()))

    checked = ["validate_secrets", "certs", "check_and_renew_certificates"]
    renewed = checked + ["nuke_certs", "certs"]

    def test_valid_certificate_no_renewal(self):
        self.preflight(True, self.checked)
        self.preflight(True, self.checked, ENABLE_NUKE_CERTS="")
        self.preflight(True, self.checked, FORCE_NUKE_CERTS="true\n")

    def test_maintenance_workflow_reports_status_without_inline_revocation(self):
        for status in ("true", "false"):
            self.preflight(True, self.checked[1:], standalone=True, STATUS=status)

    def test_bad_secrets_or_unknown_validation_error_stop(self):
        self.preflight(False, [], TEAMID="wrong")
        self.preflight(False, [], MATCH_PASSWORD="")
        for error in ["Couldn't decrypt the repo", "license agreement", "network timeout"]:
            self.preflight(False, ["validate_secrets"], PROBLEM=error)

    def test_recoverable_readonly_validation(self):
        self.preflight(True, self.checked, PROBLEM="No code signing identity found and cannot create a new one because you enabled readonly")
        self.preflight(True, self.renewed, PROBLEM="Your certificate xyz is not valid", STATUS="true", MATCH_EXIT="1")

    def test_unreliable_status_never_revokes(self):
        for status in ("missing", "", "unexpected", "true\nfalse"):
            self.preflight(False, self.checked, STATUS=status, FORCE_NUKE_CERTS="true")
        self.preflight(False, self.checked, STATUS="true", CHECK_EXIT="1")
        self.preflight(False, ["validate_secrets"], stale=True)

    def test_match_failure_is_not_authorization(self):
        self.preflight(False, self.checked, MATCH_EXIT="1")
        self.preflight(False, self.checked, STATUS="true", ENABLE_NUKE_CERTS="false")
        self.preflight(False, self.checked, STATUS="true", ENABLE_NUKE_CERTS="", FORCE_NUKE_CERTS="true")

    def test_explicit_renewal_and_failed_recovery(self):
        self.preflight(True, self.renewed, FORCE_NUKE_CERTS="True")
        self.preflight(True, self.renewed, STATUS="true", ENABLE_NUKE_CERTS="TRUE")
        self.preflight(False, self.renewed[:-1], STATUS="true", REVOKE_EXIT="1")
        self.preflight(False, self.renewed, STATUS="true", RECREATE_EXIT="1")

    def test_cleanup_failure_stops_build(self):
        self.preflight(False, ["validate_secrets"], CLEANUP_EXIT="1")
        self.preflight(False, self.checked, CLEANUP_EXIT="final")
