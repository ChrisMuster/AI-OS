#!/usr/bin/env python3
"""The change table (plan test 15).

Named test_zz so discovery runs it after every other module: it checks every row
those tests recorded (tests/rowlog.py) against changes.CHANGE_KINDS. Run on its
own, it first runs the other test modules quietly so the record is never empty.
"""
import io
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import changes  # noqa: E402
import report  # noqa: E402
import rowlog  # noqa: E402


def _ensure_rows():
    """Fill the row record by running the other modules when it is empty.

    Returns the list of those modules' failures and errors (test id and
    traceback), empty when they all passed or did not need running, so a
    caller can fail rather than report green over a failing module.
    """
    if rowlog.ROWS:
        return _OTHERS_FAILED
    suite = unittest.defaultTestLoader.discover(str(_HERE), pattern="test_[a-y]*.py")
    result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
    _OTHERS_FAILED.extend((test.id(), trace) for test, trace in result.failures + result.errors)
    return _OTHERS_FAILED


# Failures from the inner run, kept so every test that relies on it reports them.
_OTHERS_FAILED = []


def _assert_others_passed(case, problems):
    if problems:
        case.fail("other test modules failed while filling the row record:\n"
                  + "\n".join(f"{name}\n{trace}" for name, trace in problems))


def check_rows(rows):
    """Return the rows whose change is not in the table."""
    return [r for r in rows if r.get("change") not in changes.CHANGE_KINDS]


class TestChangeTable(unittest.TestCase):
    def test_every_recorded_row_is_in_the_table(self):
        _assert_others_passed(self, _ensure_rows())
        self.assertGreater(len(rowlog.ROWS), 50)
        self.assertEqual(check_rows(rowlog.ROWS), [])
        # Positive control: the retired value is caught.
        self.assertEqual(len(check_rows([{"change": "not installed"}])), 1)

    def test_every_kind_is_produced(self):
        _assert_others_passed(self, _ensure_rows())
        produced = {r["change"] for r in rowlog.ROWS}
        missing = set(changes.CHANGE_KINDS) - produced
        self.assertEqual(missing, set())

    def test_kinds_drive_the_report(self):
        def row(change, category="X", **extra):
            data = {"category": category, "name": change, "installed": "1",
                    "latest": "2", "change": change, "note": ""}
            data.update(extra)
            return data

        update = row("minor", upgrade="cmd")
        problem = row("invalid")
        failed = row("lookup failed", category="Y")
        neither = [row("not found on PATH", note="the VS Code extension carries its own copy"),
                   row("not checked", category="Docker", note="skipped by the user")]
        rows = [update, problem, failed] + neither
        self.assertEqual(report.count_updates(rows), 1)
        self.assertEqual(report.count_problems(rows), 1)
        self.assertEqual(report.failed_sources(rows, {}), ["Y: lookup failed"])
        text = report.build_report(rows, {}, "ts", suggest_commands=True)
        self.assertEqual(text.count("->"), 1)
        # Neither-kind rows alone: nothing counted, nothing failed.
        self.assertEqual(report.count_updates(neither), 0)
        self.assertEqual(report.count_problems(neither), 0)
        self.assertEqual(report.failed_sources(neither, {}), [])
        self.assertIn("Everything is up to date.", report.build_report(neither, {}, "ts"))

    def test_report_has_no_separate_list(self):
        self.assertFalse(hasattr(report, "_ACTIONABLE"))


if __name__ == "__main__":
    unittest.main()
