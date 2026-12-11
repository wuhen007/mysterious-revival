from __future__ import annotations

import argparse
import json
import platform
import re
import sys
import types
import unittest
from pathlib import Path
from time import perf_counter


class StructuredTestResult(unittest.TextTestResult):
    """Retain machine-readable details while preserving unittest console output."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.test_records = []

    @staticmethod
    def _test_id(test):
        return test.id() if hasattr(test, "id") else str(test)

    def addSuccess(self, test):
        super().addSuccess(test)
        self.test_records.append({"id": self._test_id(test), "status": "passed"})

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.test_records.append(
            {
                "id": self._test_id(test),
                "status": "failed",
                "details": self.failures[-1][1],
            }
        )

    def addError(self, test, err):
        super().addError(test, err)
        self.test_records.append(
            {
                "id": self._test_id(test),
                "status": "error",
                "details": self.errors[-1][1],
            }
        )

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.test_records.append(
            {"id": self._test_id(test), "status": "skipped", "reason": reason}
        )

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self.test_records.append(
            {"id": self._test_id(test), "status": "expected_failure"}
        )

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self.test_records.append(
            {"id": self._test_id(test), "status": "unexpected_success"}
        )

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self.test_records.append(
                {
                    "id": self._test_id(test),
                    "subtest": str(subtest),
                    "status": "failed_subtest",
                    "details": self._exc_info_to_string(err, test),
                }
            )


class StructuredTestRunner(unittest.TextTestRunner):
    resultclass = StructuredTestResult
import unittest
from pathlib import Path


def main() -> int:
    """Run the standard-library 3.0 regression suite from a plugin checkout."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json-output",
        type=Path,
        help="write a structured summary and per-test outcomes to this JSON file",
    )
    arguments = parser.parse_args()
    plugin_root = Path(__file__).resolve().parents[1]
    package_name = "astrbot_plugin_ghost_domain"
    package = types.ModuleType(package_name)
    package.__path__ = [str(plugin_root)]
    sys.modules[package_name] = package
    suite = unittest.defaultTestLoader.discover(
        str(plugin_root / "tests"), pattern="test_*.py", top_level_dir=str(plugin_root)
    )
    started = perf_counter()
    result = StructuredTestRunner(verbosity=2).run(suite)
    elapsed = perf_counter() - started
    if arguments.json_output:
        metadata_path = plugin_root / "metadata.yaml"
        try:
            metadata_text = metadata_path.read_text(encoding="utf-8")
        except OSError:
            metadata_text = ""
        version_match = re.search(
            r"^version:\s*([^\s#]+)", metadata_text, flags=re.MULTILINE
        )
        summary = {
            "suite": "3.0 regression suite",
            "environment": {
                "python_version": platform.python_version(),
                "platform": platform.platform(),
                "plugin_version": version_match.group(1) if version_match else "unknown",
            },
            "test_count": result.testsRun,
            "recorded_test_case_count": len(
                {item.get("id") for item in result.test_records if item.get("id")}
            ),
            "recorded_result_count": len(result.test_records),
            "passed": sum(item["status"] == "passed" for item in result.test_records),
            "failed": sum(
                item["status"] in {"failed", "failed_subtest"}
                for item in result.test_records
            ),
            "errors": sum(item["status"] == "error" for item in result.test_records),
            "skipped": sum(item["status"] == "skipped" for item in result.test_records),
            "expected_failures": sum(
                item["status"] == "expected_failure" for item in result.test_records
            ),
            "unexpected_successes": sum(
                item["status"] == "unexpected_success"
                for item in result.test_records
            ),
            "duration_seconds": round(elapsed, 3),
            "was_successful": result.wasSuccessful(),
            "tests": result.test_records,
        }
        arguments.json_output.parent.mkdir(parents=True, exist_ok=True)
        arguments.json_output.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
