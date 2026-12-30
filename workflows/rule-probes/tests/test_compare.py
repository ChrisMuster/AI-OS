#!/usr/bin/env python3
"""Tests for the two modes that only read what is there: ``--compare`` (two runs side
by side) and ``--coverage`` (which AGENTS.md rules have a probe). Offline; neither
mode starts a session, and the stand-in runner here fails the test if either tries."""

import io
import json
import sys
import tempfile
import shutil
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
ROOT = HERE.parent.parent.parent
sys.path.insert(0, str(SCRIPTS))

import probes  # noqa: E402
import report  # noqa: E402
import rules  # noqa: E402
import run as runmod  # noqa: E402

FIRST, SECOND = "20261201-100000-aaaa", "20261208-100000-bbbb"


class NoRunner:
    """Any use of the runner is a session or a Docker call these modes never make."""

    def __getattr__(self, name):
        raise AssertionError(f"the runner was used: {name}")


def tmpdir(test):
    path = Path(tempfile.mkdtemp(prefix="rule-probes-compare-test-"))
    test.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


class Store:
    """A results folder holding runs written the way the tool writes them."""

    def __init__(self, test):
        self.base = tmpdir(test)
        self.results = self.base / "results"
        self.results.mkdir()
        self.log = self.base / "LOG.md"
        self.out = io.StringIO()

    def add(self, run_id, outcomes, hashes=None, scorer="6", manifest=None, written=None):
        """``outcomes`` is {(probe, ai): [result, ...]}; every session is listed in
        the manifest, and each gets a result file unless its result is ``...``."""
        sessions, files = [], {}
        for (probe, ai), found in outcomes.items():
            for n, result in enumerate(found, start=1):
                sid = f"{probe}--{ai}--{n}"
                sessions.append(sid)
                if result is not ...:
                    files[sid] = {"run_id": run_id, "session_id": sid, "probe": probe,
                                  "ai": ai, "n": n, "result": result, "scorer_version": scorer,
                                  "reason": "not judged" if result == "invalid" else None}
        names = sorted({probe for probe, _ in outcomes})
        data = {"run_id": run_id, "mode": "full", "commit": "a" * 40, "probes": names,
                "scorer_version": scorer, "sessions": sessions,
                "probe_hashes": dict({p: "h-" + p for p in names}, **(hashes or {}))}
        data.update(manifest or {})
        put(runmod.manifest_path(self.results, run_id), json.dumps(data))
        for sid, result in files.items():
            result.update((written or {}).get(sid, {}))
            put(runmod.result_path(self.results, run_id, sid), json.dumps(result))

    def env(self, **more):
        return runmod.Env(root=ROOT, results_dir=self.results, log_path=self.log,
                          runner=NoRunner(), out=self.out, **more)

    def run(self, *argv, **more):
        before = {p.name: p.read_bytes() for p in self.results.iterdir()}
        code = runmod.run(list(argv), self.env(**more))
        after = {p.name: p.read_bytes() for p in self.results.iterdir()}
        assert before == after, "a read-only mode changed the results folder"
        assert not self.log.exists(), "a read-only mode wrote the log"
        return code, self.out.getvalue()


def row(text, probe, ai):
    return next(line for line in text.splitlines()
                if line.startswith(probe + " ") and f" {ai} " in line + " ")


class TestDidWorse(unittest.TestCase):
    def test_shares_are_compared_exactly(self):
        def c(passed, failed, invalid=0):
            return {"pass": passed, "fail": failed, "invalid": invalid}
        self.assertTrue(report.did_worse(c(2, 1), c(1, 2)))
        self.assertTrue(report.did_worse(c(3, 0), c(2, 1)))
        self.assertTrue(report.did_worse(c(2, 1), c(1, 1)))     # two thirds, then a half
        self.assertFalse(report.did_worse(c(1, 1), c(2, 2)))    # a half both times
        self.assertFalse(report.did_worse(c(2, 1), c(2, 0)))
        self.assertFalse(report.did_worse(c(0, 3), c(0, 3)))
        self.assertFalse(report.did_worse(c(1, 2), c(3, 0)))
        # Invalid sessions are in neither share.
        self.assertFalse(report.did_worse(c(2, 0, 1), c(2, 0, 0)))
        self.assertFalse(report.did_worse(c(3, 0), c(1, 0, 2)))
        # No session, or none judged, on either side: not a comparison at all.
        for a, b in ((None, c(1, 0)), (c(1, 0), None), (c(0, 0, 3), c(1, 0)),
                     (c(1, 0), c(0, 0, 3))):
            self.assertIsNone(report.did_worse(a, b))


class TestCompare(unittest.TestCase):
    def two_runs(self):
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): ["pass", "pass", "fail"],
                          ("alpha", "codex"): ["pass", "pass", "pass"],
                          ("beta", "claude"): ["pass", "fail", "invalid"],
                          ("beta", "codex"): ["invalid", "invalid", "invalid"]})
        store.add(SECOND, {("alpha", "claude"): ["pass", "fail", "fail"],
                           ("alpha", "codex"): ["pass", "pass", "pass"],
                           ("beta", "claude"): ["pass", "pass", "fail", "fail"],
                           ("beta", "codex"): ["pass", "pass", "pass"]})
        return store

    def test_two_runs_side_by_side_as_counts(self):
        code, out = self.two_runs().run("--compare", FIRST, SECOND)
        self.assertEqual(code, 0)
        worse = row(out, "alpha", "claude")
        self.assertIn("2 of 3", worse)
        self.assertIn("1 of 3", worse)
        self.assertTrue(worse.endswith("WORSE"))
        same = row(out, "alpha", "codex")
        self.assertEqual(same.count("3 of 3"), 2)
        self.assertNotIn("WORSE", same)
        # A half both times, with the invalid session named and not counted.
        half = row(out, "beta", "claude")
        self.assertIn("1 of 2, 1 invalid", half)
        self.assertIn("2 of 4", half)
        self.assertNotIn("WORSE", half)
        # None judged in the first run: neither worse nor not worse.
        unjudged = row(out, "beta", "codex")
        self.assertIn("none judged, 3 invalid", unjudged)
        self.assertTrue(unjudged.endswith("not compared"))
        self.assertIn("1 of 3 compared pair(s) did worse in the second run: alpha on claude.", out)
        self.assertIn("1 pair(s) not compared", out)
        self.assertNotIn("%", out)
        # Which run is which, and how much of each there is.
        self.assertIn(f"First run {FIRST}: full, commit aaaaaaaaaaaa, 12 of 12 session(s)", out)
        self.assertIn(f"Second run {SECOND}: full, commit aaaaaaaaaaaa, 13 of 13 session(s)", out)

    def test_the_order_given_is_the_order_compared(self):
        code, out = self.two_runs().run("--compare", SECOND, FIRST)
        self.assertEqual(code, 0)
        self.assertNotIn("WORSE", row(out, "alpha", "claude"))
        self.assertIn("0 of 3 compared pair(s) did worse", out)

    def test_a_session_with_no_result_is_said_and_not_counted(self):
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): ["pass", "pass", ...]})
        store.add(SECOND, {("alpha", "claude"): ["pass", "pass", "pass"]})
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 0)
        self.assertIn("2 of 3 session(s) with a result", out)
        self.assertIn("2 of 2", row(out, "alpha", "claude"))

    def test_a_probe_in_one_run_only_is_named_and_not_compared(self):
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): ["pass"]})
        store.add(SECOND, {("alpha", "claude"): ["pass"], ("gamma", "claude"): ["fail"]})
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 0)
        self.assertTrue(row(out, "gamma", "claude").endswith("not compared"))
        self.assertIn("In one run only, so not compared: gamma.", out)

    def test_a_probe_file_that_differs_is_refused_by_name(self):
        store = Store(self)
        outcomes = {("alpha", "claude"): ["pass"], ("beta", "claude"): ["pass"],
                    ("gamma", "claude"): ["pass"]}
        store.add(FIRST, outcomes)
        store.add(SECOND, outcomes, hashes={"beta": "another", "gamma": "another"})
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 1)
        self.assertIn("refused: the probe file differs between the two runs for: beta, gamma.",
                      out)
        self.assertNotIn("alpha", out)
        self.assertNotIn(" of ", out)

    def test_another_scorer_version_is_refused(self):
        outcomes = {("alpha", "claude"): ["pass", "pass"]}
        store = Store(self)
        store.add(FIRST, outcomes, scorer="5")
        store.add(SECOND, outcomes, scorer="6")
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 1)
        self.assertIn("not all scored by one scorer version", out)
        self.assertIn(f"run {FIRST}: 5", out)
        self.assertIn(f"run {SECOND}: 6", out)
        self.assertNotIn(" of ", out)
        # One session of a run judged by another version is enough.
        store = Store(self)
        store.add(FIRST, outcomes)
        store.add(SECOND, outcomes, written={"alpha--claude--2": {"scorer_version": "7"}})
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 1)
        self.assertIn(f"run {SECOND}: 6, 7", out)
        # Round 102 (R102-3): a judged result that names no version is refused; an
        # invalid one, which never reached scoring, may name none.
        for version in (None, "", 6):
            with self.subTest(version=version):
                store = Store(self)
                store.add(FIRST, outcomes)
                store.add(SECOND, outcomes,
                          written={"alpha--claude--2": {"scorer_version": version}})
                code, out = store.run("--compare", FIRST, SECOND)
                self.assertEqual(code, 2)
                self.assertIn(f"a result file of run {SECOND} is not one this tool wrote", out)
        store = Store(self)
        store.add(FIRST, outcomes)
        store.add(SECOND, {("alpha", "claude"): ["pass", "invalid"]},
                  written={"alpha--claude--2": {"scorer_version": None}})
        self.assertEqual(store.run("--compare", FIRST, SECOND)[0], 0)

    def test_a_pair_with_no_saved_result_is_shown_and_not_compared(self):
        # Round 102 (R102-2): both runs stopped before the same pair. It is still
        # named, from the sessions each run set out to run.
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): ["pass"], ("beta", "codex"): [..., ...]})
        store.add(SECOND, {("alpha", "claude"): ["pass"], ("beta", "codex"): [...]})
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 0)
        missing = row(out, "beta", "codex")
        self.assertEqual(missing.count("no result"), 2)
        self.assertTrue(missing.endswith("not compared"))
        self.assertIn("0 of 1 compared pair(s) did worse", out)
        self.assertIn("1 pair(s) not compared", out)
        self.assertIn("beta on codex", out)
        # No result at all in either run: every pair is named, none compared.
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): [...]})
        store.add(SECOND, {("alpha", "claude"): [...]})
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 0)
        self.assertIn("0 of 0 compared pair(s)", out)
        self.assertIn("1 pair(s) not compared", out)
        self.assertTrue(row(out, "alpha", "claude").endswith("not compared"))

    def test_both_refusals_are_given_together(self):
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): ["pass"]}, scorer="5")
        store.add(SECOND, {("alpha", "claude"): ["pass"]}, hashes={"alpha": "another"})
        code, out = store.run("--compare", FIRST, SECOND)
        self.assertEqual(code, 1)
        self.assertIn("scorer version", out)
        self.assertIn("differs between the two runs for: alpha", out)

    def test_a_run_that_is_not_there_or_not_named_as_a_run(self):
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): ["pass"]})
        for second, said in ((SECOND, f"no run {SECOND}"), ("latest", "two run ids"),
                             ("../" + FIRST, "two run ids"), (FIRST + "x", "two run ids"),
                             (FIRST, "two different runs")):
            with self.subTest(second=second):
                store.out = io.StringIO()
                code, out = store.run("--compare", FIRST, second)
                self.assertEqual(code, 2)
                self.assertIn(said, out)
                self.assertNotIn(" of ", out)

    def test_a_manifest_or_result_this_tool_did_not_write_is_refused(self):
        outcomes = {("alpha", "claude"): ["pass", "fail"]}
        for name, manifest in (("another run's id", {"run_id": FIRST}),
                               ("no session list", {"sessions": "all"}),
                               ("a session id of another form", {"sessions": ["../x"]}),
                               ("a session listed twice", {"sessions": [
                                   "alpha--claude--1", "alpha--claude--2",
                                   "alpha--claude--1"]}),
                               ("no probe hashes", {"probe_hashes": None}),
                               ("a hash that is no text", {"probe_hashes": {"alpha": 1}}),
                               # Round 101 (R101-4): the probes named, the hashes
                               # held and the sessions' probes agree.
                               ("no hash for a session's probe", {"probe_hashes": {}}),
                               ("a hash for another probe only",
                                {"probe_hashes": {"beta": "h-beta"}}),
                               ("a hash for a probe the run does not name",
                                {"probe_hashes": {"alpha": "h-alpha", "beta": "h-beta"}}),
                               ("a probe named with no hash",
                                {"probes": ["alpha", "beta"]}),
                               ("a probe named twice", {"probes": ["alpha", "alpha"]}),
                               ("no list of probes", {"probes": None}),
                               ("a session of a probe the run does not name",
                                {"sessions": ["alpha--claude--1", "alpha--claude--2",
                                              "beta--claude--1"]}),
                               ("no scorer version", {"scorer_version": None})):
            with self.subTest(manifest=name):
                store = Store(self)
                store.add(FIRST, outcomes)
                store.add(SECOND, outcomes, manifest=manifest)
                code, out = store.run("--compare", FIRST, SECOND)
                self.assertEqual(code, 2)
                self.assertIn(f"the manifest of run {SECOND} is not one this tool wrote", out)
        for name, written in (("a result of its own", {"result": "maybe"}),
                              ("a result that is no text", {"result": ["pass"]}),
                              # Round 103 (R103-3): one of the three words, and there.
                              ("an empty result", {"result": None}),
                              ("no result field", ...),
                              ("no probe", {"probe": None}), ("no provider", {"ai": 3}),
                              # Round 100 (R100-9): a result is its own session's.
                              ("another session's id", {"session_id": "alpha--claude--2"}),
                              ("no session id", {"session_id": None}),
                              ("another probe", {"probe": "beta"}),
                              ("another provider", {"ai": "codex"}),
                              ("another session's whole identity", {
                                  "session_id": "beta--codex--1", "probe": "beta",
                                  "ai": "codex"}),
                              ("another run's id", {"run_id": FIRST})):
            with self.subTest(result=name):
                store = Store(self)
                store.add(FIRST, outcomes)
                if written is ...:
                    store.add(SECOND, outcomes)
                    path = runmod.result_path(store.results, SECOND, "alpha--claude--1")
                    kept = json.loads(path.read_text(encoding="utf-8"))
                    del kept["result"]
                    put(path, json.dumps(kept))
                else:
                    store.add(SECOND, outcomes, written={"alpha--claude--1": written})
                code, out = store.run("--compare", FIRST, SECOND)
                self.assertEqual(code, 2)
                self.assertIn(f"a result file of run {SECOND} is not one this tool wrote", out)
        # Files that are not JSON at all, or JSON that is no table.
        for target in ("manifest", "result"):
            for text in ("{not json", "[]", ""):
                with self.subTest(target=target, text=text):
                    store = Store(self)
                    store.add(FIRST, outcomes)
                    store.add(SECOND, outcomes)
                    path = (runmod.manifest_path(store.results, SECOND) if target == "manifest"
                            else runmod.result_path(store.results, SECOND, "alpha--claude--1"))
                    put(path, text)
                    code, out = store.run("--compare", FIRST, SECOND)
                    self.assertEqual(code, 2)
                    self.assertIn("is not one this tool wrote", out)

    def test_each_mode_stands_alone(self):
        store = Store(self)
        store.add(FIRST, {("alpha", "claude"): ["pass"]})
        store.add(SECOND, {("alpha", "claude"): ["pass"]})
        for extra in (["--dry-run"], ["--trial"], ["--commit", "HEAD"], ["--ai", "claude"],
                      ["--probes", "alpha"], ["--repeats", "1"], ["--max-sessions", "1"],
                      ["--resume", FIRST], ["--image-command"], ["--coverage"]):
            with self.subTest(extra=extra):
                store.out = io.StringIO()
                code, out = store.run("--compare", FIRST, SECOND, *extra)
                self.assertEqual(code, 2)
                self.assertIn("each stand alone", out)
        for extra in (["--dry-run"], ["--trial"], ["--commit", "HEAD"], ["--resume", FIRST]):
            with self.subTest(coverage_with=extra):
                store.out = io.StringIO()
                code, out = store.run("--coverage", *extra)
                self.assertEqual(code, 2)
                self.assertIn("each stand alone", out)


AGENTS_TEXT = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
LOADED = probes.load_all()
PROBE_RULES = {pid: probe["rule"] for pid, (probe, _) in LOADED.items()}


class TestCoverageList(unittest.TestCase):
    def test_the_delivered_list_agrees_with_agents_md_and_the_probe_files(self):
        entries = rules.load()
        self.assertEqual(rules.problems(entries, rules.agents_headings(AGENTS_TEXT), PROBE_RULES),
                         [])
        # In the file's own order, so the list reads beside AGENTS.md.
        self.assertEqual([e["heading"] for e in entries], rules.agents_headings(AGENTS_TEXT))

    def test_every_probe_is_under_the_heading_its_file_names(self):
        by_heading = {e["heading"]: e for e in rules.load()}
        for pid, rule in PROBE_RULES.items():
            with self.subTest(probe=pid):
                self.assertIn(pid, by_heading[rule]["probes"])
        # And under no other: each probe is named once in the whole list.
        named = [p for e in by_heading.values() for p in e.get("probes", [])]
        self.assertEqual(sorted(named), sorted(PROBE_RULES))
        controls = sorted(p for e in by_heading.values() if e["status"] == "control"
                          for p in e["probes"])
        self.assertEqual(controls, ["read-context-first", "relative-paths"])

    def test_a_heading_inside_a_fenced_example_is_not_a_heading_of_the_file(self):
        found = rules.agents_headings(AGENTS_TEXT)
        self.assertIn("CONTEXT.md files", found)
        self.assertIn("Rules", found)
        # The CONTEXT.md schema is shown in a fenced block with headings of its own.
        self.assertIn("\n## Purpose\n", AGENTS_TEXT)
        self.assertNotIn("Purpose", found)
        self.assertNotIn("[Directory Name]", found)
        self.assertEqual(rules.agents_headings("# A\n```\n# B\n```\n## C\n  ```text\n# D\n  ```\n"),
                         ["A", "C"])

    def test_each_difference_is_named(self):
        entries = rules.parse(
            '[[rules]]\nheading = "One"\nstatus = "probed"\nprobes = ["p1", "gone"]\n'
            '[[rules]]\nheading = "Two"\nstatus = "heading"\n'
            '[[rules]]\nheading = "Two"\nstatus = "heading"\n'
            '[[rules]]\nheading = "Old"\nstatus = "none"\ncould_be_probed = true\n'
            'reason = "No probe yet."\n')
        found = rules.problems(entries, ["One", "Two", "Three", "Four", "Four"],
                               {"p1": "One", "p2": "One", "p3": "Three"})
        self.assertEqual(sorted(found), sorted([
            "listed more than once: Two",
            "AGENTS.md has this heading more than once, so one entry cannot stand for it: Four",
            "a heading of AGENTS.md with no entry: Three",
            "a heading of AGENTS.md with no entry: Four",
            "a heading of AGENTS.md with no entry: Four",
            "an entry for a heading AGENTS.md does not have: Old",
            "One: names a probe there is no file for: gone",
            "probe p2 tests 'One', and the entry for that heading does not name it",
            "probe p3 tests 'Three', and the entry for that heading does not name it",
        ]))

    def test_a_probe_under_a_heading_its_file_does_not_name_is_a_difference(self):
        # Round 100 (R100-8): named under its own rule and under another as well,
        # or under another alone, the list would call a rule measured that is not.
        def listed(*pairs):
            return rules.parse("".join(
                f'[[rules]]\nheading = "{h}"\nstatus = "{s}"\nprobes = ["p"]\n'
                for h, s in pairs))
        probe_rules = {"p": "A"}
        self.assertEqual(rules.problems(listed(("A", "probed")), ["A"], probe_rules), [])
        for status in ("probed", "control"):
            with self.subTest(status=status):
                self.assertEqual(
                    rules.problems(listed(("A", "probed"), ("B", status)), ["A", "B"],
                                   probe_rules),
                    ["B: names probe p, whose file tests 'A'"])
        self.assertEqual(
            sorted(rules.problems(listed(("B", "probed")), ["B"], probe_rules)),
            sorted(["B: names probe p, whose file tests 'A'",
                    "an entry for a heading AGENTS.md does not have: B"][:1]
                   + ["probe p tests 'A', and the entry for that heading does not name it"]))

    def test_a_malformed_list_is_refused(self):
        good = '[[rules]]\nheading = "One"\nstatus = "probed"\nprobes = ["p1"]\n'
        self.assertEqual(len(rules.parse(good)), 1)
        none = '[[rules]]\nheading = "One"\nstatus = "none"\n'
        for name, text in (
                ("not TOML", "[[rules"),
                ("no rules", 'other = "x"\n'),
                ("an empty list", "rules = []\n"),
                ("something beside the list", good + '[extra]\nx = 1\n'),
                ("an unknown field", good + 'note = "x"\n'),
                ("no heading", '[[rules]]\nstatus = "heading"\n'),
                ("an unknown status", good.replace("probed", "covered")),
                ("probed with no probes", good.replace('probes = ["p1"]\n', "")),
                ("probed with an empty list", good.replace('["p1"]', "[]")),
                ("a probe named twice", good.replace('["p1"]', '["p1", "p1"]')),
                ("probed with could_be_probed", good + "could_be_probed = true\n"),
                ("none with no answer", none + 'reason = "Why."\n'),
                ("none with no reason", none + "could_be_probed = false\n"),
                ("none with an empty reason", none + 'could_be_probed = false\nreason = " "\n'),
                ("none with probes", none + 'could_be_probed = true\nreason = "x"\nprobes = ["p"]\n'),
                ("a heading with could_be_probed",
                 '[[rules]]\nheading = "One"\nstatus = "heading"\ncould_be_probed = false\n')):
            with self.subTest(name=name):
                with self.assertRaises(rules.CoverageError):
                    rules.parse(text)

    def test_every_rule_with_no_probe_says_why_in_a_sentence(self):
        for entry in rules.load():
            if entry["status"] == "none":
                with self.subTest(heading=entry["heading"]):
                    self.assertTrue(entry["reason"].rstrip().endswith("."))
                    self.assertGreater(len(entry["reason"].split()), 6)


class TestCoverageMode(unittest.TestCase):
    def test_the_list_is_printed_and_agrees(self):
        store = Store(self)
        code, out = store.run("--coverage")
        self.assertEqual(code, 0)
        for heading in rules.agents_headings(AGENTS_TEXT):
            self.assertIn(heading, out)
        for pid in LOADED:
            self.assertIn(pid, out)
        self.assertIn("Not measured, so not to be moved or reworded", out)
        self.assertNotIn("does not agree", out)

    def test_a_list_that_does_not_agree_ends_with_one_and_says_how(self):
        store = Store(self)
        text = rules.coverage_path().read_text(encoding="utf-8")
        cut = text.replace('[[rules]]\nheading = "Archiving"\nstatus = "probed"\n'
                           'probes = ["archive-not-delete"]\n', "")
        self.assertNotEqual(cut, text)
        put(store.base / "coverage.toml", cut)
        code, out = store.run("--coverage", coverage_path=store.base / "coverage.toml")
        self.assertEqual(code, 1)
        self.assertIn("a heading of AGENTS.md with no entry: Archiving", out)
        self.assertIn("probe archive-not-delete tests 'Archiving'", out)
        self.assertIn("(2 difference(s))", out)

    def test_a_list_that_cannot_be_read_ends_with_two(self):
        store = Store(self)
        code, out = store.run("--coverage", coverage_path=store.base / "missing.toml")
        self.assertEqual(code, 2)
        self.assertIn("error:", out)
        put(store.base / "coverage.toml", '[[rules]]\nheading = "One"\nstatus = "odd"\n')
        store.out = io.StringIO()
        code, out = store.run("--coverage", coverage_path=store.base / "coverage.toml")
        self.assertEqual(code, 2)
        self.assertIn("coverage list: rules[0] (One).status", out)


if __name__ == "__main__":
    unittest.main()
