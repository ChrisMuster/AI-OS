#!/usr/bin/env python3
"""Python itself, Node and Volta (plan tests 4 and 5). No network, no real tools."""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import toolchain  # noqa: E402
from rowlog import record  # noqa: E402

INSTALLER = [{"name": "Windows installer (64-bit)"}, {"name": "Gzipped source tarball"}]
SOURCE_ONLY = [{"name": "Gzipped source tarball"}, {"name": "XZ compressed source tarball"}]


def release(name, rid, pre=False):
    return {"name": name, "pre_release": pre,
            "resource_uri": f"https://www.python.org/api/v2/downloads/release/{rid}/"}


def python_get(releases, files_by_id):
    def get(url):
        if "release_file" in url:
            return files_by_id[url.rsplit("=", 1)[1]]
        return releases
    return get


class TestPython(unittest.TestCase):
    """Plan test 4."""

    def _check(self, releases, files, base_output="Python 3.13.17"):
        rows, status = toolchain.check_python(
            get=python_get(releases, files),
            run=lambda argv, timeout=20: (0, base_output),
            base_executable="python-base", installed="3.13.17", platform="win32")
        return record(rows), status

    def test_newest_with_installer_chosen(self):
        releases = [release("Python 3.13.17", 1), release("Python 3.13.18", 2),
                    release("Python 3.14.1", 3), release("Python 3.13.19rc1", 4, pre=True)]
        rows, status = self._check(releases, {"1": INSTALLER, "2": SOURCE_ONLY})
        self.assertEqual(status, "ok")
        for row in rows:
            self.assertEqual(row["latest"], "3.13.17")
            self.assertEqual(row["change"], "up to date")
            self.assertIn("3.13.18 has no Windows installer", row["note"])
            self.assertIn("newer line available: 3.14.1", row["note"])
        # Positive control: the raw strings do not parse as versions.
        from packaging.version import InvalidVersion, Version
        with self.assertRaises(InvalidVersion):
            Version("Python 3.13.17")

    def test_newer_release_with_installer_is_patch(self):
        releases = [release("Python 3.13.17", 1), release("Python 3.13.18", 2)]
        rows, _ = self._check(releases, {"1": INSTALLER, "2": INSTALLER})
        self.assertEqual([r["change"] for r in rows], ["patch", "patch"])

    def test_unreadable_base_output_is_lookup_failed(self):
        releases = [release("Python 3.13.17", 1)]
        rows, status = self._check(releases, {"1": INSTALLER}, base_output="Python 3.13.x+")
        base = rows[1]
        self.assertEqual(base["change"], "lookup failed")
        self.assertNotEqual(status, "ok")
        self.assertEqual(rows[0]["change"], "up to date")

    def test_release_list_failure(self):
        def get(url):
            raise TimeoutError("slow")
        rows, status = toolchain.check_python(
            get=get, run=lambda argv, timeout=20: (0, "Python 3.13.17"),
            base_executable="b", installed="3.13.17", platform="win32")
        record(rows)
        self.assertEqual({r["change"] for r in rows}, {"lookup failed"})
        self.assertNotEqual(status, "ok")


NODE_INDEX = [
    {"version": "v27.0.0-alpha.1", "lts": False},
    {"version": "v26.13.1", "lts": "Lithium"},
    {"version": "v24.23.0", "lts": "Krypton"},
    {"version": "v24.22.3", "lts": "Krypton"},
    {"version": "v22.20.0", "lts": "Jod"},
]

VOLTA = """runtime node@18.20.8
runtime node@24.22.3 (default)
package @openai/codex@0.171.0 / codex / node@24.22.3 npm@built-in (default)
package @playwright/mcp@0.0.86 / playwright-mcp / node@24.22.3 npm@built-in (default)
package chrome-devtools-mcp@1.13.0 / chrome-devtools-mcp, chrome-devtools / node@24.22.3 npm@built-in (default)
"""


class TestNodeAndVolta(unittest.TestCase):
    """Plan test 5."""

    def test_newest_in_major(self):
        rows, status = toolchain.check_node(
            get=lambda url: NODE_INDEX, run=lambda argv, timeout=20: (0, "v24.22.3"),
            which=lambda name: "/bin/node")
        record(rows)
        self.assertEqual(status, "ok")
        self.assertEqual(rows[0]["latest"], "24.23.0")
        self.assertEqual(rows[0]["change"], "minor")
        self.assertIn("newest LTS line: 26", rows[0]["note"])

    def test_volta_absent(self):
        rows, status, note = toolchain.check_volta(which=lambda name: None)
        record(rows)
        self.assertEqual(rows[0]["change"], "not checked")
        self.assertEqual(rows[0]["note"], "Volta not installed")
        self.assertEqual(status, "ok")

    def test_volta_three_packages(self):
        latest = {"@openai/codex": "0.172.0", "@playwright/mcp": "0.0.86",
                  "chrome-devtools-mcp": "1.14.0"}

        def get(url):
            for name, version in latest.items():
                if f"/{name}/latest" in url:
                    return {"version": version}
            raise AssertionError(url)

        rows, status, note = toolchain.check_volta(
            skip_ids=["@openai/codex"], get=get,
            run=lambda argv, timeout=20: (0, VOLTA), which=lambda name: "/bin/volta")
        record(rows)
        self.assertEqual(status, "ok")
        self.assertEqual([r["name"] for r in rows], ["@playwright/mcp", "chrome-devtools-mcp"])
        self.assertEqual([r["change"] for r in rows], ["up to date", "minor"])
        self.assertEqual(note, "Volta also holds node 18.20.8")
        # Positive control: without the skip, Codex is listed here too.
        rows, _s, _n = toolchain.check_volta(
            get=get, run=lambda argv, timeout=20: (0, VOLTA), which=lambda name: "/bin/volta")
        self.assertIn("@openai/codex", [r["name"] for r in rows])


if __name__ == "__main__":
    unittest.main()
