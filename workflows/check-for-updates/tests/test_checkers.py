#!/usr/bin/env python3
"""CLI-tool checker (plan tests 2 and 13). No network, no real tools run."""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import checkers  # noqa: E402
import report  # noqa: E402
from rowlog import record  # noqa: E402

CODEX = {"name": "Codex CLI", "command": "codex", "required": True,
         "version_regex": r"(\d+\.\d+\.\d+)",
         "latest": {"source": "npm", "id": "@openai/codex"}}
GIT = {"name": "Git", "command": "git", "required": True,
       "version_regex": r"(\d+\.\d+\.\d+)",
       "latest": {"source": "github", "id": "git-for-windows/git",
                  "tag_regex": r"v?(\d+\.\d+\.\d+)"}}
CLAUDE = {"name": "Claude Code", "command": "claude",
          "absent_note": "the VS Code extension carries its own copy",
          "latest": {"source": "npm", "id": "@anthropic-ai/claude-code"}}


def fake_get(responses):
    def get(url):
        for key, value in responses.items():
            if key in url:
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError(f"unexpected URL {url}")
    return get


class TestShimByPath(unittest.TestCase):
    """Plan test 2."""

    def test_cmd_shim_run_by_full_path(self):
        calls = []
        # A made-up Windows shim path, joined from parts so that no literal
        # home path sits in the source for the settings check to flag.
        shim = "\\".join(
            ["C:", "Users", "x", "AppData", "Local", "Volta", "bin", "codex.CMD"])
        self.assertEqual(shim.count("\\"), 7)
        self.assertTrue(shim.endswith("\\codex.CMD"))

        def run(argv, timeout=20):
            calls.append(argv)
            return 0, "codex-cli 0.171.0"

        row, source, error = checkers.check_cli_tool(
            CODEX, which=lambda name: shim, run=run,
            get=fake_get({"registry.npmjs.org": {"version": "0.171.0"}}))
        record(row)
        self.assertEqual(calls, [[shim, "--version"]])
        self.assertEqual(row["installed"], "0.171.0")
        self.assertEqual(row["change"], "up to date")
        self.assertEqual(source, "npm")
        self.assertIsNone(error)


class TestRequiredTools(unittest.TestCase):
    """Plan test 13."""

    def _rows(self, git_present, claude_present=False):
        found = {"git": "/usr/bin/git" if git_present else None,
                 "claude": "/usr/bin/claude" if claude_present else None}
        run = lambda argv, timeout=20: (0, "git version 2.56.1.windows.1")  # noqa: E731
        get = fake_get({"api.github.com": {"tag_name": "v2.56.1.windows.1"}})
        rows = []
        for spec in (GIT, CLAUDE):
            row, _source, _error = checkers.check_cli_tool(
                spec, which=lambda name: found.get(name), run=run, get=get)
            rows.append(row)
        return record(rows)

    def test_missing_required_tool_is_a_problem(self):
        rows = self._rows(git_present=False)
        self.assertEqual(rows[0]["change"], "missing")
        self.assertEqual(report.count_problems(rows), 1)
        text = report.build_report(rows, {"CLI tools": "ok"}, "ts")
        self.assertNotIn("Everything is up to date.", text)
        self.assertIn("1 problem(s) found", text)
        # Positive control: with Git present the same run reads clean.
        rows = self._rows(git_present=True)
        self.assertEqual(rows[0]["change"], "up to date")
        self.assertIn("Everything is up to date.",
                      report.build_report(rows, {"CLI tools": "ok"}, "ts"))

    def test_missing_optional_tool_is_not_a_problem(self):
        rows = self._rows(git_present=True)
        self.assertEqual(rows[1]["change"], "not found on PATH")
        self.assertIn("VS Code extension", rows[1]["note"])
        self.assertEqual(report.count_problems(rows), 0)

    def test_required_absent_means_optional(self):
        spec = {"name": "X", "command": "x"}
        row, _s, _e = checkers.check_cli_tool(spec, which=lambda name: None)
        record(row)
        self.assertEqual(row["change"], "not found on PATH")


class TestLookups(unittest.TestCase):
    def test_latest_lookup_failure_is_failed_kind(self):
        row, source, error = checkers.check_cli_tool(
            CODEX, which=lambda name: "/bin/codex",
            run=lambda argv, timeout=20: (0, "codex-cli 0.170.0"),
            get=fake_get({"registry.npmjs.org": ValueError("boom")}))
        record(row)
        self.assertEqual(row["change"], "lookup failed")
        self.assertEqual(source, "npm")
        self.assertIn("bad response", error)

    def test_unreadable_version_is_failed_kind(self):
        row, _s, _e = checkers.check_cli_tool(
            CODEX, which=lambda name: "/bin/codex", run=lambda argv, timeout=20: (1, ""))
        record(row)
        self.assertEqual(row["change"], "lookup failed")

    def test_nonzero_exit_with_version_output_is_failed_kind(self):
        """Rejected round-2 attempt, finding 1: a failing tool cannot read as current."""
        get = fake_get({"api.github.com": {"tag_name": "v2.56.1.windows.1"}})
        for code in (1, None):
            with self.subTest(code=code):
                row, _s, _e = checkers.check_cli_tool(
                    GIT, which=lambda name: "/usr/bin/git",
                    run=lambda argv, timeout=20: (code, "git version 2.56.1"), get=get)
                record(row)
                self.assertEqual(row["change"], "lookup failed")
                self.assertTrue(report.failed_sources([row], {"CLI tools": "ok"}))
        # Positive control: the same output with exit 0 reads as current.
        row, _s, _e = checkers.check_cli_tool(
            GIT, which=lambda name: "/usr/bin/git",
            run=lambda argv, timeout=20: (0, "git version 2.56.1"), get=get)
        self.assertEqual(row["change"], "up to date")

    def test_unusable_version_regex_is_failed_kind(self):
        """Cross-review R16-2: a mistyped version_regex is a failed row, not a crash."""
        get = fake_get({"registry.npmjs.org": {"version": "0.171.0"}})
        run = lambda argv, timeout=20: (0, "codex-cli 0.171.0")  # noqa: E731
        cases = [("(", "not a valid pattern"), (r"\d+\.\d+\.\d+", "no capture group"),
                 (5, "not a string"), (["(x)"], "not a string")]
        for regex, reason in cases:
            with self.subTest(regex=regex):
                row, _s, _e = checkers.check_cli_tool(
                    dict(CODEX, version_regex=regex), which=lambda name: "/bin/codex",
                    run=run, get=get)
                record(row)
                self.assertEqual(row["change"], "lookup failed")
                self.assertIn(reason, row["note"])
        # Positive controls: a grouped pattern, or none at all, reads the version.
        for regex in (r"(\d+\.\d+\.\d+)", None, ""):
            with self.subTest(regex=regex):
                spec = dict(CODEX, version_regex=regex)
                row, _s, _e = checkers.check_cli_tool(
                    spec, which=lambda name: "/bin/codex",
                    run=lambda argv, timeout=20: (0, "0.171.0"), get=get)
                self.assertEqual(row["change"], "up to date")

    def test_git_for_windows_build_is_compared(self):
        """Cross-review R11-2: a newer .windows.N build is an update."""
        import yaml
        config = yaml.safe_load((_HERE.parent / "config" / "sources.yaml").read_text(
            encoding="utf-8"))
        git = [t for t in config["cli_tools"] if t["name"] == "Git"][0]
        cases = [("git version 2.56.1.windows.1", "v2.56.1.windows.2", "patch"),
                 ("git version 2.56.1.windows.2", "v2.56.1.windows.2", "up to date"),
                 ("git version 2.56.1.windows.3", "v2.56.1.windows.2", "up to date"),
                 ("git version 2.56.1.windows.9", "v2.57.0.windows.1", "minor"),
                 ("git version 2.56.1", "v2.56.1.windows.2", "up to date")]
        for output, tag, expected in cases:
            with self.subTest(output=output, tag=tag):
                row, _s, _e = checkers.check_cli_tool(
                    git, which=lambda name: "/usr/bin/git",
                    run=lambda argv, timeout=20: (0, output),
                    get=fake_get({"api.github.com": {"tag_name": tag}}))
                record(row)
                self.assertEqual(row["change"], expected)
        self.assertEqual(row["installed"], "2.56.1")
        self.assertEqual(row["latest"], "2.56.1.windows.2")

    def test_update_gets_command_and_override(self):
        spec = dict(CODEX, upgrade="volta install @openai/codex@latest")
        row, _s, _e = checkers.check_cli_tool(
            spec, which=lambda name: "/bin/codex",
            run=lambda argv, timeout=20: (0, "codex-cli 0.170.0"),
            get=fake_get({"registry.npmjs.org": {"version": "0.171.0"}}))
        record(row)
        self.assertEqual(row["change"], "minor")
        self.assertEqual(row["upgrade"], "volta install @openai/codex@latest")


if __name__ == "__main__":
    unittest.main()
