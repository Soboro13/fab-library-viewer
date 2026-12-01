"""Check the stdout protocol and exit status used by the GitHub workflows."""

import os
from pathlib import Path
import subprocess
import sys
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "ci_diagnostics.py"


class CiDiagnosticsTests(unittest.TestCase):
    def run_diagnostics(self, code):
        environment = dict(os.environ, USERPROFILE=r"C:\Users\tmp-runner", PYTHONIOENCODING="utf-8",
                           CI_FIXTURE_TOKEN="synthetic-private-value")
        result = subprocess.run([sys.executable, SCRIPT, "-c", code], env=environment, capture_output=True,
                                text=True, encoding="utf-8", timeout=15)
        lines = result.stdout.splitlines()
        self.assertTrue(lines[0].startswith("::stop-commands::"), result)
        marker = lines[0].removeprefix("::stop-commands::")
        annotations = lines[lines.index(f"::{marker}::") + 1:]
        return result, annotations

    def test_success_keeps_output_and_emits_no_error_annotations(self):
        result, annotations = self.run_diagnostics("print('successful output')")
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("successful output", result.stdout)
        self.assertEqual(annotations, [])

    def test_unittest_failures_are_separate_and_redacted(self):
        result, annotations = self.run_diagnostics(r"""
import unittest

class Synthetic(unittest.TestCase):
    def test_failure(self):
        self.fail(r'C:\Users\tmp-runner\fixture %100 synthetic-private-value')

    def test_error(self):
        raise RuntimeError(r'C:\\Users\\RUNNER~1\\fixture')

unittest.main()
""")
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(len(annotations), 3)
        self.assertIn("::error::ERROR: test_error", annotations[0])
        self.assertIn("::error::FAIL: test_failure", annotations[1])
        self.assertIn("%25USERPROFILE%25", annotations[0])
        self.assertIn("%25100 [redacted]", annotations[1])
        self.assertIn("%0A", annotations[1])
        self.assertIn("FAILED (failures=1, errors=1)", annotations[2])
        for sensitive in ("tmp-runner", "RUNNER~1", "synthetic-private-value"):
            self.assertNotIn(sensitive, result.stdout)

    def test_non_test_failure_keeps_final_output_within_size_limit(self):
        result, annotations = self.run_diagnostics(
            r"import sys; print('X' * 7000); print('end\rnote %0A'); sys.exit(7)"
        )
        self.assertEqual(result.returncode, 7, result)
        self.assertEqual(len(annotations), 1)
        self.assertIn("status 7%0A", annotations[0])
        self.assertIn("end%0Dnote %250A", annotations[0])
        self.assertLess(len(annotations[0].encode("utf-8")), 4096)

    def test_many_unittest_failures_leave_room_for_runner_annotation(self):
        result, annotations = self.run_diagnostics(
            "import unittest\n"
            "def fail(test): test.fail('synthetic')\n"
            "Cases = type('Cases', (unittest.TestCase,), {f'test_{i:02}': fail for i in range(11)})\n"
            "unittest.main()\n"
        )
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(len(annotations), 9)
        self.assertIn("3 additional unittest failures", annotations[-1])
