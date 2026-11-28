#!/usr/bin/env python3
"""The sources.yaml shape check (cross-review sweep after R16, group A)."""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import config_check  # noqa: E402
from rowlog import record  # noqa: E402

GIT = {"name": "Git", "command": "git", "required": True, "version_flag": "--version",
       "version_regex": r"(\d+\.\d+\.\d+)",
       "latest": {"source": "github", "id": "git-for-windows/git", "tag_regex": r"v?(\S+)"}}


def notes(rows):
    return " | ".join(r["note"] for r in rows)


class TestValidate(unittest.TestCase):
    def test_real_config_is_clean(self):
        import yaml
        path = _HERE.parent / "config" / "sources.yaml"
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        clean, rows, broken = config_check.validate(config)
        self.assertEqual((rows, broken), ([], set()))
        self.assertEqual(len(clean["cli_tools"]), len(config["cli_tools"]))
        self.assertEqual(config_check.landscape_problems(config["landscape"]), [])

    def test_wrong_shapes_are_failed_rows(self):
        cases = [
            (["a"], "sources.yaml is a list, not a table", {"python_deps", "docker"}),
            ({"python_deps": False}, "python_deps is a bool, not a table", {"python_deps"}),
            ({"python_deps": {"enabled": "yes"}}, "enabled is a str, not a bool",
             {"python_deps"}),
            ({"docker": "x"}, "docker is a str, not a table", {"docker"}),
            ({"docker": {"base_image": 5}}, "base_image is an int, not a str", {"docker"}),
            ({"docker": {"base_image": " "}}, "base_image is blank", {"docker"}),
            ({"staleness_months": True}, "staleness_months is a bool, not an int", set()),
            ({"cli_tool": []}, "unknown key 'cli_tool'", set()),
            ({"cli_tools": {"name": "Git"}}, "cli_tools is a dict, not a list", set()),
            ({"cli_tools": [None]}, "cli_tools entry 1: entry is a NoneType", set()),
            ({"cli_tools": [dict(GIT, command=5)]}, "command is an int, not a str", set()),
            ({"cli_tools": [dict(GIT, command="  ")]}, "command is blank", set()),
            ({"cli_tools": [dict(GIT, version_flag=5)]}, "version_flag is an int", set()),
            ({"cli_tools": [dict(GIT, required="no")]}, "required is a str, not a bool", set()),
            ({"cli_tools": [dict(GIT, name=["x"])]}, "name is a list, not a str", set()),
            ({"cli_tools": [dict(GIT, requried=True)]}, "unknown key 'requried'", set()),
            ({"cli_tools": [{k: v for k, v in GIT.items() if k != "command"}]},
             "command is required", set()),
            ({"cli_tools": [dict(GIT, latest="npm")]}, "latest is a str, not a table", set()),
            ({"cli_tools": [dict(GIT, latest={"source": ["npm"], "id": "x"})]},
             "source is a list, not a str", set()),
            ({"cli_tools": [dict(GIT, latest={"source": "pypi", "id": "x"})]},
             "source 'pypi' is not one of npm, github", set()),
            ({"cli_tools": [dict(GIT, latest={"source": "npm"})]}, "id is required", set()),
        ]
        for config, message, broken in cases:
            with self.subTest(message=message):
                clean, rows, got_broken = config_check.validate(config)
                record(rows)
                self.assertTrue(rows)
                self.assertIn(message, notes(rows))
                self.assertTrue(all(r["change"] == "lookup failed" for r in rows))
                self.assertEqual(got_broken, broken)
                if isinstance(config, dict) and isinstance(config.get("cli_tools"), list):
                    self.assertEqual(clean["cli_tools"], [])

    def test_bad_tool_is_dropped_and_good_ones_kept(self):
        clean, rows, _broken = config_check.validate(
            {"cli_tools": [GIT, dict(GIT, name="gh", command=5)]})
        self.assertEqual([t["name"] for t in clean["cli_tools"]], ["Git"])
        self.assertEqual(len(rows), 1)
        self.assertIn("cli_tools entry 2 (gh)", rows[0]["note"])

    def test_a_key_with_no_value_is_a_problem(self):
        """Cross-review R21-1 and its sweep: an empty value is never read as absent."""
        cases = [({"cli_tools": None}, "sources.yaml: cli_tools is empty", set()),
                 ({"python_deps": None}, "sources.yaml: python_deps is empty", {"python_deps"}),
                 ({"docker": None}, "sources.yaml: docker is empty", {"docker"}),
                 ({"staleness_months": None}, "staleness_months is empty", set()),
                 ({"python_deps": {"enabled": None}}, "python_deps: enabled is empty",
                  {"python_deps"}),
                 ({"docker": {"base_image": None}}, "docker: base_image is empty", {"docker"}),
                 ({"cli_tools": [dict(GIT, required=None)]}, "required is empty", set()),
                 ({"cli_tools": [dict(GIT, upgrade=None)]}, "upgrade is empty", set()),
                 ({"cli_tools": [dict(GIT, latest=dict(GIT["latest"], tag_regex=None))]},
                  "tag_regex is empty", set())]
        for config, message, expected_broken in cases:
            with self.subTest(message=message):
                clean, rows, broken = config_check.validate(config)
                record(rows)
                self.assertEqual(len(rows), 1, rows)
                self.assertIn(message, rows[0]["note"])
                self.assertEqual(broken, expected_broken)
                self.assertEqual(clean.get("cli_tools", []), [])
        # Positive control: the same keys left out, or an explicit empty list, are clean.
        for config in ({}, {"cli_tools": []}, {"cli_tools": [GIT]}):
            self.assertEqual(config_check.validate(config)[1:], ([], set()))
        self.assertEqual(config_check.landscape_problems({"enabled": None}),
                         ["landscape: enabled is empty (no value): give it one or remove "
                          "the line"])

    def test_empty_or_falsy_file_is_a_failed_row(self):
        """Cross-review R17-1: nothing in the file is never an empty table."""
        for config, message in ((None, "sources.yaml is empty"),
                                (False, "sources.yaml is a bool, not a table"),
                                ([], "sources.yaml is a list, not a table"),
                                (0, "sources.yaml is an int, not a table")):
            with self.subTest(config=config):
                clean, rows, broken = config_check.validate(config)
                self.assertEqual(notes(rows), message)
                self.assertEqual((clean, broken), ({}, {"python_deps", "docker"}))
        # Positive control: an empty table is a deliberate, valid config.
        self.assertEqual(config_check.validate({})[1:], ([], set()))

    def test_landscape_is_left_to_its_own_path(self):
        """Cross-review R17-3: validate() never fails on the advisory section."""
        for landscape in ([], "x", True, {"enabeld": True}, {"watch": ["Codex"]}):
            with self.subTest(landscape=landscape):
                clean, rows, broken = config_check.validate({"landscape": landscape})
                self.assertEqual((rows, broken), ([], set()))
                self.assertEqual(clean["landscape"], landscape)
                self.assertTrue(config_check.landscape_problems(landscape))


class TestLandscapeProblems(unittest.TestCase):
    def test_wrong_shapes_are_reported(self):
        cases = [
            (True, "landscape is a bool, not a table"),
            ({"watch": ["Codex"]}, "watch entry 1 is a str, not a table"),
            ({"watch": [{"name": "Zed", "aliases": "Codex"}]}, "aliases is a str, not a list"),
            ({"watch": [{"name": "Zed", "aliases": ["Codex", 5]}]}, "aliases item 2"),
            ({"signal_keywords": "renamed"}, "signal_keywords is a str, not a list"),
            ({"watch": [{"query": "q"}]}, "name is required"),
            ({"enabeld": True}, "unknown key 'enabeld'"),
        ]
        for landscape, message in cases:
            with self.subTest(message=message):
                self.assertIn(message, " | ".join(config_check.landscape_problems(landscape)))
        # Positive control: a well-formed section has no problems.
        self.assertEqual(config_check.landscape_problems(
            {"enabled": True, "signal_keywords": ["renamed"],
             "watch": [{"name": "Zed", "query": "q", "aliases": ["Codex"]}]}), [])


if __name__ == "__main__":
    unittest.main()
