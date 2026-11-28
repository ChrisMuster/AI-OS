#!/usr/bin/env python3
"""Python packages and declarations (plan tests 1, 3 and 14).

No network: PyPI responses are built in the test, installed distributions are
plain dicts, and requirements text is parsed from strings.
"""
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import pypackages  # noqa: E402
import report  # noqa: E402
import requirements_scan as scan  # noqa: E402
from rowlog import record  # noqa: E402


def dist(name, version, requires=()):
    return {"name": name, "version": version, "requires": list(requires)}


def installed_map(*dists):
    from packaging.utils import canonicalize_name
    return {canonicalize_name(d["name"]): d for d in dists}


def pypi(latest, releases=None, yanked=(), requires=None):
    """A PyPI reply. *requires* maps a version to its files' ``requires_python``."""
    versions = releases if releases is not None else [latest]
    requires = requires or {}
    return {"info": {"version": latest, "requires_python": requires.get(latest)},
            "releases": {v: [{"yanked": v in yanked, "requires_python": requires.get(v)}]
                         for v in versions}}


def run_check(installed, pypi_map, req_text="", path="requirements.txt",
              python_version="3.13.1"):
    """Run declarations and packages the way run.py does. Returns all rows."""
    decls = scan.parse_requirements(path, req_text)
    decl_rows, active = scan.check_declarations(decls, installed)
    limits = scan.parent_limits(installed, scan.requested_extras(active))
    from packaging.utils import canonicalize_name
    data = {canonicalize_name(k): (v, None) if not isinstance(v, str) else (None, v)
            for k, v in pypi_map.items()}
    rows, held, status = pypackages.check_packages(installed, active, data, limits,
                                                   python_version)
    return record(rows + decl_rows + held), status


def by_name(rows, name):
    return [r for r in rows if r["name"] == name]


class TestLookupFailure(unittest.TestCase):
    """Plan test 1."""

    def test_failed_lookup_makes_run_incomplete(self):
        installed = installed_map(dist("requests", "2.31.0"), dist("oddpkg", "abc"))
        rows, status = run_check(installed, {"requests": "HTTP 503",
                                             "oddpkg": pypi("def")})
        self.assertNotEqual(status, "ok")
        failed_row = by_name(rows, "requests")[0]
        self.assertEqual(failed_row["change"], "lookup failed")
        self.assertNotIn("upgrade", failed_row)
        unknown_row = by_name(rows, "oddpkg")[0]
        self.assertEqual(unknown_row["change"], "unknown")
        self.assertIn("upgrade", unknown_row)
        self.assertEqual(report.count_updates(rows), 1)

        text = report.build_report(rows, {"Python packages": status}, "ts",
                                   suggest_commands=True)
        self.assertIn("CHECKS THAT DID NOT RUN", text)
        self.assertIn("results are incomplete", text)
        self.assertNotIn("Everything is up to date.", text)
        self.assertIn('pip install "oddpkg==def"', text)
        self.assertEqual(text.count("->"), 1)


class TestDeclarations(unittest.TestCase):
    """Plan test 3."""

    def test_missing_mismatch_invalid_include_two_files(self):
        installed = installed_map(dist("requests", "2.31.0"))
        text = ("-r other.txt\n# comment\nrequests>=2.32\nabsentpkg>=1\n"
                "not a valid line !!\n")
        decls = scan.parse_requirements("a/requirements.txt", text)
        decls += scan.parse_requirements("b/requirements.txt", "requests<3\n")
        rows, _active = scan.check_declarations(decls, installed)
        record(rows)
        changes = sorted((r["name"], r["change"]) for r in rows)
        self.assertIn(("requests", "mismatch"), changes)
        self.assertIn(("absentpkg", "missing"), changes)
        self.assertEqual(len([r for r in rows if r["change"] == "invalid"]), 1)
        self.assertFalse(any("other.txt" in r["name"] for r in rows))
        # The b/ declaration is satisfied, so only a/ reports requests.
        self.assertEqual(len(by_name(rows, "requests")), 1)
        self.assertIn("a/requirements.txt", by_name(rows, "requests")[0]["note"])

    def test_names_are_compared_canonically(self):
        installed = installed_map(dist("PyYAML", "6.0.2"), dist("python-dateutil", "2.9.0"))
        decls = scan.parse_requirements("r.txt", "pyyaml>=6\npython_dateutil<3\n")
        rows, _active = scan.check_declarations(decls, installed)
        record(rows)
        self.assertEqual(rows, [])
        # Positive control: joining on the names as written misses both packages.
        by_written_name = {d["name"]: d for d in installed.values()}
        for decl in decls:
            self.assertIsNone(by_written_name.get(decl["req"].name))

    def test_markers(self):
        installed = installed_map()
        decls = scan.parse_requirements(
            "r.txt", 'herepkg>=1; python_version >= "3"\n'
                     'elsewhere>=1; sys_platform == "no-such-platform"\n')
        rows, _active = scan.check_declarations(decls, installed)
        record(rows)
        self.assertEqual(by_name(rows, "herepkg")[0]["change"], "missing")
        self.assertEqual(by_name(rows, "elsewhere")[0]["change"], "not for this platform")

    def test_extras(self):
        base = dist("mcp", "2.3.0", requires=['typer>=0.12; extra == "cli"', "httpx>=0.27"])
        decls = scan.parse_requirements("biblio/requirements.txt", "mcp[cli]>=2\n")
        rows, _ = scan.check_declarations(decls, installed_map(base, dist("httpx", "0.28.0")))
        record(rows)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "typer")
        self.assertEqual(rows[0]["change"], "missing")
        self.assertIn("mcp[cli]", rows[0]["note"])
        rows, _ = scan.check_declarations(
            decls, installed_map(base, dist("httpx", "0.28.0"), dist("typer", "0.15.0")))
        self.assertEqual(rows, [])

    def test_find_requirement_files(self):
        listing = "\0".join(["requirements.txt", "skills/x/requirements.txt",
                             ".venv/lib/requirements.txt",
                             "workflows/review-orchestration/runs/r1/requirements.txt",
                             "docs/requirements-notes.md", "a/requirements-dev.txt", ""])
        calls = []

        def fake_run(argv):
            calls.append(argv)
            return 0, listing

        paths, error = scan.find_requirement_files(fake_run)
        self.assertIsNone(error)
        self.assertEqual(paths, ["a/requirements-dev.txt", "requirements.txt",
                                 "skills/x/requirements.txt"])
        self.assertIn("--exclude-standard", calls[0])
        _paths, error = scan.find_requirement_files(lambda argv: (128, "fatal"))
        self.assertIn("git could not list", error)


class TestHeld(unittest.TestCase):
    """Plan test 14."""

    def test_exact_pin_is_held(self):
        installed = installed_map(dist("claude-agent-sdk", "0.2.185"))
        rows, _ = run_check(installed, {"claude-agent-sdk": pypi("0.2.190")},
                            "claude-agent-sdk==0.2.185\n", "ro/requirements.txt")
        held = [r for r in rows if r["change"] == "held"]
        self.assertEqual(len(held), 1)
        self.assertIn("ro/requirements.txt", held[0]["note"])
        self.assertEqual(report.count_updates(rows), 0)
        self.assertFalse(any("upgrade" in r for r in rows))
        # Positive control: undeclared, the same package is a counted update.
        rows, _ = run_check(installed, {"claude-agent-sdk": pypi("0.2.190")})
        self.assertEqual(report.count_updates(rows), 1)

    def test_cap_with_newer_allowed_release(self):
        installed = installed_map(dist("mcp", "2.3.0"))
        rows, _ = run_check(installed, {"mcp": pypi("3.0.0", ["2.3.0", "2.4.0", "3.0.0"])},
                            "mcp>=2,<3\n")
        update = by_name(rows, "mcp")
        self.assertEqual(len(update), 1)
        self.assertEqual(update[0]["latest"], "2.4.0")
        self.assertEqual(update[0]["change"], "minor")
        self.assertIn("3.0.0 is newer but excluded by <3,>=2 in", update[0]["note"])
        venv = pypackages.venv_python_command()
        self.assertEqual(update[0]["upgrade"], f'{venv} -m pip install "mcp==2.4.0"')
        self.assertNotIn("-U", update[0]["upgrade"])
        # Positive control: uncapped, the command names PyPI's latest exactly.
        rows, _ = run_check(installed, {"mcp": pypi("3.0.0", ["2.3.0", "2.4.0", "3.0.0"])})
        self.assertEqual(by_name(rows, "mcp")[0]["upgrade"],
                         f'{venv} -m pip install "mcp==3.0.0"')


class TestIncompletePypiResponse(unittest.TestCase):
    """Rejected round-2 attempt, finding 2: a reply with no version is a failed lookup."""

    def test_missing_version_or_releases_is_failed_kind(self):
        installed = installed_map(dist("demo", "1.0.0"))
        replies = [{"info": {}, "releases": {"1.0.0": []}},
                   {"info": {"version": ""}, "releases": {}},
                   {"info": {"version": None}},
                   {"info": "oops", "releases": {}},
                   {"releases": {"1.1.0": [{"yanked": False}]}}]
        for reply in replies:
            with self.subTest(reply=reply):
                rows, status = run_check(installed, {"demo": reply})
                row = by_name(rows, "demo")[0]
                self.assertEqual(row["change"], "lookup failed")
                self.assertNotIn("upgrade", row)
                self.assertNotEqual(status, "ok")
                self.assertEqual(report.count_updates(rows), 0)
        # A capped package also needs the release list to pick the allowed release.
        rows, status = run_check(installed, {"demo": {"info": {"version": "2.0.0"}}},
                                 "demo<2\n")
        self.assertEqual(by_name(rows, "demo")[0]["change"], "lookup failed")
        self.assertNotEqual(status, "ok")
        # Positive control: a complete reply gives a counted update with a command.
        rows, status = run_check(installed, {"demo": pypi("1.1.0")})
        self.assertEqual(status, "ok")
        self.assertEqual(by_name(rows, "demo")[0]["change"], "minor")
        self.assertIn('"demo==1.1.0"', by_name(rows, "demo")[0]["upgrade"])


class TestRequiresPython(unittest.TestCase):
    """Cross-review R10-1: never offer a release pip would refuse on this Python."""

    NEEDS_314 = {"2.0.0": ">=3.14", "1.5.0": ">=3.9"}

    def test_newest_compatible_release_is_offered(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"], requires=self.NEEDS_314)
        rows, status = run_check(installed, {"demo": reply})
        row = by_name(rows, "demo")[0]
        self.assertEqual(status, "ok")
        self.assertEqual((row["latest"], row["change"]), ("1.5.0", "minor"))
        self.assertIn("2.0.0 needs Python >=3.14 (this .venv runs 3.13.1)", row["note"])
        self.assertIn('"demo==1.5.0"', row["upgrade"])
        self.assertNotIn("2.0.0", row["upgrade"])
        # Positive control: on Python 3.14 the newest release is the update.
        rows, _ = run_check(installed, {"demo": reply}, python_version="3.14.0")
        row = by_name(rows, "demo")[0]
        self.assertEqual((row["latest"], row["note"]), ("2.0.0", ""))
        self.assertIn('"demo==2.0.0"', row["upgrade"])

    def test_nothing_newer_installs_reads_up_to_date(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = pypi("2.0.0", ["1.0.0", "2.0.0"], requires=self.NEEDS_314)
        rows, status = run_check(installed, {"demo": reply})
        row = by_name(rows, "demo")[0]
        self.assertEqual(status, "ok")
        self.assertEqual(row["change"], "up to date")
        self.assertIn("2.0.0 needs Python >=3.14", row["note"])
        self.assertNotIn("upgrade", row)
        self.assertEqual(report.count_updates(rows), 0)

    def test_capped_choice_skips_an_incompatible_release(self):
        installed = installed_map(dist("mcp", "2.3.0"))
        reply = pypi("3.0.0", ["2.3.0", "2.3.5", "2.4.0", "3.0.0"],
                     requires={"2.4.0": ">=3.14"})
        rows, _ = run_check(installed, {"mcp": reply}, "mcp<3\n")
        row = by_name(rows, "mcp")[0]
        self.assertEqual(row["latest"], "2.3.5")
        self.assertIn('"mcp==2.3.5"', row["upgrade"])

    def test_one_live_compatible_file_is_enough(self):
        # A yanked file does not count; a live file with no limit does.
        installed = installed_map(dist("demo", "1.0.0"))
        reply = pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"], requires=self.NEEDS_314)
        reply["releases"]["1.5.0"] = [{"yanked": True, "requires_python": None},
                                      {"yanked": False, "requires_python": ">=3.14"}]
        reply["releases"]["1.2.0"] = [{"yanked": False, "requires_python": ">=3.14"},
                                      {"yanked": False, "requires_python": None}]
        rows, _ = run_check(installed, {"demo": reply})
        self.assertEqual(by_name(rows, "demo")[0]["latest"], "1.2.0")

    def test_unparseable_requires_python_excludes_nothing(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = pypi("2.0.0", ["1.0.0", "2.0.0"], requires={"2.0.0": "not a specifier"})
        rows, _ = run_check(installed, {"demo": reply})
        self.assertEqual(by_name(rows, "demo")[0]["latest"], "2.0.0")

    def test_latest_files_checked_when_package_field_disagrees(self):
        """Cross-review R11-1: the latest release's own files decide too."""
        installed = installed_map(dist("demo", "1.0.0"))
        for info_requires in (None, ">=3.9"):
            with self.subTest(info_requires=info_requires):
                reply = pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"], requires=self.NEEDS_314)
                reply["info"]["requires_python"] = info_requires
                rows, status = run_check(installed, {"demo": reply})
                row = by_name(rows, "demo")[0]
                self.assertEqual(status, "ok")
                self.assertEqual(row["latest"], "1.5.0")
                self.assertIn("2.0.0 needs Python >=3.14", row["note"])
                self.assertNotIn("2.0.0", row["upgrade"])
        # The other way round: a strict package field still blocks permissive files.
        reply = pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"])
        reply["info"]["requires_python"] = ">=3.14"
        rows, _ = run_check(installed, {"demo": reply})
        self.assertEqual(by_name(rows, "demo")[0]["latest"], "1.5.0")
        # Positive control: when the files and the field both allow it, 2.0.0 is offered.
        rows, _ = run_check(installed, {"demo": pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"])})
        self.assertIn('"demo==2.0.0"', by_name(rows, "demo")[0]["upgrade"])

    def test_latest_without_installable_files_is_not_offered(self):
        """Cross-review R12-1: an empty or all-yanked latest release has nothing to install."""
        installed = installed_map(dist("demo", "1.0.0"))
        for latest_files in ([], [{"yanked": True}, {"yanked": True}]):
            with self.subTest(latest_files=latest_files):
                reply = pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"])
                reply["releases"]["2.0.0"] = latest_files
                rows, status = run_check(installed, {"demo": reply})
                row = by_name(rows, "demo")[0]
                self.assertEqual(status, "ok")
                self.assertEqual(row["latest"], "1.5.0")
                self.assertIn("2.0.0 has no installable files", row["note"])
                self.assertIn('"demo==1.5.0"', row["upgrade"])
                # With nothing newer usable, the row reads up to date with the note.
                reply = pypi("2.0.0", ["1.0.0", "2.0.0"])
                reply["releases"]["2.0.0"] = latest_files
                rows, _ = run_check(installed, {"demo": reply})
                row = by_name(rows, "demo")[0]
                self.assertEqual(row["change"], "up to date")
                self.assertIn("no installable files", row["note"])
                self.assertNotIn("upgrade", row)
        # Positive control: one live file makes 2.0.0 the update.
        reply = pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"])
        reply["releases"]["2.0.0"] = [{"yanked": True}, {"yanked": False}]
        rows, _ = run_check(installed, {"demo": reply})
        self.assertIn('"demo==2.0.0"', by_name(rows, "demo")[0]["upgrade"])

    def test_blocked_latest_without_release_list_is_failed_kind(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = {"info": {"version": "2.0.0", "requires_python": ">=3.14"}}
        rows, status = run_check(installed, {"demo": reply})
        self.assertEqual(by_name(rows, "demo")[0]["change"], "lookup failed")
        self.assertNotEqual(status, "ok")


class TestPrereleaseLatest(unittest.TestCase):
    """Cross-review R15-1: a pre-release latest must not hide a stable update."""

    def test_stable_release_behind_a_prerelease_is_offered(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = pypi("2.0.0rc1", ["1.0.0", "1.1.0", "2.0.0rc1"])
        rows, status = run_check(installed, {"demo": reply})
        row = by_name(rows, "demo")[0]
        self.assertEqual(status, "ok")
        self.assertEqual((row["latest"], row["change"]), ("1.1.0", "minor"))
        self.assertIn("2.0.0rc1 is a pre-release, not offered", row["note"])
        self.assertIn('"demo==1.1.0"', row["upgrade"])
        self.assertEqual(report.count_updates(rows), 1)
        text = report.build_report(rows, {"Python packages": status}, "ts")
        self.assertNotIn("Everything is up to date.", text)

    def test_nothing_stable_and_newer_reads_up_to_date(self):
        installed = installed_map(dist("demo", "1.0.0"))
        rows, _ = run_check(installed, {"demo": pypi("2.0.0rc1", ["1.0.0", "2.0.0rc1"])})
        row = by_name(rows, "demo")[0]
        self.assertEqual(row["change"], "up to date")
        self.assertIn("pre-release", row["note"])
        self.assertNotIn("upgrade", row)

    def test_declaration_still_limits_the_stable_choice(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = pypi("2.0.0rc1", ["1.0.0", "1.0.5", "1.1.0", "2.0.0rc1"])
        rows, _ = run_check(installed, {"demo": reply}, "demo<1.1\n")
        self.assertEqual(by_name(rows, "demo")[0]["latest"], "1.0.5")

    def test_prerelease_without_release_list_is_failed_kind(self):
        installed = installed_map(dist("demo", "1.0.0"))
        rows, status = run_check(installed, {"demo": {"info": {"version": "2.0.0rc1"}}})
        self.assertEqual(by_name(rows, "demo")[0]["change"], "lookup failed")
        self.assertNotEqual(status, "ok")

    def test_prerelease_install_and_older_prerelease_unchanged(self):
        # Positive controls: a pre-release install is still offered a newer one,
        # and a pre-release older than the install needs no release list.
        rows, _ = run_check(installed_map(dist("demo", "2.0.0b1")),
                            {"demo": pypi("2.0.0rc1", ["2.0.0b1", "2.0.0rc1"])})
        self.assertIn('"demo==2.0.0rc1"', by_name(rows, "demo")[0]["upgrade"])
        rows, status = run_check(installed_map(dist("demo", "1.1.0")),
                                 {"demo": {"info": {"version": "1.1.0rc1"}}})
        self.assertEqual((by_name(rows, "demo")[0]["change"], status), ("up to date", "ok"))


class TestDirectUrlDeclaration(unittest.TestCase):
    """Cross-review R15-2: a direct URL never gets a PyPI install command."""

    URL_LINE = "demo @ https://example.org/demo-1.0.0-py3-none-any.whl\n"

    def test_direct_url_is_checked_by_hand(self):
        installed = installed_map(dist("demo", "1.0.0"))
        for reply in (pypi("2.0.0", ["1.0.0", "2.0.0"]), "HTTP 404"):
            with self.subTest(reply=reply):
                rows, status = run_check(installed, {"demo": reply}, self.URL_LINE,
                                         path="requirements-fork.txt")
                row = by_name(rows, "demo")
                pkg = [r for r in row if r["category"] == pypackages.CATEGORY][0]
                self.assertEqual(pkg["change"], "checked by hand")
                self.assertIn("installed from a URL in requirements-fork.txt", pkg["note"])
                self.assertFalse(any("upgrade" in r for r in rows))
                self.assertEqual(status, "ok")
                self.assertEqual(report.count_updates(rows), 0)
                text = report.build_report(rows, {"Python packages": status}, "ts",
                                           suggest_commands=True)
                self.assertNotIn("pip install", text)

    def test_named_declaration_still_compared(self):
        # Positive control: the same package declared by name is an update.
        installed = installed_map(dist("demo", "1.0.0"))
        rows, _ = run_check(installed, {"demo": pypi("2.0.0", ["1.0.0", "2.0.0"])}, "demo\n")
        self.assertIn('"demo==2.0.0"', by_name(rows, "demo")[0]["upgrade"])


def run_files(installed, pypi_map, files, roots=("requirements.txt",)):
    """Like run_check, but over several files read through collect, as run.py does.

    *files* maps a project-relative path to its text; a path not in it is missing.
    Returns (rows, package status, unread rows).
    """
    def read(path):
        if path not in files:
            raise FileNotFoundError(f"no such file: {path}")
        return files[path]

    decls, constraint_decls, unread, other_index = scan.collect(list(roots), read)
    decl_rows, active = scan.check_declarations(decls, installed)
    con_rows, constrained = scan.check_constraints(constraint_decls, installed)
    declared = set(active)  # as run.py: a constraint installs nothing
    for canon, entries in constrained.items():
        active.setdefault(canon, []).extend(entries)
    limits = scan.parent_limits(installed, scan.requested_extras(active))
    from packaging.utils import canonicalize_name
    data = {canonicalize_name(k): (v, None) for k, v in pypi_map.items()}
    rows, held, status = pypackages.check_packages(installed, active, data, limits, "3.13.1",
                                                   other_index=other_index, declared=declared)
    return record(rows + unread + decl_rows + con_rows + held), status, unread


class TestReferencedFiles(unittest.TestCase):
    """Cross-review R16-1: files named by -r and -c are read, with pip's meaning."""

    DEMO = {"demo": pypi("2.0.0", ["1.0.0", "1.5.0", "2.0.0"])}

    def test_constraint_caps_the_offered_update(self):
        installed = installed_map(dist("demo", "1.0.0"))
        for line in ("-c constraints.txt", "--constraint constraints.txt",
                     "--constraint=constraints.txt", "-cconstraints.txt"):
            with self.subTest(line=line):
                files = {"requirements.txt": f"{line}\ndemo>=1\n",
                         "constraints.txt": "demo<2\n"}
                rows, status, unread = run_files(installed, self.DEMO, files)
                row = [r for r in by_name(rows, "demo") if r["category"] == pypackages.CATEGORY][0]
                self.assertEqual((row["latest"], unread), ("1.5.0", []))
                self.assertIn('"demo==1.5.0"', row["upgrade"])
                self.assertIn("excluded by <2 in constraints.txt", row["note"])
                text = report.build_report(rows, {"Python packages": status}, "ts",
                                           suggest_commands=True)
                self.assertNotIn("demo==2.0.0", text)
        # Positive control: without the -c line, 2.0.0 is offered.
        rows, _s, _u = run_files(installed, self.DEMO, {"requirements.txt": "demo>=1\n",
                                                        "constraints.txt": "demo<2\n"})
        self.assertIn('"demo==2.0.0"', by_name(rows, "demo")[0]["upgrade"])

    def test_constraint_alone_holds(self):
        installed = installed_map(dist("demo", "1.9.0"))
        files = {"requirements.txt": "-c constraints.txt\n", "constraints.txt": "demo<2\n"}
        rows, _s, _u = run_files(installed, {"demo": pypi("2.0.0", ["1.9.0", "2.0.0"])}, files)
        held = [r for r in rows if r["change"] == "held"]
        self.assertEqual(len(held), 1)
        self.assertIn("held by constraints.txt (<2)", held[0]["note"])
        self.assertFalse(any("upgrade" in r for r in rows))

    def test_constraint_is_not_a_declaration(self):
        # A constraint for a package that is not installed installs nothing, so it
        # is not missing; an installed version outside it is a mismatch.
        installed = installed_map(dist("demo", "2.1.0"))
        files = {"requirements.txt": "-c constraints.txt\n",
                 "constraints.txt": "absent<3\ndemo<2\n"}
        rows, _s, _u = run_files(installed, {"demo": pypi("2.1.0", ["2.1.0"])}, files)
        self.assertEqual(by_name(rows, "absent"), [])
        mismatch = [r for r in by_name(rows, "demo") if r["change"] == "mismatch"]
        self.assertEqual(len(mismatch), 1)
        self.assertIn("constrained in constraints.txt", mismatch[0]["note"])

    def test_requirement_file_outside_the_scan_is_read(self):
        installed = installed_map(dist("demo", "1.0.0"))
        files = {"app/requirements.txt": "-r ../shared/base.txt\n",
                 "shared/base.txt": "demo<2\n-c pins.txt\n", "shared/pins.txt": "demo<1.5\n"}
        rows, _s, unread = run_files(installed, self.DEMO, files,
                                     roots=["app/requirements.txt"])
        self.assertEqual(unread, [])
        # base.txt (relative to app/) caps below 2; pins.txt (relative to shared/)
        # below 1.5, so nothing newer installs and both files hold it.
        held = sorted(r["note"] for r in rows if r["change"] == "held")
        self.assertEqual(held, ["held by shared/base.txt (<2)", "held by shared/pins.txt (<1.5)"])
        self.assertFalse(any("upgrade" in r for r in rows))

    def test_missing_or_url_reference_is_failed_kind(self):
        installed = installed_map(dist("demo", "1.0.0"))
        for line, name, reason in (
                ("-c gone.txt", "gone.txt", "could not read (referenced from requirements.txt line 1)"),
                ("-r https://example.org/req.txt", "https://example.org/req.txt", "URL reference")):
            with self.subTest(line=line):
                rows, _s, unread = run_files(installed, self.DEMO,
                                             {"requirements.txt": f"{line}\ndemo\n"})
                self.assertEqual([r["name"] for r in unread], [name])
                self.assertEqual(unread[0]["change"], "lookup failed")
                self.assertIn(reason, unread[0]["note"])
                self.assertTrue(report.failed_sources(rows, {"Declarations": "ok"}))

    def test_reference_that_names_no_file_is_failed(self):
        """Cross-review R22-1 and its sweep: every spelling of -r or -c with no
        file is a failed row, never skipped."""
        installed = installed_map(dist("demo", "1.0.0"))
        for line, flag in (("-c", "-c"), ("--constraint", "-c"), ("--constraint=", "-c"),
                           ('-c ""', "-c"), ("-r", "-r"), ("--requirement=", "-r"),
                           ("-r ''", "-r")):
            with self.subTest(line=line):
                rows, _s, unread = run_files(installed, self.DEMO,
                                             {"requirements.txt": f"{line}\ndemo>=1\n"})
                self.assertEqual([(r["name"], r["change"]) for r in unread],
                                 [("requirements.txt line 1", "lookup failed")])
                self.assertIn(f"a {flag} option names no file", unread[0]["note"])
                self.assertTrue(report.failed_sources(rows, {"Declarations": "ok"}))
        # "-c=" names a file called "=", which cannot be read: failed all the same.
        _r, _s, unread = run_files(installed, self.DEMO, {"requirements.txt": "-c=\ndemo\n"})
        self.assertEqual([r["change"] for r in unread], ["lookup failed"])
        # Positive control: a -c that names a readable file fails nothing.
        _r, _s, unread = run_files(installed, self.DEMO, {"requirements.txt": "-c p.txt\ndemo\n",
                                                          "p.txt": "demo<3\n"})
        self.assertEqual(unread, [])

    def test_reference_loop_ends(self):
        installed = installed_map(dist("demo", "1.0.0"))
        files = {"requirements.txt": "-r requirements.txt\n-r other.txt\ndemo\n",
                 "other.txt": "-r requirements.txt\n"}
        rows, _s, unread = run_files(installed, self.DEMO, files)
        self.assertEqual(unread, [])
        self.assertEqual(len([r for r in rows if r["name"] == "demo"]), 1)

    def test_other_options_are_not_references(self):
        found = scan.references("requirements.txt",
                                "--requirements-extra x\n-e .\n--index-url https://x\n"
                                "-r base.txt # note\n")
        self.assertEqual(found, [("requirement", "base.txt", 4)])


class TestPipLineForms(unittest.TestCase):
    """Sweep after R16, group B: lines pip accepts are read the way pip reads them."""

    HASH = "--hash=sha256:" + "a" * 64

    def test_valid_lines_are_declarations(self):
        installed = installed_map(dist("demo", "1.0.0"))
        cases = {
            "continuation with hashes": f"demo==1.0.0 \\\n    {self.HASH} \\\n    {self.HASH}\n",
            "hash on the same line": f"demo==1.0.0 {self.HASH}\n",
            "other per-line option": "demo==1.0.0 --config-settings=x=1\n",
            "comment after a tab": "demo==1.0.0\t# pinned\n",
            "split specifier": "demo>=1.0 \\\n  ,<2\n",
            "comment inside a continuation": "demo>=1.0 \\\n# note\nother\n",
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                rows, _status = run_check(installed, {"demo": pypi("1.0.0"),
                                                      "other": "not installed"}, text)
                self.assertEqual([r for r in rows if r["change"] == "invalid"], [])
                decls = scan.parse_requirements("r.txt", text)
                self.assertEqual(decls[0]["req"].name, "demo")
                self.assertEqual(decls[0]["line"], 1)
        # Positive control: a line pip rejects is still invalid.
        rows, _ = run_check(installed, {"demo": pypi("1.0.0")}, "demo>=>1\n")
        self.assertEqual(by_name(rows, "demo>=>1")[0]["change"], "invalid")

    def test_paths_and_files_are_checked_by_hand(self):
        for line in ("./vendor/demo", "vendor/demo", "demo-1.0.0-py3-none-any.whl",
                     "https://example.org/demo-1.0.0.tar.gz", "C:\\src\\demo"):
            with self.subTest(line=line):
                rows, _ = run_check(installed_map(), {}, line + "\n")
                self.assertEqual([(r["name"], r["change"]) for r in rows],
                                 [(line, "checked by hand")])
                self.assertEqual(report.count_problems(rows), 0)

    def test_quoted_and_continued_reference_paths(self):
        self.assertEqual(scan.references("a/r.txt", '-r "my reqs.txt"\n'),
                         [("requirement", "a/my reqs.txt", 1)])
        self.assertEqual(scan.references("r.txt", "-r \\\n  base.txt\n"),
                         [("requirement", "base.txt", 1)])
        self.assertEqual(scan.references("r.txt", "-c base.txt -r more.txt\n"),
                         [("constraint", "base.txt", 1), ("requirement", "more.txt", 1)])


class TestNotFromPyPI(unittest.TestCase):
    """Sweep after R16, group C: a package PyPI did not supply gets no PyPI command."""

    def test_install_record_means_checked_by_hand(self):
        records = {
            '{"url": "file:///src/demo", "dir_info": {"editable": true}}': "editable install",
            '{"url": "https://github.com/o/demo", "vcs_info": {"vcs": "git"}}':
                "version control",
            '{"url": "https://example.org/demo.whl", "archive_info": {}}': "installed from",
            "not json": "unreadable install record",
        }
        reply = {"demo": pypi("2.0.0", ["1.0.0", "2.0.0"])}
        for text, phrase in records.items():
            with self.subTest(phrase=phrase):
                demo = dict(dist("demo", "1.0.0"), source=pypackages.install_source(text))
                rows, status = run_check(installed_map(demo), reply, "demo\n")
                row = by_name(rows, "demo")[0]
                self.assertEqual(row["change"], "checked by hand")
                self.assertIn(phrase, row["note"])
                self.assertFalse(any("upgrade" in r for r in rows))
                self.assertEqual(status, "ok")
        # Positive control: no record (an index install) is compared with PyPI.
        self.assertIsNone(pypackages.install_source(None))
        rows, _ = run_check(installed_map(dist("demo", "1.0.0")), reply, "demo\n")
        self.assertIn('"demo==2.0.0"', by_name(rows, "demo")[0]["upgrade"])

    def test_file_with_another_index_means_checked_by_hand(self):
        installed = installed_map(dist("demo", "1.0.0"), dist("other", "1.0.0"))
        reply = {"demo": pypi("2.0.0", ["1.0.0", "2.0.0"]),
                 "other": pypi("2.0.0", ["1.0.0", "2.0.0"])}
        for option in ("--index-url https://x/simple", "-i https://x/simple",
                       "--extra-index-url=https://x/simple", "--find-links ./wheels",
                       "--no-index"):
            with self.subTest(option=option):
                files = {"requirements.txt": "-r vendor.txt\nother\n",
                         "vendor.txt": f"{option}\ndemo\n"}
                rows, _s, _u = run_files(installed, reply, files)
                demo = by_name(rows, "demo")[0]
                self.assertEqual(demo["change"], "checked by hand")
                self.assertIn("vendor.txt (", demo["note"])
                self.assertNotIn("upgrade", demo)
                self.assertNotIn("https://x", demo["note"])  # the value is never shown

    def test_undeclared_package_under_another_index_is_checked_by_hand(self):
        """Cross-review R22-2 and its sweep: while any file uses another index, a
        package no file declares (a dependency, or one only a constraint names) may
        have come from that index, so it gets no PyPI command."""
        installed = installed_map(dist("parent", "1.0.0", ["child>=1"]),
                                  dist("child", "1.0.0"), dist("public", "1.0.0"))
        reply = {name: pypi("2.0.0", ["1.0.0", "2.0.0"])
                 for name in ("parent", "child", "public")}
        cases = {
            "dependency of a declared parent": (
                {"requirements.txt": "--index-url https://x/simple\nparent\n"},
                ["requirements.txt"]),
            "named only by a constraint": (
                {"requirements.txt": "-c pins.txt\npublic\n", "pins.txt": "child<3\n",
                 "private.txt": "--extra-index-url https://x/simple\nparent\n"},
                ["requirements.txt", "private.txt"]),
        }
        for label, (files, roots) in cases.items():
            with self.subTest(label=label):
                rows, _s, _u = run_files(installed, reply, files, roots=roots)
                child = [r for r in by_name(rows, "child")
                         if r["category"] == pypackages.CATEGORY][0]
                self.assertEqual(child["change"], "checked by hand")
                self.assertIn("not declared in any requirements file", child["note"])
                self.assertNotIn("upgrade", child)
                self.assertNotIn("https://x", child["note"])
        # The second case's public run still gets its command.
        self.assertIn('"public==2.0.0"', by_name(rows, "public")[0]["upgrade"])
        # Positive control: with no other index the dependency is compared with PyPI.
        rows, _s, _u = run_files(installed, reply, {"requirements.txt": "parent\n"})
        self.assertIn('"child==2.0.0"', by_name(rows, "child")[0]["upgrade"])

    def test_index_option_covers_its_whole_pip_run(self):
        """Cross-review R17-2: pip applies an index option to its whole run, so it
        covers every file the top-level file pulls in, in either direction."""
        installed = installed_map(dist("demo", "1.0.0"), dist("third", "1.0.0"))
        reply = {"demo": pypi("2.0.0", ["1.0.0", "2.0.0"]),
                 "third": pypi("2.0.0", ["1.0.0", "2.0.0"])}
        cases = {
            "option in the parent": {"requirements.txt": "--index-url https://x\n-r vendor.txt\n",
                                     "vendor.txt": "demo>=1\n"},
            "option in the included file": {"requirements.txt": "-r vendor.txt\ndemo>=1\n",
                                            "vendor.txt": "--extra-index-url https://x\n"},
            "option in a constraints file": {"requirements.txt": "-c pins.txt\ndemo>=1\n",
                                             "pins.txt": "--index-url https://x\n"},
        }
        for label, files in cases.items():
            with self.subTest(label=label):
                files = dict(files, **{"tools.txt": "third\n"})
                rows, _s, _u = run_files(installed, reply, files,
                                         roots=["requirements.txt", "tools.txt"])
                demo = by_name(rows, "demo")[0]
                self.assertEqual(demo["change"], "checked by hand")
                self.assertIn("another package index", demo["note"])
                self.assertFalse(any("demo==" in r.get("upgrade", "") for r in rows))
                # A separate top-level file is a separate pip run, still compared.
                self.assertIn('"third==2.0.0"', by_name(rows, "third")[0]["upgrade"])

    def test_shared_file_takes_the_option_of_any_run(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = {"demo": pypi("2.0.0", ["1.0.0", "2.0.0"])}
        files = {"a.txt": "--index-url https://x\n-r shared.txt\n", "b.txt": "-r shared.txt\n",
                 "shared.txt": "demo\n"}
        rows, _s, unread = run_files(installed, reply, files, roots=["a.txt", "b.txt"])
        self.assertEqual(unread, [])
        self.assertEqual(by_name(rows, "demo")[0]["change"], "checked by hand")
        # The shared file is still counted once, and a missing file reached by two
        # runs is one failed row.
        self.assertEqual(len(by_name(rows, "demo")), 1)
        files = {"a.txt": "-r gone.txt\n", "b.txt": "-r gone.txt\n"}
        _rows, _s, unread = run_files(installed, reply, files, roots=["a.txt", "b.txt"])
        self.assertEqual([r["name"] for r in unread], ["gone.txt"])


class TestPipIndexSettings(unittest.TestCase):
    """Sweep after R17-2: pip's own settings point every install elsewhere too."""

    def test_settings_are_found_by_name_only(self):
        output = ("global.index-url='https://user:secret@mirror/simple'\n"
                  ":env:.extra-index-url='https://x'\n"
                  "install.find-links='./wheels'\nglobal.timeout='60'\n")
        settings, error = pypackages.index_settings(
            {"PIP_NO_INDEX": "1", "PIP_TIMEOUT": "5"}, lambda argv: (0, output))
        self.assertIsNone(error)
        self.assertEqual(settings, ["PIP_NO_INDEX", "global.index-url",
                                    ":env:.extra-index-url", "install.find-links"])
        self.assertNotIn("secret", " ".join(settings))
        # Positive control: nothing set means nothing found.
        self.assertEqual(pypackages.index_settings({"PIP_INDEX_URL": " "},
                                                   lambda argv: (0, "")), ([], None))

    def test_unreadable_config_is_an_error(self):
        for result in ((1, "ERROR: bad config"), (None, "not found")):
            with self.subTest(result=result):
                settings, error = pypackages.index_settings({}, lambda argv: result)
                self.assertEqual(settings, [])
                self.assertIn("pip config list failed", error)

    def test_a_setting_marks_every_package(self):
        installed = installed_map(dist("demo", "1.0.0"))
        reply = {"demo": (pypi("2.0.0", ["1.0.0", "2.0.0"]), None)}
        rows, _held, status = pypackages.check_packages(
            installed, {}, reply, {}, "3.13.1", pip_index=["PIP_INDEX_URL"])
        self.assertEqual(rows[0]["change"], "checked by hand")
        self.assertIn("pip is set to use another package index (PIP_INDEX_URL)", rows[0]["note"])
        self.assertEqual(status, "ok")
        # Positive control: no setting, the update and its command.
        rows, _held, _status = pypackages.check_packages(installed, {}, reply, {}, "3.13.1")
        self.assertIn('"demo==2.0.0"', rows[0]["upgrade"])


BAD_MARKER = 'python_version ~= "abc"'  # raises UndefinedComparison when evaluated


class TestUnreadableLimits(unittest.TestCase):
    """Sweep after R18-1: a version limit that cannot be read is never a quiet skip."""

    def test_marker_that_cannot_be_evaluated_is_a_failed_row(self):
        installed = installed_map(dist("demo", "1.0.0"))
        decls = scan.parse_requirements("r.txt", f"demo<2; {BAD_MARKER}\n")
        for check in (scan.check_declarations, scan.check_constraints):
            with self.subTest(check=check.__name__):
                rows, active = check(decls, installed)
                record(rows)
                self.assertEqual([r["change"] for r in rows], ["lookup failed"])
                self.assertIn("could not be evaluated", rows[0]["note"])
                self.assertIn("r.txt line 1", rows[0]["note"])
                self.assertEqual(active, {})
        # Positive control: a marker that evaluates false is still "not for this platform".
        decls = scan.parse_requirements("r.txt", 'demo<2; sys_platform == "no-such"\n')
        rows, _active = scan.check_declarations(decls, installed)
        self.assertEqual([r["change"] for r in rows], ["not for this platform"])

    def test_parent_limit_with_an_unreadable_marker_is_kept(self):
        parent = dist("parent", "1.0", requires=[f"child<1.1; {BAD_MARKER}"])
        installed = installed_map(parent, dist("child", "1.0"))
        rows, _ = run_check(installed, {"parent": pypi("1.0"), "child": pypi("1.1")})
        row = by_name(rows, "child")[0]
        self.assertNotIn("upgrade", row)
        self.assertIn("required by installed parent", row["note"])

    def test_withhold_commands(self):
        rows = [{"name": "a", "note": "", "upgrade": "cmd"},
                {"name": "b", "note": "held note"},
                {"name": "c", "note": "x", "upgrade": "cmd"}]
        pypackages.withhold_commands(rows, "why")
        self.assertFalse(any("upgrade" in r for r in rows))
        self.assertEqual([r["note"] for r in rows],
                         ["command withheld: why", "held note", "x; command withheld: why"])


class FakeDist:
    def __init__(self, name, record=None, metadata_error=None, record_error=None):
        self._name, self._record = name, record
        self._metadata_error, self._record_error = metadata_error, record_error
        self.version, self.requires = "1.0.0", []

    @property
    def metadata(self):
        if self._metadata_error:
            raise self._metadata_error
        return {"Name": self._name}

    def read_text(self, filename):
        if self._record_error:
            raise self._record_error
        return self._record


class TestInstalledDistributions(unittest.TestCase):
    """Sweep after R18-2: an unreadable install file is a row or a note, never a crash."""

    def scan_dists(self, dists):
        from importlib import metadata
        from unittest import mock
        errors = []
        with mock.patch.object(metadata, "distributions", lambda: dists):
            return pypackages.installed_distributions(errors), errors

    def test_unreadable_files(self):
        decode = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
        found, errors = self.scan_dists([
            FakeDist("good"),
            FakeDist("badrecord", record_error=decode),
            FakeDist("lockedrecord", record_error=PermissionError(13, "denied")),
            FakeDist("badmeta", metadata_error=decode)])
        self.assertIsNone(found["good"]["source"])
        for name in ("badrecord", "lockedrecord"):
            self.assertIn("unreadable install record", found[name]["source"])
        self.assertNotIn("badmeta", found)
        self.assertEqual(len(errors), 1)
        self.assertIn("metadata could not be read", errors[0][1])
        # Positive control: the same package with readable metadata is found.
        found, errors = self.scan_dists([FakeDist("badmeta")])
        self.assertIn("badmeta", found)
        self.assertEqual(errors, [])

    def test_empty_record_and_missing_name(self):
        """Cross-review R19-1 and its sweep: only an absent record is an index
        install, and a package with no name is reported, not dropped."""
        found, errors = self.scan_dists([FakeDist("empty", record=""),
                                         FakeDist("blank", record="  \n"),
                                         FakeDist(""), FakeDist(None)])
        for name in ("empty", "blank"):
            self.assertIn("unreadable install record", found[name]["source"])
        self.assertEqual(sorted(found), ["blank", "empty"])
        self.assertEqual([note for _name, note in errors],
                         ["its metadata has no package name"] * 2)
        # Positive control: no record at all is an index install.
        found, errors = self.scan_dists([FakeDist("indexed", record=None)])
        self.assertIsNone(found["indexed"]["source"])
        self.assertEqual(errors, [])
        # Through the package check, an empty record gets no PyPI command.
        demo = dict(dist("demo", "1.0.0"), source=pypackages.install_source(""))
        rows, _ = run_check(installed_map(demo), {"demo": pypi("2.0.0", ["1.0.0", "2.0.0"])},
                            "demo\n")
        self.assertEqual(by_name(rows, "demo")[0]["change"], "checked by hand")
        self.assertFalse(any("upgrade" in r for r in rows))

    def test_parent_limits_reports_a_requirement_that_does_not_parse(self):
        installed = installed_map(dist("parent", "1.0", requires=["child <2 !!!", "ok<3"]))
        problems = []
        limits = scan.parent_limits(installed, problems=problems)
        record(problems)
        self.assertEqual([p["change"] for p in problems], ["invalid"])
        self.assertIn("'child <2 !!!' cannot be parsed", problems[0]["note"])
        self.assertIn("ok", limits)  # the parsable requirement still counts


class TestOddReleaseFiles(unittest.TestCase):
    """Sweep after R16, group D: odd file lists count as no files, never a crash."""

    def test_odd_file_lists_are_skipped(self):
        installed = installed_map(dist("demo", "1.0.0"))
        for odd in (["x"], {"a": 1}, "files", None):
            with self.subTest(odd=odd):
                reply = pypi("2.0.0", ["1.0.0", "1.4.0", "1.5.0", "2.0.0"])
                reply["releases"]["1.5.0"] = odd
                rows, status = run_check(installed, {"demo": reply}, "demo<2\n")
                self.assertEqual(status, "ok")
                self.assertEqual(by_name(rows, "demo")[0]["latest"], "1.4.0")


class TestUpgradeCommandInterpreter(unittest.TestCase):
    """Cross-review R9-1: the command names the .venv's Python, not a bare python."""

    def test_command_names_the_venv_python_whatever_ran_the_check(self):
        installed = installed_map(dist("requests", "2.31.0"))
        saved = sys.executable
        sys.executable = "C:/Python313/python.exe"  # a launch from outside the .venv
        try:
            rows, _ = run_check(installed, {"requests": pypi("2.32.3")})
        finally:
            sys.executable = saved
        command = by_name(rows, "requests")[0]["upgrade"]
        self.assertTrue(command.startswith(pypackages.venv_python_command() + " -m pip "))
        self.assertFalse(command.startswith("python "))

    def test_platform_paths(self):
        self.assertEqual(pypackages.venv_python_command("win32"),
                         "./.venv/Scripts/python.exe")
        self.assertEqual(pypackages.venv_python_command("linux"), "./.venv/bin/python")
        self.assertEqual(pypackages.venv_python_command("darwin"), "./.venv/bin/python")

    def test_cap_with_nothing_newer_allowed(self):
        installed = installed_map(dist("soupsieve", "2.8.4"))
        rows, _ = run_check(installed, {"soupsieve": pypi("3.0.0", ["2.8.4", "3.0.0"])},
                            "soupsieve<3\n")
        self.assertEqual([r["change"] for r in by_name(rows, "soupsieve")], ["held"])

    def test_prerelease_and_yanked_not_chosen(self):
        installed = installed_map(dist("mcp", "2.3.0"))
        rows, _ = run_check(
            installed,
            {"mcp": pypi("3.0.0", ["2.3.0", "2.5.0rc1", "2.4.0", "3.0.0"], yanked=("2.4.0",))},
            "mcp<3\n")
        self.assertEqual([r["change"] for r in by_name(rows, "mcp")], ["held"])

    def test_installed_limit_annotates_not_holds(self):
        sdk = dist("openai-codex", "0.170.0", requires=["openai-codex-cli-bin==0.170.0"])
        binary = dist("openai-codex-cli-bin", "0.170.0")
        installed = installed_map(sdk, binary)
        responses = {"openai-codex": pypi("0.170.0"), "openai-codex-cli-bin": pypi("0.171.0")}
        rows, _ = run_check(installed, responses,
                            "openai-codex==0.170.0\nopenai-codex-cli-bin==0.170.0\n",
                            "workflows/review-orchestration/requirements.txt")
        row = by_name(rows, "openai-codex-cli-bin")[0]
        self.assertEqual(row["change"], "held")
        self.assertIn("workflows/review-orchestration/requirements.txt", row["note"])
        # Positive control: without the line, an update with no command naming the SDK.
        rows, _ = run_check(installed, responses, "openai-codex==0.170.0\n")
        row = by_name(rows, "openai-codex-cli-bin")[0]
        self.assertEqual(row["change"], "minor")
        self.assertNotIn("upgrade", row)
        self.assertIn("openai-codex 0.170.0", row["note"])
        self.assertFalse(any(r["change"] == "held" for r in rows))

    def test_pymupdf_trio(self):
        trio = ["pymupdf", "pymupdfb", "pymupdf-layout"]
        dists = [dist(n, "2.1", requires=[f"{o}==2.1" for o in trio if o != n]) for n in trio]
        installed = installed_map(*dists)
        responses = {n: pypi("3.0", ["2.1", "2.2", "3.0"]) for n in trio}
        rows, _ = run_check(installed, responses, "pymupdf>=2.1,<3\n")
        self.assertEqual(by_name(rows, "pymupdf")[0]["latest"], "2.2")
        self.assertEqual(by_name(rows, "pymupdfb")[0]["latest"], "3.0")
        self.assertEqual(by_name(rows, "pymupdf-layout")[0]["latest"], "3.0")
        self.assertEqual(report.count_updates(rows), 3)
        for name in trio:
            row = by_name(rows, name)[0]
            self.assertNotIn("upgrade", row)
            self.assertIn("required by installed", row["note"])
        self.assertFalse(any(r["change"] == "held" for r in rows))

    def test_repeated_parent_requirement_noted_once(self):
        # A parent listing the same requirement twice (as pymupdf does) gives one note.
        parent = dist("parent", "1.0", requires=["child==1.0", "child==1.0"])
        installed = installed_map(parent, dist("child", "1.0"))
        rows, _ = run_check(installed, {"parent": pypi("1.0"), "child": pypi("1.1")})
        self.assertEqual(by_name(rows, "child")[0]["note"].count("required by installed"), 1)

    def test_false_marker_parent_adds_no_note(self):
        parent = dist("parent", "1.0", requires=['child==1.0; sys_platform == "no-such"'])
        installed = installed_map(parent, dist("child", "1.0"))
        rows, _ = run_check(installed, {"parent": pypi("1.0"), "child": pypi("1.1")})
        row = by_name(rows, "child")[0]
        self.assertEqual(row["note"], "")
        self.assertIn("upgrade", row)

    def test_python_version_rules(self):
        cases = [("2.9.0.post0", "2.9.0.post1", "patch"), ("2.1", "2.2", "minor"),
                 ("2.1", "3.0", "major"), ("2.1", "3.0.0rc1", "up to date"),
                 ("abc", "def", "unknown")]
        for current, latest, expected in cases:
            rows, _ = run_check(installed_map(dist("pkg", current)), {"pkg": pypi(latest)})
            self.assertEqual(by_name(rows, "pkg")[0]["change"], expected, (current, latest))
        # Positive control: the semver-only classifier misses the post release.
        import versions
        self.assertEqual(versions.classify("2.9.0.post0", "2.9.0.post1"), "up to date")


if __name__ == "__main__":
    unittest.main()
