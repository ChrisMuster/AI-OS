#!/usr/bin/env python3
"""The entry point (plan tests 9, 10, 11 and 12).

run.main is driven with the runtime hand-off, the config and the checks replaced,
and with LOG.md and .last-run pointed at a temporary folder, so nothing in the
workflow's real files changes.
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import landscape  # noqa: E402
import pypackages  # noqa: E402
import run  # noqa: E402
from rowlog import record  # noqa: E402

_REAL_LOAD_CONFIG = run._load_config  # taken before any test replaces it

OK_ROWS = [{"category": "Python packages", "name": "requests", "installed": "2.31.0",
            "latest": "2.32.3", "change": "minor", "note": "",
            "upgrade": 'python -m pip install "requests==2.32.3"'}]
FAILED_ROWS = [{"category": "Python packages", "name": "requests", "installed": "2.31.0",
                "latest": None, "change": "lookup failed", "note": "HTTP 503"}]
DOCKER_DOWN = [{"category": "Docker", "name": "Docker", "installed": None, "latest": None,
                "change": "not checked", "note": "Docker engine not running"}]
LANDSCAPE_ON = {"landscape": {"enabled": True, "signal_keywords": ["sunset"],
                              "watch": [{"name": "Tool", "query": "q"}]}}


class RunHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.log = tmp / "LOG.md"
        self.last_run = tmp / ".last-run"
        self.log.write_text("", encoding="utf-8", newline="\n")
        patches = [
            mock.patch.object(run, "_LOG_PATH", self.log),
            mock.patch.object(run, "_LAST_RUN_PATH", self.last_run),
            mock.patch.object(run, "_prepare_runtime", lambda: None),
            # This machine's pip settings stay out of the tests; a test that needs
            # them patches this again.
            mock.patch.object(pypackages, "index_settings", lambda environ, run_: ([], None)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.check_calls = 0

    def tearDown(self):
        self._tmp.cleanup()

    def main(self, argv, rows=OK_ROWS, status=None, config=None, log_rows=True):
        status = status if status is not None else {"Python packages": "ok"}
        if log_rows:  # rows with a deliberately unlisted change stay out of the table test
            record(rows)

        def fake_checks(cfg, answer, config_error=None):
            self.check_calls += 1
            return [dict(r) for r in rows], dict(status)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(run, "_load_config", lambda: dict(config or {})), \
                mock.patch.object(run, "run_checks", fake_checks), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(argv)
        return code, out.getvalue(), err.getvalue()

    def log_text(self):
        return self.log.read_text(encoding="utf-8")


class TestJsonOutput(RunHarness):
    """Plan test 9."""

    def test_json_dry_run_stdout_is_json_only(self):
        code, out, err = self.main(["--json", "--dry-run", "--docker-desktop", "skipped"])
        payload = json.loads(out)
        self.assertEqual(code, 0)
        self.assertTrue(payload["dry_run"])
        self.assertTrue(payload["complete"])
        self.assertEqual(payload["failed_sources"], [])
        self.assertIn("[DRY RUN]", err)
        # Positive control: in text mode the notice is on stdout.
        _code, out, _err = self.main(["--dry-run", "--docker-desktop", "skipped"])
        self.assertIn("[DRY RUN]", out)

    def test_json_landscape_prints_go_to_stderr(self):
        def noisy_research(topic, sources=5):
            print("RESEARCH PROGRESS LINE")
            return {"sources": []}

        with mock.patch.object(landscape, "_load_research", lambda: noisy_research):
            _code, out, err = self.main(
                ["--json", "--landscape", "--dry-run", "--docker-desktop", "skipped"],
                config=LANDSCAPE_ON)
            json.loads(out)
            self.assertIn("RESEARCH PROGRESS LINE", err)
            # Positive control: in text mode the same lines reach stdout.
            _code, out, _err = self.main(
                ["--landscape", "--dry-run", "--docker-desktop", "skipped"],
                config=LANDSCAPE_ON)
            self.assertIn("RESEARCH PROGRESS LINE", out)


class TestIncompleteRun(RunHarness):
    """Plan test 10."""

    def test_incomplete_run(self):
        self.last_run.write_text("2026-11-23T19:05:09+00:00\n", encoding="utf-8", newline="\n")
        before = self.last_run.read_bytes()
        code, out, _err = self.main(["--docker-desktop", "already current"],
                                    rows=FAILED_ROWS,
                                    status={"Python packages": "1 lookup(s) failed"})
        self.assertEqual(code, 2)
        self.assertEqual(self.last_run.read_bytes(), before)
        self.assertIn("Action: failed", self.log_text())
        self.assertIn("Python packages", self.log_text().splitlines()[-1])
        self.assertIn("results are incomplete", out)

    def test_complete_run(self):
        code, _out, _err = self.main(["--docker-desktop", "already current"])
        self.assertEqual(code, 0)
        self.assertTrue(self.last_run.is_file())
        self.assertIn("Action: completed", self.log_text())

    def test_docker_down_still_complete(self):
        code, _out, _err = self.main(["--docker-desktop", "already current"],
                                     rows=OK_ROWS + DOCKER_DOWN,
                                     status={"Python packages": "ok", "Docker": "ok"})
        self.assertEqual(code, 0)
        self.assertIn("Action: completed", self.log_text())

    def test_dry_run_incomplete_exits_2_and_writes_nothing(self):
        code, _out, _err = self.main(["--dry-run", "--docker-desktop", "skipped"],
                                     rows=FAILED_ROWS,
                                     status={"Python packages": "1 lookup(s) failed"})
        self.assertEqual(code, 2)
        self.assertEqual(self.log_text(), "")
        self.assertFalse(self.last_run.exists())


class TestUnlistedChange(RunHarness):
    """Cross-review R9-4: a change value not in the table fails closed."""

    def test_unlisted_change_cannot_complete(self):
        rows = [{"category": "CLI tools", "name": "Tool", "installed": "1.0",
                 "latest": "1.0", "change": "new failure", "note": ""}]
        for argv in (["--docker-desktop", "skipped"],
                     ["--json", "--docker-desktop", "skipped"]):
            with self.subTest(argv=argv):
                code, out, _err = self.main(argv, rows=rows,
                                            status={"CLI tools": "ok"}, log_rows=False)
                self.assertEqual(code, 2)
                self.assertFalse(self.last_run.exists())
                self.assertIn("Action: failed", self.log_text().splitlines()[-1])
                self.assertIn("new failure", self.log_text().splitlines()[-1])
                if "--json" in argv:
                    self.assertFalse(json.loads(out)["complete"])
                else:
                    self.assertNotIn("Everything is up to date.", out)
                    self.assertIn("results are incomplete", out)
        # Positive control: the same row with a listed value completes.
        code, _out, _err = self.main(["--docker-desktop", "skipped"],
                                     rows=[dict(rows[0], change="up to date")],
                                     status={"CLI tools": "ok"})
        self.assertEqual(code, 0)
        self.assertTrue(self.last_run.is_file())


class TestUnreadableRequirementsFile(RunHarness):
    """Cross-review R9-3: a tracked requirements file missing from disk."""

    def test_missing_file_is_a_failed_row_and_the_run_continues(self):
        import docker_check
        import mcp_configs
        import pypackages
        import requirements_scan
        import toolchain

        root = Path(self._tmp.name) / "root"
        (root / "present").mkdir(parents=True)
        (root / "present" / "requirements.txt").write_text(
            "requests==2.31.0\n", encoding="utf-8", newline="\n")
        files = ["gone/requirements.txt", "present/requirements.txt"]
        installed = {"requests": {"name": "requests", "version": "2.31.0", "requires": []}}
        pypi = {"requests": ({"info": {"version": "2.31.0"},
                              "releases": {"2.31.0": [{"yanked": False}]}}, None)}
        patches = [
            mock.patch.object(run, "_PROJECT_ROOT", root),
            mock.patch.object(requirements_scan, "find_requirement_files",
                              lambda _git: (files, None)),
            mock.patch.object(pypackages, "installed_distributions", lambda errors=None: installed),
            mock.patch.object(pypackages, "fetch_pypi", lambda names: pypi),
            mock.patch.object(toolchain, "check_python", lambda: ([], "ok")),
            mock.patch.object(toolchain, "check_volta", lambda skip_ids: ([], "ok", "")),
            mock.patch.object(toolchain, "check_node", lambda extra_note: ([], "ok")),
            mock.patch.object(mcp_configs, "check_mcp_configs", lambda root: ([], "ok")),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        results, status = run.run_checks({"cli_tools": []}, "skipped")
        record(results)
        unread = [r for r in results if r["name"] == "gone/requirements.txt"]
        self.assertEqual(len(unread), 1)
        self.assertEqual(unread[0]["change"], "lookup failed")
        self.assertIn("could not read", unread[0]["note"])
        self.assertNotEqual(status["Declarations"], "ok")
        # The other file and the later sections still ran.
        self.assertEqual(status["Python packages"], "ok")
        self.assertIn("Docker", status)
        self.assertIn("MCP configs", status)
        self.assertTrue(any(r["category"] == "Docker" for r in results))

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(run, "_load_config", lambda: {"cli_tools": []}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = run.main(["--docker-desktop", "skipped"])
        self.assertEqual(code, 2)
        self.assertFalse(self.last_run.exists())
        self.assertIn("gone/requirements.txt", out.getvalue())
        self.assertIn("Action: failed", self.log_text().splitlines()[-1])
        # Positive control: with the file present the same run is complete.
        (root / "gone").mkdir()
        (root / "gone" / "requirements.txt").write_text("", encoding="utf-8", newline="\n")
        with mock.patch.object(run, "_load_config", lambda: {"cli_tools": []}), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--docker-desktop", "skipped"]), 0)


class TestRequirementsThroughRun(RunHarness):
    """Requirements files through the real scan and package check: a direct URL
    declaration (cross-review R15-2) and a constraints file (R16-1)."""

    def run_with(self, line, pypi_reply, extra_files=None, pip_settings=([], None),
                 git_error=None, dist_errors=(), installed=None):
        import mcp_configs
        import requirements_scan
        import toolchain

        root = Path(self._tmp.name) / "root"
        root.mkdir(exist_ok=True)
        (root / "requirements.txt").write_text(line, encoding="utf-8", newline="\n")
        for name, text in (extra_files or {}).items():
            (root / name).write_text(text, encoding="utf-8", newline="\n")
        installed = installed or {"demo": {"name": "demo", "version": "1.0.0", "requires": []}}
        listing = ([], git_error) if git_error else (["requirements.txt"], None)

        def fake_installed(errors=None):
            errors.extend(dist_errors)
            return installed

        patches = [
            mock.patch.object(run, "_PROJECT_ROOT", root),
            mock.patch.object(requirements_scan, "find_requirement_files",
                              lambda _git: listing),
            mock.patch.object(pypackages, "installed_distributions", fake_installed),
            mock.patch.object(pypackages, "fetch_pypi",
                              lambda names: {n: pypi_reply if n == "demo" else
                                             ({"info": {"version": "1.0"},
                                               "releases": {"1.0": [{"yanked": False}]}}, None)
                                             for n in names}),
            mock.patch.object(toolchain, "check_python", lambda: ([], "ok")),
            mock.patch.object(toolchain, "check_volta", lambda skip_ids: ([], "ok", "")),
            mock.patch.object(toolchain, "check_node", lambda extra_note: ([], "ok")),
            mock.patch.object(mcp_configs, "check_mcp_configs", lambda root: ([], "ok")),
            mock.patch.object(run, "_load_config", lambda: {"cli_tools": []}),
            mock.patch.object(pypackages, "index_settings",
                              lambda environ, run_: pip_settings),
        ]
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
            code = run.main(["--docker-desktop", "skipped", "--suggest-commands"])
        return code, out.getvalue()

    def test_direct_url_gets_no_pypi_command(self):
        newer = ({"info": {"version": "2.0.0"},
                  "releases": {"1.0.0": [{"yanked": False}], "2.0.0": [{"yanked": False}]}},
                 None)
        url_line = "demo @ https://example.org/demo-1.0.0-py3-none-any.whl\n"
        for reply in (newer, (None, "HTTP 404")):
            with self.subTest(reply=reply):
                code, out = self.run_with(url_line, reply)
                self.assertEqual(code, 0)
                self.assertIn("checked by hand", out)
                self.assertIn("installed from a URL", out)
                self.assertNotIn("pip install", out)
                self.assertTrue(self.last_run.exists())
                self.last_run.unlink()
        # Positive control: declared by name, the same package gets the command.
        code, out = self.run_with("demo\n", newer)
        self.assertEqual(code, 0)
        self.assertIn('"demo==2.0.0"', out)

    def test_byte_order_mark_is_read_as_pip_reads_it(self):
        """Sweep after R16, group B: a file saved with a BOM is not invalid."""
        newer = ({"info": {"version": "2.0.0"},
                  "releases": {"1.0.0": [{"yanked": False}], "2.0.0": [{"yanked": False}]}},
                 None)
        code, out = self.run_with(chr(0xFEFF) + "demo\n", newer)
        self.assertEqual(code, 0)
        self.assertNotIn("invalid", out)
        self.assertIn('"demo==2.0.0"', out)

    def test_constraints_file_holds_through_the_report(self):
        """Cross-review R16-1: a cap in a -c file reaches the report."""
        newer = ({"info": {"version": "2.0.0"},
                  "releases": {"1.0.0": [{"yanked": False}], "2.0.0": [{"yanked": False}]}},
                 None)
        code, out = self.run_with("-c constraints.txt\ndemo>=1\n", newer,
                                  {"constraints.txt": "demo<2\n"})
        self.assertEqual(code, 0)
        self.assertIn("held by constraints.txt (<2)", out)
        self.assertNotIn("pip install", out)
        self.last_run.unlink()
        # A -c file that does not exist makes the run incomplete.
        (Path(self._tmp.name) / "root" / "constraints.txt").unlink()
        code, out = self.run_with("-c constraints.txt\ndemo>=1\n", newer)
        self.assertEqual(code, 2)
        self.assertIn("constraints.txt", out)
        self.assertFalse(self.last_run.exists())
        self.assertIn("Action: failed", self.log_text().splitlines()[-1])

    NEWER = ({"info": {"version": "2.0.0"},
              "releases": {"1.0.0": [{"yanked": False}], "2.0.0": [{"yanked": False}]}}, None)

    def test_index_option_in_the_parent_covers_an_included_file(self):
        """Cross-review R17-2, through the report."""
        code, out = self.run_with("--index-url https://x/simple\n-r vendor.txt\n", self.NEWER,
                                  {"vendor.txt": "demo>=1\n"})
        self.assertEqual(code, 0)
        self.assertIn("checked by hand", out)
        self.assertIn("--index-url in requirements.txt", out)
        self.assertNotIn("pip install", out)
        self.assertNotIn("https://x", out)

    def test_pip_settings_withhold_every_command(self):
        """Sweep after R17-2: pip's environment and config point every install."""
        code, out = self.run_with("demo\n", self.NEWER, pip_settings=(["PIP_INDEX_URL"], None))
        self.assertEqual(code, 0)
        self.assertIn("pip is set to use another package index (PIP_INDEX_URL)", out)
        self.assertNotIn("pip install", out)
        self.last_run.unlink()
        # pip's config cannot be read: the run is incomplete and no command is shown.
        code, out = self.run_with("demo\n", self.NEWER,
                                  pip_settings=([], "pip config list failed: boom"))
        self.assertEqual(code, 2)
        self.assertIn("pip settings", out)
        self.assertIn("pip config, which could not be read", out)
        self.assertNotIn("pip install", out)
        self.assertFalse(self.last_run.exists())

    def test_an_unread_limit_withholds_every_command(self):
        """Cross-review R18-1 and its sweep: a limit that could not be read may cap
        the update, so the update is listed with no command."""
        cases = [
            ("missing -c file", 2, dict(line="-c constraints.txt\ndemo>=1\n"),
             "constraints.txt"),
            ("URL reference", 2, dict(line="-c https://x/pins.txt\ndemo>=1\n"),
             "a URL reference"),
            ("invalid line", 0, dict(line="demo>=1\nnot a valid line !!\n"), "invalid"),
            ("marker that cannot be evaluated", 2,
             dict(line='demo>=1\nother<2; python_version ~= "abc"\n'), "could not be evaluated"),
            ("git cannot list the files", 2,
             dict(line="demo\n", git_error="git could not list requirements files (exit 128)"),
             "could not be listed"),
            ("installed package unreadable", 2,
             dict(line="demo\n", dist_errors=[("broken", "its metadata could not be read")]),
             "metadata could not be read"),
        ]
        for label, exit_code, kwargs, shown in cases:
            with self.subTest(label=label):
                line = kwargs.pop("line")
                code, out = self.run_with(line, self.NEWER, **kwargs)
                self.assertEqual(code, exit_code)
                self.assertIn(shown, out)
                self.assertIn("demo", out)
                self.assertIn("command withheld", out)
                self.assertNotIn("pip install", out)
                if self.last_run.exists():
                    self.last_run.unlink()
        # Positive control: the same -c file, readable and with no cap on demo,
        # gives the command back.
        code, out = self.run_with("-c constraints.txt\ndemo>=1\n", self.NEWER,
                                  {"constraints.txt": "other<5\n"})
        self.assertEqual(code, 0)
        self.assertIn('"demo==2.0.0"', out)
        self.assertNotIn("command withheld", out)

    def test_a_reference_that_names_no_file_makes_the_run_incomplete(self):
        """Cross-review R22-1: a half-written -r or -c line is a failed row, so the
        cap it was meant to bring in is never silently dropped."""
        for line in ("-c\ndemo>=1\n", "--constraint=\ndemo>=1\n", '-r ""\ndemo\n'):
            with self.subTest(line=line):
                code, out = self.run_with(line, self.NEWER)
                self.assertEqual(code, 2)
                self.assertIn("names no file", out)
                self.assertIn("command withheld", out)
                self.assertNotIn("pip install", out)
                self.assertFalse(self.last_run.exists())
                self.assertIn("Action: failed", self.log_text().splitlines()[-1])
        # Positive control: the same line naming a readable file completes.
        code, out = self.run_with("-c pins.txt\ndemo>=1\n", self.NEWER, {"pins.txt": "other<5\n"})
        self.assertEqual(code, 0)
        self.assertIn('"demo==2.0.0"', out)

    def test_a_dependency_under_another_index_gets_no_command(self):
        """Cross-review R22-2, through the report: the declared parent and its
        undeclared dependency are both checked by hand."""
        installed = {"demo": {"name": "demo", "version": "1.0.0", "requires": []},
                     "parent": {"name": "parent", "version": "1.0",
                                "requires": ["demo>=1"]}}
        code, out = self.run_with("--index-url https://x/simple\nparent\n", self.NEWER,
                                  installed=installed)
        self.assertEqual(code, 0)
        self.assertIn("not declared in any requirements file", out)
        self.assertNotIn("pip install", out)
        self.assertNotIn("https://x", out)
        self.last_run.unlink()
        # Positive control: with PyPI only, the dependency gets its command.
        code, out = self.run_with("parent\n", self.NEWER, installed=installed)
        self.assertEqual(code, 0)
        self.assertIn('"demo==2.0.0"', out)

    def test_command_keeps_the_extras_wanted_of_the_package(self):
        """Cross-review R20-1 and its sweep: the command names every extra the
        project or an installed package wants, so the upgrade installs what a new
        release's extra adds."""
        def with_parent(requires):
            return {"demo": {"name": "demo", "version": "1.0.0", "requires": []},
                    "parent": {"name": "parent", "version": "1.0", "requires": requires}}

        cases = [("declared extra", dict(line="demo[cli]>=1\n")),
                 ("two declarations, two extras",
                  dict(line="demo[cli]>=1\n-r more.txt\n", extra_files={"more.txt": "demo[gui]\n"})),
                 ("extra an installed package requires",
                  dict(line="demo\n", installed=with_parent(["demo[cli]>=1"])))]
        expected = {"declared extra": '"demo[cli]==2.0.0"',
                    "two declarations, two extras": '"demo[cli,gui]==2.0.0"',
                    "extra an installed package requires": '"demo[cli]==2.0.0"'}
        for label, kwargs in cases:
            with self.subTest(label=label):
                line = kwargs.pop("line")
                code, out = self.run_with(line, self.NEWER, **kwargs)
                self.assertEqual(code, 0)
                self.assertIn(expected[label], out)
                self.assertNotIn('"demo==2.0.0"', out)
                self.last_run.unlink()
        # Positive controls: no extra wanted, or one whose marker is false here,
        # leaves the plain command.
        for kwargs in (dict(), dict(installed=with_parent(
                ['demo[cli]>=1; sys_platform == "no-such"']))):
            code, out = self.run_with("demo\n", self.NEWER, **kwargs)
            self.assertIn('"demo==2.0.0"', out)
            self.assertNotIn("demo[", out)
            self.last_run.unlink()

    def test_a_limit_that_cannot_be_judged_withholds_the_command(self):
        """Cross-review R19-2 and its sweep: an installed requirement that does not
        parse, or a latest version that does not parse against a limit, never
        leaves a command."""
        def with_parent(requires):
            return {"demo": {"name": "demo", "version": "1.0.0", "requires": []},
                    "parent": {"name": "parent", "version": "1.0", "requires": requires}}

        odd = ({"info": {"version": "banana"},
                "releases": {"1.0.0": [{"yanked": False}], "banana": [{"yanked": False}]}}, None)
        cases = [
            ("installed requirement that does not parse",
             dict(line="demo\n", installed=with_parent(["demo <2 !!!"])),
             ["cannot be parsed", "command withheld"]),
            ("latest that does not parse, project cap", dict(line="demo<3\n", reply=odd),
             ["cannot be compared with <3 in requirements.txt"]),
            ("latest that does not parse, installed limit",
             dict(line="demo\n", reply=odd, installed=with_parent(["demo<3"])),
             ["cannot be checked against <3 required by installed parent"]),
        ]
        for label, kwargs, shown in cases:
            with self.subTest(label=label):
                line, reply = kwargs.pop("line"), kwargs.pop("reply", self.NEWER)
                code, out = self.run_with(line, reply, **kwargs)
                self.assertEqual(code, 0)  # a problem, never an incomplete run
                for text in shown:
                    self.assertIn(text, out)
                self.assertNotIn('pip install "demo==', out)
                self.last_run.unlink()
        # Positive controls: a requirement that parses and allows the update, and a
        # latest that does not parse with no limit on it, keep their commands.
        code, out = self.run_with("demo\n", self.NEWER, installed=with_parent(["demo<3"]))
        self.assertIn('"demo==2.0.0"', out)
        code, out = self.run_with("demo\n", odd)
        self.assertIn('"demo==banana"', out)


class TestNullHubDigest(RunHarness):
    """Cross-review R10-2: a null Docker Hub digest ends in exit 2, not a crash."""

    def test_null_digest_run_is_incomplete(self):
        import functools

        import docker_check
        import mcp_configs
        import pypackages
        import requirements_scan
        import toolchain

        local = "sha256:" + "e48f59cd" * 8

        def fake_docker(argv, timeout=20):
            joined = " ".join(argv)
            if "Server.Version" in joined:
                return 0, "29.0.1"
            if "Platform.Name" in joined:
                return 0, "Docker Desktop 4.52.0 (210000)"
            if "image inspect" in joined:
                return 0, f"python@{local}"
            return 0, ""

        hub = {"digest": None}
        real_check = docker_check.check_docker
        patches = [
            mock.patch.object(docker_check, "check_docker", functools.partial(
                real_check, run=fake_docker, get=lambda url: hub,
                which=lambda name: "docker")),
            mock.patch.object(requirements_scan, "find_requirement_files",
                              lambda _git: ([], None)),
            mock.patch.object(pypackages, "installed_distributions", lambda errors=None: {}),
            mock.patch.object(pypackages, "fetch_pypi", lambda names: {}),
            mock.patch.object(toolchain, "check_python", lambda: ([], "ok")),
            mock.patch.object(toolchain, "check_volta", lambda skip_ids: ([], "ok", "")),
            mock.patch.object(toolchain, "check_node", lambda extra_note: ([], "ok")),
            mock.patch.object(mcp_configs, "check_mcp_configs", lambda root: ([], "ok")),
            mock.patch.object(run, "_load_config", lambda: {"cli_tools": []}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = run.main(["--docker-desktop", "already current"])
        self.assertEqual(code, 2)
        self.assertFalse(self.last_run.exists())
        self.assertIn("no usable digest", out.getvalue())
        self.assertIn("Action: failed", self.log_text().splitlines()[-1])
        # Positive control: a real digest completes the same run.
        hub["digest"] = local
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--docker-desktop", "already current"]), 0)
        self.assertTrue(self.last_run.is_file())


class TestMalformedMcpConfig(RunHarness):
    """Cross-review R11-3: a list where servers belong ends in exit 2, not a crash."""

    def test_list_of_servers_run_is_incomplete(self):
        import json

        import mcp_configs
        import pypackages
        import requirements_scan
        import toolchain

        project = Path(self._tmp.name) / "project"
        home = Path(self._tmp.name) / "home"
        project.mkdir()
        home.mkdir()
        config = project / ".mcp.json"
        config.write_text(json.dumps({"mcpServers": [{"command": "python"}]}),
                          encoding="utf-8", newline="\n")
        real_check = mcp_configs.check_mcp_configs
        patches = [
            mock.patch.object(mcp_configs, "check_mcp_configs", lambda root: real_check(
                project, home=home, which=lambda name: "/bin/" + name)),
            mock.patch.object(requirements_scan, "find_requirement_files",
                              lambda _git: ([], None)),
            mock.patch.object(pypackages, "installed_distributions", lambda errors=None: {}),
            mock.patch.object(pypackages, "fetch_pypi", lambda names: {}),
            mock.patch.object(toolchain, "check_python", lambda: ([], "ok")),
            mock.patch.object(toolchain, "check_volta", lambda skip_ids: ([], "ok", "")),
            mock.patch.object(toolchain, "check_node", lambda extra_note: ([], "ok")),
            mock.patch.object(run, "_load_config", lambda: {"cli_tools": []}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        bad = [({"mcpServers": [{"command": "python"}]}, "mcpServers is a list"),
               # Cross-review R13-1: a numeric argument.
               ({"mcpServers": {"s": {"command": "python", "args": [42]}}},
                "args item 1 is a int")]
        for data, message in bad:
            with self.subTest(message=message):
                config.write_text(json.dumps(data), encoding="utf-8", newline="\n")
                out = io.StringIO()
                with contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(io.StringIO()):
                    code = run.main(["--docker-desktop", "skipped"])
                self.assertEqual(code, 2)
                self.assertFalse(self.last_run.exists())
                self.assertIn(message, out.getvalue())
                self.assertIn("Action: failed", self.log_text().splitlines()[-1])
        # Positive control: the same server as a table completes the run.
        config.write_text(json.dumps({"mcpServers": {"s": {"command": "python"}}}),
                          encoding="utf-8", newline="\n")
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--docker-desktop", "skipped"]), 0)
        self.assertTrue(self.last_run.is_file())


class TestEmptyRegistryVersion(RunHarness):
    """Cross-review R13-2: a blank latest version ends in exit 2, not an update."""

    def test_blank_tag_run_is_incomplete(self):
        import functools

        import checkers
        import mcp_configs
        import pypackages
        import requirements_scan
        import toolchain

        git = {"name": "Git", "command": "git", "required": True,
               "version_regex": r"(\d+\.\d+\.\d+)",
               "latest": {"source": "github", "id": "git-for-windows/git"}}
        hub = {"tag_name": ""}
        real_check = checkers.check_cli_tool
        patches = [
            mock.patch.object(checkers, "check_cli_tool", functools.partial(
                real_check, which=lambda name: "/usr/bin/git",
                run=lambda argv, timeout=20: (0, "git version 2.56.1"),
                get=lambda url: hub)),
            mock.patch.object(requirements_scan, "find_requirement_files",
                              lambda _git: ([], None)),
            mock.patch.object(pypackages, "installed_distributions", lambda errors=None: {}),
            mock.patch.object(pypackages, "fetch_pypi", lambda names: {}),
            mock.patch.object(toolchain, "check_python", lambda: ([], "ok")),
            mock.patch.object(toolchain, "check_volta", lambda skip_ids: ([], "ok", "")),
            mock.patch.object(toolchain, "check_node", lambda extra_note: ([], "ok")),
            mock.patch.object(mcp_configs, "check_mcp_configs", lambda root: ([], "ok")),
            mock.patch.object(run, "_load_config", lambda: {"cli_tools": [git]}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = run.main(["--docker-desktop", "skipped"])
        self.assertEqual(code, 2)
        self.assertFalse(self.last_run.exists())
        self.assertIn("no version", out.getvalue())
        self.assertIn("0 update(s) available; 1 check(s) did not run", out.getvalue())
        self.assertIn("Action: failed", self.log_text().splitlines()[-1])
        # Positive control: a real tag completes the same run.
        hub["tag_name"] = "v2.56.1"
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--docker-desktop", "skipped"]), 0)
        self.assertTrue(self.last_run.is_file())


class TestHalfWrittenCliConfig(RunHarness):
    """Cross-review R14-1: a bare "-" in cli_tools ends in exit 2, not a crash."""

    def test_invalid_cli_entries_make_the_run_incomplete(self):
        import functools

        import checkers
        import mcp_configs
        import pypackages
        import requirements_scan
        import toolchain
        import yaml

        git = {"name": "Git", "command": "git", "version_regex": r"(\d+\.\d+\.\d+)",
               "latest": {"source": "github", "id": "git-for-windows/git"}}
        checked = []
        real_check = checkers.check_cli_tool

        def spy(spec):
            checked.append(spec["name"])
            return functools.partial(
                real_check, which=lambda name: "/usr/bin/git",
                run=lambda argv, timeout=20: (0, "git version 2.56.1"),
                get=lambda url: {"tag_name": "v2.56.1"})(spec)

        config = {"cli_tools": [git]}
        patches = [
            mock.patch.object(checkers, "check_cli_tool", spy),
            mock.patch.object(requirements_scan, "find_requirement_files",
                              lambda _git: ([], None)),
            mock.patch.object(pypackages, "installed_distributions", lambda errors=None: {}),
            mock.patch.object(pypackages, "fetch_pypi", lambda names: {}),
            mock.patch.object(toolchain, "check_python", lambda: ([], "ok")),
            mock.patch.object(toolchain, "check_volta", lambda skip_ids: ([], "ok", "")),
            mock.patch.object(toolchain, "check_node", lambda extra_note: ([], "ok")),
            mock.patch.object(mcp_configs, "check_mcp_configs", lambda root: ([], "ok")),
            mock.patch.object(run, "_load_config", lambda: dict(config)),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        # A bare "-" is what YAML turns into a null entry.
        bare = yaml.safe_load("cli_tools:\n  - name: Git\n  -\n")["cli_tools"]
        self.assertIsNone(bare[1])
        cases = [([git, None], "cli_tools entry 2"),
                 ({"name": "Git"}, "cli_tools is a dict"),
                 ([dict(git, latest="npm")], "latest is a str"),
                 # Cross-review R16-2: a mistyped version_regex, through the real check.
                 ([dict(git, version_regex="(")], "not a valid pattern")]
        for tools, message in cases:
            with self.subTest(message=message):
                config["cli_tools"], checked[:] = tools, []
                out = io.StringIO()
                with contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(io.StringIO()):
                    code = run.main(["--docker-desktop", "skipped"])
                self.assertEqual(code, 2)
                self.assertFalse(self.last_run.exists())
                self.assertIn(message, out.getvalue())
                self.assertIn("Action: failed", self.log_text().splitlines()[-1])
        # The valid entry beside the bad one was still checked.
        config["cli_tools"], checked[:] = [git, None], []
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            run.main(["--docker-desktop", "skipped"])
        self.assertEqual(checked, ["Git"])
        # Positive control: the valid entry alone completes the run.
        config["cli_tools"] = [git]
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run.main(["--docker-desktop", "skipped"]), 0)
        self.assertTrue(self.last_run.is_file())


class TestConfigThroughRun(RunHarness):
    """Sweep after R16, group A: a mis-shaped sources.yaml ends in exit 2, not a crash."""

    def setUp(self):
        super().setUp()
        import mcp_configs
        import requirements_scan
        import toolchain

        self.holder = holder = {"config": None}
        patches = [
            mock.patch.object(requirements_scan, "find_requirement_files",
                              lambda _git: ([], None)),
            mock.patch.object(pypackages, "installed_distributions", lambda errors=None: {}),
            mock.patch.object(pypackages, "fetch_pypi", lambda names: {}),
            mock.patch.object(toolchain, "check_python", lambda: ([], "ok")),
            mock.patch.object(toolchain, "check_volta", lambda skip_ids: ([], "ok", "")),
            mock.patch.object(toolchain, "check_node", lambda extra_note: ([], "ok")),
            mock.patch.object(mcp_configs, "check_mcp_configs", lambda root: ([], "ok")),
            mock.patch.object(run, "_load_config", lambda: holder["config"]),
            mock.patch.object(landscape, "_load_research",
                              lambda: self.fail("research must not run on a bad config")),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def go(self, config, *extra):
        self.holder["config"] = config
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = run.main(["--docker-desktop", "skipped", *extra])
        return code, out.getvalue()

    def assert_incomplete(self, code, out, message):
        self.assertEqual(code, 2)
        self.assertIn("CONFIG", out)
        self.assertIn(message, out)
        self.assertFalse(self.last_run.exists())
        self.assertIn("Action: failed", self.log_text().splitlines()[-1])

    def test_bad_config_makes_the_run_incomplete(self):
        go = self.go
        cases = [(["a"], "sources.yaml is a list, not a table"),
                 ({"python_deps": False}, "python_deps is a bool, not a table"),
                 ({"docker": "x"}, "docker is a str, not a table"),
                 ({"cli_tool": []}, "unknown key 'cli_tool'")]
        for config, message in cases:
            with self.subTest(message=message):
                self.assert_incomplete(*go(config), message)
        # Positive control: a well-formed config completes.
        self.assertEqual(go({"cli_tools": []})[0], 0)
        self.assertTrue(self.last_run.is_file())

    def test_falsy_or_empty_file_is_not_an_empty_config(self):
        """Cross-review R17-1: the real loader hands YAML's value over as it is."""
        path = Path(self._tmp.name) / "sources.yaml"
        with mock.patch.object(run, "_CONFIG_PATH", path):
            for text, message in (("false\n", "sources.yaml is a bool, not a table"),
                                  ("[]\n", "sources.yaml is a list, not a table"),
                                  ("0\n", "sources.yaml is an int, not a table"),
                                  ("", "sources.yaml is empty"),
                                  ("# only a comment\n", "sources.yaml is empty")):
                with self.subTest(text=text):
                    path.write_text(text, encoding="utf-8", newline="\n")
                    self.assert_incomplete(*self.go(_REAL_LOAD_CONFIG()), message)
            # Positive control: a real table loads and completes.
            path.write_text("cli_tools: []\n", encoding="utf-8", newline="\n")
            self.assertEqual(self.go(_REAL_LOAD_CONFIG())[0], 0)
            self.assertTrue(self.last_run.is_file())

    def test_unparsable_or_unreadable_file_is_a_failed_row(self):
        """Cross-review R18-2 and its sweep: run.main itself loads the file, and a
        YAML mistake, a key given twice or bytes that are not UTF-8 end in a failed
        Config row, a report and a log entry, never a traceback."""
        path = Path(self._tmp.name) / "sources.yaml"
        cases = [(b"cli_tools: [\n", "could not be parsed"),
                 (b"cli_tools: [\n", "line 2, column 1"),
                 (b"cli_tools: []\ncli_tools: []\n", "found duplicate key 'cli_tools'"),
                 (b"cli_tools:\n  - name: a\n    name: b\n", "duplicate key 'name' (line 3"),
                 (b"cli_tools: [\xff]\n", "could not be read as UTF-8")]
        with mock.patch.object(run, "_CONFIG_PATH", path), \
                mock.patch.object(run, "_load_config", _REAL_LOAD_CONFIG):
            for data, message in cases:
                with self.subTest(message=message):
                    path.write_bytes(data)
                    code, out = self.go(None)
                    self.assert_incomplete(code, out, message)
                    self.assertNotIn("Traceback", out)
                    code, out = self.go(None, "--landscape")
                    self.assertIn("config unreadable: sources.yaml could not be", out)
            # Positive control: the same file, written correctly, completes.
            path.write_bytes(b"cli_tools: []\n")
            self.assertEqual(self.go(None)[0], 0)
            self.assertTrue(self.last_run.is_file())

    def test_a_key_with_no_value_makes_the_run_incomplete(self):
        """Cross-review R21-1: a half-written sources.yaml never checks less without
        a word, read through the real loader."""
        path = Path(self._tmp.name) / "sources.yaml"
        tool = (b"cli_tools:\n  - name: Git\n    command: git\n    required:\n"
                b"    latest: {source: github, id: git-for-windows/git}\n")
        cases = [(b"cli_tools:\n", "cli_tools is empty"),
                 (tool, "required is empty"),
                 (b"cli_tools: []\ndocker:\n", "docker is empty")]
        with mock.patch.object(run, "_CONFIG_PATH", path), \
                mock.patch.object(run, "_load_config", _REAL_LOAD_CONFIG):
            for data, message in cases:
                with self.subTest(message=message):
                    path.write_bytes(data)
                    code, out = self.go(None)
                    self.assert_incomplete(code, out, message)
                    self.assertNotIn("Everything is up to date.", out)
            # Positive control: an explicit empty list completes.
            path.write_bytes(b"cli_tools: []\n")
            self.assertEqual(self.go(None)[0], 0)
            self.assertTrue(self.last_run.is_file())

    def test_loader_refusals_and_merge_keys(self):
        path = Path(self._tmp.name) / "sources.yaml"
        with mock.patch.object(run, "_CONFIG_PATH", path):
            path.write_bytes(b"cli_tools: []\n")
            with mock.patch.object(run, "open", create=True,
                                   side_effect=PermissionError(13, "Permission denied")):
                with self.assertRaises(run.ConfigUnreadable) as caught:
                    _REAL_LOAD_CONFIG()
            self.assertIn("PermissionError: Permission denied", str(caught.exception))
            self.assertNotIn(str(path), str(caught.exception))
            # A merge key may be overridden by an explicit key, as YAML allows.
            path.write_bytes(b"cli_tools:\n  - &g {name: a, command: a}\n"
                             b"  - <<: *g\n    name: b\n")
            self.assertEqual([t["name"] for t in _REAL_LOAD_CONFIG()["cli_tools"]], ["a", "b"])

    def test_bad_landscape_section_never_makes_the_run_incomplete(self):
        """Cross-review R17-3: landscape is advisory with or without --landscape."""
        for landscape_value in ([], "x", {"enabled": True, "watch": ["Codex"]},
                                {"enabeld": True}):
            with self.subTest(landscape=landscape_value):
                config = {"cli_tools": [], "landscape": landscape_value}
                code, out = self.go(config)
                self.assertEqual(code, 0)
                self.assertNotIn("CONFIG", out)
                self.assertTrue(self.last_run.is_file())
                self.last_run.unlink()
                code, out = self.go(config, "--landscape")
                self.assertEqual(code, 0)
                self.assertIn("config unreadable", out)
                self.assertTrue(self.last_run.is_file())
                self.last_run.unlink()


class TestDockerDesktopAnswer(RunHarness):
    """Plan test 11."""

    def test_flag_required(self):
        for argv in ([], ["--docker-desktop", "   "]):
            code, _out, err = self.main(argv)
            self.assertEqual(code, 1)
            self.assertIn("--docker-desktop is required", err)
        self.assertEqual(self.check_calls, 0)
        self.assertEqual(self.log_text(), "")

    def test_answer_in_started_entry_even_when_incomplete(self):
        code, _out, _err = self.main(["--docker-desktop", "updated to 4.52.0"],
                                     rows=FAILED_ROWS,
                                     status={"Python packages": "1 lookup(s) failed"})
        self.assertEqual(code, 2)
        lines = self.log_text().splitlines()
        self.assertIn("Action: started", lines[0])
        self.assertIn("updated to 4.52.0", lines[0])
        self.assertIn("Action: failed", lines[1])


class TestLandscapeAdvisory(RunHarness):
    """Plan test 12."""

    def _landscape_run(self, research):
        with mock.patch.object(landscape, "_load_research", research):
            return self.main(["--landscape", "--docker-desktop", "skipped"],
                             config=LANDSCAPE_ON)

    def test_failed_product_research(self):
        def failing(topic, sources=5):
            raise RuntimeError("network down")
        code, out, _err = self._landscape_run(lambda: failing)
        self.assertEqual(code, 0)
        self.assertTrue(self.last_run.is_file())
        self.assertIn("Action: completed", self.log_text())
        self.assertIn("! Tool: research failed", out)
        self.assertNotIn("CHECKS THAT DID NOT RUN", out)

    def test_web_research_unavailable(self):
        def unavailable():
            raise ImportError("no skill")
        code, out, _err = self._landscape_run(unavailable)
        self.assertEqual(code, 0)
        self.assertIn("Could not run landscape watch", out)
        self.assertIn("Action: completed", self.log_text())

    def test_landscape_disabled(self):
        with mock.patch.object(landscape, "_load_research", lambda: None):
            code, out, _err = self.main(
                ["--landscape", "--docker-desktop", "skipped"],
                config={"landscape": {"enabled": False}})
        self.assertEqual(code, 0)
        self.assertIn("disabled", out)
        self.assertTrue(self.last_run.is_file())


if __name__ == "__main__":
    unittest.main()
