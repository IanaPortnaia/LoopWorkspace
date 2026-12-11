#!/usr/bin/env python3
"""Export native test diagnostics without changing the validation verdict."""

import argparse
import json
from pathlib import Path
import subprocess


def capture(args, output, timeout=90):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        record = {"command": args, "returncode": result.returncode,
                  "stdout": result.stdout, "stderr": result.stderr}
    except (OSError, subprocess.TimeoutExpired) as exc:
        record = {"command": args, "error": str(exc)}
    output.write_text(json.dumps(record, indent=2), encoding="utf-8")


def collect(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    capture(["xcodebuild", "-version"], root / "diagnostic-xcode.json")
    capture(["xcrun", "simctl", "list", "-j"], root / "diagnostic-simulators.json")
    for bundle in sorted(root.rglob("*.xcresult")):
        destination = bundle.with_suffix(".diagnostics")
        destination.mkdir(exist_ok=True)
        capture(["xcrun", "xcresulttool", "get", "test-results", "summary", "--path", str(bundle)],
                destination / "summary.json")
        capture(["xcrun", "xcresulttool", "export", "diagnostics", "--path", str(bundle),
                 "--output-path", str(destination / "logs")], destination / "export.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    collect(parser.parse_args().root)
