#!/usr/bin/env python3
"""Unit tests for report formatting."""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import report  # noqa: E402
from rowlog import record  # noqa: E402


def row(category, name, change, **extra):
    base = {"category": category, "name": name, "installed": "1.0.0",
            "latest": "1.1.0", "change": change, "note": ""}
    base.update(extra)
    return record(base)


class TestReport(unittest.TestCase):
    def test_count_updates(self):
        results = [row("Python packages", "a", "minor"),
                   row("CLI tools", "b", "up to date"),
                   row("CLI tools", "c", "not found on PATH", installed=None, latest=None)]
        self.assertEqual(report.count_updates(results), 1)

    def test_contains_sections_in_order(self):
        results = [row("Docker", "Docker", "not checked", note="skipped by the user"),
                   row("Python packages", "requests", "minor")]
        text = report.build_report(results, {"Python packages": "ok"}, "ts")
        self.assertLess(text.index("PYTHON PACKAGES"), text.index("DOCKER"))
        self.assertIn("1 update(s) available.", text)

    def test_all_up_to_date(self):
        text = report.build_report([], {"Python packages": "ok"}, "ts")
        self.assertIn("Everything is up to date.", text)

    def test_up_to_date_packages_hidden_unless_verbose(self):
        results = [row("Python packages", "quiet", "up to date"),
                   row("Python packages", "loud", "minor")]
        text = report.build_report(results, {}, "ts")
        self.assertNotIn("quiet", text)
        self.assertIn("1 up to date; --verbose", text)
        self.assertIn("quiet", report.build_report(results, {}, "ts", verbose=True))

    def test_suggest_commands_use_the_row(self):
        results = [
            row("Python packages", "requests", "minor",
                upgrade='python -m pip install "requests==1.1.0"'),
            row("CLI tools", "Claude Code", "minor",
                upgrade="npm install -g @anthropic-ai/claude-code@latest"),
            row("Python packages", "withheld", "minor", note="upgrade together"),
            row("CLI tools", "gh", "minor"),
        ]
        text = report.build_report(results, {}, "ts", suggest_commands=True)
        self.assertIn('pip install "requests==1.1.0"', text)
        self.assertNotIn("-U", text)
        self.assertIn("npm install -g @anthropic-ai/claude-code@latest", text)
        self.assertEqual(text.count("(no command: see the note)"), 1)
        self.assertEqual(text.count("(no command: see the vendor's instructions)"), 1)

    def test_closing_lines(self):
        update = row("Python packages", "a", "minor")
        problem = row("Declarations", "b", "missing")
        failed = row("Python packages", "c", "lookup failed")
        self.assertEqual(report.closing_line([update], []), "1 update(s) available.")
        self.assertEqual(report.closing_line([update, problem], []),
                         "1 update(s) available; 1 problem(s) found.")
        failed_list = report.failed_sources([failed], {"Python packages": "ok"})
        self.assertEqual(failed_list, ["Python packages: lookup failed"])
        self.assertEqual(
            report.closing_line([update, problem, failed], failed_list),
            "1 update(s) available; 1 problem(s) found; "
            "1 check(s) did not run - results are incomplete.")

    def test_failed_source_listed_once(self):
        failed = row("Python packages", "c", "lookup failed")
        listed = report.failed_sources([failed], {"Python packages": "1 lookup(s) failed"})
        self.assertEqual(listed, ["Python packages: 1 lookup(s) failed"])


if __name__ == "__main__":
    unittest.main()
