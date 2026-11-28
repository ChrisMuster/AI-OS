#!/usr/bin/env python3
"""MCP server configs (plan test 7), against config files in a temporary folder."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import mcp_configs  # noqa: E402
from rowlog import record  # noqa: E402


def found(name):
    return f"/bin/{name}" if name in ("node", "python", "npx") else None


class TestMcpConfigs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.home = self.tmp / "home"
        self.project = self.tmp / "project"
        self.other_project = self.tmp / "other"
        for folder in (self.home, self.project, self.other_project, self.home / ".codex"):
            folder.mkdir(parents=True, exist_ok=True)
        (self.project / "server.py").write_text("", encoding="utf-8", newline="\n")
        (self.other_project / "tool.py").write_text("", encoding="utf-8", newline="\n")

    def tearDown(self):
        self._tmp.cleanup()

    def write_json(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8", newline="\n")

    def rows(self):
        rows, status = mcp_configs.check_mcp_configs(self.project, home=self.home, which=found)
        record(rows)
        self.assertEqual(status, "ok")
        return {r["name"].split(" (")[0]: r for r in rows}

    def test_moved_entry_file_is_broken(self):
        entry = self.tmp / "gone" / "index.js"
        self.write_json(self.project / ".mcp.json", {"mcpServers": {
            "devtools": {"command": "node", "args": [str(entry)]},
            "biblio": {"command": "python", "args": ["server.py"]},
            "playwright": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
        }})
        rows = self.rows()
        self.assertEqual(rows["devtools"]["change"], "broken")
        self.assertIn("index.js", rows["devtools"]["note"])
        self.assertEqual(rows["biblio"]["change"], "up to date")
        self.assertEqual(rows["playwright"]["change"], "up to date")

    def test_url_server_not_checked(self):
        self.write_json(self.project / ".mcp.json", {"mcpServers": {
            "remote": {"type": "http", "url": "https://example.invalid/mcp"}}})
        row = self.rows()["remote"]
        self.assertEqual((row["change"], row["note"]), ("not checked", "remote"))

    def test_relative_path_resolves_against_cwd(self):
        self.write_json(self.home / ".claude.json", {"mcpServers": {
            "withcwd": {"command": "python", "args": ["tool.py"],
                        "cwd": str(self.other_project)}}})
        self.assertEqual(self.rows()["withcwd"]["change"], "up to date")

    def test_project_entry_resolves_against_project_path(self):
        self.write_json(self.home / ".claude.json", {"projects": {
            str(self.other_project): {"mcpServers": {
                "here": {"command": "python", "args": ["tool.py"]},
                "gone": {"command": "python", "args": ["missing.py"]}}}}})
        rows = self.rows()
        # Positive control: tool.py exists in the project path, not beside ~/.claude.json.
        self.assertFalse((self.home / "tool.py").exists())
        self.assertEqual(rows["here"]["change"], "up to date")
        self.assertEqual(rows["gone"]["change"], "broken")

    def test_no_fixed_base_is_not_checked(self):
        self.write_json(self.home / ".claude.json", {"mcpServers": {
            "userwide": {"command": "python", "args": ["missing.py"]}}})
        (self.home / ".codex" / "config.toml").write_text(
            '[mcp_servers.codexsrv]\ncommand = "python"\nargs = ["missing.py"]\n',
            encoding="utf-8", newline="\n")
        rows = self.rows()
        for name in ("userwide", "codexsrv"):
            self.assertEqual(rows[name]["change"], "not checked")
            self.assertIn("starting folder", rows[name]["note"])

    def test_working_directory_must_exist(self):
        """Cross-review R12-2: a moved or removed cwd is broken, not healthy."""
        gone = self.tmp / "moved-away"
        self.write_json(self.project / ".mcp.json", {"mcpServers": {
            "here": {"command": "python", "args": ["tool.py"],
                     "cwd": str(self.other_project)},
            "gone": {"command": "python", "cwd": str(gone)},
            "relgone": {"command": "python", "cwd": "no-such-subfolder"},
            "relhere": {"command": "python", "cwd": "."}}})
        self.write_json(self.home / ".claude.json", {"mcpServers": {
            "unfixed": {"command": "python", "cwd": "sub"},
            "unfixedbad": {"command": "no-such-tool", "cwd": "sub"}}})
        rows = self.rows()
        self.assertEqual(rows["here"]["change"], "up to date")
        self.assertEqual(rows["gone"]["change"], "broken")
        self.assertIn("working directory not found", rows["gone"]["note"])
        self.assertEqual(rows["relgone"]["change"], "broken")
        self.assertEqual(rows["relhere"]["change"], "up to date")
        self.assertEqual(rows["unfixed"]["change"], "not checked")
        self.assertIn("starting folder", rows["unfixed"]["note"])
        self.assertEqual(rows["unfixedbad"]["change"], "broken")

    def test_nothing_to_launch_is_broken(self):
        """Cross-review R14-2: no usable command and no url cannot run."""
        self.write_json(self.project / ".mcp.json", {"mcpServers": {
            "empty": {"command": ""},
            "blank": {"command": "   "},
            "typeonly": {"type": "http"},
            "blankurl": {"type": "http", "url": " "},
            "nothing": {},
            "remote": {"type": "http", "url": "https://example.invalid/mcp"}}})
        rows = self.rows()
        for name in ("empty", "blank", "typeonly", "blankurl", "nothing"):
            self.assertEqual((rows[name]["change"], rows[name]["note"]),
                             ("broken", "no command or url"), name)
        # Positive control: a server with a url stays a remote, not-checked row.
        self.assertEqual((rows["remote"]["change"], rows["remote"]["note"]),
                         ("not checked", "remote"))

    def test_typescript_entry_files_are_checked(self):
        """Cross-review R14-3: .ts, .tsx, .mts and .cts arguments are files."""
        (self.project / "server.ts").write_text("", encoding="utf-8", newline="\n")
        self.write_json(self.project / ".mcp.json", {"mcpServers": {
            "here": {"command": "node", "args": ["server.ts"]},
            "gone": {"command": "node", "args": ["missing.ts"]},
            "gonetsx": {"command": "node", "args": ["missing.tsx"]},
            "gonemts": {"command": "node", "args": ["missing.mts"]},
            "gonects": {"command": "node", "args": ["missing.cts"]}}})
        rows = self.rows()
        self.assertEqual(rows["here"]["change"], "up to date")
        for name in ("gone", "gonetsx", "gonemts", "gonects"):
            self.assertEqual(rows[name]["change"], "broken", name)

    def test_missing_command_is_broken(self):
        self.write_json(self.project / ".mcp.json", {"mcpServers": {
            "nocmd": {"command": "no-such-tool"}}})
        self.assertEqual(self.rows()["nocmd"]["change"], "broken")

    def test_unreadable_config_fails_the_source(self):
        (self.project / ".mcp.json").write_text("{not json", encoding="utf-8", newline="\n")
        rows, status = mcp_configs.check_mcp_configs(self.project, home=self.home, which=found)
        record(rows)
        self.assertNotEqual(status, "ok")
        self.assertEqual(rows[0]["change"], "lookup failed")

    def check_shape(self, path, data):
        """Write *data*, run the check, and return (rows, status)."""
        if path.suffix == ".toml":
            path.write_text(data, encoding="utf-8", newline="\n")
        else:
            self.write_json(path, data)
        rows, status = mcp_configs.check_mcp_configs(self.project, home=self.home, which=found)
        record(rows)
        return rows, status

    def test_wrong_shapes_are_failed_rows(self):
        """Cross-review R11-3: a mistyped collection is never read as no servers."""
        good = {"command": "python", "args": ["server.py"]}
        cases = [
            (self.project / ".mcp.json", {"mcpServers": []}),
            (self.project / ".mcp.json", {"mcpServers": [good]}),
            (self.project / ".mcp.json", [good]),
            (self.project / ".mcp.json", {"mcpServers": {"s": "python server.py"}}),
            (self.project / ".mcp.json", {"mcpServers": {"s": {"command": "python",
                                                               "args": "server.py"}}}),
            (self.home / ".claude.json", {"projects": []}),
            (self.home / ".claude.json", {"projects": {str(self.other_project): {
                "mcpServers": [good]}}}),
            (self.home / ".claude.json", {"projects": {str(self.other_project): ["x"]}}),
            (self.home / ".codex" / "config.toml", 'mcp_servers = ["python"]\n'),
            # Cross-review R13-1: every argument must be a string.
            (self.project / ".mcp.json", {"mcpServers": {"s": {"command": "python",
                                                               "args": [42]}}}),
            (self.project / ".mcp.json", {"mcpServers": {"s": {"command": "python",
                                                               "args": ["-u", ["x"]]}}}),
            (self.home / ".codex" / "config.toml",
             '[mcp_servers.s]\ncommand = "python"\nargs = [1]\n'),
        ]
        for path, data in cases:
            with self.subTest(path=path.name, data=data):
                for stale in (self.project / ".mcp.json", self.home / ".claude.json",
                              self.home / ".codex" / "config.toml"):
                    stale.unlink(missing_ok=True)
                rows, status = self.check_shape(path, data)
                self.assertNotEqual(status, "ok")
                self.assertTrue(any(r["change"] == "lookup failed" for r in rows))
        # Positive control: the same files with tables read clean.
        for stale in (self.home / ".claude.json", self.home / ".codex" / "config.toml"):
            stale.unlink(missing_ok=True)
        rows, status = self.check_shape(self.project / ".mcp.json", {"mcpServers": {"s": good}})
        self.assertEqual(status, "ok")
        rows, status = self.check_shape(self.project / ".mcp.json",
                                        {"mcpServers": None, "other": 1})
        self.assertEqual((rows, status), ([], "ok"))


if __name__ == "__main__":
    unittest.main()
