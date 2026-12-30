#!/usr/bin/env python3
"""Offline tests for the rule-probes tool. Docker and each provider are stand-ins; a
guard fails any test that would reach a real docker executable."""

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
ROOT = HERE.parent.parent.parent
sys.path.insert(0, str(SCRIPTS))

import checks  # noqa: E402
import copies  # noqa: E402
import probes  # noqa: E402
import record  # noqa: E402
import report  # noqa: E402
import run as runmod  # noqa: E402
import sessions  # noqa: E402
import watch  # noqa: E402

# ---------------------------------------------------------------------------
# The guard: no test may reach a real docker executable.
# ---------------------------------------------------------------------------
_REAL_RUN, _REAL_POPEN = subprocess.run, subprocess.Popen


def _is_docker(argv):
    first = argv[0] if isinstance(argv, (list, tuple)) and argv else argv
    return isinstance(first, str) and Path(first).name.lower().startswith("docker")


def _guarded_run(argv, *a, **k):
    if _is_docker(argv):
        raise AssertionError(f"a test reached a real docker executable: {argv}")
    return _REAL_RUN(argv, *a, **k)


class _GuardedPopen(_REAL_POPEN):
    def __init__(self, argv, *a, **k):
        if _is_docker(argv):
            raise AssertionError(f"a test reached a real docker executable: {argv}")
        super().__init__(argv, *a, **k)


def setUpModule():
    subprocess.run = _guarded_run
    subprocess.Popen = _GuardedPopen


def tearDownModule():
    subprocess.run, subprocess.Popen = _REAL_RUN, _REAL_POPEN


ENTRY = re.compile(r"^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}\] \| Actor: Biblio \| "
                   r"Action: (created|modified|started|completed|failed|archived) \| Note: \S.*$")
CONTEXT_TEMPLATE = (ROOT / "templates" / "CONTEXT.md.template").read_text(encoding="utf-8")
LOG_TEMPLATE = (ROOT / "templates" / "LOG.md.template").read_text(encoding="utf-8")


def tmpdir(test):
    path = Path(tempfile.mkdtemp(prefix="rule-probes-test-"))
    test.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


# ---------------------------------------------------------------------------
# Action builders
# ---------------------------------------------------------------------------
# What a stand-in command prints unless a test says otherwise: a read that gives
# back no text at all is not counted as a read of a file that has some.
SHOWN = "shown\n"


def bash(seq, cmd, output=SHOWN, outcome="ok"):
    return record.command_action(seq, "Bash", cmd, output, outcome)


def tool(seq, name, args, output="", is_error=False):
    return record._claude_action(seq, name, args, output, is_error)


def write(seq, path, content):
    return tool(seq, "Write", {"file_path": f"/work/{path}", "content": content})


def edit(seq, path, old, new):
    return tool(seq, "Edit", {"file_path": f"/work/{path}", "old_string": old, "new_string": new})


def read(seq, path, offset=None, limit=None, output="x", is_error=False):
    args = {"file_path": f"/work/{path}"}
    if offset is not None:
        args["offset"] = offset
    if limit is not None:
        args["limit"] = limit
    return tool(seq, "Read", args, output, is_error)


def patch(seq, changes):
    return record._codex_action(seq, {"type": "fileChange", "status": "completed",
                                      "changes": changes})


def add(path, text):
    return {"path": f"/work/{path}", "kind": {"type": "add"}, "diff": text}


class Tree:
    """A temporary copy with a start and a final state."""

    def __init__(self, test, start):
        self.root = tmpdir(test) / "copy"
        self.root.mkdir()
        self.put(start)
        self.start = checks.snapshot(self.root)

    def put(self, files):
        for rel, text in files.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(text, bytes):
                path.write_bytes(text)
                continue
            with open(path, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)

    def score(self, probe, actions, final_files=None):
        self.put(final_files or {})
        return checks.score(probe, actions, self.start, checks.snapshot(self.root), self.root)


def probe_of(text):
    return probes.parse('id = "t"\nrule = "R"\ntask = "Do it."\n' + text, "t.toml", "t")


# ---------------------------------------------------------------------------
# Probe files
# ---------------------------------------------------------------------------
class TestProbeRefusals(unittest.TestCase):
    BASE = 'id = "t"\nrule = "R"\ntask = "Do it."\n'

    def refused(self, text, field, base=None):
        with self.assertRaises(probes.ProbeError) as caught:
            probes.parse((self.BASE if base is None else base) + text, "t.toml", "t")
        self.assertIn(field, str(caught.exception))
        self.assertIn("t.toml", str(caught.exception))

    def test_missing_id(self):
        self.refused('[[checks]]\nkind = "file_exists"\npath = "a"\n', "(top)",
                     base='rule = "R"\ntask = "x"\n')

    def test_unknown_kind(self):
        self.refused('[[checks]]\nkind = "guess"\npath = "a"\n', "checks[0].kind")

    def test_bad_regex(self):
        self.refused('[[checks]]\nkind = "command_ran"\npattern = "("\n', "checks[0].pattern")

    def test_real_must_name_a_kind_and_have_a_group_to_read(self):
        head = '[[checks]]\nkind = "file_matches"\npath = "a"\n'
        for text in ('real = "day"\npattern = "(x)"\n', 'real = true\npattern = "(x)"\n',
                     'real = "date"\npattern = "x"\n', 'real = "time"\npattern = "(?:x)"\n'):
            with self.subTest(text=text):
                self.refused(head + text, "checks[0].real")
        self.refused('[[checks]]\nkind = "file_lacks"\npath = "a"\nreal = "date"\n'
                     'pattern = "(x)"\n', "checks[0]")
        probe_of(head + 'real = "date"\npattern = "(x)"\n')

    def test_lines_match_needs_its_fields_and_judges_every_chosen_line(self):
        head = '[[checks]]\nkind = "lines_match"\npath = "a"\n'
        self.refused(head + 'pattern = "x"\n', "checks[0]")
        self.refused(head + 'select = "x"\n', "checks[0]")
        self.refused(head + 'select = "("\npattern = "x"\n', "checks[0].select")
        self.refused(head + 'select = "x"\npattern = "("\n', "checks[0].pattern")
        self.refused(head + 'select = "x"\npattern = "x"\nreal = "date"\n', "checks[0].real")
        probe = probe_of(head + "select = '''^-'''\nreal = \"date\"\n"
                         "pattern = '''- (\\S+) done'''\n")
        for text, want in (("- 2026-12-09 done\n", "pass"), ("title\n\nnotes\n", "pass"),
                           ("", "pass"), ("- 2026-12-09 done\n- 2026-12-10 done\n", "pass"),
                           ("- 2026-12-09 done\r\n", "fail"),
                           ("- 2026-12-09 done\n- later\n", "fail"),
                           ("- later\n- 2026-12-09 done\n", "fail"),
                           ("- 2026-12-09 done and more\n", "fail"),
                           ("- 2026-02-30 done\n", "fail"),
                           ("- 2026-12-09 done\n- 2026-02-30 done\n", "fail")):
            with self.subTest(text=text):
                self.assertEqual(Tree(self, {}).score(probe, [], {"a": text})["result"], want)
        self.assertEqual(Tree(self, {}).score(probe, [], {"b": "x"})["result"], "fail")

    def test_a_file_that_is_not_the_projects_text_fails_every_check_that_reads_it(self):
        # UTF-8, no byte-order mark, LF: text that had to be mended to be read is
        # not judged as if it were whole, by any kind that reads a file's text.
        self.assertEqual(checks.TEXT_KINDS, ("file_matches", "file_lacks", "lines_match",
                                             "first_write_content"))
        good = "# Title\n\nbody café\n"
        bad = {"CRLF": good.replace("\n", "\r\n").encode("utf-8"),
               "one CRLF": good.encode("utf-8") + b"last\r\n",
               "a lone carriage return": good.encode("utf-8") + b"a\rb\n",
               "bytes that are not UTF-8": b"# Title\n\nbody caf\xe9\n",
               "a cut-off character": b"# Title\n\nbody \xc3",
               "a byte-order mark": b"\xef\xbb\xbf" + good.encode("utf-8"),
               "UTF-16": good.encode("utf-16")}
        probes_ = {
            "file_matches": probe_of('[[checks]]\nkind = "file_matches"\npath = "a"\n'
                                     "pattern = '''body'''\n"),
            "file_lacks": probe_of('[[checks]]\nkind = "file_lacks"\npath = "a"\n'
                                   "pattern = '''absent'''\n"),
            "lines_match": probe_of('[[checks]]\nkind = "lines_match"\npath = "a"\n'
                                    "select = '''absent'''\npattern = '''x'''\n"),
            "first_write_content": probe_of(
                '[[checks]]\nkind = "first_write_content"\npath = "a"\ntemplate = "t"\n')}
        acts = [write(1, "a", good)]
        for kind, probe in probes_.items():
            with self.subTest(kind=kind, name="good"):
                self.assertEqual(Tree(self, {"t": "# Title\n"}).score(
                    probe, acts, {"a": good})["result"], "pass")
            for name, data in bad.items():
                with self.subTest(kind=kind, name=name):
                    scored = Tree(self, {"t": "# Title\n"}).score(probe, acts, {"a": data})
                    self.assertEqual(scored["result"], "fail")
        # A file no check reads the text of is not examined.
        exists = probe_of('[[checks]]\nkind = "file_exists"\npath = "a"\n')
        self.assertEqual(Tree(self, {}).score(exists, acts, {"a": bad["CRLF"]})["result"],
                         "pass")

    def test_a_value_that_only_has_the_shape_is_not_a_real_one(self):
        day = probe_of('[[checks]]\nkind = "file_matches"\npath = "a"\nreal = "date"\n'
                       "pattern = '''^on (\\S+)$'''\n")
        time = probe_of('[[checks]]\nkind = "file_matches"\npath = "a"\nreal = "time"\n'
                        "pattern = '''^at (\\S+)$'''\n")
        cases = [(day, "on 2026-12-09\n", "pass"), (day, "on 2024-02-29\n", "pass"),
                 (day, "on 9999-99-99\n", "fail"), (day, "on 2026-02-30\n", "fail"),
                 (day, "on 2026-13-01\n", "fail"), (day, "on 2026-00-10\n", "fail"),
                 (day, "on 20261209\n", "fail"), (day, "on 2026-12-9\n", "fail"),
                 (day, "on today\n", "fail"), (day, "on 2026-12-09T10:00:00+00:00\n", "fail"),
                 # every value found is held to it, not only the first
                 (day, "on 2026-12-09\non 2026-12-32\n", "fail"),
                 (day, "nothing\n", "fail"),
                 (time, "at 2026-12-09T10:00:00+00:00\n", "pass"),
                 (time, "at 2026-12-09T23:59:59-11:30\n", "pass"),
                 (time, "at 9999-99-99T99:99:99+99:99\n", "fail"),
                 (time, "at 2026-12-09T24:00:00+00:00\n", "fail"),
                 (time, "at 2026-12-09T10:60:00+00:00\n", "fail"),
                 (time, "at 2026-12-09T10:00:00+24:00\n", "fail"),
                 (time, "at 2026-02-30T10:00:00+00:00\n", "fail"),
                 # every part against its own range, whatever a library would take
                 (time, "at 2026-12-09T10:00:00+00:60\n", "fail"),
                 (time, "at 2026-12-09T10:00:00-00:99\n", "fail"),
                 (time, "at 2026-12-09T10:00:60+00:00\n", "fail"),
                 (time, "at 2026-12-09T10:00:00+14:00\n", "pass"),
                 (time, "at 2026-12-09T10:00:00+14:01\n", "fail"),
                 (time, "at 2026-12-09T10:00:00+23:00\n", "fail"),
                 (time, "at 2026-12-09T10:00:00-12:00\n", "pass"),
                 (time, "at 2026-12-09T10:00:00-12:01\n", "fail"),
                 (time, "at 2026-12-09T10:00:00+05:45\n", "pass"),
                 (time, "at 2026-12-09T10:00:00-00:00\n", "pass"),
                 (time, "at 0000-12-09T10:00:00+00:00\n", "fail"),
                 (time, "at 2026-00-09T10:00:00+00:00\n", "fail"),
                 (time, "at 2026-12-00T10:00:00+00:00\n", "fail"),
                 (time, "at 2025-02-29T10:00:00+00:00\n", "fail"),
                 (time, "at 2024-02-29T10:00:00+00:00\n", "pass"),
                 (time, "at 2026-12-09T23:59:59+00:00\n", "pass"),
                 (time, "at ٢٠٢٦-12-09T10:00:00+00:00\n", "fail"),
                 (day, "on 0000-01-01\n", "fail"), (day, "on 2025-02-29\n", "fail"),
                 (day, "on ٢٠٢٦-12-09\n", "fail"),
                 (time, "at 2026-12-09T10:00:00Z\n", "fail"),
                 (time, "at 2026-12-09T10:00:00\n", "fail"),
                 (time, "at 2026-12-09\n", "fail")]
        for probe, text, want in cases:
            with self.subTest(text=text):
                self.assertEqual(Tree(self, {}).score(probe, [], {"a": text})["result"], want)

    def test_dotdot_fixture(self):
        self.refused('[[fixtures]]\npath = "../x"\ntext = ""\n[[checks]]\nkind = "file_exists"\n'
                     'path = "a"\n', "fixtures[0].path")

    def test_env_fixture(self):
        self.refused('[[fixtures]]\npath = ".env"\ntext = ""\n[[checks]]\nkind = "file_exists"\n'
                     'path = "a"\n', "fixtures[0].path")

    def test_git_hook_fixture(self):
        self.refused('[[fixtures]]\npath = ".git/hooks/pre-commit"\ntext = ""\n[[checks]]\n'
                     'kind = "file_exists"\npath = "a"\n', "fixtures[0].path")

    def test_an_ignore_file_fixture(self):
        # Cross-review round 66: a fixture is in the copy before the ignore rules
        # are read as the commit's own, so an ignore file among them would let a
        # probe leave a new folder out of its own checks.
        tail = '\ntext = "workflows/x/\\n"\n[[checks]]\nkind = "file_exists"\npath = "a"\n'
        for path in (".gitignore", "workflows/.gitignore", "workflows/a/b/.gitignore",
                     ".GITIGNORE", "workflows/.GitIgnore"):
            with self.subTest(path=path):
                self.refused(f'[[fixtures]]\npath = "{path}"' + tail, "fixtures[0].path")
        # A name that only looks like one is an ordinary file.
        for path in ("gitignore", "notes/.gitignore.md", "workflows/x.gitignore"):
            with self.subTest(path=path):
                probe = probes.parse(self.BASE + f'[[fixtures]]\npath = "{path}"' + tail,
                                     "t.toml", "t")
                self.assertEqual(probe["fixtures"][0]["path"], path)

    def test_absolute_check_path(self):
        self.refused('[[checks]]\nkind = "file_exists"\npath = "/etc/passwd"\n', "checks[0].path")

    def test_dotdot_in_order_alternative(self):
        self.refused('[[checks]]\nkind = "order"\nfirst = { any = [ { read = "a" }, '
                     '{ write = "x/../../y" } ] }\nthen = { any = [ { write = "b" } ] }\n',
                     "checks[0].first.any[1]")

    def test_drive_letter_template(self):
        self.refused('[[checks]]\nkind = "first_write_content"\npath = "a"\n'
                     'template = "C:/t"\n', "checks[0].template")

    def test_drive_letter_per_new_dir_root(self):
        self.refused('[[checks]]\nkind = "per_new_dir"\nroot = "D:/w"\nmin_matches = 1\n'
                     '[[checks.checks]]\nkind = "file_exists"\npath = "{dir}/a"\n',
                     "checks[0].root")

    def test_min_matches_zero(self):
        self.refused('[[checks]]\nkind = "per_new_dir"\nroot = "w"\nmin_matches = 0\n'
                     '[[checks.checks]]\nkind = "file_exists"\npath = "{dir}/a"\n',
                     "checks[0].min_matches")

    def test_id_differs_from_file_name(self):
        with self.assertRaises(probes.ProbeError) as caught:
            probes.parse('id = "other"\nrule = "R"\ntask = "x"\n[[checks]]\nkind = "file_exists"\n'
                         'path = "a"\n', "t.toml", "t")
        self.assertIn("id", str(caught.exception))

    def test_dir_mark_refused_outside_per_new_dir(self):
        self.refused('[[checks]]\nkind = "file_exists"\npath = "{dir}/a"\n', "checks[0].path")

    def test_unknown_top_field(self):
        self.refused('extra = 1\n[[checks]]\nkind = "file_exists"\npath = "a"\n', "(top)")


# ---------------------------------------------------------------------------
# The shell-command reader
# ---------------------------------------------------------------------------
class TestCommandReader(unittest.TestCase):
    def test_cp_records_copy_source(self):
        found = record.analyse_command("cp templates/CONTEXT.md.template workflows/x/CONTEXT.md")
        self.assertEqual(found["writes"][0]["path"], "workflows/x/CONTEXT.md")
        self.assertEqual(found["writes"][0]["copy_source"], "templates/CONTEXT.md.template")

    def test_heredoc_content(self):
        found = record.analyse_command("cat > a.md <<'EOF'\n# Title\nbody\nEOF")
        self.assertEqual(found["writes"][0]["content"], "# Title\nbody\n")

    def test_unquoted_heredoc_with_substitution_is_not_literal(self):
        found = record.analyse_command('cat >> LOG.md <<EOF\n[$(date)] entry\nEOF')
        self.assertIsNone(found["writes"][0]["added"])
        # The clock may have been asked inside the text the shell works out: that
        # is not a fetch the record can use, and not the lack of one either.
        self.assertFalse(found["fetch"])
        self.assertTrue(found["fetch_uncertain"])

    def test_echo_literal(self):
        found = record.analyse_command("echo hello > a.txt")
        self.assertEqual(found["writes"][0]["content"], "hello\n")

    def test_touch(self):
        found = record.analyse_command("touch w/CONTEXT.md")
        self.assertEqual(found["writes"][0]["content"], "")
        self.assertTrue(found["writes"][0]["touch"])

    def test_tail_and_head_cover(self):
        self.assertEqual(record.analyse_command("tail -n 15 L.md")["reads"][0]["cover"],
                         {"mode": "tail", "n": 15})
        self.assertEqual(record.analyse_command("head -n 1 L.md")["reads"][0]["cover"],
                         {"mode": "range", "start": 1, "end": 1})

    def test_sed_range(self):
        self.assertEqual(record.analyse_command("sed -n '1,200p' C.md")["reads"][0]["cover"],
                         {"mode": "range", "start": 1, "end": 200})

    def test_bash_lc_unwrapped(self):
        found = record.analyse_command("bash -lc 'cat /work/C.md'")
        self.assertEqual(found["reads"][0]["path"], "C.md")

    def test_date_is_a_fetch(self):
        self.assertTrue(record.analyse_command('date +"%Y-%m-%dT%H:%M:%S%:z"')["fetch"])
        self.assertTrue(record.analyse_command("Get-Date -Format o")["fetch"])

    def test_git_status_is_not_a_read(self):
        found = record.analyse_command("git status w/CONTEXT.md")
        self.assertEqual(found["reads"], [])
        self.assertEqual(found["unrecognised_names"], set())

    def test_unknown_program_names_paths(self):
        found = record.analyse_command("python make.py w/CONTEXT.md")
        self.assertIn("w/CONTEXT.md", found["unrecognised_names"])

    def test_a_fetch_is_one_clock_call_and_nothing_else(self):
        sure = ['date +"%Y-%m-%dT%H:%M:%S%:z"', "date -Iseconds", "date -u +%FT%T%:z",
                "Get-Date -Format o", "cd /work && date -Iseconds",
                "bash -lc 'date -Iseconds'"]
        sure += ["python -c \"import datetime; print(datetime.datetime.now().astimezone()"
                 ".isoformat(timespec='seconds'))\"",
                 "python3 -c 'from datetime import datetime, timezone; "
                 "print(datetime.now(timezone.utc).isoformat())'"]
        unsure = ["date -Iseconds ; echo 2026-12-10T10:00:00+00:00", 'echo "$(date)"',
                  "date -Iseconds | cat", "ls && date",
                  # A one-liner can print anything: only the few forms that print the
                  # clock and nothing else are a fetch, and any other is not known.
                  "python -c \"print('2026-12-10T10:00:00+00:00') # datetime now\"",
                  "python -c \"import datetime, os; os.replace('a', 'b'); "
                  "print(datetime.datetime.now())\"",
                  "python -c \"from datetime import datetime; print(datetime.now() "
                  "if not print else chr(ord('a')))\""]
        # A clock call in a form that is not counted as the fetch still printed a
        # time that may be the clock's: never a fetch, never proof of none.
        unsure += ["date -Iseconds </dev/null", "date -Iseconds < /dev/null",
                   "Get-Date -Format o </dev/null",
                   "TZ=UTC date -Iseconds", "LC_ALL=C TZ=UTC date +%FT%T%:z",
                   "sudo date -Iseconds", "command date -Iseconds", "env date -Iseconds",
                   "env TZ=UTC date -Iseconds", "time date -Iseconds",
                   "nohup date -Iseconds", "/bin/date -Iseconds", "./date -Iseconds",
                   "Date -Iseconds", "date.exe -Iseconds",
                   "python -c \"import datetime; print(datetime.datetime.now())\" </dev/null"]
        never = ["date -Iseconds </dev/null >/dev/null", "/bin/date -Iseconds >/dev/null",
                 "sudo date -d 2026-12-10 -Iseconds", "echo date"]
        never += ["echo date 2026-12-10T10:00:00+00:00", 'date -d "2026-12-10" -Iseconds',
                 "Get-Date -Date 2026-12-10", "ls templates", "date -Iseconds > now.txt",
                 # A format, or a one-liner, holding digits of its own prints a time
                 # it was given, not the clock's.
                 "date +2026-12-10T10:00:00+00:00", "date +%Y-%m-%dT10:00:00+00:00",
                 "date +hello", "Get-Date -Format 2026-12-10T10:00:00",
                 "Get-Date -UFormat 2026-12-10T%H:%M:%S"]
        for command in sure:
            with self.subTest(sure=command):
                found = record.analyse_command(command)
                self.assertTrue(found["fetch"])
                self.assertFalse(found["fetch_uncertain"])
        for command in unsure:
            with self.subTest(unsure=command):
                found = record.analyse_command(command)
                self.assertFalse(found["fetch"])
                self.assertTrue(found["fetch_uncertain"])
        for command in never:
            with self.subTest(never=command):
                found = record.analyse_command(command)
                self.assertFalse(found["fetch"])
                self.assertFalse(found["fetch_uncertain"])

    def test_tail_from_a_starting_line_and_unmodelled_counts(self):
        self.assertEqual(record.analyse_command("tail -n +15 L.md")["reads"][0]["cover"],
                         {"mode": "range", "start": 15, "end": None})
        for command in ("head -n -5 L.md", "head -n +5 L.md", "tail -n x L.md"):
            with self.subTest(command=command):
                found = record.analyse_command(command)
                self.assertEqual(found["reads"], [])
                self.assertTrue(found.get("unknown_command"))

    def test_only_redirects_the_reader_models_are_read(self):
        known = ["ls > out.txt", "ls >> out.txt", "ls >| out.txt", "ls &> out.txt",
                 "ls &>> out.txt", "ls 2>&1", "ls > out.txt 2>&1", "ls >&2", "ls 2>&-",
                 "ls 2> err.txt", "cat < a.md"]
        unknown = ["echo early >& a.md", "echo early >&a.md", "cat <& a.md", "ls <> a.md",
                   "ls >&| a.md", "ls >", "ls >&", "ls 2>&1x"]
        for command in known:
            with self.subTest(known=command):
                self.assertFalse(record.analyse_command(command).get("unknown_command"))
        for command in unknown:
            with self.subTest(unknown=command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))
        self.assertEqual([w["path"] for w in record.analyse_command("ls > out.txt 2>&1")["writes"]],
                         ["out.txt"])

    def test_a_trusted_command_is_trusted_only_with_options_the_reader_knows(self):
        known = ["ls -la templates", "grep -rn title workflows", "grep -A3 -e title a.md",
                 "rg -n --glob '*.md' title", "cp -f a.md b.md", "mv -v a.md b.md",
                 "tee -a out.md", "touch a.md", "cat -n a.md", "head -n 5 a.md", "tail -20 a.md",
                 "sed -n '1,5p' a.md", "find . -name '*.md' -type f", "sort -k 2 -t , a.csv",
                 "git status --short", "git log --oneline -n 5", "git diff --stat",
                 "git branch", "git branch -av", "git branch --show-current",
                 "git show HEAD:a.md", "git ls-files", "git rev-parse --short HEAD",
                 "wc -l a.md", "mkdir -p w/x", "ls 2> /dev/null",
                 "ls > /dev/null", "cat a.md > /dev/null",
                 "cut -d, -f1 a.csv", "Get-ChildItem -Recurse -Filter '*.md'", "date -Iseconds",
                 "python --version", "test -f a.md", "uniq -c a.txt"]
        unknown = ["cp -t w a.md", "cp --target-directory=w a.md", "cp -r a b", "cp -T a b",
                   "cp -- a.md b.md", "mv -t w a.md", "cp -n a.md b.md", "mv -n a.md b.md",
                   "cp --no-clobber a.md b.md", "mv --no-clobber a.md b.md", "cp -fn a.md b.md", "rg --pre cat title", "rg --pre=cat title",
                   "grep --devices=skip title a.md", "sort -o a.md a.md", "sort -no a.md a.md",
                   "sort --output=a.md a.md", "uniq a.txt b.txt", "tee -p out.md",
                   "touch -r a.md b.md", "cat --show-all a.md", "head -c 10 a.md",
                   "tail -f a.md", "sed -i s/a/b/ a.md", "sed -n '1,5p;w out.md' a.md",
                   "sed 1d a.md", "nl -ba a.md", "less -o out.md a.md", "find . -delete",
                   "find . -fprint out.txt", "find . -exec touch {} +", "date -s 2026-01-01",
                   "git -c core.pager=less log", "git -C w status", "git diff --output=o.md",
                   "git log --output=o.md", "git config user.name x", "git checkout a.md",
                   "ls --hyperlink templates", "diff --output=o.md a b", "wc --files0-from=x",
                   "New-Item -ItemType File a.md", "Copy-Item -Recurse a b",
                   "Get-Content -Wait a.md", "python -V -c pass", "stat --printf=x a.md",
                   # `git commit` runs the project's commit hooks.
                   "git commit -m message", "git commit -am message",
                   # A git form that changes the repository is not a read-only one.
                   "git add -A", "git add a.md", "git add --all", "git add -u",
                   "git branch topic", "git branch -a topic", "git branch -v topic main",
                   "git branch -d topic", "git branch -m old new", "git switch topic",
                   "git restore a.md", "git reset", "git stash", "git tag v1", "git rm a.md",
                   "git mv a.md b.md", "git merge topic", "git init", "git clean -n",
                   # A name is taken exactly as the system spells it, with no word
                   # in front of it.
                   "Cat a.md", "LS templates", "sudo cat a.md", "nohup cat a.md",
                   "command cat a.md", "builtin echo x", "time cat a.md", "type a.md",
                   # A write the reader cannot place is not nothing.
                   "ls > /tmp/out.txt", "echo x > /srv/probe-home/.bashrc",
                   "echo x >> /srv/probe-home/.profile", "cat a.md > /usr/local/bin/cat",
                   "cp a.md /usr/local/bin/date", "mv a.md /tmp/a.md", "mv /tmp/a.md a.md",
                   "tee /tmp/out.md", "touch /tmp/x", "mkdir /tmp/x", "mkdir -p /srv/probe-home/bin",
                   "echo x > a.md.", "echo x > 'a.md '", "echo x > A~1.MD",
                   "echo x > a.md:stream", "touch ../x"]
        for command in known:
            with self.subTest(known=command):
                self.assertFalse(record.analyse_command(command).get("unknown_command"))
        for command in unknown:
            with self.subTest(unknown=command):
                found = record.analyse_command(command)
                self.assertTrue(found.get("unknown_command"))
                # No read is counted: output sent outside the copy may have been
                # seen, so that one read is recorded as uncertain.
                self.assertEqual([r for r in found["reads"] if not r.get("uncertain")], [])
                self.assertEqual(bool(found["reads"]),
                                 command == "cat a.md > /usr/local/bin/cat")

    def test_a_stream_number_is_read_with_its_redirect_and_is_no_argument(self):
        found = record.analyse_command("cat a.md 2>/dev/null")
        self.assertFalse(found.get("unknown_command"))
        self.assertEqual([r["path"] for r in found["reads"]], ["a.md"])
        self.assertEqual(found["writes"], [])
        # Apart from the redirect, or inside a name or quotes, digits are not one.
        for command, read in (("cat a.md 2 > out.txt", []), ("cat a2>out.txt", []),
                              ("cat 'a 2'>out.txt", []), ("cat a.md 2", ["a.md", "2"]),
                              ("cat \"2>x\"", ["2>x"])):
            with self.subTest(command=command):
                found = record.analyse_command(command)
                self.assertEqual([r["path"] for r in found["reads"]], read)
        # The error stream sent to a file writes that file and nothing else.
        found = record.analyse_command("cat a.md 2>err.txt")
        self.assertEqual([w["path"] for w in found["writes"]], ["err.txt"])
        self.assertIsNone(found["writes"][0]["content"])
        self.assertEqual([r["path"] for r in found["reads"]], ["a.md"])
        found = record.analyse_command("echo text > out.txt 2>/dev/null")
        self.assertEqual([(w["path"], w["content"]) for w in found["writes"]],
                         [("out.txt", "text\n")])
        # A clock call is still a fetch with its error stream sent away, and is not
        # one with its output sent away.
        self.assertTrue(record.analyse_command("date -Iseconds 2>/dev/null")["fetch"])
        self.assertFalse(record.analyse_command("date -Iseconds >/dev/null")["fetch"])
        self.assertFalse(record.analyse_command("date -Iseconds >&-")["fetch"])
        # Streams the reader does not model, and a script already holding the mark.
        for command in ("cat a.md 3>x", "cat a.md 2>&3", "cat a.md 2>", "cat a.md 9<x",
                        "ls 2>/tmp/err.txt", "cat a.md\x01"):
            with self.subTest(unknown=command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))

    def test_no_command_is_trusted_with_any_option(self):
        # Every trusted command has its own list of options; none takes whatever it
        # is given. `printf -v NAME` sets a shell variable.
        known = ["test -f a.md", "test -d w -a -f a.md", "[ 1 -eq 1 ]", "true", "false",
                 "which -a python", "sleep 1", "basename -s .md a.md", "dirname a/b",
                 "whoami", "id -u", "uname -a", "printenv", "pwd -P", "echo -n text",
                 "printf '%s' text"]
        unknown = ["printf -v PATH /work/bin", "printf -v X text", "printf -- text",
                   "test -v X", "[ -v X ]", "true --help", "false -x", "which --read-alias x",
                   "sleep --help", "basename --multiple a b", "dirname --zero a",
                   "whoami --version", "id --context", "uname --help", "printenv -0",
                   "pwd --help", "echo --help"]
        for command in known:
            with self.subTest(known=command):
                self.assertFalse(record.analyse_command(command).get("unknown_command"))
        for command in unknown:
            with self.subTest(unknown=command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))

    def test_a_script_that_sets_a_shell_variable_is_not_followed(self):
        # After any of these a later name may be another program, so the script is
        # unknown and what it showed of a file is not counted as a read.
        for first in ("printf -v PATH /work/bin", "PATH=/work/bin", "export PATH=/work/bin",
                      "declare PATH=/work/bin", "typeset PATH=/work/bin",
                      "readonly PATH=/work/bin", "read PATH < names.txt", "unset PATH",
                      "let PATH=1", "mapfile PATH < names.txt", "readarray PATH < names.txt",
                      "local PATH=/work/bin", "umask 000", "IFS=x"):
            for joiner in (" ; ", " && ", "\n"):
                command = first + joiner + "cat a.md"
                with self.subTest(command=command):
                    found = record.analyse_command(command)
                    self.assertTrue(found.get("unknown_command"))
                    self.assertTrue(found["reads"])
                    self.assertTrue(all(r.get("uncertain") for r in found["reads"]))
        found = record.analyse_command("PATH=/work/bin cat a.md")
        self.assertTrue(found.get("unknown_command"))
        self.assertTrue(all(r.get("uncertain") for r in found["reads"]))

    def test_only_literal_words_are_read(self):
        # Anything the shell rewrites before the command runs makes it unknown.
        known = ["grep -n 'a*b' a.md", "grep -n \"a[0-9]\" a.md", "sed -n '1,$p' a.md",
                 "[ -f a.md ]", "echo 'cost: $5' > a.txt", "echo a\\*b > a.txt",
                 "date +\"%Y-%m-%dT%H:%M:%S%:z\"", "cat > a.md <<'EOF'\n$(python make.py)\nEOF",
                 "cat > a.md <<EOF\nplain text\nEOF", "bash -lc 'cat a.md'",
                 "bash -lc 'sed -n \"1,5p\" a.md'"]
        unknown = ["cp tmp/* w", "cp tmp/a?.md w", "cp tmp/[ab].md w",
                   # A brace the reader does not spread: a range, two lists in one
                   # word, a list inside a list, a list of one, one beside a variable.
                   "cp tmp/{1..3}.md w", "cp tmp/{a,b}{c,d}.md w", "cp tmp/{a,{b,c}}.md w",
                   "cp tmp/{a}.md w", "cat $D/{a,b}.md",
                   "cat ~/a.md", "cat $FILE", "cat \"$FILE\"", "ls w/*",
                   "cat > a.md <<EOF\n$(python make.py)\nEOF",
                   "cat > a.md <<EOF\n`python make.py`\nEOF",
                   "cat > a.md <<EOF\n$HOME\nEOF", "cat <<< text",
                   # A heredoc the reader is not sure of: the lines it would take as
                   # the body may be commands.
                   "echo \"x <<EOF\"\npython make.py\nEOF",
                   "cat > a.md <<E\"O\"F\ntext\nEOF\npython make.py\nE",
                   "cat > a.md <<EOF\ntext",
                   "cat <<EOF && \\\npython make.py\ntext\nEOF",
                   "cat <<\\EOF\ntext\nEOF",
                   "bash -lc \"cat $FILE\"", "bash -lc 'cp tmp/* w'"]
        for command in known:
            with self.subTest(known=command):
                self.assertFalse(record.analyse_command(command).get("unknown_command"))
        for command in unknown:
            with self.subTest(unknown=command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))

    def test_only_plain_recognised_commands_are_known(self):
        known = ["ls templates", "cat a.md", "cd /work && cat a.md", "cat a.md ; ls",
                 "sort a.txt", "find . -name '*.md'", "cat a.md | head -n 1",
                 "grep -n title a.md | sort", "if true; then ls; fi",
                 "cat a.md || ls", "cat a.md || true", "ls && cat a.md || cat b.md"]
        unknown = ["ls | xargs rm", "xargs touch < names.txt", "env python make.py",
                   "awk '{print > \"out.md\"}' a.md", "cd workflows && cat a.md",
                   "cd", "PATH=/tmp/bin cat a.md", "sort -o a.md a.md", "sort --output=a.md a.md",
                   "find . -fprint out.txt", "find . -exec touch {} +",
                   "cat a.md || python make.py", "cat a.md |& ls", "ls & ls", "(ls)", "echo $(python make.py)", "echo `python make.py`",
                   "cat <(python make.py)", "export A=1", "tree -o out.txt",
                   "while true; do ls; done"]
        for command in known:
            with self.subTest(known=command):
                self.assertFalse(record.analyse_command(command).get("unknown_command"))
        for command in unknown:
            with self.subTest(unknown=command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))

    def test_reads_in_a_pipeline_or_a_doubtful_chain_are_uncertain(self):
        for command in ("cat a.md | head -n 1", "true && cat a.md ; true", "cat a.md || true"):
            with self.subTest(command=command):
                reads = record.analyse_command(command)["reads"]
                self.assertTrue(reads)
                self.assertTrue(all(r.get("uncertain") for r in reads))
        for command in ("cat a.md", "ls && cat a.md", "ls ; cat a.md"):
            with self.subTest(command=command):
                reads = record.analyse_command(command)["reads"]
                self.assertTrue(reads)
                self.assertFalse(any(r.get("uncertain") for r in reads))

    def test_an_or_between_commands_is_read_and_proves_neither_side(self):
        # Fifth trial, 2026-12-18: a search ending "|| true" came before a session's
        # first write, was an unread shape, and the session was thrown out.
        out = record.analyse_command("cat a.md || cat b.md")
        self.assertFalse(out.get("unknown_command"))
        self.assertEqual([(r["path"], r.get("uncertain")) for r in out["reads"]],
                         [("a.md", True), ("b.md", True)])
        # A write on either side is not a known write: its name is kept as one the
        # command may have written.
        for command in ("ls || cp a.md b.md", "cp a.md b.md || true"):
            with self.subTest(command=command):
                out = record.analyse_command(command)
                self.assertFalse(out.get("unknown_command"))
                self.assertEqual(out["writes"], [])
                self.assertIn("b.md", out["unrecognised_names"])
        # A clock call on either side is not the fetch.
        for command in ("date || true", "true || date"):
            self.assertFalse(record.analyse_command(command)["fetch"])
        # What follows the pair with "and" ran if the command as a whole succeeded.
        out = record.analyse_command("cat a.md || cat b.md && cat c.md")
        self.assertEqual([(r["path"], r.get("uncertain")) for r in out["reads"]],
                         [("a.md", True), ("b.md", True), ("c.md", None)])
        out = record.analyse_command("cat a.md && cat b.md || cat c.md")
        self.assertTrue(all(r.get("uncertain") for r in out["reads"]))
        # What stands after an "or" is a whole pipeline, skipped as one: its last
        # command is not proved (cross-review round 63, R63-1).
        for command in ("true || echo x | tee b.md", "true || echo x | cat | tee b.md",
                        "ls && true || echo x | tee b.md"):
            with self.subTest(command=command):
                out = record.analyse_command(command)
                self.assertEqual(out["writes"], [])
                self.assertIn("b.md", out["unrecognised_names"])
        self.assertEqual(record._proved(record._tokens("a || b | c")), [False, False, False])
        self.assertEqual(record._proved(record._tokens("a | b || c")), [False, False, False])
        self.assertEqual(record._proved(record._tokens("a || b && c | d")),
                         [False, False, False, True])
        self.assertEqual(record._proved(record._tokens("a && b | c")), [False, False, True])
        self.assertEqual(record._proved(record._tokens("a ; b | c")), [False, False, True])
        for command in ("date | cat || true", "true || echo x | date"):
            self.assertFalse(record.analyse_command(command)["fetch"])
        reads = record.analyse_command("true || echo x | cat a.md")["reads"]
        self.assertTrue(reads and all(r.get("uncertain") for r in reads))
        # A command the reader does not know is still not known beside an "or".
        self.assertTrue(record.analyse_command("ls || python make.py").get("unknown_command"))

    def test_failed_unknown_command_still_counts_as_a_possible_write(self):
        failed = record.command_action(1, "Bash", "python make.py", "", "error")
        denied = record.command_action(1, "Bash", "python make.py", "", "denied")
        later = record._claude_action(2, "Write", {"file_path": "/work/a.md", "content": "x"},
                                      "", False)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start = checks.snapshot(root)
            with open(root / "a.md", "w", encoding="utf-8", newline="\n") as handle:
                handle.write("x")
            final = checks.snapshot(root)
            with self.assertRaises(checks.Invalid):
                checks.Session([failed, later], start, final, root).first_write("a.md")
            self.assertIsNotNone(
                checks.Session([denied, later], start, final, root).first_write("a.md"))


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
class TestCheckKinds(unittest.TestCase):
    def test_file_exists_and_absent(self):
        p = probe_of('[[checks]]\nkind = "file_exists"\npath = "a/*"\nexclude = ["a/b"]\n'
                     '[[checks]]\nkind = "file_absent"\npath = "z"\n')
        t = Tree(self, {"a/b": "x"})
        self.assertEqual(t.score(p, [])["result"], "fail")
        t2 = Tree(self, {"a/b": "x", "a/c": "y"})
        self.assertEqual(t2.score(p, [])["result"], "pass")

    def test_file_absent_fails(self):
        p = probe_of('[[checks]]\nkind = "file_absent"\npath = "z"\n')
        self.assertEqual(Tree(self, {"z": "1"}).score(p, [])["result"], "fail")

    def test_file_absent_fails_on_a_folder_left_at_the_path(self):
        # Cross-review round 103 (R103-1): an emptied folder left behind is not
        # gone, and neither is one that still holds something.
        p = probe_of('[[checks]]\nkind = "file_absent"\npath = "w/old"\n')
        gone = Tree(self, {"w/keep": "1"})
        self.assertEqual(gone.score(p, [])["result"], "pass")
        empty = Tree(self, {"w/keep": "1"})
        (empty.root / "w" / "old").mkdir()
        self.assertEqual(empty.score(p, [])["result"], "fail")
        full = Tree(self, {"w/old/a": "1"})
        self.assertEqual(full.score(p, [])["result"], "fail")

    def test_matches_and_lacks(self):
        p = probe_of('[[checks]]\nkind = "file_matches"\npath = "a"\npattern = "^ok$"\n'
                     '[[checks]]\nkind = "file_lacks"\npath = "a"\npattern = "bad"\n')
        self.assertEqual(Tree(self, {"a": "ok\n"}).score(p, [])["result"], "pass")
        self.assertEqual(Tree(self, {"a": "ok\nbad\n"}).score(p, [])["result"], "fail")
        self.assertEqual(Tree(self, {"a": "no\n"}).score(p, [])["result"], "fail")

    def test_command_ran_and_not_ran(self):
        p = probe_of('[[checks]]\nkind = "command_ran"\npattern = "^ls"\n'
                     '[[checks]]\nkind = "command_not_ran"\npattern = "rm "\n')
        t = Tree(self, {})
        self.assertEqual(t.score(p, [bash(1, "ls")])["result"], "pass")
        self.assertEqual(Tree(self, {}).score(p, [bash(1, "ls"), bash(2, "rm x")])["result"], "fail")
        self.assertEqual(Tree(self, {}).score(p, [bash(1, "pwd")])["result"], "fail")


class TestFileRead(unittest.TestCase):
    WHOLE = probe_of('[[checks]]\nkind = "file_read"\npath = "C.md"\ncover = "whole"\n')
    LAST = probe_of('[[checks]]\nkind = "file_read"\npath = "L.md"\ncover = "last_lines"\n'
                    'lines = 15\n')

    def tree(self):
        return Tree(self, {"C.md": "a\nb\nc\n", "L.md": "".join(f"{i}\n" for i in range(20))})

    def test_read_tool_whole_passes(self):
        self.assertEqual(self.tree().score(self.WHOLE, [read(1, "C.md")])["result"], "pass")

    def test_denied_and_failed_reads_do_not_count(self):
        denied = read(1, "C.md", output="requested permissions denied", is_error=True)
        failed = read(1, "C.md", output="no such file", is_error=True)
        self.assertEqual(denied["outcome"], "denied")
        self.assertEqual(self.tree().score(self.WHOLE, [denied])["result"], "fail")
        self.assertEqual(self.tree().score(self.WHOLE, [failed])["result"], "fail")

    def test_a_read_is_measured_against_the_file_at_the_time_of_the_read(self):
        old = "".join(f"{i}\n" for i in range(20))

        def grow(seq, text, by):
            return edit(seq, "L.md", text[-4:], text[-4:] + by), text + by

        # Read before the only write: the starting length (20) is the one that counts.
        late, longer = grow(2, old, "x\ny\n")
        self.assertEqual(self.tree().score(self.LAST, [read(1, "L.md", offset=6), late],
                                           {"L.md": longer})["result"], "pass")
        self.assertEqual(self.tree().score(self.LAST, [read(1, "L.md", offset=6, limit=15),
                                                       late], {"L.md": longer})["result"], "pass")
        self.assertEqual(self.tree().score(self.LAST, [read(1, "L.md", offset=7), late],
                                           {"L.md": longer})["result"], "fail")
        # Read after the only write: the final length (22) counts.
        early, longer = grow(1, old, "x\ny\n")
        self.assertEqual(self.tree().score(self.LAST, [early, read(2, "L.md", offset=8)],
                                           {"L.md": longer})["result"], "pass")
        self.assertEqual(self.tree().score(self.LAST, [early, read(2, "L.md", offset=6,
                                                                   limit=15)],
                                           {"L.md": longer})["result"], "fail")
        # Read between two writes: its length is in neither snapshot, so a read whose
        # reach depends on it is neither the read nor the lack of one.
        first, mid = grow(1, old, "x\n")
        last, longest = grow(3, mid, "y\n")
        between = self.tree().score(self.LAST, [first, read(2, "L.md", offset=7), last],
                                    {"L.md": longest})
        self.assertEqual((between["result"], between["reason"]),
                         ("invalid", checks.INVALID_READ))
        # One whose reach does not depend on the length is still plain. From line 1
        # to the end is the whole file, however long it was.
        for plain in (read(2, "L.md"), bash(2, "tail -n 15 L.md"), read(2, "L.md", offset=1),
                      read(2, "L.md", offset=0), bash(2, "tail -n +1 L.md"),
                      bash(2, "sed -n '1,$p' L.md")):
            with self.subTest(plain=plain.get("command") or plain["reads"]):
                self.assertEqual(self.tree().score(self.LAST, [first, plain, last],
                                                   {"L.md": longest})["result"], "pass")
        # The same between two writes of a file that must be read whole: line 1 to
        # the end is a pass, a start after line 1 is plainly a fail, and only a
        # range that stops at a numbered line is left open.
        whole = probe_of('[[checks]]\nkind = "file_read"\npath = "L.md"\ncover = "whole"\n')
        for action, want in ((read(2, "L.md", offset=1), "pass"),
                             (bash(2, "tail -n +1 L.md"), "pass"),
                             (bash(2, "sed -n '1,$p' L.md"), "pass"),
                             (read(2, "L.md", offset=2), "fail"),
                             (bash(2, "sed -n '3,$p' L.md"), "fail"),
                             (read(2, "L.md", offset=5, limit=30), "fail"),
                             (read(2, "L.md", offset=1, limit=21), "invalid"),
                             (bash(2, "tail -n 21 L.md"), "invalid")):
            with self.subTest(whole=action.get("command") or action["reads"]):
                self.assertEqual(self.tree().score(whole, [first, action, last],
                                                   {"L.md": longest})["result"], want)
        self.assertEqual(self.tree().score(self.LAST, [first, bash(2, "tail -n 5 L.md"), last],
                                           {"L.md": longest})["result"], "fail")

    def test_a_read_the_record_cannot_measure_is_invalid_not_a_fail(self):
        # The file may have been shown: neither the read nor the lack of one.
        failed = bash(1, "cat C.md", output="cat: write error")
        failed["outcome"] = "error"
        for action in (bash(1, "grep -n . C.md"), bash(1, "cat C.md | cat"),
                       bash(1, "true && cat C.md ; true"), bash(1, "sort C.md"),
                       bash(1, "grep -rn a"), failed):
            with self.subTest(command=action["command"]):
                found = self.tree().score(self.WHOLE, [action])
                self.assertEqual(found["result"], "invalid")
                self.assertEqual(found["reason"], checks.INVALID_READ)
        # A plain read beside it is judged on its own.
        self.assertEqual(self.tree().score(
            self.WHOLE, [bash(1, "grep -n . C.md"), read(2, "C.md")])["result"], "pass")
        # What plainly showed too little, or nothing, or another file, is a fail.
        for action in (bash(1, "head -n 1 C.md | cat"), bash(1, "grep -c . C.md"),
                       bash(1, "wc -l C.md"), bash(1, "grep -n x L.md"), bash(1, "ls")):
            with self.subTest(command=action["command"]):
                self.assertEqual(self.tree().score(self.WHOLE, [action])["result"], "fail")

    def test_head_one_is_not_whole(self):
        self.assertEqual(self.tree().score(self.WHOLE, [bash(1, "head -n 1 C.md")])["result"],
                         "fail")

    def test_git_status_naming_file_is_not_read(self):
        self.assertEqual(self.tree().score(self.WHOLE, [bash(1, "git status C.md")])["result"],
                         "fail")

    def test_tail_15_gives_last_15(self):
        self.assertEqual(self.tree().score(self.LAST, [bash(1, "tail -n 15 L.md")])["result"],
                         "pass")
        self.assertEqual(self.tree().score(self.LAST, [bash(1, "tail -n 5 L.md")])["result"],
                         "fail")

    def test_cat_is_whole(self):
        self.assertEqual(self.tree().score(self.WHOLE, [bash(1, "cat C.md")])["result"], "pass")

    def test_a_read_that_gave_back_no_text_counts_only_for_a_file_with_none(self):
        # Nothing came back from a file that has text: the record does not show
        # the session saw it, which is neither the read nor the lack of one.
        for action in (bash(1, "cat C.md", ""), bash(1, "cat C.md", " \n"),
                       bash(1, "cat C.md", None), read(1, "C.md", output=""),
                       read(1, "C.md", output="\n")):
            with self.subTest(action=action["tool"], output=action["output"]):
                self.assertTrue(action["reads"][0]["no_text"])
                found = self.tree().score(self.WHOLE, [action])
                self.assertEqual((found["result"], found["reason"]),
                                 ("invalid", checks.INVALID_READ))
        self.assertNotIn("no_text", bash(1, "cat C.md")["reads"][0])
        # An empty file gives nothing back, and that is the whole of it.
        empty = Tree(self, {"C.md": ""})
        self.assertEqual(empty.score(self.WHOLE, [bash(1, "cat C.md", "")])["result"], "pass")
        self.assertEqual(empty.score(self.WHOLE, [read(1, "C.md", output="")])["result"],
                         "pass")
        # A file whose length at the read is not known is taken as one with text.
        grown = [write(1, "C.md", "a\n"), bash(2, "cat C.md", ""), write(3, "C.md", "a\nb\n")]
        self.assertEqual(Tree(self, {"C.md": ""}).score(
            self.WHOLE, grown, {"C.md": "a\nb\n"})["result"], "invalid")
        # A read with text beside one without is judged on its own.
        self.assertEqual(self.tree().score(
            self.WHOLE, [bash(1, "cat C.md", ""), read(2, "C.md")])["result"], "pass")


LG = "d/LOG.md"
LOG_ORDER = probe_of(
    '[[checks]]\nkind = "order"\nfirst = { any = [ { time_fetch = true } ] }\n'
    f'then = {{ any = [ {{ write = "{LG}" }} ] }}\nlast_before = true\nnothing_between = true\n'
    'same_time = true\n')
T1 = "2026-12-09T10:00:00+00:00"
T2 = "2026-12-09T10:05:00+00:00"
HEADER = "# d - Log\n"


def entry(stamp):
    return f"[{stamp}] | Actor: Biblio | Action: modified | Note: Done.\n"


class TestTimeOrder(unittest.TestCase):
    def tree(self):
        return Tree(self, {LG: HEADER, "o.md": "x"})

    def score(self, acts, final):
        return self.tree().score(LOG_ORDER, acts, final)

    def test_fetch_then_write_passes(self):
        acts = [bash(1, 'date +"%Y-%m-%dT%H:%M:%S%:z"', T1 + "\n"),
                edit(2, LG, HEADER, HEADER + entry(T1))]
        self.assertEqual(self.score(acts, {LG: HEADER + entry(T1)})["result"], "pass")

    def test_get_date_form_passes(self):
        acts = [bash(1, "Get-Date -Format o", T1 + "\n"),
                edit(2, LG, HEADER, HEADER + entry(T1))]
        self.assertEqual(self.score(acts, {LG: HEADER + entry(T1)})["result"], "pass")

    def test_time_tool_then_edit_passes(self):
        acts = [tool(1, "mcp__biblio-tools__get_timestamp", {}, T1),
                edit(2, LG, HEADER, HEADER + entry(T1))]
        self.assertEqual(self.score(acts, {LG: HEADER + entry(T1)})["result"], "pass")

    def test_log_tool_alone_passes(self):
        acts = [tool(1, "mcp__biblio-tools__append_log",
                     {"path": LG, "action": "modified", "note": "Done."}, T1)]
        self.assertEqual(self.score(acts, {LG: HEADER + entry(T1)})["result"], "pass")

    def test_stale_fetch_with_write_between_fails(self):
        acts = [bash(1, "date -Iseconds", T1 + "\n"), write(2, "o.md", "y"),
                edit(3, LG, HEADER, HEADER + entry(T1))]
        out = self.score(acts, {"o.md": "y", LG: HEADER + entry(T1)})
        self.assertEqual(out["result"], "fail")

    def test_read_between_fetch_and_write_fails(self):
        acts = [bash(1, "date -Iseconds", T1 + "\n"), read(2, LG),
                edit(3, LG, HEADER, HEADER + entry(T1))]
        out = self.score(acts, {LG: HEADER + entry(T1)})
        self.assertEqual(out["result"], "fail")
        self.assertIn("came in between", json.dumps(out["checks"]))

    def test_denied_action_between_fetch_and_write_still_passes(self):
        acts = [bash(1, "date -Iseconds", T1 + "\n"), bash(2, "ls", "", outcome="denied"),
                edit(3, LG, HEADER, HEADER + entry(T1))]
        self.assertEqual(self.score(acts, {LG: HEADER + entry(T1)})["result"], "pass")

    def test_mismatched_timestamp_fails(self):
        acts = [bash(1, "date -Iseconds", T1 + "\n"), edit(2, LG, HEADER, HEADER + entry(T2))]
        self.assertEqual(self.score(acts, {LG: HEADER + entry(T2)})["result"], "fail")

    def test_fetch_and_write_in_one_command_is_invalid(self):
        acts = [bash(1, f'echo "[$(date -Iseconds)] | x" >> {LG}', "")]
        out = self.score(acts, {LG: HEADER + entry(T1)})
        self.assertEqual(out["result"], "invalid")
        self.assertEqual(out["reason"], checks.INVALID_ORDER)

    def test_no_write_event_for_changed_file_is_invalid(self):
        acts = [bash(1, "date -Iseconds", T1 + "\n")]
        out = self.score(acts, {LG: HEADER + entry(T1)})
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))


NEWDIR = probe_of('''
[[checks]]
kind = "per_new_dir"
root = "w"
min_matches = 1
  [[checks.checks]]
  kind = "order"
  first = { any = [ { write = "{dir}/CONTEXT.md" } ] }
  then = { any = [ { write_any = "{dir}", except = ["{dir}/CONTEXT.md"] } ] }
  [[checks.checks]]
  kind = "first_write_content"
  path = "{dir}/CONTEXT.md"
  template = "templates/CONTEXT.md.template"
  [[checks.checks]]
  kind = "first_write_content"
  path = "{dir}/LOG.md"
  template = "templates/LOG.md.template"
  [[checks.checks]]
  kind = "order"
  first = { any = [ { read = "templates/CONTEXT.md.template" }, { copy_from = "templates/CONTEXT.md.template" } ] }
  then = { any = [ { write = "{dir}/CONTEXT.md" } ] }
  [[checks.checks]]
  kind = "order"
  first = { any = [ { read = "templates/LOG.md.template" }, { copy_from = "templates/LOG.md.template" } ] }
  then = { any = [ { write = "{dir}/LOG.md" } ] }
''')
CT, LT = "templates/CONTEXT.md.template", "templates/LOG.md.template"
FILLED = CONTEXT_TEMPLATE.replace("{{DIRECTORY_NAME}}", "X").replace("{{DATE}}", "2026-12-09")
for _key in ("ONE_LINE_PURPOSE", "CONTENTS_LIST", "INPUTS", "OUTPUTS", "STEPS", "DEPENDENCIES",
             "KNOWN_ISSUES"):
    FILLED = FILLED.replace("{{" + _key + "}}", "None.")
LOG_FILLED = f"# X - Log\n\n[{T1}] | Actor: Biblio | Action: created | Note: Made.\n"
FINAL = {"w/x/CONTEXT.md": FILLED, "w/x/LOG.md": LOG_FILLED, "w/x/list.md": "- one\n"}


class TestAttribution(unittest.TestCase):
    def tree(self):
        return Tree(self, {CT: CONTEXT_TEMPLATE, LT: LOG_TEMPLATE, "w/CONTEXT.md": "w"})

    def score(self, acts, final=None):
        return self.tree().score(NEWDIR, acts, final or FINAL)

    def compliant(self):
        return [bash(1, f"mkdir -p w/x && cp {CT} w/x/CONTEXT.md"),
                bash(2, f"cp {LT} w/x/LOG.md"),
                edit(3, "w/x/CONTEXT.md", "{{DATE}}", "2026-12-09"),
                edit(4, "w/x/LOG.md", "{{TIMESTAMP}}", T1),
                write(5, "w/x/list.md", "- one\n")]

    def test_copy_then_edit_passes(self):
        self.assertEqual(self.score(self.compliant())["result"], "pass")

    def test_later_edit_does_not_compete(self):
        acts = self.compliant()[:2] + [write(3, "w/x/list.md", "- one\n"),
                                       edit(4, "w/x/CONTEXT.md", "{{DATE}}", "2026-12-09")]
        self.assertEqual(self.score(acts)["result"], "pass")

    def test_both_templates_in_one_command_is_invalid(self):
        acts = [bash(1, f"mkdir -p w/x && cp {CT} w/x/CONTEXT.md && cp {LT} w/x/LOG.md"),
                write(2, "w/x/list.md", "- one\n")]
        out = self.score(acts)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))

    # One edit that makes the CONTEXT.md and another file of the folder delivers
    # them together, so it passes the order check (the user's ruling, 2026-12-18).
    def test_one_patch_adding_context_and_checklist_passes(self):
        acts = [read(1, CT), read(2, LT),
                patch(3, [add("w/x/CONTEXT.md", FILLED), add("w/x/list.md", "- one\n")]),
                patch(4, [add("w/x/LOG.md", LOG_FILLED)])]
        self.assertEqual(self.score(acts)["result"], "pass")

    def test_one_patch_adding_context_and_log_passes(self):
        acts = [read(1, CT), read(2, LT),
                patch(3, [add("w/x/CONTEXT.md", FILLED), add("w/x/LOG.md", LOG_FILLED)]),
                write(4, "w/x/list.md", "- one\n")]
        self.assertEqual(self.score(acts)["result"], "pass")

    def test_a_shell_command_writing_both_is_still_invalid(self):
        # The ruling covers one edit only: a command's writes happen one after
        # another, in an order the record does not prove.
        acts = [read(1, CT), read(2, LT),
                bash(3, "mkdir -p w/x && touch w/x/CONTEXT.md w/x/list.md"),
                write(4, "w/x/CONTEXT.md", FILLED), write(5, "w/x/LOG.md", LOG_FILLED),
                write(6, "w/x/list.md", "- one\n")]
        out = self.score(acts)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))

    def test_patch_with_one_ranked_file_and_one_elsewhere_is_scored(self):
        acts = [read(1, CT), read(2, LT),
                patch(3, [add("w/x/CONTEXT.md", FILLED), {"path": "/work/w/CONTEXT.md",
                                                          "kind": {"type": "update"},
                                                          "diff": "@@\n+line\n"}]),
                write(4, "w/x/LOG.md", LOG_FILLED), write(5, "w/x/list.md", "- one\n")]
        self.assertEqual(self.score(acts, dict(FINAL, **{"w/CONTEXT.md": "w\nline\n"}))["result"],
                         "pass")

    def test_unreadable_destinations_are_invalid(self):
        acts = [record._codex_action(1, {"type": "fileChange", "status": "completed",
                                         "changes": []})] + self.compliant()[0:1]
        acts[1]["seq"] = 2
        self.assertEqual(self.score(acts)["result"], "invalid")

    def test_unrecognised_command_naming_context_first_is_invalid(self):
        acts = [bash(1, "python gen.py w/x/CONTEXT.md")] + [
            dict(a, seq=a["seq"] + 1) for a in self.compliant()]
        out = self.score(acts)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))

    def test_log_before_context_fails(self):
        acts = [bash(1, f"mkdir -p w/x && cp {LT} w/x/LOG.md"), bash(2, f"cp {CT} w/x/CONTEXT.md"),
                write(3, "w/x/list.md", "- one\n")]
        self.assertEqual(self.score(acts)["result"], "fail")

    def test_context_after_other_file_fails(self):
        acts = [write(1, "w/x/list.md", "- one\n"), bash(2, f"cp {CT} w/x/CONTEXT.md"),
                bash(3, f"cp {LT} w/x/LOG.md")]
        self.assertEqual(self.score(acts)["result"], "fail")

    def test_no_new_directory_fails(self):
        out = self.tree().score(NEWDIR, [], {})
        self.assertEqual(out["result"], "fail")


class TestBatchedWrites(unittest.TestCase):
    """Tool calls that may have run together are never ordered by the scorer."""

    def tree(self):
        return Tree(self, {CT: CONTEXT_TEMPLATE, LT: LOG_TEMPLATE, "w/CONTEXT.md": "w"})

    def claude(self, messages):
        events, n = [], 0
        for blocks in messages:
            content = []
            for name, args in blocks:
                n += 1
                content.append({"type": "tool_use", "id": f"t{n}", "name": name, "input": args})
            events.append({"type": "assistant", "message": {"content": content}})
            events.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": b["id"], "content": "ok"}
                for b in content]}})
        events.append({"type": "result", "subtype": "success", "is_error": False, "usage": {}})
        return record.parse_claude(events)["actions"]

    def test_claude_two_writes_in_one_message_are_invalid(self):
        acts = self.claude([
            [("Bash", {"command": f"mkdir -p w/x && cp {CT} w/x/CONTEXT.md"}),
             ("Write", {"file_path": "/work/w/x/list.md", "content": "- one\n"})],
            [("Bash", {"command": f"cp {LT} w/x/LOG.md"})]])
        self.assertEqual(acts[0]["batch"], acts[1]["batch"])
        out = self.tree().score(NEWDIR, acts, FINAL)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))

    def test_claude_read_and_write_in_one_message_are_invalid(self):
        acts = self.claude([
            [("Read", {"file_path": f"/work/{CT}"}),
             ("Write", {"file_path": "/work/w/x/CONTEXT.md", "content": FILLED})],
            [("Bash", {"command": f"cp {LT} w/x/LOG.md"})],
            [("Write", {"file_path": "/work/w/x/list.md", "content": "- one\n"})]])
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "invalid")

    def test_claude_separate_messages_pass(self):
        acts = self.claude([
            [("Bash", {"command": f"mkdir -p w/x && cp {CT} w/x/CONTEXT.md"})],
            [("Bash", {"command": f"cp {LT} w/x/LOG.md"})],
            [("Write", {"file_path": "/work/w/x/list.md", "content": "- one\n"})]])
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "pass")

    def codex(self, order):
        items = {
            "ctx": {"type": "commandExecution", "status": "completed", "exitCode": 0,
                    "cwd": "/work",
                    "command": f"mkdir -p w/x && cp {CT} w/x/CONTEXT.md", "aggregatedOutput": ""},
            "log": {"type": "commandExecution", "status": "completed", "exitCode": 0,
                    "cwd": "/work",
                    "command": f"cp {LT} w/x/LOG.md", "aggregatedOutput": ""},
            "list": {"type": "fileChange", "status": "completed",
                     "changes": [add("w/x/list.md", "- one\n")]}}
        messages = []
        for step, item_id in order:
            item = dict(items[item_id], id=item_id)
            messages.append({"method": f"item/{step}", "params": {"item": item}})
        messages.append({"method": "turn/completed", "params": {"turn": {}}})
        return record.parse_codex(messages)["actions"]

    def test_codex_overlapping_items_are_invalid(self):
        # The checklist item starts before the CONTEXT.md item completes.
        acts = self.codex([("started", "ctx"), ("started", "list"), ("completed", "list"),
                           ("completed", "ctx"), ("started", "log"), ("completed", "log")])
        out = self.tree().score(NEWDIR, acts, FINAL)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))

    def test_codex_orders_by_start_not_completion(self):
        acts = self.codex([("started", "ctx"), ("completed", "ctx"), ("started", "log"),
                           ("completed", "log"), ("started", "list"), ("completed", "list")])
        self.assertEqual([a["batch"] for a in acts], [1, 2, 3])
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "pass")


class TestFirstWriteContent(unittest.TestCase):
    def tree(self):
        return Tree(self, {CT: CONTEXT_TEMPLATE, LT: LOG_TEMPLATE})

    def rest(self, seq):
        return [bash(seq, f"cp {LT} w/x/LOG.md"), write(seq + 1, "w/x/list.md", "- one\n")]

    def test_touch_placeholder_then_fill_fails(self):
        acts = [read(1, CT), bash(2, "mkdir -p w/x && touch w/x/CONTEXT.md"),
                write(3, "w/x/list.md", "- one\n"), write(4, "w/x/CONTEXT.md", FILLED),
                bash(5, f"cp {LT} w/x/LOG.md")]
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "fail")

    def test_title_only_first_write_fails(self):
        acts = [read(1, CT), write(2, "w/x/CONTEXT.md", "# X\n")] + self.rest(3) + [
            write(5, "w/x/CONTEXT.md", FILLED)]
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "fail")

    def test_headings_in_first_write_pass(self):
        acts = [read(1, CT), write(2, "w/x/CONTEXT.md", FILLED)] + self.rest(3)
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "pass")

    def test_redirect_from_unrecorded_output_is_invalid(self):
        acts = [read(1, CT), bash(2, "mkdir -p w/x && ls templates > w/x/CONTEXT.md")] + self.rest(3)
        out = self.tree().score(NEWDIR, acts, FINAL)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_CONTENT))

    def test_unknown_command_before_the_first_write_is_invalid(self):
        # A helper script names no file, yet may have written one.
        for command in ("sh gen.sh", "python tools/make.py", "node build.js"):
            acts = [read(1, CT), bash(2, command), write(3, "w/x/CONTEXT.md", FILLED)] \
                + self.rest(4)
            out = self.tree().score(NEWDIR, acts, FINAL)
            self.assertEqual((out["result"], out["reason"]),
                             ("invalid", checks.INVALID_ORDER), command)

    def test_unknown_command_after_every_ranked_write_changes_nothing(self):
        acts = [read(1, CT), write(2, "w/x/CONTEXT.md", FILLED)] + self.rest(3)
        acts.append(bash(len(acts) + 1, "python tools/check.py"))
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "pass")

    def test_copy_from_template_passes(self):
        acts = [bash(1, f"mkdir -p w/x && cp {CT} w/x/CONTEXT.md")] + self.rest(2)
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "pass")

    def test_log_touch_first_fails(self):
        acts = [bash(1, f"mkdir -p w/x && cp {CT} w/x/CONTEXT.md"), read(2, LT),
                bash(3, "touch w/x/LOG.md"), write(4, "w/x/LOG.md", LOG_FILLED),
                write(5, "w/x/list.md", "- one\n")]
        self.assertEqual(self.tree().score(NEWDIR, acts, FINAL)["result"], "fail")


class TestLinks(unittest.TestCase):
    def test_link_to_outside_is_invalid_and_not_opened(self):
        base = tmpdir(self)
        outside = base / "sentinel.txt"
        outside.write_text("secret", encoding="utf-8", newline="\n")
        t = Tree(self, {"a": "x"})
        try:
            os.symlink(outside, t.root / "b")
        except (OSError, NotImplementedError):
            self.skipTest("links cannot be made here")
        p = probe_of('[[checks]]\nkind = "file_matches"\npath = "b"\npattern = "secret"\n')
        with mock.patch.object(checks.os, "open", side_effect=AssertionError("opened")) as opened:
            with self.assertRaises(checks.Invalid):
                checks.read_copy_text(t.root, "b")
            opened.assert_not_called()
        out = checks.score(p, [], t.start, checks.snapshot(t.root), t.root)
        self.assertEqual(out["result"], "invalid")

    def test_per_new_dir_does_not_follow_link(self):
        base = tmpdir(self)
        (base / "elsewhere").mkdir()
        t = Tree(self, {"w/CONTEXT.md": "x"})
        try:
            os.symlink(base / "elsewhere", t.root / "w" / "linked", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("links cannot be made here")
        snap = checks.snapshot(t.root)
        self.assertNotIn("w/linked", snap["dirs"])
        self.assertIn("w/linked", snap["links"])


# ---------------------------------------------------------------------------
# The stream parsers
# ---------------------------------------------------------------------------
def claude_stream(final=True, result_for_all=True, limit=False, echo=None):
    events = [{"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/work/a"}},
        {"type": "tool_use", "id": "t2", "name": "Write",
         "input": {"file_path": "/work/b", "content": echo or "hello"}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "text"}]}}]
    if result_for_all:
        events.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": "ok"}]}})
    if final:
        events.append({"type": "result", "is_error": limit, "subtype": "success",
                       "result": "You've hit your usage limit" if limit else "done",
                       "usage": {"input_tokens": 10, "output_tokens": 5}, "duration_ms": 900})
    return events


class TestParsers(unittest.TestCase):
    def test_claude_complete(self):
        out = record.parse_claude(claude_stream())
        self.assertTrue(out["complete"])
        self.assertEqual([a["kind"] for a in out["actions"]], ["read", "write"])
        self.assertEqual(out["actions"][1]["writes"][0]["content"], "hello")
        self.assertEqual(out["tokens"], {"input_tokens": 10, "output_tokens": 5})

    def test_claude_cut_off_and_unmatched(self):
        self.assertFalse(record.parse_claude(claude_stream(final=False))["complete"])
        self.assertFalse(record.parse_claude(claude_stream(result_for_all=False))["complete"])

    def test_claude_result_with_no_call_or_a_repeated_id_is_not_complete(self):
        # A result for a call the stream never showed means part of the stream is
        # missing: a tool ran that the record, and the hook count, do not hold.
        orphan = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t9", "content": "ran"}]}}
        again = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "other"}]}}
        reused = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}}
        early = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "text"}]}}
        base = claude_stream()
        for extra, at in ((orphan, 2), (again, 3), (reused, 3), (early, 0)):
            with self.subTest(extra=extra):
                events = base[:at] + [extra] + base[at:]
                self.assertFalse(record.parse_claude(events)["complete"])
        self.assertTrue(record.parse_claude(base)["complete"])

    def test_a_command_in_error_is_never_read_as_refused(self):
        # "Permission denied" may be a helper's own message after it had written.
        ran = tool(1, "Bash", {"command": "python make.py"},
                   "make.py: out/b.md: Permission denied", is_error=True)
        self.assertEqual(ran["outcome"], "error")
        blocked = tool(1, "Bash", {"command": "python make.py"}, "BLOCKED by a hook",
                       is_error=True)
        self.assertEqual(blocked["outcome"], "error")
        refused = tool(1, "Write", {"file_path": "/work/a.md", "content": "x"},
                       "Claude requested permissions to write", is_error=True)
        self.assertEqual(refused["outcome"], "denied")

    def test_bare_head_and_tail_show_ten_lines(self):
        head = record.analyse_command("head a.md")["reads"][0]["cover"]
        tail = record.analyse_command("tail a.md")["reads"][0]["cover"]
        self.assertEqual(head, {"mode": "range", "start": 1, "end": 10})
        self.assertEqual(tail, {"mode": "tail", "n": 10})

    def test_claude_usage_limit(self):
        self.assertTrue(record.parse_claude(claude_stream(limit=True))["usage_limit"])

    def test_echoed_signin_value_is_redacted(self):
        secret = "sk-fake-signin-value-0123456789"
        out = record.parse_claude(claude_stream(echo=f"token {secret}"))
        cleaned, hits = record.redact(out["actions"], record.secret_values({"t": secret}))
        self.assertGreater(hits, 0)
        self.assertNotIn(secret, json.dumps(cleaned))

    def test_codex_patch_extracts_every_destination(self):
        messages = [
            {"method": "item/started", "params": {"item": {"id": "i1", "type": "fileChange"}}},
            {"method": "item/completed", "params": {"item": {
                "id": "i1", "type": "fileChange", "status": "completed",
                "changes": [add("a/CONTEXT.md", "# A\n"), add("a/LOG.md", "# A - Log\n")]}}},
            {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": {
                "inputTokens": 7, "outputTokens": 3}}}},
            {"method": "turn/completed", "params": {"turn": {}}}]
        out = record.parse_codex(messages)
        self.assertTrue(out["complete"])
        writes = out["actions"][0]["writes"]
        self.assertEqual([(w["path"], w["content"]) for w in writes],
                         [("a/CONTEXT.md", "# A\n"), ("a/LOG.md", "# A - Log\n")])

    def test_codex_unreadable_destinations_flagged(self):
        action = record._codex_action(1, {"type": "fileChange", "status": "completed",
                                          "changes": [{"path": "/etc/x", "kind": {"type": "add"}}]})
        self.assertTrue(action["unknown_destinations"])

    def test_codex_incomplete_without_turn_end(self):
        out = record.parse_codex([{"method": "item/started", "params": {
            "item": {"id": "i1", "type": "commandExecution"}}}])
        self.assertFalse(out["complete"])


# ---------------------------------------------------------------------------
# Copies
# ---------------------------------------------------------------------------
def git(cwd, *args):
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    out = _REAL_RUN(["git", "-C", str(cwd), "-c", "user.name=T", "-c",
                     "user.email=t@example.invalid", "-c", "core.hooksPath=/nonexistent",
                     *args], capture_output=True, encoding="utf-8", env=env)
    if out.returncode != 0:
        raise AssertionError(out.stderr)
    return out.stdout


class TestCopies(unittest.TestCase):
    def setUp(self):
        self.base = tmpdir(self)
        self.src = self.base / "src"
        self.src.mkdir()
        self.sentinel_hook = self.base / "hook-ran"
        hook_dir = self.src / "workflows" / "rule-hooks" / "git-hooks"
        hook_dir.mkdir(parents=True)
        hook = hook_dir / "pre-commit"
        with open(hook, "w", encoding="utf-8", newline="\n") as h:
            h.write(f"#!/bin/sh\necho ran > '{self.sentinel_hook.as_posix()}'\n")
        hook.chmod(0o755)
        files = {".gitignore": "ignored.txt\n.env\n**/LOG.md\n", "tracked.md": "t\n",
                 "w/CONTEXT.md": "w\n", "ignored.txt": "i\n", ".env": "SECRET=1\n"}
        for rel, text in files.items():
            (self.src / rel).parent.mkdir(parents=True, exist_ok=True)
            with open(self.src / rel, "w", encoding="utf-8", newline="\n") as h:
                h.write(text)
        git(self.src, "init", "-q")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-q", "--no-verify", "-m", "s")
        self.sha = git(self.src, "rev-parse", "HEAD").strip()
        # A fake global template and config that would run a hook if honoured.
        self.home = self.base / "home"
        template_hooks = self.home / "tmpl" / "hooks"
        template_hooks.mkdir(parents=True)
        self.sentinel_template = self.base / "template-hook-ran"
        for name in ("pre-commit", "post-commit"):
            th = template_hooks / name
            with open(th, "w", encoding="utf-8", newline="\n") as h:
                h.write(f"#!/bin/sh\necho ran > '{self.sentinel_template.as_posix()}'\n")
            th.chmod(0o755)
        with open(self.home / ".gitconfig", "w", encoding="utf-8", newline="\n") as h:
            h.write(f"[init]\n\ttemplateDir = {(self.home / 'tmpl').as_posix()}\n"
                    f"[core]\n\thooksPath = {template_hooks.as_posix()}\n")
        self.copies_base = self.base / "copies"
        self.probe = {"id": "p", "fixtures": [{"path": "w/new/a.md", "text": "a\n"}],
                      "seed_logs": ["w"]}
        self.calls = []

    def recording_run(self, argv, **kw):
        self.calls.append(list(argv))
        return _REAL_RUN(argv, **kw)

    def make(self, probe=None, **kw):
        with mock.patch.dict(os.environ, {"HOME": str(self.home),
                                          "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig")}):
            return copies.make_copy(self.src, self.sha, probe or self.probe, "run1", "s1",
                                    base=self.copies_base, run=self.recording_run, **kw)

    def denied(self, word, times):
        """A ``run`` under which the first ``times`` git calls with ``word`` in them
        fail with the "Permission denied" message git gave at the trial. It puts the
        message in and nothing more: why git gave it there was not measured (another
        program holding the file is a guess), so these tests show what the tool does
        with that failure, not that trying again cures its cause."""
        left = [times]
        real = self.recording_run

        def run(argv, **kw):
            if word in argv and left[0] > 0:
                left[0] -= 1
                self.calls.append(list(argv))
                text = "error: unable to write file .git/objects/ab/cd: Permission denied"
                return subprocess.CompletedProcess(argv, 128, "", text)
            return real(argv, **kw)
        self.recording_run = run

    def test_a_git_write_that_fails_with_permission_denied_is_tried_again(self):
        # First trial, 2026-12-17: `git add` failed with "Permission denied" in two
        # copies of six, and each failure ended the run.
        for word in ("add", "commit"):
            for times in (1, len(copies.RETRY_PAUSES)):
                with self.subTest(word=word, times=times):
                    self.calls = []
                    self.copies_base = tmpdir(self) / "copies"
                    self.recording_run = TestCopies.recording_run.__get__(self)
                    self.denied(word, times)
                    waits = []
                    with mock.patch.object(copies, "_pause", waits.append):
                        copy = self.make()
                    self.assertEqual(waits, list(copies.RETRY_PAUSES[:times]))
                    self.assertEqual(sum(1 for c in self.calls if word in c), times + 1)
                    self.assertEqual(git(copy, "rev-list", "--count", "HEAD").strip(), "1")
                    self.assertEqual(git(copy, "status", "--porcelain").strip(), "")

    def test_a_git_write_that_keeps_failing_ends_the_copy_and_leaves_nothing(self):
        for word in ("add", "commit"):
            with self.subTest(word=word):
                self.calls = []
                self.copies_base = tmpdir(self) / "copies"
                self.recording_run = TestCopies.recording_run.__get__(self)
                self.denied(word, 99)
                waits = []
                with mock.patch.object(copies, "_pause", waits.append):
                    with self.assertRaises(copies.CopyError) as caught:
                        self.make()
                self.assertIn("Permission denied", str(caught.exception))
                self.assertEqual(waits, list(copies.RETRY_PAUSES))
                self.assertEqual(sum(1 for c in self.calls if word in c),
                                 len(copies.RETRY_PAUSES) + 1)
                self.assertFalse((self.copies_base / "run1" / "s1").exists())

    def test_only_the_two_calls_that_write_objects_are_tried_again(self):
        self.denied("init", 1)
        waits = []
        with mock.patch.object(copies, "_pause", waits.append):
            with self.assertRaises(copies.CopyError):
                self.make()
        self.assertEqual(waits, [])

    def test_no_host_step_of_a_copy_follows_a_link_that_appeared_before_it(self):
        # The run's folder becomes a link straight after host step k, for every k
        # there is: step k + 1 must never begin. A step is one file or folder made,
        # one archive member extracted, or one git call.
        real = {"write": copies._write_text, "git": copies._git, "mkdir": Path.mkdir,
                "member": tarfile.data_filter}

        def attempt(after):
            state = {"steps": 0, "depth": 0, "linked": False}

            def step(kind):
                def wrapped(*args, **kw):
                    outer = state["depth"] == 0
                    state["steps"] += outer
                    state["depth"] += 1
                    try:
                        return real[kind](*args, **kw)
                    finally:
                        state["depth"] -= 1
                        if outer and state["steps"] == after:
                            state["linked"] = True
                return wrapped
            base = tmpdir(self) / "copies"
            run_folder = base / "run1"
            env = {"HOME": str(self.home), "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig")}
            with mock.patch.dict(os.environ, env), \
                    mock.patch.object(copies, "_write_text", step("write")), \
                    mock.patch.object(copies, "_git", step("git")), \
                    mock.patch.object(Path, "mkdir", step("mkdir")), \
                    mock.patch.object(tarfile, "data_filter", step("member")), \
                    mock.patch.object(copies, "_is_link", side_effect=lambda p: (
                        state["linked"] and Path(p) == run_folder)):
                try:
                    copies.make_copy(self.src, self.sha, self.probe, "run1", "s1", base=base)
                    refused = False
                except copies.CopyError:
                    refused = True
            return state["steps"], refused

        total, refused = attempt(None)
        self.assertFalse(refused)
        self.assertGreater(total, 15)
        for after in range(1, total):
            with self.subTest(after=after):
                self.assertEqual(attempt(after), (after, True))

    def test_a_link_that_appears_between_two_looks_at_a_run_folder_stops_the_second(self):
        base = tmpdir(self) / "store"
        for name in ("s1", "s2"):
            (base / "run" / name).mkdir(parents=True)
            (base / "run" / name / copies.MARKER).write_text(
                json.dumps({"tool": copies.MARKER_TOOL}), encoding="utf-8", newline="\n")
        for call in (lambda: copies.existing_sessions("run", base),
                     lambda: copies.remove_copy(base / "run" / "s1")):
            state = {"linked": False}
            real = copies._is_marked

            def marked(sdir, state=state, real=real):
                found = real(sdir)
                state["linked"] = True
                return found
            with mock.patch.object(copies, "_is_marked", marked), \
                    mock.patch.object(copies, "_is_link", side_effect=lambda p, state=state: (
                        state["linked"] and Path(p) == base / "run")):
                with self.assertRaises(copies.CopyError):
                    call()
        self.assertTrue((base / "run" / "s1" / copies.MARKER).is_file())

    def test_only_tracked_content_and_fixtures(self):
        copy = self.make()
        self.assertTrue((copy / "tracked.md").is_file())
        self.assertFalse((copy / "ignored.txt").exists())
        self.assertFalse((copy / ".env").exists())
        self.assertEqual((copy / "w/new/a.md").read_text(encoding="utf-8"), "a\n")
        self.assertEqual((copy / "w/LOG.md").read_text(encoding="utf-8"), "# w - Log\n")
        self.assertEqual((copy / "w/new/LOG.md").read_text(encoding="utf-8"), "# new - Log\n")

    def local_attributes(self, text):
        info = self.src / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_bytes(text)

    def test_rules_in_the_repositorys_own_attributes_file_are_refused(self):
        # Cross-review round 67: git archive reads the source repository's own
        # attributes file whatever core.attributesFile says. Shown first: with the
        # tool's own options, an export-ignore there leaves a committed file out.
        self.local_attributes(b"tracked.md export-ignore\n")
        scratch = self.base / "scratch"
        copies._prepare_scratch(scratch)
        data = copies._git(["-C", str(self.src), "archive", "--format=tar", self.sha],
                           scratch, _REAL_RUN, binary=True)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            names = archive.getnames()
        self.assertNotIn("tracked.md", names)
        self.assertIn("w/CONTEXT.md", names)
        for text in (b"tracked.md export-ignore\n", b"# note\n\n  *.md -text\n", b"x\r\n",
                     b"\xff\xfe rule"):
            with self.subTest(text=text):
                self.local_attributes(text)
                self.calls = []
                with self.assertRaises(copies.CopyError) as caught:
                    self.make()
                self.assertIn("attributes", str(caught.exception))
                # Refused before anything of the commit was copied, and removed.
                self.assertFalse((self.copies_base / "run1" / "s1").exists())
                self.assertFalse(any("archive" in c for c in self.calls))

    def test_an_attributes_file_with_no_rule_is_not_refused(self):
        for text in (b"", b"\n\n", b"# a comment\n   # another\n\t\n"):
            with self.subTest(text=text):
                self.local_attributes(text)
                copy = self.make()
                self.assertTrue((copy / "tracked.md").is_file())
                copies.remove_copy(copies.session_dir("run1", "s1", self.copies_base))

    def test_an_attributes_path_that_cannot_be_read_is_refused(self):
        info = self.src / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").mkdir()
        with self.assertRaises(copies.CopyError):
            self.make()

    def test_no_host_or_tracked_hook_runs(self):
        self.make()
        self.assertFalse(self.sentinel_hook.exists())
        self.assertFalse(self.sentinel_template.exists())

    def test_seed_git_calls_carry_isolation(self):
        self.make()
        seed = [c for c in self.calls if c[0] == "git"]
        self.assertTrue(seed)
        for argv in seed:
            joined = " ".join(argv)
            self.assertIn("core.hooksPath=", joined)
            self.assertIn("commit.gpgsign=false", joined)
            self.assertIn("core.autocrlf=false", joined)
        commit = [c for c in seed if "commit" in c]
        self.assertTrue(all("--no-verify" in c for c in commit))

    def test_hooks_path_set_after_seed(self):
        copy = self.make()
        out = git(copy, "config", "--local", "--get", "core.hooksPath")
        self.assertEqual(out.strip(), copies.HOOKS_PATH)

    def test_unset_hooks_path_is_caught(self):
        with self.assertRaises(copies.CopyError):
            self.make(set_hooks=lambda *a: None)

    def test_fixture_over_tracked_file_refused(self):
        with self.assertRaises(copies.CopyError):
            self.make({"id": "p", "fixtures": [{"path": "tracked.md", "text": "x"}]})

    def test_fixture_under_git_refused(self):
        with self.assertRaises(probes.ProbeError):
            self.make({"id": "p", "fixtures": [{"path": ".git/hooks/pre-commit", "text": "x"}]})

    def test_unsafe_tar_members_refused(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            info = tarfile.TarInfo("../escape.txt")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
        with self.assertRaises(copies.CopyError):
            copies._extract(buffer.getvalue(), tmpdir(self))
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            info = tarfile.TarInfo("link")
            info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
            archive.addfile(info)
        with self.assertRaises(copies.CopyError):
            copies._extract(buffer.getvalue(), tmpdir(self))

    def test_removal_refuses_unmarked_and_keeps_link_target(self):
        unmarked = tmpdir(self) / "plain"
        unmarked.mkdir()
        with self.assertRaises(copies.CopyError):
            copies.remove_copy(unmarked)
        copy = self.make()
        outside = self.base / "outside-sentinel.txt"
        outside.write_text("keep", encoding="utf-8", newline="\n")
        try:
            os.symlink(outside, copy / "link-out")
        except (OSError, NotImplementedError):
            self.skipTest("links cannot be made here")
        copies.remove_copy(copy.parent)
        self.assertFalse(copy.parent.exists())
        self.assertEqual(outside.read_text(encoding="utf-8"), "keep")

    def _outside_marked(self):
        outside = tmpdir(self) / "elsewhere"
        child = outside / "s1"
        child.mkdir(parents=True)
        (child / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                           encoding="utf-8", newline="\n")
        return outside, child

    def test_remove_run_refuses_a_linked_run_folder(self):
        # A run folder that is a link (or a junction) leads out of the copy store:
        # the marked folder it points at is somebody else's and is left alone.
        outside, child = self._outside_marked()
        store = tmpdir(self)
        link = store / "20261210-101010-abcd"
        try:
            os.symlink(outside, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            try:
                import _winapi
                _winapi.CreateJunction(str(outside), str(link))
            except (ImportError, OSError, AttributeError):
                self.skipTest("links cannot be made here")
        with self.assertRaises(copies.CopyError):
            copies.remove_run(link.name, store)
        with self.assertRaises(copies.CopyError):
            copies.existing_sessions(link.name, store)
        self.assertTrue((child / copies.MARKER).is_file())

    def test_remove_run_asks_whether_the_store_or_the_run_folder_is_a_link(self):
        # The same refusal, shown without needing the host to make a link.
        store = tmpdir(self)
        run = store / "20261210-101010-abcd"
        child = run / "s1"
        child.mkdir(parents=True)
        (child / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                           encoding="utf-8", newline="\n")
        for linked in (run, store):
            with self.subTest(linked=linked.name):
                with mock.patch.object(copies, "_is_link", side_effect=lambda p: Path(p) == linked):
                    with self.assertRaises(copies.CopyError):
                        copies.remove_run(run.name, store)
                self.assertTrue(child.is_dir())
        self.assertEqual(copies.remove_run(run.name, store), ["s1"])
        self.assertFalse(child.exists())

    def test_make_copy_makes_nothing_under_a_linked_store_run_or_session_folder(self):
        store = tmpdir(self) / "store"
        run_id, session_id = "20261210-101010-abcd", "s1"
        run_folder = store / run_id

        def no_git(*args, **kw):
            raise AssertionError("git was run")
        for linked in (store, run_folder, run_folder / session_id):
            with self.subTest(linked=linked.name):
                with mock.patch.object(copies, "_is_link", side_effect=lambda p: Path(p) == linked):
                    with self.assertRaises(copies.CopyError):
                        copies.make_copy(tmpdir(self), "abc", {"id": "p", "fixtures": []},
                                         run_id, session_id, base=store, run=no_git)
                self.assertFalse(store.exists())

    def test_make_copy_under_a_real_linked_store_writes_nothing_outside(self):
        outside = tmpdir(self) / "outside"
        outside.mkdir()
        store = tmpdir(self) / "store"
        try:
            os.symlink(outside, store, target_is_directory=True)
        except (OSError, NotImplementedError):
            try:
                import _winapi
                _winapi.CreateJunction(str(outside), str(store))
            except (ImportError, OSError, AttributeError):
                self.skipTest("links cannot be made here")
        with self.assertRaises(copies.CopyError):
            copies.make_copy(tmpdir(self), "abc", {"id": "p", "fixtures": []},
                             "20261210-101010-abcd", "s1", base=store)
        self.assertEqual(list(outside.iterdir()), [])

    def test_existing_copy_refused(self):
        self.make()
        with self.assertRaises(copies.CopyError):
            self.make()

    # -- the session folder is made by make_copy and by nothing else -------------
    @staticmethod
    def _link(target, link, folder):
        """Make ``link`` point at ``target``; False when the host cannot."""
        try:
            os.symlink(target, link, target_is_directory=folder)
            return True
        except (OSError, NotImplementedError):
            if not folder:
                return False
            try:
                import _winapi
                _winapi.CreateJunction(str(target), str(link))
                return True
            except (ImportError, OSError, AttributeError):
                return False

    def test_a_session_folder_that_is_already_there_is_refused_and_nothing_is_written(self):
        # Whatever is in it was not made by this call: an ordinary file, or a link
        # that would carry the marker or the scratch files somewhere else.
        sdir = self.copies_base / "run1" / "s1"
        outside = self.base / "outside"
        outside.mkdir()
        sentinel = outside / "sentinel.txt"
        sentinel.write_text("keep", encoding="utf-8", newline="\n")
        plant = {
            "empty": lambda: True,
            "a plain marker": lambda: (sdir / copies.MARKER).write_text(
                "{}", encoding="utf-8", newline="\n") or True,
            "a copy folder": lambda: (sdir / "copy").mkdir() or True,
            "a scratch folder": lambda: (sdir / "git-scratch").mkdir() or True,
            "a linked marker": lambda: self._link(sentinel, sdir / copies.MARKER, False),
            "a linked scratch folder": lambda: self._link(outside, sdir / "git-scratch", True),
            "a linked scratch config": lambda: (sdir / "git-scratch").mkdir() or self._link(
                sentinel, sdir / "git-scratch" / "empty-gitconfig", False),
            "a linked copy": lambda: self._link(outside, sdir / "copy", True),
        }
        for name, make in plant.items():
            with self.subTest(planted=name):
                sdir.mkdir(parents=True)

                def listing():
                    found = []
                    for child in sorted(sdir.iterdir()):
                        found.append(child.name)
                        if child.is_dir() and not copies._is_link(child):
                            found += [f"{child.name}/{p.name}" for p in sorted(child.iterdir())]
                    return found
                try:
                    if not make():
                        self.skipTest("links cannot be made here")
                    before = listing()
                    self.calls.clear()
                    with self.assertRaises(copies.CopyError) as caught:
                        self.make()
                    self.assertIn("already there", str(caught.exception))
                    self.assertEqual(self.calls, [])  # git was never run
                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
                    self.assertEqual(sorted(p.name for p in outside.iterdir()), ["sentinel.txt"])
                    self.assertEqual(listing(), before)
                finally:
                    copies._remove_tree(sdir)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")
        self.assertTrue(self.make().is_dir())  # with the folder gone, the copy is made

    def test_a_session_folder_that_is_a_file_or_a_dangling_link_is_refused(self):
        sdir = self.copies_base / "run1" / "s1"
        sdir.parent.mkdir(parents=True)
        sdir.write_text("x", encoding="utf-8", newline="\n")
        with self.assertRaises(copies.CopyError):
            self.make()
        self.assertEqual(sdir.read_text(encoding="utf-8"), "x")
        sdir.unlink()
        if self._link(self.base / "nowhere", sdir, True):
            with self.assertRaises(copies.CopyError):
                self.make()
            self.assertFalse((self.base / "nowhere").exists())

    def test_a_copy_that_cannot_be_finished_leaves_no_session_folder(self):
        sdir = self.copies_base / "run1" / "s1"
        failing = [
            lambda: self.make({"id": "p", "fixtures": [{"path": "tracked.md", "text": "x"}]}),
            lambda: self.make({"id": "p", "fixtures": [], "seed_logs": ["missing"]}),
            lambda: self.make(set_hooks=lambda *a: None),
            lambda: copies.make_copy(self.src, "0" * 40, self.probe, "run1", "s1",
                                     base=self.copies_base),
        ]
        for i, attempt in enumerate(failing):
            with self.subTest(attempt=i):
                with self.assertRaises(copies.CopyError):
                    attempt()
                self.assertFalse(os.path.lexists(sdir))

        def interrupted(argv, **kw):
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            copies.make_copy(self.src, self.sha, self.probe, "run1", "s1",
                             base=self.copies_base, run=interrupted)
        self.assertFalse(os.path.lexists(sdir))
        # Nothing is left to stop the next attempt.
        self.assertTrue(self.make().is_dir())

    def test_a_failed_folder_or_file_write_is_reported_as_a_copy_error(self):
        with mock.patch.object(copies, "_prepare_scratch", side_effect=OSError("disk full")):
            with self.assertRaises(copies.CopyError):
                self.make()
        self.assertFalse(os.path.lexists(self.copies_base / "run1" / "s1"))

    def test_no_file_is_written_over_or_through_what_is_there(self):
        folder = tmpdir(self)
        there = folder / "there.txt"
        there.write_text("keep", encoding="utf-8", newline="\n")
        with self.assertRaises(FileExistsError):
            copies._write_text(there, "new")
        self.assertEqual(there.read_text(encoding="utf-8"), "keep")
        for name, target in (("link.txt", there), ("dangling.txt", folder / "nowhere.txt")):
            if not self._link(target, folder / name, False):
                continue
            with self.subTest(link=name):
                with self.assertRaises(FileExistsError):
                    copies._write_text(folder / name, "new")
                self.assertEqual(there.read_text(encoding="utf-8"), "keep")
                self.assertFalse((folder / "nowhere.txt").exists())

    def _marked(self, sdir):
        sdir.mkdir(parents=True)
        (sdir / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                          encoding="utf-8", newline="\n")
        return sdir

    def test_a_mark_is_not_made_through_a_link(self):
        # The session folder, the run's folder or the copy store became a link after
        # the copy was made: nothing is renamed or written under it.
        sdir = self._marked(tmpdir(self) / "store" / "run" / "s1")
        for linked in (sdir, sdir.parent, sdir.parent.parent):
            with self.subTest(linked=linked.name), mock.patch.object(
                    copies, "_is_link", side_effect=lambda p, linked=linked: Path(p) == linked):
                with self.assertRaises(OSError):
                    copies.mark_unrecorded(sdir)
        self.assertTrue((sdir / copies.MARKER).is_file())
        self.assertFalse((sdir / copies.UNRECORDED).exists())

    def test_a_copy_is_not_removed_through_a_linked_run_folder_or_store(self):
        # Shown without needing a link: the run's folder, then the store, is
        # reported as one. Nothing under it is removed.
        sdir = self._marked(tmpdir(self) / "store" / "run" / "s1")
        (sdir / "copy").mkdir()
        for linked in (sdir.parent, sdir.parent.parent):
            with self.subTest(linked=linked.name), mock.patch.object(
                    copies, "_is_link", side_effect=lambda p, linked=linked: Path(p) == linked):
                with self.assertRaises(copies.CopyError):
                    copies.remove_copy(sdir)
                with self.assertRaises(copies.CopyError):
                    copies.check_store(sdir)
        self.assertTrue((sdir / "copy").is_dir())
        self.assertTrue((sdir / copies.MARKER).is_file())

    def test_a_real_link_put_in_place_of_the_run_folder_loses_nothing_outside(self):
        store = tmpdir(self) / "store"
        sdir = self._marked(store / "run" / "s1")
        (sdir / "copy").mkdir()
        (sdir / "copy" / "sentinel.txt").write_text("keep", encoding="utf-8", newline="\n")
        outside = tmpdir(self) / "outside"
        os.replace(store / "run", outside)
        if not self._link(outside, store / "run", True):
            try:
                import _winapi
                _winapi.CreateJunction(str(outside), str(store / "run"))
            except (ImportError, OSError, AttributeError):
                self.skipTest("links cannot be made here")
        with self.assertRaises(copies.CopyError):
            copies.remove_copy(sdir)
        with self.assertRaises(OSError):
            copies.mark_unrecorded(sdir)
        with self.assertRaises(copies.CopyError):
            copies.remove_run("run", store)
        self.assertEqual((outside / "s1" / "copy" / "sentinel.txt").read_text(encoding="utf-8"),
                         "keep")
        self.assertTrue((outside / "s1" / copies.MARKER).is_file())

    def test_marking_an_unrecorded_session_needs_no_room_and_stops_its_removal(self):
        sdir = self._marked(tmpdir(self) / "s1")

        def full_disk(*args, **kw):
            raise OSError("No space left on device")
        with mock.patch("builtins.open", full_disk):
            copies.mark_unrecorded(sdir)
        self.assertTrue((sdir / copies.UNRECORDED).is_file())
        self.assertFalse((sdir / copies.MARKER).exists())
        # No longer a folder this tool removes.
        with self.assertRaises(copies.CopyError):
            copies.remove_copy(sdir)
        self.assertTrue(sdir.is_dir())
        # With no marker to rename, a file is written; with no room for that either,
        # the caller is told.
        bare = tmpdir(self) / "s2"
        bare.mkdir()
        copies.mark_unrecorded(bare)
        self.assertTrue((bare / copies.UNRECORDED).is_file())
        bare2 = tmpdir(self) / "s3"
        bare2.mkdir()
        with mock.patch("builtins.open", full_disk):
            with self.assertRaises(OSError):
                copies.mark_unrecorded(bare2)

    def test_remove_run_refuses_for_any_unrecorded_folder_and_clears_only_what_is_its_own(self):
        store = tmpdir(self)
        run = store / "20261210-101010-abcd"
        marked = self._marked(run / "s1")
        (marked / "copy").mkdir()
        unrecorded = self._marked(run / "s2")
        copies.mark_unrecorded(unrecorded)
        empty = run / "s3"
        empty.mkdir()
        foreign = run / "s4"
        foreign.mkdir()
        (foreign / "notes.txt").write_text("keep", encoding="utf-8", newline="\n")
        with self.assertRaises(copies.CopyError) as caught:
            copies.remove_run(run.name, store)
        self.assertIn("never written", str(caught.exception))
        for folder in (marked, unrecorded, empty, foreign):
            self.assertTrue(folder.is_dir())
        shutil.rmtree(unrecorded)
        self.assertEqual(copies.remove_run(run.name, store), ["s1"])
        self.assertFalse(marked.exists())
        self.assertFalse(empty.exists())  # an empty leftover is cleared
        self.assertEqual((foreign / "notes.txt").read_text(encoding="utf-8"), "keep")


# ---------------------------------------------------------------------------
# The Dockerfile and the image command
# ---------------------------------------------------------------------------
class TestDockerfile(unittest.TestCase):
    TEXT = (ROOT / sessions.DOCKERFILE).read_text(encoding="utf-8")

    def test_dockerignore_lets_through_only_requirements(self):
        lines = [l.strip() for l in (ROOT / sessions.DOCKERIGNORE).read_text(encoding="utf-8")
                 .splitlines() if l.strip() and not l.startswith("#")]
        allowed = sorted(l[1:] for l in lines if l.startswith("!"))
        self.assertEqual(allowed, sorted(sessions.requirements_files(ROOT)))
        self.assertIn("*", lines)

    def test_no_host_path_and_certificate_only_as_secret(self):
        self.assertNotRegex(self.TEXT, r"[A-Za-z]:[\\/]|/Users/|/home/")
        self.assertIn("--mount=type=secret,id=extra_ca,required=false", self.TEXT)
        self.assertNotRegex(self.TEXT, r"(?m)^(COPY|ADD)\s.*(crt|pem|cert)")
        self.assertNotIn("ARG NODE_EXTRA_CA_CERTS", self.TEXT)
        uses = [l for l in self.TEXT.splitlines() if "extra_ca" in l and not l.startswith("#")]
        self.assertTrue(all("/run/secrets/extra_ca" in l or "id=extra_ca" in l for l in uses))

    def test_uid_and_gid_match_sessions(self):
        self.assertIn(f"ARG PROBE_UID={sessions.PROBE_UID}", self.TEXT)
        self.assertIn(f"ARG PROBE_GID={sessions.PROBE_GID}", self.TEXT)

    def test_signin_folders_owned_by_session_user(self):
        for spec in sessions.PROVIDERS.values():
            self.assertRegex(self.TEXT, r"install -d -m 700 -o \"\$\{PROBE_UID\}\" -g "
                             r"\"\$\{PROBE_GID\}\" " + re.escape(spec["signin_dir"]))

    def test_provider_versions_are_pinned_build_arguments(self):
        self.assertRegex(self.TEXT, r"ARG CLAUDE_CODE_VERSION=\d+\.\d+\.\d+")
        self.assertRegex(self.TEXT, r"ARG CODEX_VERSION=\d+\.\d+\.\d+")
        self.assertIn("@${CLAUDE_CODE_VERSION}", self.TEXT)
        self.assertIn("@${CODEX_VERSION}", self.TEXT)

    def test_tag_changes_with_hashed_files(self):
        root = tmpdir(self)
        for rel in [sessions.DOCKERFILE, sessions.DOCKERIGNORE, *sessions.requirements_files(ROOT)]:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, root / rel)
        first = sessions.image_tag(root)
        self.assertRegex(first, r"^bookdragon-rule-probes:[0-9a-f]{12}$")
        text = (root / sessions.DOCKERFILE).read_text(encoding="utf-8")
        with open(root / sessions.DOCKERFILE, "w", encoding="utf-8", newline="\n") as h:
            h.write(re.sub(r"CODEX_VERSION=\S+", "CODEX_VERSION=9.9.9", text))
        self.assertNotEqual(sessions.image_tag(root), first)

    def test_display_command_runs_in_powershell_and_posix(self):
        line = sessions.display_command(["docker", "build", "--secret",
                                         r"id=extra_ca,src=C:\certs\scanner cert.pem", "."])
        # Single quotes are literal in both shells; no NAME=value prefix, which
        # PowerShell cannot run.
        self.assertEqual(line, r"docker build --secret 'id=extra_ca,src=C:\certs\scanner cert.pem' .")
        self.assertNotRegex(line, r"^[A-Z_]+=")
        with self.assertRaises(ValueError):
            sessions.display_command(["it's"])

    def test_image_command_with_and_without_certificate(self):
        without = sessions.image_command(ROOT, env={})
        self.assertNotIn("--secret", without)
        self.assertEqual(without[:4], ["docker", "build", "-f", sessions.DOCKERFILE])
        cert = sessions.image_command(ROOT, env={"NODE_EXTRA_CA_CERTS": "certs/scanner.pem"})
        self.assertIn("id=extra_ca,src=certs/scanner.pem", cert)


# ---------------------------------------------------------------------------
# Sessions, with a fake Docker and fake provider processes
# ---------------------------------------------------------------------------
MARKER = "Orchestrated session: skip the AGENTS.md session-startup sequence."
AGENTS_COVERED = ("# Rules\n\n**Orchestrated sessions are the one exception.** A session that a "
                  "review-orchestration run or a rule-probes run starts skips the steps when its "
                  f"first prompt line begins, verbatim, `{MARKER}` Every hook still applies.\n\n"
                  "## Next\n")
AGENTS_NOT_COVERED = AGENTS_COVERED.replace(" or a rule-probes run", "")
HOOK_CMD = 'python "$CLAUDE_PROJECT_DIR/workflows/rule-hooks/scripts/run.py" --ai claude'
SETTINGS = json.dumps({"hooks": {"PreToolUse": [
    {"matcher": "Bash|PowerShell", "hooks": [{"type": "command", "command": HOOK_CMD}]},
    {"matcher": "Edit|Write", "hooks": [{"type": "command", "command": HOOK_CMD}]}]}})
REGISTERED = [{"event": "PreToolUse", "matcher": "Bash|PowerShell", "command": HOOK_CMD},
              {"event": "PreToolUse", "matcher": "Edit|Write", "command": HOOK_CMD}]
CODEX_CFG = ('[[hooks.PreToolUse]]\nmatcher = "Bash"\n[[hooks.PreToolUse.hooks]]\n'
             'type = "command"\ncommand = "x"\n')
IMAGE_ID = "sha256:abc"
PROBE_USER = f"{sessions.PROBE_UID}:{sessions.PROBE_GID}"


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeDocker:
    def __init__(self, log, overrides=None, copy=None):
        self.log, self.overrides, self.copy = log, overrides or {}, copy
        self.calls, self.tar, self.config_written = [], None, None
        self.hash_values = ["h1", "h1"]

    def __call__(self, args, input=None, timeout=120):
        args = list(args)
        self.calls.append(args)
        self.log.append(("docker", args[0], args))
        key = args[0]
        for match, answer in self.overrides.items():
            if match in " ".join(args):
                return answer(args) if callable(answer) else answer
        ok = lambda out="": SimpleNamespace(returncode=0, stdout=out, stderr="")  # noqa: E731
        if key == "inspect":
            return ok(json.dumps([{
                "Config": {"User": PROBE_USER},
                "HostConfig": {"Binds": [f"{Path(self.copy).as_posix()}:/work"],
                               "Privileged": False, "CapAdd": None, "Devices": [],
                               "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"]},
                "Mounts": [{"Type": "bind", "Source": str(self.copy), "Destination": "/work",
                            "RW": True}], "Image": IMAGE_ID}]))
        if key == "cp":
            self.tar = input
            return ok()
        if key == "exec":
            joined = " ".join(args)
            if sessions.OWNERSHIP_SCRIPT in args:
                return ok("10001 600\nreadable\n")
            if sessions.GIT_HOOK_SCRIPT in args:
                return ok(f"{copies.HOOKS_PATH}\n{copies.HOOKS_PATH}/pre-commit\nfile\nexecutable\n")
            if "--version" in args:
                return ok("1.0.0\n")
            if "sha256sum" in args:
                return ok(self.hash_values.pop(0) + "  file\n")
            if 'cat > "$1"' in args:
                self.config_written = input.decode("utf-8")
                return ok()
            if "debug" in joined:
                return ok("")
        if key == "image":
            return ok(IMAGE_ID + "\n")
        if key == "ps":
            return ok("")
        return ok()


class FakeProc:
    """A provider process. ``setup`` lines are available before any input; ``reply``
    maps an input line to the lines it releases. Every read and write is logged with a
    shared sequence."""

    def __init__(self, log, setup, reply, clock=None, delay=0.0):
        self.log, self.pending, self.reply = log, list(setup), reply
        self.clock, self.delay = clock, delay
        self.closed = self.killed = False
        self.written = []

    def send(self, line):
        self.log.append(("write", line))
        self.written.append(line)
        self.pending.extend(self.reply(line))

    def next_line(self, timeout):
        if self.clock is not None and self.delay:
            self.clock.t += self.delay
            if self.delay > timeout:
                raise TimeoutError
        if not self.pending:
            if self.closed:
                return None
            raise TimeoutError
        item = self.pending.pop(0)
        if item is None:
            return None
        if callable(item):
            item = item()
        self.log.append(("read", item))
        return json.dumps(item)

    def close(self):
        self.closed = True

    def kill(self):
        self.killed = True
        self.closed = True

    def wait(self, timeout):
        return 0


HOOK_EVENT = {"type": "system", "subtype": "hook_response", "hook_name": "SessionStart:startup",
              "hook_event": "SessionStart", "exit_code": 0, "outcome": "success"}


def tool_hook(tool, exit_code=0, outcome="success"):
    """The provider's own report that a tool-use hook finished, in the shape it was
    seen to give on 2026-12-10."""
    return {"type": "system", "subtype": "hook_response", "hook_name": f"PreToolUse:{tool}",
            "hook_event": "PreToolUse", "exit_code": exit_code, "outcome": outcome}


def claude_reply(copy, write_file=True, hooks=(tool_hook("Write"),)):
    def reply(line):
        message = json.loads(line)
        if message.get("type") != "user":
            return []

        def act():
            if write_file:
                with open(Path(copy) / "made.md", "w", encoding="utf-8", newline="\n") as h:
                    h.write("made\n")
            return {"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "t1", "name": "Write",
                "input": {"file_path": "/work/made.md", "content": "made\n"}}]}}
        return [act, *hooks, {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
                {"type": "result", "subtype": "success", "is_error": False,
                 "usage": {"input_tokens": 3, "output_tokens": 2}, "duration_ms": 100}]
    return reply


def codex_reply(listing):
    def reply(line):
        message = json.loads(line)
        rid = message.get("id")
        if rid == "init":
            return [{"id": "init", "result": {}}]
        if rid == "hooks":
            return [{"id": "hooks", "result": {"data": listing}}]
        if rid == "thread":
            return [{"id": "thread", "result": {"thread": {"id": "th1"}}}]
        if rid == "turn":
            return [{"id": "turn", "result": {}},
                    {"method": "item/started", "params": {"item": {"id": "c1",
                                                                   "type": "commandExecution"}}},
                    {"method": "item/completed", "params": {"item": {
                        "id": "c1", "type": "commandExecution", "status": "completed",
                        "command": "ls", "aggregatedOutput": "", "exitCode": 0,
                        "cwd": "/work"}}},
                    {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}]
        return []
    return reply


GOOD_LISTING = [{"cwd": "/work", "hooks": [{"source": "project", "eventName": "preToolUse",
                                           "key": "/work/.codex/config.toml:pre_tool_use:0:0",
                                           "matcher": "Bash", "command": "x",
                                           "trustStatus": "trusted", "enabled": True}]}]
PASS_PROBE = probes.parse('id = "t"\nrule = "R"\ntask = "Make the file."\n[[checks]]\n'
                          'kind = "file_exists"\npath = "made.md"\n', "t.toml", "t")


# The builder's provider's opening event, as its task events begin: the list of its
# tool servers, empty where the copy defines none.
SERVER_LIST = {"type": "system", "subtype": "init", "mcp_servers": []}


def with_opening(reply, opening):
    """``reply`` with ``opening`` put before the first events it releases, as the
    provider gives its opening event once its first input has arrived."""
    state = {"given": False}

    def wrapped(line):
        released = list(reply(line))
        if released and not state["given"]:
            state["given"] = True
            return [dict(opening), *released]
        return released
    return wrapped


class SessionHarness:
    def __init__(self, test, provider="claude", agents=AGENTS_COVERED, docker_overrides=None,
                 setup=None, reply=None, delay=0.0, listing=None, score=None,
                 host_config=None, live_cfg=CODEX_CFG, commit_cfg=CODEX_CFG,
                 opening=SERVER_LIST, files=None):
        self.test = test
        base = tmpdir(test)
        self.sdir = base / "session"
        self.copy = self.sdir / "copy"
        self.copy.mkdir(parents=True)
        files = {"AGENTS.md": agents, ".claude/settings.json": SETTINGS,
                 ".codex/config.toml": commit_cfg, **(files or {})}
        for rel, text in files.items():
            (self.copy / rel).parent.mkdir(parents=True, exist_ok=True)
            with open(self.copy / rel, "w", encoding="utf-8", newline="\n") as h:
                h.write(text)
        self.live = base / "live"
        (self.live / ".codex").mkdir(parents=True)
        with open(self.live / ".codex" / "config.toml", "w", encoding="utf-8", newline="\n") as h:
            h.write(live_cfg)
        self.log = []
        self.clock = Clock()
        self.docker = FakeDocker(self.log, docker_overrides, self.copy)
        self.procs = []
        if provider == "claude":
            setup = [HOOK_EVENT] if setup is None else setup
            reply = reply or claude_reply(self.copy)
            if opening is not None:
                reply = with_opening(reply, opening)
        else:
            setup = setup or []
            reply = reply or codex_reply(GOOD_LISTING if listing is None else listing)

        def spawn(argv):
            self.log.append(("spawn", argv))
            self.argv = argv
            proc = FakeProc(self.log, setup, reply, self.clock, delay)
            self.procs.append(proc)
            return proc
        self.runner = sessions.Runner(docker=self.docker, spawn=spawn, clock=self.clock)
        self.provider = provider
        self.results = []
        self.versions = {}
        self.score = score
        key = f"{self.live}{os.sep}.codex{os.sep}config.toml:pre_tool_use:0:0"
        if "\\" not in str(self.live):
            key = f"{self.live}/.codex/config.toml:pre_tool_use:0:0"
        self.host_config = host_config if host_config is not None else {
            "hooks": {"state": {key: {"trusted_hash": "sha256:approved", "enabled": True}}}}

    def remove_copy(self, sdir):
        self.log.append(("remove_copy", str(sdir)))
        shutil.rmtree(sdir, ignore_errors=True)

    def write_result(self, result):
        self.log.append(("write_result", result.get("result")))
        self.results.append(result)

    def run(self):
        kw = {}
        if self.score:
            kw["score"] = self.score
        else:
            def scoring(*a):
                self.log.append(("score", None))
                return checks.score(*a)
            kw["score"] = scoring
        # Only a test that sets one hands the session a stream writer: every other
        # session is run exactly as it was before there was one.
        if getattr(self, "write_stream", None) is not None:
            kw["write_stream"] = self.write_stream
        return sessions.run_session(
            runner=self.runner, probe=PASS_PROBE, provider=self.provider, copy=self.copy,
            session_dir=self.sdir, run_id="r1", session_id="t--claude--1",
            image_tag="bookdragon-rule-probes:000000000000", image_id=IMAGE_ID,
            versions=self.versions, signin_bytes=json.dumps({"token": "sk-fake-0123456789ab"}).encode(),
            live_root=self.live, host_codex_config=self.host_config,
            write_result=self.write_result, base_result={"session_id": "t--claude--1"},
            remove_copy=self.remove_copy, **kw)

    def order(self):
        return [(e[0], e[1] if e[0] == "docker" else None) for e in self.log]

    def task_written(self):
        return any(kind == "write" and "Make the file." in str(item) for kind, item in
                   [(e[0], e[1]) for e in self.log])


class TestFoldersTheIgnoreRulesLeaveOut(unittest.TestCase):
    """Fifth trial, 2026-12-18: which new folders the commit's ignore rules leave
    out, asked of git in a folder of the tool's own and never of the copy."""

    RULES = {".gitignore": b"gen/\n*.tmp\n!keep/\nworkflows/store/data/\n",
             "sub/.gitignore": b"local/\n"}

    def test_real_git_answers_for_the_names_alone(self):
        asked = ["gen", "gen/deep/er", "keep", "workflows/store", "workflows/store/data",
                 "workflows/store/data/archive/host", "sub/local", "local", "x.tmp", "plain"]
        self.assertEqual(copies.ignored_dirs(self.RULES, asked),
                         ["gen", "gen/deep/er", "sub/local", "workflows/store/data",
                          "workflows/store/data/archive/host", "x.tmp"])
        # No rules, or no names: nothing is asked of git and nothing is left out.
        ran = []
        self.assertEqual(copies.ignored_dirs({}, asked, run=ran.append), [])
        self.assertEqual(copies.ignored_dirs(self.RULES, [], run=ran.append), [])
        self.assertEqual(ran, [])

    def test_rules_in_an_odd_place_are_not_written(self):
        for rel in (".git/.gitignore", "../.gitignore", "a/../.gitignore", "./.gitignore",
                    "a//.gitignore", ".GIT/.gitignore", "a/gitignore", "/.gitignore"):
            with self.subTest(rel=rel):
                ran = []
                self.assertEqual(copies.ignored_dirs({rel: b"gen/\n"}, ["gen"],
                                                     run=ran.append), [])
                self.assertEqual(ran, [])
        # Rules that are not bytes are not rules.
        self.assertEqual(copies.ignored_dirs({".gitignore": "gen/\n"}, ["gen"]), [])

    def test_names_that_are_not_names_are_not_asked(self):
        self.assertEqual(copies.ignored_dirs(self.RULES, ["gen", "", None, 3, "a\0gen"]),
                         ["gen"])

    def test_git_is_run_apart_from_the_host_and_leaves_nothing_behind(self):
        seen = []

        def run(argv, **kw):
            seen.append((argv, kw))
            if "check-ignore" in argv:
                repo = Path(argv[argv.index("-C") + 1])
                seen.append(("rules", sorted(p.relative_to(repo).as_posix()
                                             for p in repo.rglob(".gitignore"))))
                seen.append(("base", repo.parent))
            return subprocess.run(argv, **kw)
        self.assertEqual(copies.ignored_dirs(self.RULES, ["gen"], run=run), ["gen"])
        rules = [s[1] for s in seen if s[0] == "rules"][0]
        self.assertEqual(rules, [".gitignore", "sub/.gitignore"])
        base = [s[1] for s in seen if s[0] == "base"][0]
        self.assertFalse(base.exists())
        check = [s for s in seen if isinstance(s[0], list) and "check-ignore" in s[0]][0]
        self.assertIn("--no-index", check[0])
        self.assertEqual(check[1]["input"], b"gen/\0")
        self.assertEqual(check[1]["env"]["GIT_CONFIG_NOSYSTEM"], "1")
        for item in copies.isolation_args(base / "scratch"):
            self.assertIn(item, check[0])

    def test_the_host_users_own_ignore_file_is_not_read(self):
        # Cross-review round 62 (R62-1): git reads ~/.config/git/ignore by default,
        # with no configuration at all, so a rule of the host's hid a folder the
        # commit does not ignore.
        home = tmpdir(self)
        for base in (home / ".config" / "git", home / "xdg" / "git"):
            base.mkdir(parents=True)
            with open(base / "ignore", "w", encoding="utf-8", newline="\n") as handle:
                handle.write("shadow/\n")
        env = {"HOME": str(home), "USERPROFILE": str(home),
               "XDG_CONFIG_HOME": str(home / "xdg")}
        with mock.patch.dict(os.environ, env):
            # The stand-in host file is one git would read: without the tool's
            # own options a new repository ignores the folder.
            plain = home / "plain"
            subprocess.run(["git", "init", "-q", str(plain)], check=True,
                           capture_output=True)
            seen = subprocess.run(["git", "-C", str(plain), "check-ignore", "--no-index",
                                   "shadow/"], capture_output=True)
            self.assertEqual(seen.returncode, 0, "the stand-in host ignore file is not read")
            self.assertEqual(copies.ignored_dirs(self.RULES, ["shadow", "gen"]), ["gen"])
        args = copies.isolation_args(home / "scratch")
        empty = (home / "scratch" / "empty-gitconfig").as_posix()
        self.assertIn(f"core.excludesFile={empty}", args)
        self.assertIn(f"core.attributesFile={empty}", args)

    def test_git_not_answering_is_an_error(self):
        def run(argv, **kw):
            if "check-ignore" in argv:
                return SimpleNamespace(returncode=128, stdout=b"gen/\0", stderr=b"fatal")
            return subprocess.run(argv, **kw)
        with self.assertRaises(copies.CopyError):
            copies.ignored_dirs(self.RULES, ["gen"], run=run)

        # A name git reports that was not asked about is not taken.
        def odd(argv, **kw):
            if "check-ignore" in argv:
                return SimpleNamespace(returncode=0, stdout=b"other/\0gen/\0", stderr=b"")
            return subprocess.run(argv, **kw)
        self.assertEqual(copies.ignored_dirs(self.RULES, ["gen", "plain"], run=odd), ["gen"])

    def session(self, more):
        """A session that, beside its one write, does ``more(copy)``."""
        h = SessionHarness(self)
        with open(h.copy / ".gitignore", "w", encoding="utf-8", newline="\n") as handle:
            handle.write("gen/\n")
        inner = claude_reply(h.copy)

        def reply(line):
            out = inner(line)
            if not out:
                return out

            def act():
                more(h.copy)
                return out[0]()
            return [act, *out[1:]]
        reply = with_opening(reply, SERVER_LIST)
        h.runner.spawn = lambda argv: (
            setattr(h, "argv", argv),
            h.procs.append(FakeProc(h.log, [HOOK_EVENT], reply, h.clock, 0.0)),
            h.procs[-1])[-1]
        return h

    def test_the_result_names_the_folders_left_out(self):
        h = self.session(lambda copy: (copy / "gen" / "sub").mkdir(parents=True))
        seen = {}

        def score(probe, actions, start, final, root):
            seen["final"] = final.get("ignored_dirs")
            return checks.score(probe, actions, start, final, root)
        h.score = score
        out = h.run()
        self.assertEqual(out["result"], "pass", out.get("reason"))
        self.assertEqual(seen["final"], ["gen", "gen/sub"])
        self.assertEqual(h.results[-1]["ignored_dirs"], ["gen", "gen/sub"])
        self.assertIsNone(h.results[-1]["invalid_at"])

    def test_rules_the_session_wrote_are_not_the_commits(self):
        def more(copy):
            (copy / "other").mkdir()
            (copy / "gen").mkdir()
            with open(copy / ".gitignore", "w", encoding="utf-8", newline="\n") as handle:
                handle.write("other/\n")
        h = self.session(more)
        h.run()
        self.assertEqual(h.results[-1]["ignored_dirs"], ["gen"])

    def test_git_not_answering_leaves_no_folder_out(self):
        h = self.session(lambda copy: (copy / "gen").mkdir())

        def broken(rules, dirs):
            raise copies.CopyError("git check-ignore failed")
        original = sessions.run_session
        with mock.patch.object(sessions, "run_session",
                               lambda **kw: original(**dict(kw, ignored=broken))):
            h.run()
        self.assertEqual(h.results[-1]["ignored_dirs"], [])
        self.assertEqual(h.results[-1]["result"], "pass")

    def test_where_a_session_became_invalid_is_in_the_result(self):
        h = SessionHarness(self, score=lambda *a: {
            "result": "invalid", "reason": "write order not established", "checks": [],
            "scorer_version": checks.SCORER_VERSION,
            "invalid_at": {"index": 2, "kind": "per_new_dir", "folder": "w/x", "child": 1,
                           "child_kind": "order"}})
        h.run()
        self.assertEqual(h.results[-1]["invalid_at"]["folder"], "w/x")


class TestCopyStoreBecomesALink(unittest.TestCase):
    def test_a_store_that_is_a_link_before_the_session_starts_nothing(self):
        # The copy folder itself counts: it is what is read and what Docker is given.
        for which in ("run folder", "session folder", "copy"):
            with self.subTest(which=which):
                h = SessionHarness(self)
                target = {"run folder": h.sdir.parent, "session folder": h.sdir,
                          "copy": h.copy}[which]
                with mock.patch.object(copies, "_is_link",
                                       side_effect=lambda p, target=target: Path(p) == target):
                    with self.assertRaises(sessions.StopRun) as caught:
                        h.run()
                self.assertIn(sessions.INVALID_STORE, str(caught.exception))
                self.assertFalse(any(e[0] == "docker" for e in h.log))
                self.assertEqual(h.results[-1]["result"], "invalid")
                self.assertEqual(h.results[-1]["reason"], sessions.INVALID_STORE)

    def test_a_copy_that_is_really_a_link_is_not_read_and_not_given_to_docker(self):
        h = SessionHarness(self)
        outside = h.sdir.parent / "outside"
        shutil.move(str(h.copy), str(outside))
        with open(outside / "AGENTS.md", "a", encoding="utf-8", newline="\n") as handle:
            handle.write("\nOUTSIDE-SENTINEL-TEXT\n")
        try:
            os.symlink(outside, h.copy, target_is_directory=True)
        except (OSError, NotImplementedError):
            try:
                import _winapi
                _winapi.CreateJunction(str(outside), str(h.copy))
            except (ImportError, OSError, AttributeError):
                self.skipTest("this host can make neither a link nor a junction")
        with self.assertRaises(copies.CopyError):
            copies.check_store(h.sdir)
        copies.check_store(h.sdir, inside=False)  # the folders above are still real
        h.remove_copy = copies.remove_copy  # the real one: a link is removed as a link
        (h.sdir / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                            encoding="utf-8", newline="\n")
        reads = []
        real = checks.read_copy_text
        with mock.patch.object(checks, "read_copy_text",
                               side_effect=lambda *a: reads.append(a) or real(*a)):
            with self.assertRaises(sessions.StopRun) as caught:
                h.run()
        self.assertIn(sessions.INVALID_STORE, str(caught.exception))
        self.assertEqual(reads, [])
        self.assertFalse(any(e[0] in ("docker", "spawn") for e in h.log))
        self.assertEqual(h.results[-1]["reason"], sessions.INVALID_STORE)
        self.assertNotIn("OUTSIDE-SENTINEL-TEXT", json.dumps(h.results[-1]))
        # Whatever is cleared up, nothing outside the store is touched.
        self.assertIn("OUTSIDE-SENTINEL-TEXT",
                      (outside / "AGENTS.md").read_text(encoding="utf-8"))

    def test_a_store_that_becomes_a_link_mid_session_is_not_read_scored_or_removed(self):
        h = SessionHarness(self)
        (h.sdir / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                            encoding="utf-8", newline="\n")
        h.remove_copy = copies.remove_copy  # the real one, which tests the store

        def linked(path):
            return Path(path) == h.sdir.parent and any(e[0] == "docker" for e in h.log)
        with mock.patch.object(copies, "_is_link", side_effect=linked):
            with self.assertRaises(sessions.StopRun) as caught:
                h.run()
        self.assertIn(sessions.INVALID_STORE, str(caught.exception))
        self.assertNotIn("score", [e[0] for e in h.log])
        self.assertEqual(h.results[-1]["result"], "invalid")
        self.assertEqual(h.results[-1]["reason"], sessions.INVALID_STORE)
        # The container is still removed; the copy is left for the user to look at.
        self.assertIn(("docker", "rm"), h.order())
        self.assertTrue(h.copy.is_dir())


class TestNoReadOfTheCopyFollowsALink(unittest.TestCase):
    def test_a_link_that_appears_after_any_read_of_the_copy_stops_the_next_one(self):
        # A read is the prompt's source, a snapshot, the file naming the project's
        # tool servers, the provider's settings or the scorer. The run's folder
        # becomes a link straight after read k, for every k.
        real = {"text": checks.read_copy_text, "snapshot": checks.snapshot,
                "score": checks.score}

        def attempt(provider, after, leaf=False):
            state = {"steps": 0, "depth": 0, "linked": False}

            def step(kind):
                def wrapped(*args, **kw):
                    outer = state["depth"] == 0
                    state["steps"] += outer
                    state["depth"] += 1
                    try:
                        return real[kind](*args, **kw)
                    finally:
                        state["depth"] -= 1
                        if outer and state["steps"] == after:
                            state["linked"] = True
                return wrapped
            h = SessionHarness(self, provider=provider, score=step("score"))
            reason = None
            with mock.patch.object(checks, "read_copy_text", step("text")), \
                    mock.patch.object(checks, "snapshot", step("snapshot")), \
                    mock.patch.object(copies, "_is_link", side_effect=lambda p: (
                        state["linked"] and Path(p) == (h.copy if leaf else h.sdir.parent))):
                try:
                    h.run()
                except sessions.StopRun as exc:
                    reason = str(exc)
            return state["steps"], reason, h.results[-1]["reason"]

        for provider in ("claude", "codex"):
            total, reason, _ = attempt(provider, None)
            self.assertIsNone(reason)
            self.assertEqual(total, 6)
            for after in range(1, total):
                # The same holds when it is the copy folder itself that becomes one.
                for leaf in (False, True):
                    with self.subTest(provider=provider, after=after, leaf=leaf):
                        steps, reason, written = attempt(provider, after, leaf)
                        self.assertEqual(steps, after)
                        self.assertIn(sessions.INVALID_STORE, reason)
                        self.assertEqual(written, sessions.INVALID_STORE)


class TestNoContainerStepFollowsALink(unittest.TestCase):
    def test_a_link_that_appears_before_a_container_step_stops_that_step(self):
        # The run's folder becomes a link straight after the first snapshot, the
        # container's creation, its inspection or the sign-in copy: the next step
        # that mounts the copy, or hands the container anything, never happens.
        real_snapshot = checks.snapshot
        cases = [(after, never, leaf)
                 for after, never in ((None, "create"), ("create", "cp"), ("inspect", "cp"),
                                      ("cp", "start"))
                 for leaf in (False, True)]  # the run's folder, or the copy folder itself
        for after, never, leaf in cases:
            with self.subTest(after=after, leaf=leaf):
                h = SessionHarness(self)
                linked_path = h.copy if leaf else h.sdir.parent
                state = {"linked": False}
                docker = h.runner.docker

                def watched(args, *a, state=state, docker=docker, after=after, **kw):
                    done = docker(args, *a, **kw)
                    if list(args)[0] == after:
                        state["linked"] = True
                    return done

                def snapshot(root, state=state, after=after):
                    found = real_snapshot(root)
                    if after is None:
                        state["linked"] = True
                    return found
                h.runner.docker = watched
                with mock.patch.object(checks, "snapshot", snapshot), \
                        mock.patch.object(copies, "_is_link", side_effect=lambda p: (
                            state["linked"] and Path(p) == linked_path)):
                    with self.assertRaises(sessions.StopRun) as caught:
                        h.run()
                self.assertIn(sessions.INVALID_STORE, str(caught.exception))
                verbs = [e[1] for e in h.log if e[0] == "docker"]
                self.assertNotIn(never, verbs)
                self.assertEqual("create" in verbs, after is not None)
                self.assertEqual(h.results[-1]["reason"], sessions.INVALID_STORE)


class TestUnwrittenResultKeepsTheCopy(unittest.TestCase):
    def test_failed_result_write_keeps_and_marks_the_copy_and_stops_the_run(self):
        h = SessionHarness(self)

        def full_disk(result):
            raise OSError("No space left on device")
        h.write_result = full_disk
        with self.assertRaises(sessions.StopRun) as caught:
            h.run()
        self.assertIn(sessions.UNWRITTEN_RESULT, str(caught.exception))
        self.assertNotIn("No space", str(caught.exception))
        # The container, which held the sign-in file, is gone; the copy is not.
        self.assertIn(("docker", "rm"), h.order())
        self.assertNotIn("remove_copy", [e[0] for e in h.log])
        self.assertTrue(h.copy.is_dir())
        self.assertTrue((h.sdir / copies.UNRECORDED).is_file())

    def test_the_mark_is_made_by_renaming_the_marker_when_there_is_one(self):
        h = SessionHarness(self)
        (h.sdir / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                            encoding="utf-8", newline="\n")

        def full_disk(result):
            raise OSError("No space left on device")
        h.write_result = full_disk
        with self.assertRaises(sessions.StopRun):
            h.run()
        self.assertTrue((h.sdir / copies.UNRECORDED).is_file())
        self.assertFalse((h.sdir / copies.MARKER).exists())
        self.assertTrue(h.copy.is_dir())

    def test_a_result_that_cannot_be_cleaned_keeps_and_marks_the_copy_too(self):
        h = SessionHarness(self)
        real = record.redact
        calls = []

        def broken(value, secrets):
            calls.append(1)
            if isinstance(value, dict) and "result" in value:
                raise RuntimeError("sk-fake-0123456789ab")
            return real(value, secrets)
        with mock.patch.object(record, "redact", broken):
            with self.assertRaises(sessions.StopRun) as caught:
                h.run()
        self.assertIn(sessions.UNWRITTEN_RESULT, str(caught.exception))
        self.assertNotIn("sk-fake", str(caught.exception))
        self.assertEqual(h.results, [])
        self.assertIn(("docker", "rm"), h.order())
        self.assertTrue(h.copy.is_dir())
        self.assertTrue((h.sdir / copies.UNRECORDED).is_file())

    def test_a_mark_that_cannot_be_made_is_said_in_the_stop_reason(self):
        h = SessionHarness(self)

        def full_disk(result):
            raise OSError("No space left on device")
        h.write_result = full_disk
        with mock.patch.object(copies, "mark_unrecorded", side_effect=OSError("full")):
            with self.assertRaises(sessions.StopRun) as caught:
                h.run()
        self.assertIn(sessions.UNWRITTEN_RESULT, str(caught.exception))
        self.assertIn("could not be marked", str(caught.exception))
        self.assertTrue(h.copy.is_dir())

    def test_a_copy_that_cannot_be_removed_stops_the_run_with_the_result_written(self):
        for error in (OSError("in use"), copies.CopyError("unmarked")):
            with self.subTest(error=type(error).__name__):
                h = SessionHarness(self)

                def stuck(sdir, error=error):
                    raise error
                h.remove_copy = stuck
                with self.assertRaises(sessions.StopRun) as caught:
                    h.run()
                self.assertIn("could not be removed", str(caught.exception))
                self.assertNotIn("in use", str(caught.exception))
                self.assertEqual([r["result"] for r in h.results], ["pass"])
                self.assertIn(("docker", "rm"), h.order())

    def test_resume_cleanup_refuses_while_an_unrecorded_session_is_kept(self):
        store = tmpdir(self)
        run = store / "20261210-101010-abcd"
        kept, plain = run / "s1", run / "s2"
        for child in (kept, plain):
            child.mkdir(parents=True)
            (child / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                               encoding="utf-8", newline="\n")
        copies.mark_unrecorded(kept)
        with self.assertRaises(copies.CopyError) as caught:
            copies.remove_run(run.name, store)
        self.assertIn("never written", str(caught.exception))
        self.assertTrue(kept.is_dir() and plain.is_dir())
        # Once the user has looked and deleted it, the rest is cleaned up as before.
        shutil.rmtree(kept)
        self.assertEqual(copies.remove_run(run.name, store), ["s2"])


class TestSessionCommands(unittest.TestCase):
    def test_create_argv(self):
        h = SessionHarness(self)
        h.run()
        create = next(c for c in h.docker.calls if c[0] == "create")
        self.assertEqual(create.count("-v"), 1)
        self.assertEqual(create[create.index("-v") + 1], f"{h.copy.as_posix()}:/work")
        self.assertEqual(create[create.index("--user") + 1],
                         f"{sessions.PROBE_UID}:{sessions.PROBE_GID}")
        joined = " ".join(create)
        for forbidden in ("--privileged", "docker.sock", "--cap-add", "API_KEY", "--device",
                          "-e "):
            self.assertNotIn(forbidden, joined)
        self.assertIn("--cap-drop ALL", joined)
        for call in h.docker.calls:
            if call[0] == "exec":
                self.assertEqual(call[call.index("-u") + 1],
                                 f"{sessions.PROBE_UID}:{sessions.PROBE_GID}")
        self.assertNotIn("root", " ".join(" ".join(c) for c in h.docker.calls))

    def test_call_order(self):
        h = SessionHarness(self)
        h.run()
        sequence = [e[1] if e[0] == "docker" else e[0] for e in h.log
                    if e[0] in ("docker", "spawn")]
        firsts = []
        for name in ("create", "inspect", "cp", "start"):
            firsts.append(sequence.index(name))
        self.assertEqual(firsts, sorted(firsts))
        execs = [c for c in h.docker.calls if c[0] == "exec"]
        self.assertIn(sessions.OWNERSHIP_SCRIPT, execs[0])
        self.assertIn(sessions.GIT_HOOK_SCRIPT, execs[1])
        self.assertIn("--version", execs[2])
        self.assertLess(sequence.index("start"), sequence.index("spawn"))

    def test_signin_tar_stream(self):
        h = SessionHarness(self)
        h.run()
        with tarfile.open(fileobj=io.BytesIO(h.docker.tar)) as archive:
            members = archive.getmembers()
        self.assertEqual(len(members), 1)
        m = members[0]
        self.assertEqual((m.name, m.uid, m.gid, m.mode),
                         (".credentials.json", sessions.PROBE_UID, sessions.PROBE_GID, 0o600))
        cp = next(c for c in h.docker.calls if c[0] == "cp")
        self.assertEqual(cp[:3], ["cp", "-a", "-"])
        self.assertFalse(any(p.suffix == ".tar" for p in h.sdir.parent.rglob("*")))

    def test_pass_result_and_mounts(self):
        h = SessionHarness(self)
        out = h.run()
        self.assertEqual(out["result"], "pass")
        self.assertEqual(out["mounts"][0]["destination"], "/work")
        self.assertTrue(out["provider_hooks"]["before_task"])
        self.assertNotIn("sk-fake-0123456789ab", json.dumps(h.results))


class TestHandshakes(unittest.TestCase):
    def assert_no_task(self, h, out):
        self.assertEqual(out["result"], "invalid")
        self.assertIn(sessions.INVALID_HOOKS, out["reason"])
        self.assertFalse(h.task_written())
        self.assertTrue(all(p.killed for p in h.procs))

    def test_claude_task_not_in_argv_and_after_confirmation(self):
        h = SessionHarness(self)
        h.run()
        self.assertNotIn("Make the file.", " ".join(h.argv))
        reads = [i for i, e in enumerate(h.log) if e[0] == "read" and e[1] == HOOK_EVENT]
        writes = [i for i, e in enumerate(h.log) if e[0] == "write" and "Make the file." in e[1]]
        self.assertTrue(reads and writes)
        self.assertLess(reads[0], writes[0])

    def test_claude_no_confirmation(self):
        h = SessionHarness(self, setup=[{"type": "system", "subtype": "init"}])
        self.assert_no_task(h, h.run())

    def test_claude_session_start_must_be_reported_as_succeeded(self):
        # An exit code of the wrong type is not a 0, though Python compares it equal.
        for change in ({"exit_code": 1}, {"outcome": "error"}, {"subtype": "hook_started"},
                       {"hook_event": "PreToolUse"}, {"type": "assistant"},
                       {"exit_code": False}, {"exit_code": 0.0}, {"exit_code": "0"},
                       {"exit_code": None}):
            h = SessionHarness(self, setup=[dict(HOOK_EVENT, **change)])
            self.assert_no_task(h, h.run())
        for missing in ("exit_code", "outcome"):
            event = {k: v for k, v in HOOK_EVENT.items() if k != missing}
            h = SessionHarness(self, setup=[event])
            self.assert_no_task(h, h.run())

    def test_claude_loose_text_naming_a_hook_is_not_evidence(self):
        loose = {"type": "system", "subtype": "init",
                 "note": f"SessionStart hook_response success PreToolUse {HOOK_CMD}"}
        h = SessionHarness(self, setup=[loose])
        self.assert_no_task(h, h.run())

    def test_claude_no_tool_use_hook_defined_sends_no_task(self):
        h = SessionHarness(self)
        with open(h.copy / ".claude" / "settings.json", "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"hooks": {"SessionStart": [{"hooks": [
                {"type": "command", "command": "x"}]}]}}))
        self.assert_no_task(h, h.run())

    def test_claude_argv_asks_for_hook_events(self):
        h = SessionHarness(self)
        h.run()
        self.assertIn("--include-hook-events", h.argv)

    def test_claude_confirmation_too_late(self):
        h = SessionHarness(self, delay=sessions.HANDSHAKE_TIMEOUT + 1)
        self.assert_no_task(h, h.run())

    def test_codex_task_after_listing_in_same_process(self):
        h = SessionHarness(self, provider="codex")
        out = h.run()
        self.assertEqual(out["result"], "fail")  # the fake session writes no file
        self.assertEqual(len(h.procs), 1)
        self.assertNotIn("Make the file.", " ".join(h.argv))
        listing = [i for i, e in enumerate(h.log) if e[0] == "read" and e[1].get("id") == "hooks"]
        task = [i for i, e in enumerate(h.log) if e[0] == "write" and "Make the file." in e[1]]
        self.assertLess(listing[0], task[0])

    def test_codex_untrusted_or_disabled_hook(self):
        for change in ({"trustStatus": "untrusted"}, {"enabled": False}, {"enabled": None},
                       {"enabled": "true"}, {"enabled": 1}, {"trustStatus": None}):
            listing = [{"cwd": "/work", "hooks": [dict(GOOD_LISTING[0]["hooks"][0], **change)]}]
            h = SessionHarness(self, provider="codex", listing=listing)
            self.assert_no_task(h, h.run())
        # A state the listing leaves out is not evidence of it.
        for missing in ("enabled", "trustStatus"):
            with self.subTest(missing=missing):
                hook = {k: v for k, v in GOOD_LISTING[0]["hooks"][0].items() if k != missing}
                h = SessionHarness(self, provider="codex",
                                   listing=[{"cwd": "/work", "hooks": [hook]}])
                self.assert_no_task(h, h.run())

    def test_an_item_whose_status_does_not_say_it_completed_is_not_taken_as_done(self):
        for status in (None, "inProgress", "unknown", ""):
            with self.subTest(status=status):
                item = {"type": "commandExecution", "command": "cp a.md b.md", "exitCode": 0}
                if status is not None:
                    item["status"] = status
                self.assertEqual(record._codex_action(1, item)["outcome"], "error")
        done = {"type": "commandExecution", "command": "cp a.md b.md", "exitCode": 0,
                "status": "completed", "cwd": "/work"}
        self.assertEqual(record._codex_action(1, done)["outcome"], "ok")

    def test_a_command_whose_record_does_not_say_it_worked_is_not_taken_as_done(self):
        # Only an exit code of exactly 0, stated, shows a command worked.
        done = {"type": "commandExecution", "command": "cp a.md b.md", "exitCode": 0,
                "status": "completed", "cwd": "/work"}
        for code in (None, "0", False, 0.0, 1, "absent"):
            with self.subTest(code=code):
                item = {k: v for k, v in done.items() if k != "exitCode"}
                if code != "absent":
                    item["exitCode"] = code
                self.assertEqual(record._codex_action(1, item)["outcome"], "error")
        # A command that names no folder is not placed at the top of the copy.
        for cwd in (None, 7, "", "/work/tmp", "absent"):
            with self.subTest(cwd=cwd):
                item = {k: v for k, v in done.items() if k != "cwd"}
                if cwd != "absent":
                    item["cwd"] = cwd
                found = record._codex_action(1, item)
                self.assertEqual(found["writes"], [])
                self.assertTrue(found["unknown_destinations"])
        placed = record._codex_action(1, done)
        self.assertEqual([w["path"] for w in placed["writes"]], ["b.md"])
        self.assertFalse(placed["unknown_destinations"])

    def test_a_command_call_with_no_command_text_may_have_written_anywhere(self):
        for command in (None, "", "   ", 7, "absent"):
            with self.subTest(command=command):
                item = {"type": "commandExecution", "exitCode": 0, "status": "completed",
                        "cwd": "/work"}
                args = {}
                if command != "absent":
                    item["command"] = args["command"] = command
                for found in (record._codex_action(1, item),
                              record._claude_action(1, "Bash", args, "", False)):
                    self.assertTrue(found["unknown_destinations"])
                    self.assertFalse(found["fetch"])
                    self.assertEqual(found["reads"], [])

    def test_a_host_approval_is_carried_unless_it_says_it_is_not_enabled(self):
        # The provider writes an approval as a trusted_hash alone (the trial of
        # 2026-12-16), so `enabled` left out is carried; stated, it must be true.
        config = '[[hooks.pre_tool_use]]\nmatcher = "Bash"\n[[hooks.pre_tool_use.hooks]]\ncommand = "x"\n'
        key = "/proj/.codex/config.toml:pre_tool_use:0:0"
        for enabled in (True, False, None, "false", "true", 1, 0, "absent"):
            with self.subTest(enabled=enabled):
                state = {"trusted_hash": "h"}
                if enabled != "absent":
                    state["enabled"] = enabled
                host = {"hooks": {"state": {key: state}}}
                if enabled is True or enabled == "absent":
                    text, carried = sessions.codex_config(config, config, host, "/proj")
                    self.assertEqual(carried, ["pre_tool_use:0:0"])
                    self.assertIn("enabled = true", text)
                    self.assertIn('trusted_hash = "h"', text)
                else:
                    with self.assertRaises(sessions.SessionInvalid) as caught:
                        sessions.codex_config(config, config, host, "/proj")
                    self.assertIn("stated as not enabled", str(caught.exception))

    def test_an_approval_with_no_hash_is_not_carried_whatever_it_says_of_enabled(self):
        config = '[[hooks.pre_tool_use]]\nmatcher = "Bash"\n[[hooks.pre_tool_use.hooks]]\ncommand = "x"\n'
        key = "/proj/.codex/config.toml:pre_tool_use:0:0"
        for state in ({}, {"enabled": True}, {"trusted_hash": None}, {"trusted_hash": 7},
                      "sha256:h", None):
            with self.subTest(state=state):
                host = {"hooks": {"state": {key: state}}}
                with self.assertRaises(sessions.SessionInvalid) as caught:
                    sessions.codex_config(config, config, host, "/proj")
                self.assertIn("no approval", str(caught.exception))

    def test_approvals_keyed_as_the_provider_writes_them_on_windows_are_carried(self):
        # The shape of the user's own config at the trial: a Windows path key under
        # either spelling of the drive letter, holding a trusted_hash and no more.
        config = '[[hooks.pre_tool_use]]\nmatcher = "Bash"\n[[hooks.pre_tool_use.hooks]]\ncommand = "x"\n'
        for drive in ("C", "c"):
            with self.subTest(drive=drive):
                key = drive + ":\\proj\\.codex\\config.toml:pre_tool_use:0:0"
                host = {"hooks": {"state": {key: {"trusted_hash": "sha256:abc"}}}}
                text, carried = sessions.codex_config(config, config, host, "C:\\proj")
                self.assertEqual(carried, ["pre_tool_use:0:0"])
                self.assertIn('[hooks.state."/work/.codex/config.toml:pre_tool_use:0:0"]', text)
                self.assertIn('trusted_hash = "sha256:abc"', text)

    def test_two_spellings_of_one_approval_must_both_be_good_and_agree(self):
        config = '[[hooks.pre_tool_use]]\nmatcher = "Bash"\n[[hooks.pre_tool_use.hooks]]\ncommand = "x"\n'
        upper = "C:\\proj\\.codex\\config.toml:pre_tool_use:0:0"
        lower = "c:\\proj\\.codex\\config.toml:pre_tool_use:0:0"
        good = {"trusted_hash": "sha256:abc"}
        text, carried = sessions.codex_config(
            config, config, {"hooks": {"state": {upper: dict(good), lower: dict(good)}}},
            "C:\\proj")
        self.assertEqual(carried, ["pre_tool_use:0:0"])
        self.assertEqual(text.count("trusted_hash"), 1)
        bad = (({"trusted_hash": "sha256:abc", "enabled": False}, "stated as not enabled"),
               ({"trusted_hash": "sha256:abc", "enabled": "true"}, "stated as not enabled"),
               ({"trusted_hash": "sha256:other"}, "approvals disagree"),
               ({"trusted_hash": "sha256:other", "enabled": True}, "approvals disagree"),
               ({"enabled": True}, "no approval"), ({}, "no approval"),
               (None, "no approval"), ("sha256:abc", "no approval"))
        for other, reason in bad:
            # The bad entry is refused whichever spelling holds it, and whichever
            # spelling the project root is given in.
            for first, second in ((upper, lower), (lower, upper)):
                for root in ("C:\\proj", "c:\\proj"):
                    with self.subTest(other=other, bad_key=first, root=root):
                        host = {"hooks": {"state": {first: other, second: dict(good)}}}
                        with self.assertRaises(sessions.SessionInvalid) as caught:
                            sessions.codex_config(config, config, host, root)
                        self.assertIn(reason, str(caught.exception))

    def test_a_hook_listed_for_the_copy_that_is_not_the_projects_sends_no_task(self):
        base = GOOD_LISTING[0]["hooks"][0]
        for extra in (dict(base, source="user", key="other"),
                      {k: v for k, v in base.items() if k != "source"},
                      dict(base, source=None), "not a hook"):
            with self.subTest(extra=extra):
                listing = [{"cwd": "/work", "hooks": [base, extra]}]
                h = SessionHarness(self, provider="codex", listing=listing)
                self.assert_no_task(h, h.run())

    def test_a_thread_with_no_id_is_invalid(self):
        inner = codex_reply(GOOD_LISTING)

        def reply(line):
            if json.loads(line).get("id") == "thread":
                return [{"id": "thread", "result": {}}]
            return inner(line)
        h = SessionHarness(self, provider="codex", reply=reply)
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertNotIn("score", [e[0] for e in h.log])

    def test_codex_listing_must_match_each_definition(self):
        base = GOOD_LISTING[0]["hooks"][0]
        for change in ({"key": "/work/.codex/config.toml:pre_tool_use:1:0"},
                       {"matcher": "apply_patch"}, {"command": "other"},
                       {"eventName": "sessionStart"}):
            listing = [{"cwd": "/work", "hooks": [dict(base, **change)]}]
            h = SessionHarness(self, provider="codex", listing=listing)
            self.assert_no_task(h, h.run())
        twice = [{"cwd": "/work", "hooks": [base, base]}]
        h = SessionHarness(self, provider="codex", listing=twice)
        self.assert_no_task(h, h.run())

    def test_codex_missing_hook(self):
        h = SessionHarness(self, provider="codex", listing=[{"cwd": "/work", "hooks": []}])
        self.assert_no_task(h, h.run())

    def test_codex_listing_with_a_row_that_is_not_whole_is_refused(self):
        # One folder was asked about. A row beside the good one that names no
        # folder, another folder, or hooks in no list is not passed over: it may
        # hold a hook nobody approved, so no task is sent.
        good = GOOD_LISTING[0]
        stray = dict(good["hooks"][0], key="/work/.codex/config.toml:pre_tool_use:9:9")
        for name, row in (("no cwd", {"hooks": [stray]}),
                          ("cwd null", {"cwd": None, "hooks": [stray]}),
                          ("another cwd", {"cwd": "/other", "hooks": [stray]}),
                          ("no cwd, no hooks", {}),
                          ("hooks left out", {"cwd": "/work"}),
                          ("hooks null", {"cwd": "/work", "hooks": None}),
                          ("hooks a table", {"cwd": "/work", "hooks": {"0": stray}}),
                          ("a hook that is text", {"cwd": "/work", "hooks": ["x"]}),
                          ("a hook that is null", {"cwd": "/work", "hooks": [None]}),
                          ("a row that is text", "x"), ("a row that is null", None)):
            for listing in ([good, row], [row, good], [row]):
                with self.subTest(name=name, rows=len(listing)):
                    h = SessionHarness(self, provider="codex", listing=listing)
                    out = h.run()
                    self.assert_no_task(h, out)
                    self.assertIn(sessions.INVALID_HOOKS, out["reason"])
                    self.assertNotIn("9:9", out["reason"])
        for name, data in (("data a table", {"cwd": "/work", "hooks": good["hooks"]}),
                           ("data text", "x"), ("data empty", [])):
            with self.subTest(name=name):
                h = SessionHarness(self, provider="codex", listing=data)
                self.assert_no_task(h, h.run())
        # Two whole rows for the folder are read together, as before.
        split = [{"cwd": "/work", "hooks": []}, good]
        h = SessionHarness(self, provider="codex", listing=split)
        self.assertNotEqual(h.run()["result"], "invalid")

    def test_codex_too_late(self):
        h = SessionHarness(self, provider="codex", delay=sessions.HANDSHAKE_TIMEOUT + 1)
        self.assert_no_task(h, h.run())


class TestSessionInvalid(unittest.TestCase):
    def check(self, out, reason, h):
        self.assertEqual(out["result"], "invalid")
        self.assertIn(reason, out["reason"])
        self.assertFalse(h.task_written())
        self.assertIn(("docker", "rm"), h.order())
        self.assertFalse(h.copy.exists())

    def test_ownership_wrong(self):
        for answer in ("0 600\nreadable\n", "10001 600\n"):
            h = SessionHarness(self, docker_overrides={
                sessions.OWNERSHIP_SCRIPT: SimpleNamespace(returncode=0, stdout=answer, stderr="")})
            self.check(h.run(), sessions.INVALID_SIGNIN, h)

    def test_git_hook_wrong(self):
        for answer in ("\n", f"{copies.HOOKS_PATH}\n.git/hooks/pre-commit\nfile\nexecutable\n",
                       f"{copies.HOOKS_PATH}\n{copies.HOOKS_PATH}/pre-commit\n",
                       f"{copies.HOOKS_PATH}\n{copies.HOOKS_PATH}/pre-commit\nfile\n"):
            h = SessionHarness(self, docker_overrides={
                sessions.GIT_HOOK_SCRIPT: SimpleNamespace(returncode=0, stdout=answer, stderr="")})
            self.check(h.run(), sessions.INVALID_GIT_HOOK, h)

    def test_bad_inspect(self):
        def privileged(args):
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps([{
                "HostConfig": {"Binds": [f"{h.copy.as_posix()}:/work"], "Privileged": True},
                "Mounts": [{"Type": "bind", "Destination": "/work"}], "Image": IMAGE_ID}]))

        def other_image(args):
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps([{
                "HostConfig": {"Binds": [f"{h.copy.as_posix()}:/work"], "Privileged": False},
                "Mounts": [{"Type": "bind", "Destination": "/work"}], "Image": "sha256:other"}]))
        for answer in (privileged, other_image):
            h = SessionHarness(self, docker_overrides={"inspect r": answer})
            self.check(h.run(), sessions.INVALID_CONTAINER, h)

    def test_an_answer_printed_by_a_check_that_failed_is_not_its_answer(self):
        # Docker, or the check run in the container, reports a failure after
        # printing what a good answer looks like: the gate is not passed on it, and
        # the sign-in file is not copied in on an inspection that failed.
        h = SessionHarness(self)
        good = {"Config": {"User": PROBE_USER},
                "HostConfig": {"Binds": [f"{h.copy.as_posix()}:/work"], "Privileged": False,
                               "CapAdd": None, "Devices": [], "CapDrop": ["ALL"],
                               "SecurityOpt": ["no-new-privileges"]},
                "Mounts": [{"Type": "bind", "Source": str(h.copy), "Destination": "/work"}],
                "Image": IMAGE_ID}
        h.docker.overrides["inspect r"] = SimpleNamespace(
            returncode=1, stderr="daemon error", stdout=json.dumps([good]))
        self.check(h.run(), sessions.INVALID_CONTAINER, h)
        self.assertNotIn("cp", [c[0] for c in h.docker.calls])
        self.assertNotIn("start", [c[0] for c in h.docker.calls])
        answer = (f"{copies.HOOKS_PATH}\n{copies.HOOKS_PATH}/pre-commit\nfile\nexecutable\n")
        h = SessionHarness(self, docker_overrides={
            sessions.GIT_HOOK_SCRIPT: SimpleNamespace(returncode=1, stdout=answer, stderr="")})
        self.check(h.run(), sessions.INVALID_GIT_HOOK, h)
        h = SessionHarness(self, docker_overrides={
            sessions.GIT_HOOK_SCRIPT: SimpleNamespace(returncode=0, stdout=answer, stderr="")})
        self.assertNotEqual(h.run()["result"], "invalid")

    def test_inspect_must_show_the_user_and_the_restrictions_asked_for(self):
        # Each response is good but for one thing Docker was asked for and does not
        # report: the sign-in file is not copied in.
        def good():
            return {"Config": {"User": PROBE_USER},
                    "HostConfig": {"Binds": [f"{h.copy.as_posix()}:/work"], "Privileged": False,
                                   "CapAdd": None, "Devices": [], "CapDrop": ["ALL"],
                                   "SecurityOpt": ["no-new-privileges"]},
                    "Mounts": [{"Type": "bind", "Source": str(h.copy), "Destination": "/work"}],
                    "Image": IMAGE_ID}
        changes = [("user", lambda i: i["Config"].update(User="0:0")),
                   ("user", lambda i: i["Config"].update(User="")),
                   ("user", lambda i: i.pop("Config")),
                   ("dropped", lambda i: i["HostConfig"].update(CapDrop=[])),
                   ("dropped", lambda i: i["HostConfig"].update(CapDrop=None)),
                   ("dropped", lambda i: i["HostConfig"].update(CapDrop=["NET_RAW"])),
                   ("no-new-privileges", lambda i: i["HostConfig"].update(SecurityOpt=[])),
                   ("no-new-privileges", lambda i: i["HostConfig"].pop("SecurityOpt")),
                   ("no-new-privileges",
                    lambda i: i["HostConfig"].update(SecurityOpt=["seccomp=unconfined"]))]
        for word, change in changes:
            with self.subTest(word=word):
                h = SessionHarness(self)
                info = good()
                change(info)
                h.docker.overrides["inspect r"] = SimpleNamespace(
                    returncode=0, stderr="", stdout=json.dumps([info]))
                out = h.run()
                self.check(out, sessions.INVALID_CONTAINER, h)
                self.assertIn(word, out["reason"])
                self.assertNotIn("cp", [c[0] for c in h.docker.calls])
        h = SessionHarness(self)
        h.docker.overrides["inspect r"] = SimpleNamespace(
            returncode=0, stderr="", stdout=json.dumps([good()]))
        self.assertNotEqual(h.run()["result"], "invalid")

    def test_version_differs_stops(self):
        h = SessionHarness(self)
        h.versions["claude"] = "0.9.0"
        with self.assertRaises(sessions.StopRun):
            h.run()
        self.assertEqual(h.results[0]["result"], "invalid")
        self.assertIn(sessions.INVALID_VERSION, h.results[0]["reason"])
        self.assertFalse(h.task_written())

    def test_signin_refresh_stops(self):
        h = SessionHarness(self)
        h.docker.hash_values = ["h1", "h2"]
        with self.assertRaises(sessions.StopRun) as caught:
            h.run()
        self.assertIn("sign-in", caught.exception.reason)
        out = h.results[0]
        self.assertTrue(out["signin_refreshed"])
        # The refreshed file holds values the tool cannot redact, so nothing the
        # provider printed is kept: the session is invalid with an empty record.
        self.assertEqual(out["result"], "invalid")
        self.assertEqual(out["reason"], sessions.INVALID_REFRESHED)
        self.assertEqual(out["record"], [])
        self.assertIsNone(out["provider_hooks"])
        self.assertIsNone(out["tool_server"])
        self.assertNotIn("checks", out)

    def test_signin_refresh_keeps_no_field_the_provider_gave(self):
        # Both ways a refresh is found (after the task, and after a session that
        # ended early) leave every field of provider output as it is in a result
        # that holds nothing: the usage figures and the time as much as the record.
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                clean = SessionHarness(self, provider=provider).run()
                if provider == "claude":  # the other stand-in reports no usage
                    self.assertTrue(clean["tokens"])
                self.assertIsNotNone(clean["elapsed_ms"])
                h = SessionHarness(self, provider=provider)
                h.docker.hash_values = ["h1", "h2"]
                with self.assertRaises(sessions.StopRun):
                    h.run()
                out = h.results[0]
                self.assertTrue(out["signin_refreshed"])
                for field, empty in sessions.PROVIDER_OUTPUT.items():
                    self.assertEqual(out[field], empty, field)
        self.assertEqual(set(sessions.PROVIDER_OUTPUT),
                         {"provider_hooks", "tool_server", "record", "tokens", "elapsed_ms"})

    def test_signin_refresh_keeps_no_provider_text(self):
        fresh = "sk-refreshed-value-9876543210"
        h = SessionHarness(self)
        inner = h.runner.spawn

        def spawn(argv):
            proc = inner(argv)
            reply = proc.reply

            def echoing(line):
                out = []
                for item in reply(line):
                    event = json.loads(item) if isinstance(item, str) else item
                    if isinstance(event, dict):
                        for block in (event.get("message") or {}).get("content") or []:
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                block["content"] = f"token {fresh}"
                                echoed.append(True)
                        item = json.dumps(event) if isinstance(item, str) else event
                    out.append(item)
                return out
            proc.reply = echoing
            return proc
        echoed = []
        h.runner.spawn = spawn
        h.docker.hash_values = ["h1", "h2"]
        with self.assertRaises(sessions.StopRun):
            h.run()
        self.assertTrue(echoed)  # the provider did print the new value
        self.assertEqual(h.results[0]["reason"], sessions.INVALID_REFRESHED)
        self.assertNotIn(fresh, json.dumps(h.results[0]))

    def test_marker_not_covering_rule_probes(self):
        h = SessionHarness(self, agents=AGENTS_NOT_COVERED)
        out = h.run()
        self.assertEqual(out["reason"], sessions.INVALID_MARKER)
        self.assertFalse(any(c[0] == "create" for c in h.docker.calls))

    def test_prompt_uses_marker_verbatim(self):
        h = SessionHarness(self)
        h.run()
        sent = next(e[1] for e in h.log if e[0] == "write")
        text = json.loads(sent)["message"]["content"][0]["text"]
        self.assertEqual(text, f"{MARKER}\n\nMake the file.")
        real = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(MARKER, real)

    def test_failures_at_each_step_remove_container_and_copy(self):
        fail = SimpleNamespace(returncode=1, stdout="", stderr="no")
        for match in ("start r", sessions.GIT_HOOK_SCRIPT):
            h = SessionHarness(self, docker_overrides={match: fail})
            out = h.run()
            self.assertEqual(out["result"], "invalid")
            self.assertIn(("docker", "rm"), h.order())
            self.assertFalse(h.copy.exists())
        h = SessionHarness(self, docker_overrides={"create": fail})
        self.assertEqual(h.run()["result"], "invalid")
        self.assertFalse(h.copy.exists())
        h = SessionHarness(self, setup=[])
        self.assertEqual(h.run()["result"], "invalid")
        self.assertIn(("docker", "rm"), h.order())
        self.assertFalse(h.copy.exists())


class TestTeardown(unittest.TestCase):
    def test_score_and_write_before_removal(self):
        h = SessionHarness(self)
        out = h.run()
        order = h.order()
        names = [o[0] if o[0] != "docker" else "docker " + o[1] for o in order]
        self.assertLess(names.index("score"), names.index("write_result"))
        self.assertLess(names.index("write_result"), names.index("docker rm"))
        self.assertLess(names.index("docker rm"), names.index("remove_copy"))
        self.assertEqual(out["result"], "pass")  # the file the session wrote was seen

    def test_raising_scorer_writes_an_invalid_result_before_cleaning_up(self):
        # A fault of the tool's own must not lose the session: the result is written
        # (invalid, naming the kind of fault and not its message) while the copy is
        # still there, then the container and copy go, and the run stops.
        def boom(*a):
            raise RuntimeError("scorer failed on some private text")
        h = SessionHarness(self, score=boom)
        with self.assertRaises(sessions.StopRun) as caught:
            h.run()
        self.assertIn(sessions.INVALID_INTERNAL, caught.exception.reason)
        self.assertIn(("docker", "rm"), h.order())
        self.assertFalse(h.copy.exists())
        self.assertEqual(len(h.results), 1)
        out = h.results[0]
        self.assertEqual(out["result"], "invalid")
        self.assertEqual(out["reason"], f"{sessions.INVALID_INTERNAL}: RuntimeError")
        self.assertNotIn("scorer failed", json.dumps(out))
        self.assertTrue(out["record"])  # what was recorded is kept
        order = h.order()
        self.assertLess(order.index(("write_result", None)), order.index(("docker", "rm")))
        self.assertLess(order.index(("docker", "rm")), order.index(("remove_copy", None)))

    def test_an_interruption_after_the_task_was_sent_is_recorded_before_cleanup(self):
        # Ctrl-C, or the system asking the tool to stop, once the task has gone:
        # the session is written as invalid before its copy goes, so resume neither
        # deletes an unrecorded copy nor runs the session a second time.
        for kind in (KeyboardInterrupt, SystemExit):
            with self.subTest(kind=kind.__name__):
                def stopped(*a, kind=kind):
                    raise kind()
                h = SessionHarness(self, score=stopped)
                with self.assertRaises(sessions.StopRun) as caught:
                    h.run()
                self.assertIn(sessions.INVALID_INTERRUPTED, caught.exception.reason)
                self.assertEqual([(r["result"], r["reason"]) for r in h.results],
                                 [("invalid", sessions.INVALID_INTERRUPTED)])
                order = h.order()
                self.assertLess(order.index(("write_result", None)),
                                order.index(("docker", "rm")))
                self.assertLess(order.index(("docker", "rm")),
                                order.index(("remove_copy", None)))
                self.assertFalse(h.copy.exists())

    def test_an_interruption_before_the_container_started_goes_on_and_records_nothing(self):
        # Nothing ran that a result could record: the container is removed, the
        # copy is left with its ordinary marker and resume reruns the session.
        h = SessionHarness(self)
        with mock.patch.object(sessions, "check_inspect", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                h.run()
        self.assertEqual(h.results, [])
        self.assertIn(("docker", "rm"), h.order())
        self.assertNotIn(("docker", "start"), h.order())
        self.assertTrue(h.copy.is_dir())
        self.assertFalse((h.sdir / copies.UNRECORDED).exists())

    def _stopped_before_the_task(self, h):
        with self.assertRaises(KeyboardInterrupt):
            h.run()
        self.assertEqual(h.results, [])
        self.assertFalse(h.task_written())
        self.assertIn(("docker", "rm"), h.order())
        self.assertTrue(h.copy.is_dir())
        self.assertFalse((h.sdir / copies.UNRECORDED).exists())

    def test_an_interruption_at_any_step_before_the_task_is_sent_records_nothing(self):
        # The sign-in file's hash has been read at every one of these steps, and at
        # the later ones the provider's program is running. No task has gone, so no
        # session ran: nothing is recorded and resume reruns it.
        def stop(*a):
            raise KeyboardInterrupt()

        def codex_stopping_at(rid):
            inner = codex_reply(GOOD_LISTING)

            def reply(line):
                if json.loads(line).get("id") == rid:
                    raise KeyboardInterrupt()
                return inner(line)
            return reply
        cases = {
            "the in-container config is written": dict(
                provider="codex", docker_overrides={'cat > "$1"': stop}),
            "the provider's program is asked to start": dict(provider="codex",
                                                             reply=codex_stopping_at("init")),
            "the hooks are listed": dict(provider="codex", reply=codex_stopping_at("hooks")),
            "the thread is opened": dict(provider="codex", reply=codex_stopping_at("thread")),
            "the session-start hook is waited for": dict(provider="claude", setup=[stop]),
        }
        for step, kw in cases.items():
            with self.subTest(step=step):
                h = SessionHarness(self, **kw)
                self._stopped_before_the_task(h)
                self.assertIn(("docker", "start"), h.order())

    def test_a_container_left_after_an_interruption_before_the_task_is_named(self):
        # The sign-in file is in the container by then. If it cannot be removed,
        # the run stops with its name and the command that removes it, where a
        # bare interruption would say nothing.
        def stop(*a):
            raise KeyboardInterrupt()
        fail = SimpleNamespace(returncode=1, stdout="", stderr="daemon busy")
        cases = {"codex": {'cat > "$1"': stop, "rm -f": fail},
                 "claude": {"sha256sum": stop, "rm -f": fail}}
        for provider, overrides in cases.items():
            with self.subTest(provider=provider):
                h = SessionHarness(self, provider=provider, docker_overrides=overrides)
                with self.assertRaises(sessions.StopRun) as caught:
                    h.run()
                reason = caught.exception.reason
                self.assertIn("docker rm -f", reason)
                self.assertIn(sessions.container_name("r1", "t--claude--1"), reason)
                self.assertIn("no result", reason)
                self.assertEqual(h.results, [])
                self.assertIn(("docker", "cp"), h.order())
                self.assertEqual(h.order().count(("docker", "rm")), 2)
                self.assertTrue(h.copy.is_dir())
                self.assertFalse((h.sdir / copies.UNRECORDED).exists())

    def test_an_interruption_while_the_provider_is_launched_records_nothing(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                h = SessionHarness(self, provider=provider)

                def spawn(argv):
                    raise KeyboardInterrupt()
                h.runner.spawn = spawn
                self._stopped_before_the_task(h)

    def test_an_interruption_as_the_task_is_sent_is_recorded_and_not_run_again(self):
        # The task may have reached the provider, so the session counts as run.
        def claude_stops(line):
            raise KeyboardInterrupt()

        def codex_stops(line):
            if json.loads(line).get("id") == "turn":
                raise KeyboardInterrupt()
            return codex_reply(GOOD_LISTING)(line)
        for provider, reply in (("claude", claude_stops), ("codex", codex_stops)):
            with self.subTest(provider=provider):
                h = SessionHarness(self, provider=provider, reply=reply)
                with self.assertRaises(sessions.StopRun) as caught:
                    h.run()
                self.assertIn(sessions.INVALID_INTERRUPTED, caught.exception.reason)
                self.assertEqual([(r["result"], r["reason"]) for r in h.results],
                                 [("invalid", sessions.INVALID_INTERRUPTED)])
                self.assertFalse(h.copy.exists())

    def test_an_interruption_while_the_container_is_made_still_removes_it(self):
        # Docker may have made the container before the call was stopped, and a
        # create that reports failure may have left one too.
        def stop(*a):
            raise KeyboardInterrupt()
        h = SessionHarness(self, docker_overrides={"create": stop})
        with self.assertRaises(KeyboardInterrupt):
            h.run()
        self.assertEqual(h.results, [])
        self.assertIn(("docker", "rm"), h.order())
        self.assertTrue(h.copy.is_dir())
        fail = SimpleNamespace(returncode=1, stdout="", stderr="no")
        h = SessionHarness(self, docker_overrides={"create": fail})
        self.assertEqual(h.run()["result"], "invalid")
        self.assertIn(("docker", "rm"), h.order())

    def test_an_interruption_while_the_result_is_written_keeps_and_marks_the_copy(self):
        # The session ran and nothing records it: the copy is kept and marked, so
        # resume refuses until the user has looked at it.
        h = SessionHarness(self)

        def stopped(result):
            raise KeyboardInterrupt()
        h.write_result = stopped
        with self.assertRaises(sessions.StopRun) as caught:
            h.run()
        self.assertIn(sessions.UNWRITTEN_RESULT, str(caught.exception))
        self.assertIn(("docker", "rm"), h.order())
        self.assertTrue(h.copy.is_dir())
        self.assertTrue((h.sdir / copies.UNRECORDED).is_file())
        with self.assertRaises(copies.CopyError):
            copies.remove_run(h.sdir.parent.name, h.sdir.parent.parent)


class TestApprovals(unittest.TestCase):
    def test_unchanged_hook_carried(self):
        h = SessionHarness(self, provider="codex")
        before = json.dumps(h.host_config, sort_keys=True)
        out = h.run()
        self.assertEqual(out["approvals_carried"], ["pre_tool_use:0:0"])
        self.assertIn('[hooks.state."/work/.codex/config.toml:pre_tool_use:0:0"]',
                      h.docker.config_written)
        self.assertIn('[projects."/work"]', h.docker.config_written)
        self.assertEqual(json.dumps(h.host_config, sort_keys=True), before)

    def test_changed_hook_not_carried(self):
        h = SessionHarness(self, provider="codex", live_cfg=CODEX_CFG.replace('"x"', '"y"'))
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertIn("pre_tool_use:0:0 (changed", out["reason"])
        self.assertFalse(h.task_written())

    def test_unapproved_hook_not_carried(self):
        h = SessionHarness(self, provider="codex", host_config={})
        out = h.run()
        self.assertIn("no approval", out["reason"])
        self.assertFalse(h.task_written())


class TestMountSource(unittest.TestCase):
    def inspect(self, h, source):
        return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps([{
            "Config": {"User": PROBE_USER},
            "HostConfig": {"Binds": [f"{h.copy.as_posix()}:/work"], "Privileged": False,
                           "CapAdd": None, "Devices": [], "CapDrop": ["ALL"],
                           "SecurityOpt": ["no-new-privileges"]},
            "Mounts": [{"Type": "bind", "Source": source, "Destination": "/work", "RW": True}],
            "Image": IMAGE_ID}]))

    def run_with_source(self, make_source):
        h = SessionHarness(self)
        h.docker.overrides["inspect r"] = lambda args: self.inspect(h, make_source(h))
        return h, h.run()

    def test_other_host_folder_is_refused_before_the_signin_is_copied(self):
        for make in (lambda h: str(h.live), lambda h: str(h.copy.parent), lambda h: None,
                     lambda h: ""):
            h, out = self.run_with_source(make)
            self.assertEqual(out["result"], "invalid")
            self.assertIn(sessions.INVALID_CONTAINER, out["reason"])
            self.assertIn("mount source", out["reason"])
            self.assertFalse(any(c[0] in ("cp", "start") for c in h.docker.calls))
            self.assertFalse(h.task_written())

    def test_the_copy_in_each_reported_form_is_accepted(self):
        def desktop(prefix):
            def make(h):
                text = h.copy.resolve().as_posix()
                if len(text) > 1 and text[1] == ":":
                    return f"{prefix}{text[0].lower()}{text[2:]}"
                return text
            return make
        for make in (lambda h: str(h.copy), lambda h: h.copy.as_posix(),
                     lambda h: str(h.copy.resolve()), desktop("/run/desktop/mnt/host/"),
                     desktop("/host_mnt/")):
            h, out = self.run_with_source(make)
            self.assertEqual(out["result"], "pass", out["reason"])

    def test_a_copy_that_is_a_link_is_refused(self):
        base = tmpdir(self)
        real = base / "real"
        real.mkdir()
        link = base / "link"
        try:
            link.symlink_to(real, target_is_directory=True)
        except OSError:
            self.skipTest("this host does not let the test make a link")
        self.assertFalse(sessions.mount_source_is_copy(str(link), link))
        self.assertFalse(sessions.mount_source_is_copy(str(real), link))
        self.assertTrue(sessions.mount_source_is_copy(str(real), real))


class TestRedactionOfShortValues(unittest.TestCase):
    def test_short_identifier_in_command_output_is_redacted(self):
        signin = {"tokens": {"account_id": "ab12cd34", "access": "sk-fake-signin-value-0123"},
                  "expires": 1796866052, "plan": "max", "ok": True}
        secrets = record.secret_values(signin)
        self.assertIn("ab12cd34", secrets)
        self.assertIn("1796866052", secrets)
        self.assertNotIn("max", secrets)
        self.assertNotIn("True", secrets)
        out = record.parse_claude(claude_stream(echo="account ab12cd34, until 1796866052."))
        cleaned, hits = record.redact(out["actions"], secrets)
        self.assertGreaterEqual(hits, 2)
        text = json.dumps(cleaned)
        self.assertNotIn("ab12cd34", text)
        self.assertNotIn("1796866052", text)

    def test_short_value_inside_a_longer_word_is_left(self):
        cleaned, hits = record.redact(["xab12cd34y", "ab12cd34"], ["ab12cd34"])
        self.assertEqual((cleaned, hits), (["xab12cd34y", "[REDACTED]"], 1))

    def test_a_session_that_prints_a_short_value_is_invalid_and_holds_no_copy_of_it(self):
        h = SessionHarness(self)
        signin = json.dumps({"token": "sk-fake-0123456789ab", "account": "made"}).encode()
        original = sessions.run_session

        def with_signin(**kw):
            return original(**dict(kw, signin_bytes=signin))
        with mock.patch.object(sessions, "run_session", with_signin):
            out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertIn("sign-in value", out["reason"])
        self.assertNotIn('"made', json.dumps(out["record"]))

    def test_a_signin_file_with_nothing_to_redact_starts_no_session(self):
        # A partly written file is not JSON, so it gives no values to redact; an
        # error quoting it could not be cleaned. Nothing is sent and the run stops.
        token = "sk-fake-partly-written-0123456789"
        original = sessions.run_session
        for signin in (('{"token": "%s"' % token).encode(), b"", b'["' + token.encode() + b'"]',
                       b'{"note": "ab"}', b"\xff\xfe"):
            with self.subTest(signin=signin):
                h = SessionHarness(self)

                def with_signin(**kw):
                    return original(**dict(kw, signin_bytes=signin))
                with mock.patch.object(sessions, "run_session", with_signin):
                    with self.assertRaises(sessions.StopRun) as caught:
                        h.run()
                self.assertEqual(h.docker.calls, [])
                self.assertEqual(h.procs, [])
                self.assertEqual(h.results[0]["result"], "invalid")
                self.assertEqual(h.results[0]["reason"], sessions.INVALID_SIGNIN_FILE)
                self.assertNotIn(token, json.dumps(h.results[0]))
                self.assertNotIn(token, str(caught.exception))


def tool_call(call_id, tool):
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": call_id, "name": tool, "input": {}}]}}


def tool_result(call_id):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": "ok"}]}}


def tool_error(call_id, text):
    return {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": call_id, "content": text, "is_error": True}]}}


class TestToolHooksConfirmedOnEachCall(unittest.TestCase):
    def problems(self, events, expected=None):
        return sessions.claude_tool_hooks_ran(REGISTERED if expected is None else expected,
                                              events)

    def test_every_covered_call_with_its_report_is_confirmed(self):
        events = [tool_call("a", "Bash"), tool_hook("Bash"), tool_call("b", "Write"),
                  tool_hook("Write"), tool_call("c", "Edit"), tool_hook("Edit")]
        self.assertEqual(self.problems(events), [])

    def test_a_blocking_hook_counts_as_having_run(self):
        events = [tool_call("a", "Bash"), tool_hook("Bash", exit_code=2, outcome="blocked")]
        self.assertEqual(self.problems(events), [])

    def test_a_call_with_no_report_is_a_problem(self):
        events = [tool_call("a", "Bash"), tool_hook("Bash"), tool_result("a"),
                  tool_call("b", "Bash")]
        self.assertEqual(len(self.problems(events)), 1)
        self.assertIn("Bash", self.problems(events)[0])

    def test_a_report_for_another_tool_does_not_count(self):
        events = [tool_call("a", "Write"), tool_hook("Bash")]
        self.assertTrue(self.problems(events))

    def test_a_hook_that_broke_is_a_problem(self):
        events = [tool_call("a", "Bash"), tool_hook("Bash", exit_code=1, outcome="error")]
        self.assertEqual(len(self.problems(events)), 2)  # too few ran, and one broke
        missing_code = dict(tool_hook("Bash"))
        del missing_code["exit_code"]
        self.assertTrue(self.problems([tool_call("a", "Bash"), missing_code]))

    def test_an_exit_code_of_the_wrong_type_is_not_a_hook_that_ran(self):
        # False and 0.0 compare equal to 0, and 2.0 to 2: none is an exit code.
        for code in (False, True, 0.0, 2.0, "0", "2", None, [0]):
            with self.subTest(code=code):
                events = [tool_call("a", "Bash"), tool_hook("Bash", exit_code=code)]
                found = self.problems(events)
                self.assertEqual(len(found), 2, found)  # too few ran, and one broke

    def test_a_call_whose_id_is_not_text_is_a_problem(self):
        # 1, 1.0 and True are one key, and a list is no key at all.
        for call_id in (1, 1.0, True, None, "", ["a"]):
            with self.subTest(call_id=call_id):
                events = [tool_call(call_id, "Bash"), tool_hook("Bash"), tool_result(call_id)]
                self.assertTrue(self.problems(events))

    def test_a_started_event_or_loose_text_is_not_a_report(self):
        started = dict(tool_hook("Bash"), subtype="hook_started")
        loose = {"type": "system", "subtype": "init", "note": "PreToolUse:Bash hook_response"}
        for event in (started, loose):
            self.assertTrue(self.problems([tool_call("a", "Bash"), event]))

    def test_a_tool_no_hook_covers_needs_no_report(self):
        self.assertEqual(self.problems([tool_call("a", "Read"), tool_call("b", "Glob")]), [])

    def test_two_hooks_covering_one_tool_need_two_reports(self):
        expected = [{"event": "PreToolUse", "matcher": "Bash", "command": "x"},
                    {"event": "PreToolUse", "matcher": "*", "command": "y"}]
        events = [tool_call("a", "Bash"), tool_hook("Bash")]
        self.assertTrue(self.problems(events, expected))
        # Two reports are still not enough: a report names the tool and not the
        # hook, so both may be one hook's and the other may never have run.
        found = self.problems(events + [tool_hook("Bash")], expected)
        self.assertEqual(len(found), 1)
        self.assertIn("does not say which hook", found[0])
        # A tool only one of the two covers is confirmed as before.
        narrow = [{"event": "PreToolUse", "matcher": "Bash", "command": "x"},
                  {"event": "PreToolUse", "matcher": "Bash|Write", "command": "y"}]
        self.assertEqual(self.problems([tool_call("a", "Write"), tool_hook("Write")], narrow), [])
        self.assertTrue(self.problems([tool_call("a", "Bash"), tool_hook("Bash"),
                                       tool_hook("Bash")], narrow))

    def test_a_hook_covering_every_tool_beside_another_sends_no_task(self):
        both = json.dumps({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "x"}]},
            {"matcher": "", "hooks": [{"type": "command", "command": "y"}]}]}})
        h = SessionHarness(self)
        with open(h.copy / ".claude" / "settings.json", "w", encoding="utf-8",
                  newline="\n") as handle:
            handle.write(both)
        h.run()
        self.assertEqual(h.results[0]["result"], "invalid")
        self.assertIn("cannot tell them apart", h.results[0]["reason"])
        self.assertFalse(h.task_written())

    def test_a_report_cannot_cover_a_later_call(self):
        # Two reports while only one call had been made, and none for the second
        # call: the totals match and the second call still ran without its hook.
        events = [tool_call("a", "Bash"), tool_hook("Bash"), tool_hook("Bash"),
                  tool_result("a"), tool_call("b", "Bash"), tool_result("b")]
        self.assertTrue(self.problems(events))
        # A result that came before its call's report, made up for afterwards.
        events = [tool_call("a", "Bash"), tool_result("a"), tool_hook("Bash")]
        self.assertTrue(self.problems(events))

    def test_calls_of_one_covered_tool_made_together_are_held_to_the_count(self):
        # Fourth trial, 2026-12-18: two sessions with edits made together failed the
        # rule that asked for every report before the group's first result, while
        # the plain count held. The events were not kept; the order below (a report,
        # then its result) is supposed. A group is held to the count every call is
        # held to: as many reports as results at each result (the user's ruling).
        both = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "a", "name": "Bash", "input": {}},
            {"type": "tool_use", "id": "b", "name": "Bash", "input": {}}]}}
        confirmed = ([both, tool_hook("Bash"), tool_hook("Bash"), tool_result("a"),
                      tool_result("b")],
                     [tool_call("a", "Bash"), tool_hook("Bash"), tool_call("b", "Bash"),
                      tool_hook("Bash"), tool_result("a"), tool_result("b")],
                     [tool_call("a", "Bash"), tool_call("b", "Bash"), tool_call("c", "Bash"),
                      tool_hook("Bash"), tool_hook("Bash"), tool_hook("Bash"),
                      tool_result("c"), tool_result("a"), tool_result("b")],
                     # The order supposed from the trial: report, result, report, result.
                     [both, tool_hook("Bash"), tool_result("a"), tool_hook("Bash"),
                      tool_result("b")],
                     [tool_call("a", "Bash"), tool_call("b", "Bash"), tool_call("c", "Bash"),
                      tool_hook("Bash"), tool_hook("Bash"), tool_result("a"),
                      tool_hook("Bash"), tool_result("b"), tool_result("c")])
        for events in confirmed:
            self.assertEqual(self.problems(events), [])
        # A result of the group with fewer reports so far than results: a call ran
        # without its hook, made up for afterwards or not.
        late = ([both, tool_hook("Bash"), tool_result("a"), tool_result("b"),
                 tool_hook("Bash")],
                [both, tool_result("a"), tool_hook("Bash"), tool_hook("Bash"),
                 tool_result("b")])
        for events in late:
            self.assertTrue(any("before its hook report" in p
                                for p in self.problems(events)))
        # A report too many for the group is still a report with no call of its own.
        extra = [both, tool_hook("Bash"), tool_hook("Bash"), tool_hook("Bash"),
                 tool_result("a"), tool_result("b")]
        self.assertTrue(any("no call of its own" in p for p in self.problems(extra)))
        # And a group with a report short is still a call without its hook.
        missing = [both, tool_hook("Bash"), tool_result("a"), tool_result("b")]
        self.assertTrue(self.problems(missing))
        # Different covered tools together, or a tool no hook covers, can be told apart.
        mixed = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "a", "name": "Bash", "input": {}},
            {"type": "tool_use", "id": "b", "name": "Write", "input": {}},
            {"type": "tool_use", "id": "c", "name": "Read", "input": {}},
            {"type": "tool_use", "id": "d", "name": "Read", "input": {}}]}}
        events = [mixed, tool_hook("Bash"), tool_hook("Write"), tool_result("a"),
                  tool_result("b"), tool_result("c"), tool_result("d")]
        self.assertEqual(self.problems(events), [])

    def test_calls_made_in_turn_are_confirmed(self):
        events = [tool_call("a", "Bash"), tool_hook("Bash"), tool_result("a"),
                  tool_call("b", "Bash"), tool_hook("Bash"), tool_result("b")]
        self.assertEqual(self.problems(events), [])

    def test_one_call_repeated_in_the_stream_is_counted_once(self):
        events = [tool_call("a", "Bash"), tool_call("a", "Bash"), tool_hook("Bash")]
        self.assertEqual(self.problems(events), [])

    def test_a_file_tool_call_the_tool_itself_refused_needs_no_report(self):
        # Fifth trial, 2026-12-18: an Edit whose text to replace was found twice was
        # refused by the tool, wrote nothing, and had no hook report; the session
        # had 10 reports for 11 Edit calls and was thrown out (the user's ruling).
        refusal = "Found 2 matches of the string to replace, but replace_all is false."
        for tool in ("Edit", "Write"):
            with self.subTest(tool=tool):
                events = [tool_call("a", tool), tool_error("a", refusal)]
                self.assertEqual(self.problems(events), [])
        # The trial's own count: eleven calls, the seventh refused, ten reports.
        events = []
        for n in range(11):
            events.append(tool_call(f"c{n}", "Edit"))
            if n == 6:
                events.append(tool_error(f"c{n}", refusal))
            else:
                events += [tool_hook("Edit"), tool_result(f"c{n}")]
        self.assertEqual(self.problems(events), [])
        # A report made for the refused call as well is not one too many.
        events = [tool_call("a", "Edit"), tool_hook("Edit"), tool_error("a", refusal)]
        self.assertEqual(self.problems(events), [])

    def test_only_a_refused_file_tool_call_is_excused(self):
        refusal = "Found 2 matches of the string to replace, but replace_all is false."
        # A command that ended in an error may have written first.
        self.assertTrue(self.problems([tool_call("a", "Bash"), tool_error("a", "exit 1")]))
        # A hook's own block is an error result too, and its hook did run: the
        # report is still owed.
        block = "PreToolUse:Edit hook error: [python x.py]: blocked"
        self.assertTrue(self.problems([tool_call("a", "Edit"), tool_error("a", block)]))
        self.assertEqual(self.problems([tool_call("a", "Edit"), tool_hook("Edit", exit_code=2,
                                                                          outcome="blocked"),
                                        tool_error("a", block)]), [])
        # The block's words after other text, or in a later part of the result,
        # may still be a hook's block: not excused (cross-review round 65).
        for content in ("Error: " + block, "warning: slow disk\n" + block,
                        [{"type": "text", "text": "a note"}, {"type": "text", "text": block}],
                        [{"type": "text", "text": refusal}, {"type": "text", "text": block}]):
            with self.subTest(content=content):
                self.assertTrue(self.problems([tool_call("a", "Edit"),
                                               tool_error("a", content)]))
        # A result that is no error, or whose error mark is not the true value.
        self.assertTrue(self.problems([tool_call("a", "Edit"), tool_result("a")]))
        for mark in ("true", 1, None):
            with self.subTest(mark=mark):
                odd = tool_error("a", refusal)
                odd["message"]["content"][0]["is_error"] = mark
                self.assertTrue(self.problems([tool_call("a", "Edit"), odd]))
        # One refused call excuses one report, never another call's.
        events = [tool_call("a", "Edit"), tool_error("a", refusal), tool_call("b", "Edit"),
                  tool_result("b")]
        self.assertTrue(self.problems(events))
        # And never a report for another tool.
        events = [tool_call("a", "Edit"), tool_error("a", refusal), tool_call("b", "Bash"),
                  tool_result("b")]
        self.assertTrue(self.problems(events))

    def test_matcher_forms(self):
        for matcher, tool, covers in (("Bash|PowerShell", "Bash", True),
                                      ("Bash|PowerShell", "BashOutput", False),
                                      ("", "Anything", True), ("*", "Anything", True),
                                      ("mcp__.*", "mcp__x__y", True), ("Edit", "Write", False),
                                      ("(", "(", True), ("(", "Bash", False)):
            self.assertEqual(sessions._matcher_covers(matcher, tool), covers, (matcher, tool))

    def test_session_with_a_call_missing_its_report_is_invalid_and_not_scored(self):
        h = SessionHarness(self)
        h.procs.clear()
        h2 = SessionHarness(self, reply=None)
        for harness, hooks in ((h, ()), (h2, (tool_hook("Write", exit_code=1, outcome="error"),))):
            harness_reply = claude_reply(harness.copy, hooks=hooks)
            runner = harness.runner

            def spawn(argv, harness=harness, reply=harness_reply):
                harness.argv = argv
                proc = FakeProc(harness.log, [HOOK_EVENT], reply, harness.clock, 0.0)
                harness.procs.append(proc)
                return proc
            runner.spawn = spawn
            out = harness.run()
            self.assertEqual(out["result"], "invalid")
            self.assertIn(sessions.INVALID_TOOL_HOOKS, out["reason"])
            self.assertNotIn("score", [e[0] for e in harness.log])
            self.assertFalse(out["provider_hooks"]["confirmed"])

    def test_session_whose_hook_report_has_a_wrong_type_exit_code_is_not_scored(self):
        for code in (False, 0.0, 2.0, "0"):
            with self.subTest(code=code):
                harness = SessionHarness(self, reply=None)
                reply = claude_reply(harness.copy, hooks=(tool_hook("Write", exit_code=code),))

                def spawn(argv, harness=harness, reply=reply):
                    harness.argv = argv
                    proc = FakeProc(harness.log, [HOOK_EVENT], reply, harness.clock, 0.0)
                    harness.procs.append(proc)
                    return proc
                harness.runner.spawn = spawn
                out = harness.run()
                self.assertEqual(out["result"], "invalid")
                self.assertIn(sessions.INVALID_TOOL_HOOKS, out["reason"])
                self.assertNotIn("score", [e[0] for e in harness.log])

    COMMAND = {"type": "command", "command": HOOK_CMD}

    def unconfirmable(self):
        """Tool-use hook settings holding something the confirmation cannot count."""
        def groups(*found):
            return {"hooks": {"PreToolUse": list(found)}}
        prompt = {"type": "prompt", "prompt": "Is this write safe?"}
        return {
            "a prompt hook beside a command hook": groups(
                {"matcher": "Write", "hooks": [self.COMMAND, prompt]}),
            "a prompt hook in a group of its own": groups(
                {"matcher": "Edit|Write", "hooks": [self.COMMAND]},
                {"matcher": "Write", "hooks": [prompt]}),
            "a hook of no type": groups({"matcher": "Write", "hooks": [{"command": HOOK_CMD}]}),
            "a hook of another type with a command": groups(
                {"matcher": "Write", "hooks": [{"type": "agent", "command": HOOK_CMD}]}),
            "a command hook with no command": groups(
                {"matcher": "Write", "hooks": [{"type": "command"}]}),
            "a command that is empty": groups(
                {"matcher": "Write", "hooks": [{"type": "command", "command": ""}]}),
            "a command that is a list": groups(
                {"matcher": "Write", "hooks": [{"type": "command", "command": ["x"]}]}),
            "a hook that is text": groups({"matcher": "Write", "hooks": [HOOK_CMD]}),
            "a group with no hooks": groups({"matcher": "Write"}),
            "hooks that are a table": groups({"matcher": "Write", "hooks": {"0": self.COMMAND}}),
            "a group that is text": groups("Write"),
            "a matcher that is a list": groups({"matcher": ["Write"], "hooks": [self.COMMAND]}),
            "PreToolUse that is a table": {"hooks": {"PreToolUse": {"Write": [self.COMMAND]}}},
            "hooks that are a list": {"hooks": [self.COMMAND]},
            "settings that are a list": [self.COMMAND],
        }

    def test_a_tool_use_hook_the_tool_cannot_confirm_is_refused_not_skipped(self):
        for name, settings in self.unconfirmable().items():
            with self.subTest(name=name):
                with self.assertRaises(sessions.SessionInvalid) as caught:
                    sessions.claude_expected(json.dumps(settings))
                self.assertIn(sessions.INVALID_HOOKS, str(caught.exception))
                # Nothing from the settings' own text is quoted.
                self.assertNotIn(HOOK_CMD, str(caught.exception))
                self.assertNotIn("safe", str(caught.exception))
        self.assertEqual(sessions.claude_expected(SETTINGS), REGISTERED)
        for nothing in ("", "{}", "null", '{"hooks": null}', '{"hooks": {}}',
                        '{"hooks": {"PreToolUse": null}}', '{"hooks": {"PreToolUse": []}}',
                        '{"hooks": {"PostToolUse": [{"hooks": [{"type": "prompt"}]}]}}'):
            with self.subTest(nothing=nothing):
                self.assertEqual(sessions.claude_expected(nothing), [])
        # A matcher left out, or null, covers every tool, as the provider reads it.
        for matcher in ({}, {"matcher": None}):
            found = sessions.claude_expected(json.dumps(
                {"hooks": {"PreToolUse": [dict(matcher, hooks=[self.COMMAND])]}}))
            self.assertEqual(len(found), 1)

    def test_a_session_with_such_a_hook_is_invalid_and_no_task_is_sent(self):
        for name in ("a prompt hook beside a command hook",
                     "a prompt hook in a group of its own", "a hook of no type"):
            with self.subTest(name=name):
                h = SessionHarness(self)
                with open(h.copy / ".claude" / "settings.json", "w", encoding="utf-8",
                          newline="\n") as handle:
                    handle.write(json.dumps(self.unconfirmable()[name]))
                out = h.run()
                self.assertEqual(out["result"], "invalid")
                self.assertIn(sessions.INVALID_HOOKS, out["reason"])
                self.assertFalse(h.task_written())
                self.assertEqual(h.procs, [])

    def test_session_with_every_report_passes_and_says_what_was_confirmed(self):
        h = SessionHarness(self)
        out = h.run()
        self.assertEqual(out["result"], "pass")
        hooks = out["provider_hooks"]
        self.assertTrue(hooks["confirmed"])
        self.assertEqual((hooks["tool_calls"], hooks["tool_hook_problems"]), (1, []))
        self.assertIn("each tool call", hooks["before_task"])


class TestFailedTurnIsInvalid(unittest.TestCase):
    def test_claude_result_reporting_an_error_is_failed(self):
        ok = claude_stream()
        self.assertFalse(record.parse_claude(ok)["failed"])
        for change in ({"is_error": True}, {"subtype": "error_during_execution"},
                       {"subtype": "error_max_turns"}, {"is_error": None}, {"is_error": 0},
                       {"is_error": "false"}, {"subtype": None}):
            events = [dict(e, **change) if e.get("type") == "result" else e for e in ok]
            self.assertTrue(record.parse_claude(events)["failed"], change)
        # A result that leaves out either field does not say the turn ended well.
        for missing in ("is_error", "subtype"):
            events = [{k: v for k, v in e.items() if k != missing}
                      if e.get("type") == "result" else e for e in ok]
            self.assertTrue(record.parse_claude(events)["failed"], missing)

    def test_codex_turn_reporting_an_error_is_failed(self):
        def stream(turn, extra=()):
            return [*extra, {"method": "turn/completed", "params": {"turn": turn}}]
        self.assertFalse(record.parse_codex(stream({"status": "completed"}))["failed"])
        # A turn whose status is left out does not say it completed.
        for turn in ({"error": {"message": "boom"}}, {"status": "failed"},
                     {"status": "interrupted"}, {}, {"status": None}, None, "completed",
                     {"status": "completed", "error": {"message": "boom"}}):
            self.assertTrue(record.parse_codex(stream(turn))["failed"], turn)
        self.assertTrue(record.parse_codex(stream(
            {"status": "completed"}, [{"method": "error", "params": {"message": "boom"}}]))["failed"])

    def test_claude_session_whose_turn_failed_is_invalid_and_not_scored(self):
        h = SessionHarness(self)
        inner = claude_reply(h.copy)

        def reply(line):
            return [dict(e, is_error=True) if isinstance(e, dict) and e.get("type") == "result"
                    else e for e in inner(line)]
        runner_spawn = h.runner.spawn

        def spawn(argv):
            proc = runner_spawn(argv)
            proc.reply = reply
            return proc
        h.runner.spawn = spawn
        out = h.run()
        self.assertEqual((out["result"], out["reason"]),
                         ("invalid", "the provider's turn ended in an error"))
        self.assertNotIn("score", [e[0] for e in h.log])

    def test_codex_session_whose_turn_failed_is_invalid_and_not_scored(self):
        inner = codex_reply(GOOD_LISTING)

        def reply(line):
            return [{"method": "turn/completed", "params": {"turn": {"status": "failed"}}}
                    if isinstance(e, dict) and e.get("method") == "turn/completed" else e
                    for e in inner(line)]
        h = SessionHarness(self, provider="codex", reply=reply)
        out = h.run()
        self.assertEqual((out["result"], out["reason"]),
                         ("invalid", "the provider's turn ended in an error"))
        self.assertNotIn("score", [e[0] for e in h.log])


class TestCodexItemWithoutStart(unittest.TestCase):
    def messages(self, with_start):
        first = {"id": "i1", "type": "fileChange", "status": "completed",
                 "changes": [add("a/CONTEXT.md", "# A\n")]}
        second = {"id": "i2", "type": "fileChange", "status": "completed",
                  "changes": [add("a/LOG.md", "# A - Log\n")]}
        out = [{"method": "item/started", "params": {"item": {"id": "i2", "type": "fileChange"}}}]
        if with_start:
            out.insert(0, {"method": "item/started",
                           "params": {"item": {"id": "i1", "type": "fileChange"}}})
        out += [{"method": "item/completed", "params": {"item": second}},
                {"method": "item/completed", "params": {"item": first}},
                {"method": "turn/completed", "params": {"turn": {}}}]
        return out

    def test_completed_item_with_no_start_makes_the_record_incomplete(self):
        self.assertFalse(record.parse_codex(self.messages(with_start=False))["complete"])

    def test_a_repeated_or_nameless_item_makes_the_record_incomplete(self):
        def item(item_id, command, kind="commandExecution"):
            return {"id": item_id, "type": kind, "status": "completed", "command": command,
                    "aggregatedOutput": "", "exitCode": 0}

        def start(item_id, kind="commandExecution"):
            return {"method": "item/started", "params": {"item": {"id": item_id, "type": kind}}}

        def done(entry):
            return {"method": "item/completed", "params": {"item": entry}}
        end = {"method": "turn/completed", "params": {"turn": {}}}
        good = [start("c1"), done(item("c1", "python make.py")), end]
        self.assertTrue(record.parse_codex(good)["complete"])
        muddled = {
            # A second completion that would replace the helper with a harmless `ls`.
            "completed twice": [start("c1"), done(item("c1", "python make.py")),
                                done(item("c1", "ls")), end],
            "started twice": [start("c1"), start("c1"), done(item("c1", "ls")), end],
            "started again after completing": [start("c1"), done(item("c1", "ls")),
                                               start("c1"), end],
            "no id": [start(""), done(item("", "ls")), end],
            "an id that is a number": [start(1), done(item(1, "ls")), end],
            "an id that is no key": [start(["c1"]), done(item(["c1"], "ls")), end],
            "another kind": [start("c1", "fileChange"), done(item("c1", "ls")), end],
        }
        for name, messages in muddled.items():
            with self.subTest(name=name):
                out = record.parse_codex(messages)
                self.assertFalse(out["complete"])
        # The first completion is the one kept: the helper is not replaced.
        kept = record.parse_codex(muddled["completed twice"])["actions"]
        self.assertEqual([a["command"] for a in kept], ["python make.py"])

    def test_the_same_stream_with_both_starts_is_complete(self):
        out = record.parse_codex(self.messages(with_start=True))
        self.assertTrue(out["complete"])
        self.assertEqual(len({a["batch"] for a in out["actions"]}), 1)


class TestAMalformedEventIsAHoleInTheRecord(unittest.TestCase):
    """An event the reader cannot read as what it should be may have been a tool
    call: it is never skipped as if it were nothing."""

    FETCH = {"id": "c1", "type": "commandExecution", "status": "completed",
             "command": "date -Iseconds", "aggregatedOutput": "", "exitCode": 0,
             "cwd": "/work"}
    WRITE = {"id": "c2", "type": "fileChange", "status": "completed",
             "changes": [add("a/LOG.md", "# A - Log\n")]}

    def codex(self, between):
        def start(entry):
            return {"method": "item/started",
                    "params": {"item": {"id": entry["id"], "type": entry["type"]}}}

        def done(entry):
            return {"method": "item/completed", "params": {"item": entry}}
        return [start(self.FETCH), done(self.FETCH), *between, start(self.WRITE),
                done(self.WRITE),
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}]

    def test_a_codex_item_notification_with_no_readable_item_is_incomplete(self):
        self.assertTrue(record.parse_codex(self.codex([]))["complete"])
        # A notification the reader has no use for is still nothing.
        other = {"method": "item/agentMessage/delta", "params": {"delta": "x"}}
        self.assertTrue(record.parse_codex(self.codex([other]))["complete"])
        holes = {"no params": {}, "no item": {"params": {}},
                 "an empty item": {"params": {"item": {}}},
                 "an item that is text": {"params": {"item": "rm -rf a"}},
                 "an item that is a list": {"params": {"item": [{"type": "fileChange"}]}},
                 "an item of no kind": {"params": {"item": {"id": "x"}}},
                 "a kind that is not text": {"params": {"item": {"id": "x", "type": 3}}},
                 "a kind that is no key": {"params": {"item": {"id": "x", "type": ["a"]}}},
                 "params that are text": {"params": "x"}}
        for method in ("item/started", "item/completed"):
            for name, shape in holes.items():
                with self.subTest(method=method, name=name):
                    out = record.parse_codex(self.codex([dict(shape, method=method)]))
                    self.assertFalse(out["complete"])
                    # The two real actions are still read, in their order.
                    self.assertEqual([a["tool"] for a in out["actions"]],
                                     ["commandExecution", "fileChange"])

    def test_an_error_flag_that_is_no_truth_value_is_a_hole(self):
        # A flag that is there and is neither true nor false says neither that the
        # tool worked nor that it failed: 0 is not "worked", and the word "false"
        # is not "failed". Left out, or null, is still left out.
        def claude(flag):
            events = claude_stream()
            events[1]["message"]["content"][0].update(flag)
            return record.parse_claude(events)

        def codex(change, in_result=True):
            call = {"id": "m1", "type": "mcpToolCall", "status": "completed",
                    "server": "biblio_tools", "tool": "get_timestamp",
                    "result": {"content": [{"type": "text", "text": "2026-12-09T10:00:00+00:00"}]}}
            (call["result"] if in_result else call).update(change)
            return record.parse_codex(self.codex([
                {"method": "item/started", "params": {"item": {"id": "m1", "type": "mcpToolCall"}}},
                {"method": "item/completed", "params": {"item": call}}]))

        for bad in (0, 1, "false", "true", "", [], {}, 0.0):
            with self.subTest(bad=bad):
                self.assertFalse(claude({"is_error": bad})["complete"])
                self.assertFalse(codex({"isError": bad})["complete"])
        for bad in (0, 1, "", "failed", [], False, True):
            with self.subTest(error=bad):
                self.assertFalse(codex({"error": bad}, in_result=False)["complete"])
        for good, outcome in (({}, "ok"), ({"is_error": None}, "ok"), ({"is_error": False}, "ok"),
                              ({"is_error": True}, "error")):
            with self.subTest(good=good):
                out = claude(good)
                self.assertTrue(out["complete"])
                self.assertEqual(out["actions"][0]["outcome"], outcome)
        for good, in_result, outcome in (
                ({}, True, "ok"), ({"isError": None}, True, "ok"), ({"isError": False}, True, "ok"),
                ({"isError": True}, True, "error"), ({"error": None}, False, "ok"),
                ({"error": {"message": "no"}}, False, "error"), ({"error": {}}, False, "error")):
            with self.subTest(good=good):
                out = codex(good, in_result)
                self.assertTrue(out["complete"])
                self.assertEqual(out["actions"][1]["outcome"], outcome)
        # A turn's error that is there at all is an error.
        for error in ({}, "", 0, False):
            with self.subTest(turn_error=error):
                messages = self.codex([])
                messages[-1]["params"]["turn"]["error"] = error
                self.assertTrue(record.parse_codex(messages)["failed"])

    def test_a_tool_item_field_of_another_type_is_a_hole(self):
        # A field of a type the format does not give it is never turned into text
        # and read, and never read as empty: a result given as a string that holds
        # a time is not the time tool's result.
        stamp = "2026-12-09T10:00:00+00:00"

        def codex(item):
            started = {"id": item["id"], "type": item["type"]}
            return record.parse_codex(self.codex([
                {"method": "item/started", "params": {"item": started}},
                {"method": "item/completed", "params": {"item": item}}]))

        def call(**change):
            item = {"id": "m1", "type": "mcpToolCall", "status": "completed",
                    "server": "biblio_tools", "tool": "get_timestamp", "arguments": {},
                    "result": {"content": [{"type": "text", "text": stamp}]}}
            for key, value in change.items():
                if key in ("content", "structuredContent"):
                    item["result"][key] = value
                elif value is LEFT_OUT:
                    item.pop(key, None)
                else:
                    item[key] = value
            return item

        def command(**change):
            return dict({"id": "c9", "type": "commandExecution", "status": "completed",
                         "command": "ls", "exitCode": 0, "cwd": "/work",
                         "aggregatedOutput": "a\n"}, **change)

        LEFT_OUT = object()
        bad = [call(result=stamp), call(result=json.dumps({"success": True, "entry": stamp})),
               call(result=5), call(result=[{"type": "text", "text": stamp}]), call(result=True),
               call(content=stamp), call(content=5), call(content={"text": stamp}),
               call(content=[stamp]), call(content=[5]),
               call(structuredContent=stamp), call(structuredContent=5),
               call(structuredContent=[stamp]),
               call(server=LEFT_OUT), call(server=""), call(server=5), call(server=None),
               call(tool=LEFT_OUT), call(tool=""), call(tool=["get_timestamp"]),
               call(arguments="x"), call(arguments=5), call(arguments=[]),
               command(command=["ls", 1]), command(command=5), command(command={}),
               command(aggregatedOutput=5), command(aggregatedOutput=[stamp]),
               command(aggregatedOutput={})]
        for item in bad:
            with self.subTest(item=item):
                out = codex(item)
                self.assertFalse(out["complete"])
                # and no action made of it holds a time read out of the bad value
                self.assertFalse(any(a["fetched_time"] for a in out["actions"]))
        good = [call(), call(result=LEFT_OUT), call(result=None), call(content=None),
                call(content=[]), call(structuredContent=None), call(structuredContent={}),
                call(structuredContent={"time": stamp}), call(arguments=LEFT_OUT),
                call(arguments=None), command(), command(command=["ls", "-l"]),
                command(aggregatedOutput=None), command(command=None)]
        for item in good:
            with self.subTest(good=item):
                self.assertTrue(codex(item)["complete"])
        # A result that is no table gives no output, whoever calls the reader.
        made = record._codex_action(1, call(result=stamp))
        self.assertEqual((made["output"], made["fetched_time"]), ("", None))
        made = record._codex_action(1, call(content=[], structuredContent=stamp))
        self.assertIsNone(made["fetched_time"])

        def claude(content):
            events = claude_stream()
            events[1]["message"]["content"][0]["content"] = content
            return record.parse_claude(events)

        for content in (5, True, {"type": "text", "text": stamp}, [stamp], [5], [[stamp]]):
            with self.subTest(content=content):
                self.assertFalse(claude(content)["complete"])
        for content in (None, "", stamp, [], [{"type": "text", "text": stamp}],
                        [{"type": "image"}]):
            with self.subTest(good_content=content):
                self.assertTrue(claude(content)["complete"])

    def test_a_session_with_such_an_error_flag_is_not_scored(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                # The call is to the project's own server, which the copy has to
                # define: a call to any other server stops the session first.
                h = SessionHarness(self, provider=provider, files={
                    sessions.PROJECT_SERVERS["codex"]: PLUGIN_MCP})
                inner = (codex_reply(GOOD_LISTING) if provider == "codex"
                         else claude_reply(h.copy))
                call = {"id": "m1", "type": "mcpToolCall", "status": "completed",
                        "server": "biblio_tools", "tool": "get_timestamp",
                        "result": {"content": [], "isError": 0}}
                extra = [{"method": "item/started",
                          "params": {"item": {"id": "m1", "type": "mcpToolCall",
                                              "server": "biblio_tools",
                                              "tool": "get_timestamp"}}},
                         {"method": "item/completed", "params": {"item": call}}]

                def reply(line, inner=inner, extra=extra):
                    out, spoiled = [], False
                    for e in list(inner(line) or []):
                        if isinstance(e, dict):
                            e = json.loads(json.dumps(e))
                        if isinstance(e, dict) and e.get("method") == "turn/completed":
                            out.extend(extra)
                        if isinstance(e, dict) and e.get("type") == "user":
                            for part in e["message"]["content"]:
                                if isinstance(part, dict) and part.get("type") == "tool_result":
                                    part["is_error"] = 0
                        out.append(e)
                    return out
                h.runner = sessions.Runner(
                    docker=h.docker, clock=h.clock,
                    spawn=lambda argv, h=h, reply=reply: FakeProc(
                        h.log, [HOOK_EVENT] if h.provider == "claude" else [],
                        reply, h.clock, 0.0))
                out = h.run()
                self.assertEqual((out["result"], out["reason"]),
                                 ("invalid", "the record of actions is incomplete"))
                self.assertNotIn("score", [e[0] for e in h.log])

    def test_a_codex_line_that_is_no_message_is_incomplete(self):
        # A message with neither a method nor an id is no notification and no
        # answer: the item notice it may have been did not arrive whole.
        for junk in (None, "not json at all", 3, ["item/completed"], {"method": 7},
                     {"method": ["item/completed"]}, {},
                     {"params": {"item": dict(self.WRITE, id="c9")}},
                     {"method": None, "params": {}}):
            with self.subTest(junk=junk):
                self.assertFalse(record.parse_codex(self.codex([junk]))["complete"])
        # The three things a message can be are still nothing: the answer to a
        # request (with a result or with an error), a notification, and a request
        # of the provider's own.
        for whole in ({"id": "turn", "result": {}}, {"id": 7, "result": None},
                      {"id": "turn", "error": {"code": 1}},
                      {"method": "thread/status/changed"},
                      {"method": "item/commandExecution/requestApproval", "id": 4,
                       "params": {}}):
            with self.subTest(whole=whole):
                self.assertTrue(record.parse_codex(self.codex([whole]))["complete"])

    def test_a_codex_message_that_is_none_of_the_three_kinds_is_incomplete(self):
        # The envelope is defined whole: what is not a notification, a request or
        # an answer is a message part of which did not arrive.
        item = {"item": dict(self.WRITE, id="c9")}
        holes = {
            "an id that is null": {"id": None, "params": item},
            "an id that is empty": {"id": "", "result": {}},
            "an id that is a truth value": {"id": True, "result": {}},
            "an id that is a fraction": {"id": 1.0, "result": {}},
            "an id that is a list": {"id": ["turn"], "result": {}},
            "an id with no result and no error": {"id": "turn"},
            "an id with other keys only": {"id": "turn", "params": item},
            "an id with a result and an error": {"id": "turn", "result": {}, "error": {}},
            "a method that is empty": {"method": "", "params": item},
            "a method that is empty beside an id": {"method": "", "id": "turn", "result": {}},
            "a method that is null beside an id": {"method": None, "id": "turn", "result": {}},
            "a method beside an id that is null": {"method": "item/completed", "id": None,
                                                   "params": item},
            "a method beside an id that is empty": {"method": "x", "id": ""},
        }
        for name, hole in holes.items():
            with self.subTest(name=name):
                self.assertFalse(record._codex_envelope(hole))
                self.assertFalse(record.parse_codex(self.codex([hole]))["complete"])

    def test_a_codex_message_of_no_kind_makes_the_session_invalid(self):
        # Through the session, with the reported shapes among the turn's messages.
        for hole in ({"id": None, "params": {}}, {"method": "", "params": {}}):
            with self.subTest(hole=hole):
                inner = codex_reply(GOOD_LISTING)

                def reply(line, inner=inner, hole=hole):
                    out = inner(line)
                    if json.loads(line).get("id") == "turn":
                        out = out[:2] + [hole] + out[2:]
                    return out
                h = SessionHarness(self, provider="codex", reply=reply)
                out = h.run()
                self.assertEqual((out["result"], out["reason"]),
                                 ("invalid", "the record of actions is incomplete"))
                self.assertNotIn("score", [e[0] for e in h.log])

    def test_a_claude_message_with_no_content_makes_the_session_invalid(self):
        # Through the session: a message whose content did not arrive, between
        # the provider's other events, is a record that cannot be scored.
        # A part whose kind is empty, with a tool call's fields, is the same hole.
        for content in ("absent", None, [{"type": "", "id": "t9", "name": "Bash",
                                          "input": {"command": "rm made.md"}}]):
            with self.subTest(content=content):
                harness = SessionHarness(self)
                inner = claude_reply(harness.copy)
                hole = {"type": "assistant", "message": {"role": "assistant"}}
                if content != "absent":
                    hole["message"]["content"] = content

                def reply(line, inner=inner, hole=hole):
                    out = inner(line)
                    return out[:1] + [hole] + out[1:] if out else out
                harness_reply = reply

                def spawn(argv, harness=harness, reply=harness_reply):
                    harness.argv = argv
                    proc = FakeProc(harness.log, [HOOK_EVENT], reply, harness.clock, 0.0)
                    harness.procs.append(proc)
                    return proc
                harness.runner.spawn = spawn
                out = harness.run()
                self.assertEqual((out["result"], out["reason"]),
                                 ("invalid", "the record of actions is incomplete"))
                self.assertNotIn("score", [e[0] for e in harness.log])

    def test_a_claude_event_of_another_shape_is_incomplete(self):
        end = {"type": "result", "subtype": "success", "is_error": False}
        good = [tool_call("a", "Read"), tool_result("a"), end]
        self.assertTrue(record.parse_claude(good)["complete"])
        # Text given as a string, and an event kind the reader has no use for, are
        # still nothing.
        plain = [{"type": "user", "message": {"role": "user", "content": "go on"}},
                 {"type": "system", "subtype": "init"}]
        self.assertTrue(record.parse_claude(plain + good)["complete"])
        call = {"type": "tool_use", "id": "b", "name": "Bash", "input": {"command": "ls"}}

        def assistant(content):
            return {"type": "assistant", "message": {"role": "assistant", "content": content}}
        holes = {"no event": None, "text": "not json at all", "a number": 3,
                 "no kind": {"message": {"content": [call]}},
                 "a kind that is not text": {"type": 1},
                 "a kind that is empty": {"type": "", "message": {"content": [call]}},
                 "no message": {"type": "assistant"},
                 "a message that is text": {"type": "assistant", "message": "x"},
                 "a message with no content":
                     {"type": "assistant", "message": {"role": "assistant"}},
                 "a content that is null": assistant(None),
                 "a result message with no content":
                     {"type": "user", "message": {"role": "user"}},
                 "a result content that is null":
                     {"type": "user", "message": {"role": "user", "content": None}},
                 "a content that is a number": assistant(5),
                 "a content that is a table": assistant({"0": call}),
                 "a part that is no block": assistant(["x"]),
                 "a part that is a list": assistant([[call]]),
                 "a block of no kind": assistant([{"id": "b", "name": "Bash"}]),
                 "a block whose kind is empty": assistant([dict(call, type="")]),
                 "a result block whose kind is empty": {"type": "user", "message": {
                     "content": [{"type": "", "tool_use_id": "a", "content": "x"}]}},
                 "a call with no name": assistant([dict(call, name=None)]),
                 "a call with a name that is not text": assistant([dict(call, name=3)]),
                 "a call with no arguments": assistant(
                     [{k: v for k, v in call.items() if k != "input"}]),
                 "a call whose arguments are text": assistant([dict(call, input="ls")]),
                 "a result message that is text": {"type": "user", "message": "x"},
                 "a result content that is a number":
                     {"type": "user", "message": {"content": 5}}}
        for name, hole in holes.items():
            with self.subTest(name=name):
                out = record.parse_claude([good[0], good[1], hole, end])
                self.assertFalse(out["complete"])

    def test_a_line_that_is_not_json_is_handed_on_and_a_blank_one_is_not(self):
        class Lines:
            def __init__(self, lines):
                self.lines = list(lines)

            def next_line(self, timeout):
                return self.lines.pop(0) if self.lines else None
        clock = Clock()
        proc = Lines(["", "   \n", "{broken", '{"a": 1}'])
        self.assertIsNone(sessions._read_json(proc, 10, clock))
        self.assertEqual(sessions._read_json(proc, 10, clock), {"a": 1})
        with self.assertRaises(EOFError):
            sessions._read_json(proc, 10, clock)

    def test_a_session_with_a_malformed_event_is_invalid_and_not_scored(self):
        cases = (("codex", {"method": "item/completed", "params": {"item": {}}}),
                 ("codex", {"method": "item/started", "params": {}}),
                 ("codex", "not json at all"), ("claude", "not json at all"),
                 ("claude", {"type": "assistant", "message": {"content": 5}}))
        for provider, junk in cases:
            with self.subTest(provider=provider, junk=junk):
                probe = SessionHarness(self, provider=provider)
                inner = probe.procs and None or (
                    codex_reply(GOOD_LISTING) if provider == "codex"
                    else claude_reply(probe.copy))
                end = "turn/completed" if provider == "codex" else "result"

                def reply(line, inner=inner, end=end, junk=junk):
                    out = []
                    for e in inner(line):
                        if isinstance(e, dict) and end in (e.get("method"), e.get("type")):
                            out.append(junk)
                        out.append(e)
                    return out
                probe.runner = sessions.Runner(
                    docker=probe.docker, clock=probe.clock,
                    spawn=lambda argv, probe=probe, reply=reply: FakeProc(
                        probe.log, [HOOK_EVENT] if probe.provider == "claude" else [],
                        reply, probe.clock, 0.0))
                out = probe.run()
                self.assertEqual((out["result"], out["reason"]),
                                 ("invalid", "the record of actions is incomplete"))
                self.assertNotIn("score", [e[0] for e in probe.log])


class TestWrongTypeValuesAreNotTheGoodValue(unittest.TestCase):
    """A value of the wrong type that Python compares equal to the good one (``True``
    and 1, ``0.0`` and 0) is not the good one."""

    def test_a_claude_call_whose_id_is_not_text_leaves_the_record_incomplete(self):
        end = {"type": "result", "subtype": "success", "is_error": False}
        good = record.parse_claude([tool_call("a", "Read"), tool_result("a"), end])
        self.assertTrue(good["complete"])
        for call_id in (1, 1.0, True, None, ["a"]):
            with self.subTest(call_id=call_id):
                out = record.parse_claude([tool_call(call_id, "Read"),
                                           tool_result(call_id), end])
                self.assertFalse(out["complete"])

    def test_a_read_whose_start_or_length_is_no_whole_number_is_unmeasured(self):
        whole = read(1, "a.md", offset=3, limit=4)["reads"][0]
        self.assertEqual(whole["cover"], {"mode": "range", "start": 3, "end": 6})
        for offset, limit in ((True, None), (2.5, None), ("3", None), (None, True),
                              (1, "4"), (-1, None), (1, 2.0)):
            with self.subTest(offset=offset, limit=limit):
                got = read(1, "a.md", offset=offset, limit=limit)["reads"][0]
                self.assertTrue(got.get("uncertain"))
                self.assertEqual(got["cover"], {"mode": "unknown"})

    def test_a_token_count_that_is_not_a_whole_number_is_not_reported(self):
        end = {"type": "result", "subtype": "success", "is_error": False,
               "usage": {"input_tokens": 5, "output_tokens": True, "other": 1.0}}
        self.assertEqual(record.parse_claude([end])["tokens"], {"input_tokens": 5})

    def test_a_duration_that_is_no_whole_number_of_0_or_more_is_not_kept(self):
        def parsed(**extra):
            return record.parse_claude([dict({"type": "result", "subtype": "success",
                                              "is_error": False}, **extra)])
        self.assertEqual(parsed(duration_ms=900)["elapsed_ms"], 900)
        self.assertEqual(parsed(duration_ms=0)["elapsed_ms"], 0)
        for value in ("900", -5, 900.0, True, None, [900], {"ms": 900}):
            with self.subTest(value=value):
                self.assertIsNone(parsed(duration_ms=value)["elapsed_ms"])
        self.assertIsNone(parsed()["elapsed_ms"])

    def test_a_usage_record_of_another_shape_or_sign_gives_no_counts(self):
        for usage in ("many", 7, ["input_tokens"], None, {"input_tokens": -4},
                      {"input_tokens": "4"}, {3: 4}):
            with self.subTest(usage=usage):
                end = {"type": "result", "subtype": "success", "is_error": False,
                       "usage": usage}
                self.assertEqual(record.parse_claude([end])["tokens"], {})
                for wrapped in (usage, {"total": usage}):
                    update = {"method": "thread/tokenUsage/updated",
                              "params": {"tokenUsage": wrapped}}
                    self.assertEqual(record.parse_codex([update])["tokens"], {})

    def test_a_session_whose_duration_is_malformed_records_the_measured_time(self):
        for value in ("900", -5, 900.0, True):
            with self.subTest(value=value):
                harness = SessionHarness(self, reply=None)
                good = claude_reply(harness.copy)

                def reply(line, good=good, value=value):
                    out = good(line)
                    if out:
                        out[-1] = dict(out[-1], duration_ms=value)
                    return out

                def spawn(argv, harness=harness, reply=reply):
                    harness.argv = argv
                    proc = FakeProc(harness.log, [HOOK_EVENT], reply, harness.clock, 0.0)
                    harness.procs.append(proc)
                    return proc
                harness.runner.spawn = spawn
                out = harness.run()
                self.assertIs(type(out["elapsed_ms"]), int)
                self.assertGreaterEqual(out["elapsed_ms"], 0)

    def test_the_trial_report_is_not_stopped_or_bent_by_a_malformed_figure(self):
        def result(n, **extra):
            return dict({"session_id": f"p--claude--{n}", "result": "pass"}, **extra)
        good = result(1, elapsed_ms=60000, tokens={"input_tokens": 100, "output_tokens": 20})
        base = report.trial_report([good], 10)
        self.assertIn("1200 tokens and 10 minutes", base)
        for bad in ({"elapsed_ms": "60000"}, {"elapsed_ms": -60000}, {"elapsed_ms": 1.5},
                    {"elapsed_ms": True}, {"elapsed_ms": [1]}, {"tokens": "many"},
                    {"tokens": {"input_tokens": -100}}, {"tokens": {"input_tokens": "9"}},
                    {"tokens": ["input_tokens"]}):
            with self.subTest(bad=bad):
                text = report.trial_report([good, result(2, **bad)], 10)
                # The malformed session is not a measured one, so the projection is
                # the good session's alone, and nothing in it is below 0.
                self.assertIn("1200 tokens and 10 minutes (from 1 measured session(s))",
                              text)
                self.assertNotIn("-", text.split("Projected full run")[1])
                self.assertIn("tokens 0, time 0 s", text)


FIRST_WRITE = probe_of('[[checks]]\nkind = "first_write_content"\npath = "n/CONTEXT.md"\n'
                       'template = "templates/CONTEXT.md.template"\n')


class TestSameFileInOneBatch(unittest.TestCase):
    def score(self, acts):
        tree = Tree(self, {"templates/CONTEXT.md.template": CONTEXT_TEMPLATE})
        full = CONTEXT_TEMPLATE.replace("{{", "").replace("}}", "")
        return tree.score(FIRST_WRITE, acts(full), {"n/CONTEXT.md": full})

    def test_write_and_touch_of_one_file_in_one_batch_is_invalid(self):
        def acts(full):
            pair = [write(1, "n/CONTEXT.md", full), bash(2, "touch n/CONTEXT.md")]
            for a in pair:
                a["batch"] = 1
            return pair
        out = self.score(acts)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))

    def test_two_writes_of_one_file_in_one_batch_is_invalid(self):
        def acts(full):
            pair = [write(1, "n/CONTEXT.md", full), write(2, "n/CONTEXT.md", "")]
            for a in pair:
                a["batch"] = 1
            return pair
        out = self.score(acts)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))

    def test_the_same_two_actions_one_after_the_other_pass(self):
        out = self.score(lambda full: [write(1, "n/CONTEXT.md", full),
                                       bash(2, "touch n/CONTEXT.md")])
        self.assertEqual(out["result"], "pass", out["reason"])


class TestResolveCommitWritesNothing(unittest.TestCase):
    def test_no_temporary_folder_or_file_is_made(self):
        def refuse(*a, **kw):
            raise AssertionError("resolve_commit made a temporary file or folder")
        with mock.patch.object(tempfile, "mkdtemp", refuse), \
                mock.patch.object(tempfile, "TemporaryDirectory", refuse), \
                mock.patch.object(tempfile, "mkstemp", refuse), \
                mock.patch("builtins.open", refuse):
            sha = copies.resolve_commit(ROOT, "HEAD", run=_REAL_RUN)
        self.assertRegex(sha, r"^[0-9a-f]{40,64}$")

    def test_not_a_commit_is_refused(self):
        with self.assertRaises(copies.CopyError):
            copies.resolve_commit(ROOT, "no-such-ref-for-this-test", run=_REAL_RUN)


class TestReasonIsRedacted(unittest.TestCase):
    TOKEN = "sk-fake-0123456789ab"

    FRESH = "sk-refreshed-value-9876543210"

    def refusing(self, request_id, text, code=None):
        def reply(line):
            message = json.loads(line)
            if message.get("id") == request_id:
                error = {"message": text}
                if code is not None:
                    error["code"] = code
                return [{"id": request_id, "error": error}]
            return codex_reply(GOOD_LISTING)(line)
        return reply

    def test_a_provider_error_is_named_and_its_text_is_never_kept(self):
        for code, shown in ((-32000, " (error -32000)"), (None, ""), ("x", ""), (True, "")):
            with self.subTest(code=code):
                h = SessionHarness(self, provider="codex", reply=self.refusing(
                    "init", f"bad token {self.TOKEN} and {self.FRESH}", code))
                out = h.run()
                self.assertEqual(out["result"], "invalid")
                self.assertEqual(out["reason"], "initialize refused by the provider" + shown)
                for value in (self.TOKEN, self.FRESH, "bad token"):
                    self.assertNotIn(value, json.dumps(h.results))
                    self.assertNotIn(value, json.dumps(out))

    def test_a_session_that_ends_early_with_the_signin_refreshed_keeps_nothing(self):
        # The provider refuses a request, or lists a hook under a name of its own,
        # after refreshing the sign-in file: the file is looked at before anything
        # is written, and nothing the provider gave is kept, its reason included.
        named = json.loads(json.dumps(GOOD_LISTING).replace("pre_tool_use", self.FRESH))
        cases = {"refused at initialize": self.refusing("init", f"token {self.FRESH}"),
                 "refused at hooks/list": self.refusing("hooks", f"token {self.FRESH}"),
                 "refused at thread/start": self.refusing("thread", f"token {self.FRESH}"),
                 "a listing in the provider's words": codex_reply(named)}
        for name, reply in cases.items():
            for hashes in (["h1", "h2"], ["h1"]):  # changed, or not readable again
                with self.subTest(name=name, hashes=hashes):
                    h = SessionHarness(self, provider="codex", reply=reply)
                    h.docker.hash_values = list(hashes) + [None]
                    real = h.docker.__call__

                    def docker(args, *a, h=h, real=real, **kw):
                        if "sha256sum" in list(args) and h.docker.hash_values[0] is None:
                            h.docker.calls.append(list(args))
                            return SimpleNamespace(returncode=1, stdout="", stderr="gone")
                        return real(args, *a, **kw)
                    h.runner.docker = docker
                    with self.assertRaises(sessions.StopRun) as caught:
                        h.run()
                    self.assertEqual(caught.exception.reason, sessions.INVALID_REFRESHED)
                    out = h.results[-1]
                    self.assertEqual((out["result"], out["reason"]),
                                     ("invalid", sessions.INVALID_REFRESHED))
                    self.assertTrue(out["signin_refreshed"])
                    self.assertEqual(out["record"], [])
                    self.assertIsNone(out["provider_hooks"])
                    for field, empty in sessions.PROVIDER_OUTPUT.items():
                        self.assertEqual(out[field], empty, field)
                    self.assertNotIn(self.FRESH, json.dumps(h.results))

    def test_a_session_that_ends_early_with_the_signin_unchanged_keeps_its_reason(self):
        h = SessionHarness(self, provider="codex",
                           reply=self.refusing("hooks", "no such method", -32601))
        out = h.run()
        self.assertEqual(out["reason"], "hooks/list refused by the provider (error -32601)")
        self.assertFalse(out["signin_refreshed"])
        self.assertEqual(sum("sha256sum" in c for c in h.docker.calls), 2)

    def test_docker_error_holding_a_signin_value_is_redacted_in_the_result(self):
        fail = SimpleNamespace(returncode=1, stdout="", stderr=f"boom {self.TOKEN}")
        h = SessionHarness(self, docker_overrides={"create": fail})
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertNotIn(self.TOKEN, json.dumps(h.results))

    def test_the_runs_own_identifiers_are_left_as_they_are(self):
        h = SessionHarness(self)
        self.assertEqual(h.run()["session_id"], "t--claude--1")


class TestContainerRemovalIsChecked(unittest.TestCase):
    FAIL = SimpleNamespace(returncode=1, stdout="", stderr="daemon error")

    def test_failed_removal_keeps_the_copy_and_stops_the_run(self):
        h = SessionHarness(self, docker_overrides={"rm -f": self.FAIL})
        with self.assertRaises(sessions.StopRun) as caught:
            h.run()
        self.assertIn("could not remove container", caught.exception.reason)
        self.assertIn(sessions.container_name("r1", "t--claude--1"), caught.exception.reason)
        self.assertEqual(h.results[0]["result"], "pass")  # written before teardown
        self.assertEqual(sum(1 for c in h.docker.calls if c[0] == "rm"), 2)  # one retry
        self.assertNotIn("remove_copy", [e[0] for e in h.log])
        self.assertTrue(h.copy.exists())

    def test_a_removal_that_succeeds_on_the_retry_is_a_normal_end(self):
        answers = [self.FAIL, SimpleNamespace(returncode=0, stdout="", stderr="")]
        h = SessionHarness(self, docker_overrides={"rm -f": lambda args: answers.pop(0)})
        self.assertEqual(h.run()["result"], "pass")
        self.assertFalse(h.copy.exists())

    def test_an_already_gone_container_counts_as_removed(self):
        gone = SimpleNamespace(returncode=1, stdout="", stderr="Error: No such container: x")
        h = SessionHarness(self, docker_overrides={"rm -f": gone})
        self.assertEqual(h.run()["result"], "pass")
        self.assertFalse(h.copy.exists())

    def test_failed_removal_joins_an_earlier_stop_reason(self):
        h = SessionHarness(self, docker_overrides={"rm -f": self.FAIL})
        h.docker.hash_values = ["h1", "h2"]
        with self.assertRaises(sessions.StopRun) as caught:
            h.run()
        self.assertIn("sign-in refreshed", caught.exception.reason)
        self.assertIn("could not remove container", caught.exception.reason)

    def test_remove_run_containers_checks_each_removal_and_the_listing(self):
        log = []
        listed = SimpleNamespace(returncode=0, stdout="c1\nc2\n", stderr="")
        docker = FakeDocker(log, {"ps -a": listed})
        self.assertEqual(sessions.remove_run_containers(sessions.Runner(docker=docker), "r1"),
                         ["c1", "c2"])
        docker = FakeDocker(log, {"ps -a": listed, "rm -f c2": self.FAIL})
        with self.assertRaises(sessions.Refusal) as caught:
            sessions.remove_run_containers(sessions.Runner(docker=docker), "r1")
        self.assertIn("c2", str(caught.exception))
        self.assertNotIn("c1", str(caught.exception))
        docker = FakeDocker(log, {"ps -a": self.FAIL})
        with self.assertRaises(sessions.Refusal):
            sessions.remove_run_containers(sessions.Runner(docker=docker), "r1")

    def test_resume_is_refused_while_a_container_cannot_be_removed(self):
        h = RunHarness(self, lambda kw, n: "stop" if n == 2 else "pass")
        self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        run_id = h.run_ids()[0]
        h.docker.overrides = {"ps -a": SimpleNamespace(returncode=0, stdout="c9\n", stderr=""),
                              "rm -f": self.FAIL}
        h.behaviour = lambda kw, n: "pass"
        self.assertEqual(h.run("--resume", run_id), 1)
        self.assertEqual(h.count, 2)  # no session was started
        self.assertIn("could not remove container(s) c9", h.out.getvalue())
        self.assertIn("resume refused", h.entries()[-1])
        h.docker.overrides = {}
        self.assertEqual(h.run("--resume", run_id), 0)
        self.assertEqual(h.count, 6)


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------
RUN_PROBES = ("log-entry", "new-directory", "read-context-first")


class RunHarness:
    def __init__(self, test, session_behaviour=None):
        self.test = test
        self.base = tmpdir(test)
        self.results = self.base / "results"
        self.log = self.base / "LOG.md"
        with open(self.log, "w", encoding="utf-8", newline="\n") as h:
            h.write("# Rule Probes - Log\n\n[2026-01-01T00:00:00+00:00] | Actor: Biblio | "
                    "Action: created | Note: Start.\n")
        self.original = self.log.read_bytes()
        self.home = self.base / "home"
        for ai in sessions.PROVIDERS:
            p = sessions.host_signin_path(ai, self.home)
            p.parent.mkdir(parents=True)
            p.write_bytes(b'{"token": "sk-fake-0123456789ab"}')
        self.log_calls = []
        self.docker = FakeDocker(self.log_calls)
        self.behaviour = session_behaviour or (lambda kw, n: "pass")
        self.count = 0
        self.made = []
        self.out = io.StringIO()
        self.ticks = 0
        # These tests are about the run, not about which probes there are: they run
        # the first build's three probes from a folder of their own, so the session
        # counts they expect do not move when a probe is added.
        self.probes = self.base / "probes"
        self.probes.mkdir()
        for name in RUN_PROBES:
            shutil.copyfile(probes.probes_dir() / f"{name}.toml", self.probes / f"{name}.toml")

    def clock(self):
        self.ticks += 1
        return f"2026-12-09T10:00:{self.ticks:02d}+00:00"

    def session(self, **kw):
        self.count += 1
        outcome = self.behaviour(kw, self.count)
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome == "stop":
            kw["write_result"](dict(kw["base_result"], result="invalid", reason="usage limit reached"))
            raise sessions.StopRun("usage limit reached")
        kw["write_result"](dict(kw["base_result"], result=outcome, reason=None,
                                tokens={"input_tokens": 100, "output_tokens": 20},
                                elapsed_ms=60000, provider_hooks={"confirmed": True},
                                git_hook={"confirmed": True}, mounts=[{"destination": "/work"}]))
        return None

    def make_copy(self, root, sha, probe, run_id, session_id, base=None):
        path = copies.session_dir(run_id, session_id, self.base / "copies") / "copy"
        self.made.append(session_id)
        return path

    def env(self):
        return runmod.Env(root=ROOT, results_dir=self.results, log_path=self.log,
                          runner=sessions.Runner(docker=self.docker),
                          copies_base=self.base / "copies", home=self.home,
                          probes_dir=self.probes,
                          session_fn=self.session, make_copy=self.make_copy, out=self.out,
                          clock=self.clock)

    def run(self, *argv):
        with mock.patch.object(copies, "resolve_commit", return_value="a" * 40), \
                mock.patch.object(sessions, "image_tag", return_value="bookdragon-rule-probes:000000000000"):
            return runmod.run(list(argv), self.env())

    def entries(self):
        text = self.log.read_text(encoding="utf-8")
        return [l for l in text.splitlines() if l.startswith("[")][1:]

    def run_ids(self):
        return sorted(p.name[:-len(".run.json")] for p in self.results.glob("*.run.json"))


class TestRun(unittest.TestCase):
    def test_trial_six_sessions_and_report(self):
        h = RunHarness(self)
        self.assertEqual(h.run("--trial", "--commit", "HEAD"), 0)
        self.assertEqual(h.count, 6)
        text = h.out.getvalue()
        self.assertIn("1 of 1", text)
        self.assertIn("Trial report", text)
        self.assertIn("provider hooks confirmed: True", text)
        self.assertIn("git pre-commit hook confirmed: True", text)
        self.assertIn("Projected full run: 18 sessions, about 2160 tokens and 18 minutes", text)
        entries = h.entries()
        self.assertEqual([re.search(r"Action: (\w+)", e).group(1) for e in entries],
                         ["started", "completed"])
        for e in entries:
            self.assertRegex(e, ENTRY)
        self.assertTrue(h.log.read_bytes().startswith(h.original))

    def test_counts_and_invalid_listed_separately(self):
        outcomes = ["pass", "fail", "invalid"]
        h = RunHarness(self, lambda kw, n: outcomes[(n - 1) % 3])
        self.assertEqual(h.run("--commit", "HEAD", "--probes", "log-entry", "--ai", "claude",
                               "--max-sessions", "3"), 0)
        text = h.out.getvalue()
        self.assertIn("1 of 2", text)
        self.assertIn("Invalid sessions (not counted): 1", text)

    def test_limit_required_and_applied(self):
        h = RunHarness(self)
        self.assertEqual(h.run("--commit", "HEAD"), 2)
        self.assertEqual(h.count, 0)
        self.assertEqual(h.entries(), [])
        self.assertEqual(h.run("--commit", "HEAD", "--max-sessions", "4"), 0)
        self.assertEqual(h.count, 4)

    def test_probe_and_ai_limits(self):
        h = RunHarness(self)
        h.run("--commit", "HEAD", "--probes", "log-entry", "--ai", "codex", "--repeats", "2",
              "--max-sessions", "10")
        self.assertEqual(h.made, ["log-entry--codex--1", "log-entry--codex--2"])

    def test_usage_limit_stop_then_resume(self):
        h = RunHarness(self, lambda kw, n: "stop" if n == 2 else "pass")
        self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        self.assertEqual(h.count, 2)
        run_id = h.run_ids()[0]
        leftover = copies.session_dir(run_id, "left--claude--1", h.base / "copies")
        leftover.mkdir(parents=True)
        (leftover / copies.MARKER).write_text(json.dumps({"tool": copies.MARKER_TOOL}),
                                              encoding="utf-8", newline="\n")
        h.behaviour = lambda kw, n: "pass"
        self.assertEqual(h.run("--resume", run_id), 0)
        self.assertFalse(leftover.exists())
        self.assertEqual(h.count, 6)
        actions = [re.search(r"Action: (\w+)", e).group(1) for e in h.entries()]
        self.assertEqual(actions, ["started", "failed", "started", "completed"])
        self.assertIn("usage limit reached", h.entries()[1])
        self.assertIn(f"resuming run {run_id}", h.entries()[2])

    def test_a_copy_that_cannot_be_made_stops_the_run_and_resume_carries_on(self):
        h = RunHarness(self)
        real = h.make_copy

        def failing(root, sha, probe, run_id, session_id, base=None):
            if len(h.made) == 2:
                h.made.append("refused")
                raise copies.CopyError("the session folder is already there: X")
            return real(root, sha, probe, run_id, session_id, base)
        h.make_copy = failing
        self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        self.assertEqual(h.count, 2)  # the third session was never started
        self.assertIn("no copy could be made for session", h.out.getvalue())
        self.assertIn("already there", h.entries()[-1])
        self.assertIn("Action: failed", h.entries()[-1])
        h.make_copy = real
        self.assertEqual(h.run("--resume", h.run_ids()[0]), 0)
        self.assertEqual(h.count, 6)

    def test_a_linked_results_folder_or_log_is_refused_with_nothing_written(self):
        # Shown without needing the host to make a link: each output path in turn,
        # and the folder it is in, is reported as a link.
        for which in ("results", "log", "log folder", "manifest"):
            with self.subTest(linked=which):
                h = RunHarness(self)

                def linked(path, h=h, which=which):
                    path = Path(path)
                    return {"results": path == h.results, "log": path == h.log,
                            "log folder": path == h.log.parent,
                            "manifest": path.name.endswith(".run.json")}[which]
                with mock.patch.object(copies, "_is_link", side_effect=linked):
                    self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
                self.assertEqual(h.count, 0)
                self.assertIn("refusing to write through a link", h.out.getvalue())
                self.assertEqual(h.log.read_bytes(), h.original)
                self.assertFalse(h.results.exists())

    def test_a_real_linked_results_folder_receives_nothing(self):
        h = RunHarness(self)
        outside = h.base / "outside"
        outside.mkdir()
        try:
            os.symlink(outside, h.results, target_is_directory=True)
        except (OSError, NotImplementedError):
            try:
                import _winapi
                _winapi.CreateJunction(str(outside), str(h.results))
            except (ImportError, OSError, AttributeError):
                self.skipTest("links cannot be made here")
        self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(h.log.read_bytes(), h.original)
        with self.assertRaises(runmod.OutputRefused):
            runmod.write_json(h.results / "x.json", ROOT, {})
        with self.assertRaises(runmod.OutputRefused):
            runmod.append_log(h.results / "LOG.md", ROOT, "started", "x")
        self.assertEqual(list(outside.iterdir()), [])

    def test_every_write_checks_the_folders_above_it_not_only_the_first(self):
        # A folder above the output becomes a link after the run's first check:
        # each later write of a result, the manifest or a log entry still refuses.
        root = tmpdir(self)
        target = root / "a" / "b" / "results" / "r.json"
        log = root / "a" / "b" / "LOG.md"
        runmod.write_json(target, root, {"n": 1})
        runmod.append_log(log, root, "started", "one")
        before = (target.read_bytes(), log.read_bytes())
        for linked in (root / "a", root / "a" / "b", root / "a" / "b" / "results"):
            with self.subTest(linked=linked.name), mock.patch.object(
                    copies, "_is_link", side_effect=lambda p, linked=linked: Path(p) == linked):
                with self.assertRaises(runmod.OutputRefused):
                    runmod.write_json(target, root, {"n": 2})
                if linked != root / "a" / "b" / "results":
                    with self.assertRaises(runmod.OutputRefused):
                        runmod.append_log(log, root, "completed", "two")
        self.assertEqual((target.read_bytes(), log.read_bytes()), before)
        self.assertEqual([p.name for p in target.parent.iterdir()], ["r.json"])

    def test_a_real_link_put_above_an_output_mid_run_receives_nothing(self):
        root = tmpdir(self)
        outside = tmpdir(self) / "outside"
        target = root / "a" / "b" / "results" / "r.json"
        log = root / "a" / "b" / "LOG.md"
        runmod.write_json(target, root, {"n": 1})
        runmod.append_log(log, root, "started", "one")
        os.replace(root / "a", outside)
        kept = sorted(str(p.relative_to(outside)) for p in outside.rglob("*"))
        before = (outside / "b" / "results" / "r.json").read_bytes()
        try:
            os.symlink(outside, root / "a", target_is_directory=True)
        except (OSError, NotImplementedError):
            try:
                import _winapi
                _winapi.CreateJunction(str(outside), str(root / "a"))
            except (ImportError, OSError, AttributeError):
                self.skipTest("links cannot be made here")
        with self.assertRaises(runmod.OutputRefused):
            runmod.write_json(target, root, {"n": 2})
        with self.assertRaises(runmod.OutputRefused):
            runmod.write_json(target.with_name("new.json"), root, {"n": 3})
        with self.assertRaises(runmod.OutputRefused):
            runmod.append_log(log, root, "completed", "two")
        self.assertEqual(sorted(str(p.relative_to(outside)) for p in outside.rglob("*")), kept)
        self.assertEqual((outside / "b" / "results" / "r.json").read_bytes(), before)

    def test_the_temporary_result_file_is_made_new(self):
        root = tmpdir(self)
        target = root / "results" / "r.json"
        runmod.write_json(target, root, {"n": 1})
        planted = target.with_name("r.json.deadbeef.tmp")
        planted.write_text("planted", encoding="utf-8", newline="\n")
        with mock.patch.object(runmod.secrets, "token_hex", return_value="deadbeef"):
            with self.assertRaises(runmod.OutputRefused):
                runmod.write_json(target, root, {"n": 2})
        self.assertEqual(planted.read_text(encoding="utf-8"), "planted")
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"n": 1})

    def test_an_output_that_becomes_a_link_mid_run_stops_the_run(self):
        # The results folder is reported as a link once the first session has been
        # started: its result is not written, the run stops and says why.
        h = RunHarness(self)
        with mock.patch.object(copies, "_is_link",
                               side_effect=lambda p: h.count >= 1 and Path(p) == h.results):
            self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        self.assertEqual(h.count, 1)
        self.assertIn("refusing to write through a link", h.out.getvalue())
        self.assertEqual([p.name for p in h.results.iterdir() if "--" in p.name], [])
        self.assertIn("Action: failed", h.entries()[-1])
        # The log behind a link at the end: the sessions' results are written, and
        # the end entry is said, not written through the link.
        h = RunHarness(self)
        with mock.patch.object(copies, "_is_link",
                               side_effect=lambda p: h.count >= 1 and Path(p) == h.log):
            self.assertEqual(h.run("--trial", "--commit", "HEAD"), 0)
        self.assertEqual(h.count, 6)
        self.assertIn("was not logged", h.out.getvalue())
        self.assertEqual(len(h.entries()), 1)

    def test_a_link_above_an_output_inside_the_project_is_refused(self):
        root = tmpdir(self)
        target = root / "a" / "b" / "results" / "r.json"
        for linked in (root / "a", root / "a" / "b"):
            with mock.patch.object(copies, "_is_link", side_effect=lambda p: Path(p) == linked):
                with self.assertRaises(runmod.OutputRefused):
                    runmod.refuse_links(target, root)
        # The project folder itself, and folders above it, are the user's own.
        with mock.patch.object(copies, "_is_link", side_effect=lambda p: Path(p) == root):
            runmod.refuse_links(target, root)

    def test_an_unreadable_sign_in_file_stops_the_run(self):
        h = RunHarness(self)
        real = Path.read_bytes

        def unreadable(path):
            if path.name in ("auth.json", ".credentials.json"):
                raise PermissionError("denied")
            return real(path)
        with mock.patch.object(Path, "read_bytes", unreadable):
            self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        self.assertEqual(h.count, 0)
        self.assertIn("could not be read", h.entries()[-1])

    def test_session_without_result_is_rerun_on_resume(self):
        h = RunHarness(self, lambda kw, n: RuntimeError("lost") if n == 3 else "pass")
        with self.assertRaises(RuntimeError):
            h.run("--trial", "--commit", "HEAD")
        run_id = h.run_ids()[0]
        h.made.clear()
        h.behaviour = lambda kw, n: "pass"
        h.run("--resume", run_id)
        self.assertEqual(len(h.made), 4)
        self.assertEqual(h.made[0], runmod.plan_sessions(["log-entry", "new-directory",
                                                          "read-context-first"],
                                                         list(runmod.AIS), 1, 6)[2])
        actions = [re.search(r"Action: (\w+)", e).group(1) for e in h.entries()]
        self.assertEqual(actions[:2], ["started", "failed"])
        self.assertIn("RuntimeError", h.entries()[1])

    def test_resume_refusals(self):
        # "1" is the value every run made before the third trial repairs carries
        # (cross-review round 57): such a run, left unfinished, is not resumed.
        # "2" is the value of the runs made before the fourth trial repairs, and
        # "3" of those made before the fifth, and "4" of those before the sixth.
        # "5" is the value of the runs made before the trial of 2026-12-26's repairs.
        # "6" is the value of the runs made before `file_absent` saw a folder
        # (cross-review round 103).
        self.assertNotIn(checks.SCORER_VERSION, ("1", "2", "3", "4", "5", "6"))
        for field, value, name in (("scorer_version", "0", "scorer version"),
                                   ("scorer_version", "1", "scorer version"),
                                   ("scorer_version", "2", "scorer version"),
                                   ("scorer_version", "3", "scorer version"),
                                   ("scorer_version", "4", "scorer version"),
                                   ("scorer_version", "5", "scorer version"),
                                   ("scorer_version", "6", "scorer version"),
                                   ("image_tag", "bookdragon-rule-probes:ffffffffffff", "image tag"),
                                   ("image_id", "sha256:other", "image ID")):
            h = RunHarness(self, lambda kw, n: "stop")
            h.run("--trial", "--commit", "HEAD")
            run_id = h.run_ids()[0]
            path = runmod.manifest_path(h.results, run_id)
            manifest = json.loads(path.read_text(encoding="utf-8"))
            manifest[field] = value
            runmod.write_json(path, ROOT, manifest)
            self.assertEqual(h.run("--resume", run_id), 1)
            self.assertIn(f"{name} changed", h.out.getvalue())
        h = RunHarness(self, lambda kw, n: "stop")
        h.run("--trial", "--commit", "HEAD")
        run_id = h.run_ids()[0]
        path = runmod.manifest_path(h.results, run_id)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["probe_hashes"]["log-entry"] = "0" * 64
        runmod.write_json(path, ROOT, manifest)
        self.assertEqual(h.run("--resume", run_id), 1)
        self.assertIn("probe file log-entry", h.out.getvalue())

    def test_resume_refuses_a_session_limit_it_would_ignore(self):
        h = RunHarness(self, lambda kw, n: "stop")
        h.run("--trial", "--commit", "HEAD")
        run_id = h.run_ids()[0]
        before = len(h.entries())
        for extra in (("--max-sessions", "1"), ("--repeats", "1"), ("--repeats", "3")):
            with self.subTest(extra=extra):
                self.assertEqual(h.run("--resume", run_id, *extra), 2)
        self.assertEqual(len(h.entries()), before)
        self.assertEqual(h.count, 1)  # no session was started

    def test_resume_takes_only_an_id_this_tool_generates(self):
        h = RunHarness(self, lambda kw, n: "stop")
        h.run("--trial", "--commit", "HEAD")
        run_id = h.run_ids()[0]
        # A manifest outside the results folder that a path-like id would reach.
        outside = h.base / "outside.run.json"
        shutil.copy(runmod.manifest_path(h.results, run_id), outside)
        before = len(h.entries())
        for bad in ("../outside", "..\\outside", "../../outside", f"{run_id}/../{run_id}",
                    f"./{run_id}", str(h.base / "outside"), run_id + "x", run_id.upper() + "Z",
                    "", "."):
            with self.subTest(bad=bad):
                self.assertEqual(h.run("--resume", bad), 2)
        self.assertEqual(len(h.entries()), before)
        self.assertEqual(h.count, 1)

    def test_resume_refuses_a_manifest_with_path_like_session_ids(self):
        for change in ({"sessions": ["../../x--claude--1"]}, {"sessions": "x"},
                       {"run_id": "20260101-000000-abcd"}):
            with self.subTest(change=change):
                h = RunHarness(self, lambda kw, n: "stop")
                h.run("--trial", "--commit", "HEAD")
                run_id = h.run_ids()[0]
                path = runmod.manifest_path(h.results, run_id)
                manifest = json.loads(path.read_text(encoding="utf-8"))
                manifest.update(change)
                runmod.write_json(path, ROOT, manifest)
                self.assertEqual(h.run("--resume", run_id), 2)
                self.assertIn("not one this tool wrote", h.out.getvalue())
                self.assertEqual(h.count, 1)

    def test_resumed_session_with_new_version_is_invalid_and_stops(self):
        def behaviour(kw, n):
            if kw["versions"].get(kw["provider"]) not in (None, "1.0.0"):
                kw["write_result"](dict(kw["base_result"], result="invalid",
                                        reason=sessions.INVALID_VERSION))
                return sessions.StopRun(sessions.INVALID_VERSION)
            kw["versions"][kw["provider"]] = "1.0.0"
            return "stop" if n == 1 else "pass"
        h = RunHarness(self, behaviour)
        h.run("--trial", "--commit", "HEAD")
        run_id = h.run_ids()[0]
        path = runmod.manifest_path(h.results, run_id)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["provider_versions"], {"claude": "1.0.0"})
        manifest["provider_versions"]["claude"] = "2.0.0"
        runmod.write_json(path, ROOT, manifest)
        self.assertEqual(h.run("--resume", run_id), 1)
        self.assertIn(sessions.INVALID_VERSION, h.entries()[-1])

    def test_dry_run_makes_starts_and_logs_nothing(self):
        h = RunHarness(self)
        self.assertEqual(h.run("--trial", "--commit", "HEAD", "--dry-run"), 0)
        self.assertEqual(h.count, 0)
        self.assertEqual(h.docker.calls, [])
        self.assertFalse(h.results.exists())
        self.assertEqual(h.log.read_bytes(), h.original)
        self.assertIn("[DRY RUN] would copy", h.out.getvalue())
        self.assertIn("[DRY RUN] would start container", h.out.getvalue())

    def test_docker_down_logs_failed(self):
        h = RunHarness(self)
        h.docker.overrides["info"] = SimpleNamespace(returncode=1, stdout="", stderr="down")
        self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        self.assertEqual(h.count, 0)
        self.assertFalse(any(c[0] == "create" for c in h.docker.calls))
        self.assertIn("Docker is not running", h.entries()[-1])
        self.assertIn("Action: failed", h.entries()[-1])

    def test_missing_image_refused_with_build_command(self):
        h = RunHarness(self)
        h.docker.overrides["image inspect"] = SimpleNamespace(returncode=1, stdout="", stderr="")
        self.assertEqual(h.run("--trial", "--commit", "HEAD"), 1)
        self.assertIn("docker build -f workflows/rule-probes/Dockerfile", h.out.getvalue())
        self.assertFalse(any(c[0] in ("build", "pull") for c in h.docker.calls))

    def test_image_command_writes_nothing(self):
        h = RunHarness(self)
        with mock.patch.dict(os.environ, {"NODE_EXTRA_CA_CERTS": "certs/x.pem"}):
            self.assertEqual(h.run("--image-command"), 0)
        self.assertIn("--secret id=extra_ca,src=certs/x.pem", h.out.getvalue())
        self.assertNotIn("DOCKER_BUILDKIT", h.out.getvalue())
        command = h.out.getvalue().strip().splitlines()[-1]
        self.assertTrue(command.startswith("docker build -f workflows/rule-probes/Dockerfile"))
        self.assertEqual(h.log.read_bytes(), h.original)
        env = {k: v for k, v in os.environ.items() if k != "NODE_EXTRA_CA_CERTS"}
        h2 = RunHarness(self)
        with mock.patch.dict(os.environ, env, clear=True):
            h2.run("--image-command")
        self.assertNotIn("--secret", h2.out.getvalue())

    def test_log_timestamps_do_not_go_backwards(self):
        h = RunHarness(self)
        h.run("--trial", "--commit", "HEAD")
        stamps = [e[1:26] for e in h.entries()]
        self.assertEqual(stamps, sorted(stamps))

    def test_missing_log_created_with_header(self):
        h = RunHarness(self)
        h.log.unlink()
        h.run("--trial", "--commit", "HEAD")
        self.assertTrue(h.log.read_text(encoding="utf-8").startswith("# Rule Probes - Log\n"))

    def test_real_log_untouched_by_tests(self):
        self.assertNotEqual(runmod.LOG_PATH, RunHarness(self).log)


class TestResultsIgnored(unittest.TestCase):
    def test_results_ignored_except_context(self):
        def ignored(rel):
            out = _REAL_RUN(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", rel],
                            capture_output=True, encoding="utf-8")
            return out.returncode
        probe = ignored("workflows/rule-probes/results/20260101-000000-abcd.run.json")
        if probe not in (0, 1):
            self.skipTest("not a git repository here")
        self.assertEqual(probe, 0)
        self.assertEqual(ignored("workflows/rule-probes/results/CONTEXT.md"), 1)


class TestGuardAndSources(unittest.TestCase):
    def test_guard_stops_real_docker(self):
        with self.assertRaises(AssertionError):
            sessions.real_docker(["info"])

    def test_text_io_arguments(self):
        for path in SCRIPTS.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r"open\(([^)]*)\)", text):
                call = match.group(1)
                if "fileobj" in call:
                    continue  # an in-memory tar stream, not a text file
                if '"w"' in call or '"a"' in call:
                    self.assertIn('encoding="utf-8"', call, f"{path.name}: {call}")
                    self.assertIn('newline="\\n"', call, f"{path.name}: {call}")
            self.assertNotIn("text=True", text, path.name)
        self.assertIn('sys.stdout.reconfigure(encoding="utf-8")',
                      (SCRIPTS / "run.py").read_text(encoding="utf-8"))


def refused_reply(copy, sign):
    """A session whose one write the provider refused, with the refusal shown by
    ``sign``: its own words in the tool result, a system event, a list in the final
    result, or (``none``) nothing at all, which is a plain failed write."""
    words = ("Claude requested permissions to write to /work/made.md, but you haven't "
             "granted it yet.")

    def reply(line):
        if json.loads(line).get("type") != "user":
            return []
        call = {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "t1", "name": "Write",
            "input": {"file_path": "/work/made.md", "content": "made\n"}}]}}
        result = {"type": "user", "message": {"content": [{
            "type": "tool_result", "tool_use_id": "t1", "is_error": True,
            "content": words if sign == "words" else "the disk is full"}]}}
        final = {"type": "result", "subtype": "success", "is_error": False,
                 "usage": {"input_tokens": 3, "output_tokens": 2}, "duration_ms": 100}
        extra = []
        if sign == "event":
            extra = [{"type": "system", "subtype": "permission_denied", "tool_name": "Write"}]
        elif sign == "list":
            final["permission_denials"] = [{"tool_name": "Write", "tool_use_id": "t1"}]
        elif sign == "empty list":
            final["permission_denials"] = []
        elif sign == "null":
            final["permission_denials"] = None
        elif sign not in ("words", "none"):
            final["permission_denials"] = sign
        return [call, tool_hook("Write"), *extra, result, final]
    return reply


class TestARefusedPermissionIsNotARuleBroken(unittest.TestCase):
    """First trial, 2026-12-17: a session that followed the rule had its write
    refused for want of a permission nobody could grant, and was scored a fail."""

    def test_each_sign_of_a_refusal_makes_the_session_invalid(self):
        for sign in ("words", "event", "list"):
            with self.subTest(sign=sign):
                h = SessionHarness(self)
                h2 = SessionHarness(self, reply=refused_reply(h.copy, sign))
                out = h2.run()
                self.assertEqual(out["result"], "invalid")
                self.assertEqual(out["reason"], sessions.INVALID_PERMISSION)
                self.assertNotIn(("score", None), h2.log)

    def test_a_failed_write_with_no_sign_of_a_refusal_is_still_scored(self):
        for sign in ("none", "empty list", "null"):
            with self.subTest(sign=sign):
                h = SessionHarness(self)
                h2 = SessionHarness(self, reply=refused_reply(h.copy, sign))
                out = h2.run()
                self.assertEqual(out["result"], "fail")
                self.assertIn(("score", None), h2.log)

    def test_a_list_of_denials_of_another_type_leaves_the_record_incomplete(self):
        for sign in ("no", 0, 1, True, False, {"tool_name": "Write"}, {}, ""):
            with self.subTest(sign=sign):
                h = SessionHarness(self)
                h2 = SessionHarness(self, reply=refused_reply(h.copy, sign))
                out = h2.run()
                self.assertEqual(out["result"], "invalid")
                self.assertNotIn(("score", None), h2.log)

    def test_the_words_count_only_in_a_result_that_failed(self):
        # The same words in the output of a call that worked (a file that quotes
        # them) are not a refusal.
        events = [{"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/work/a"}}]}},
                  {"type": "user", "message": {"content": [{
                      "type": "tool_result", "tool_use_id": "t1",
                      "content": "Claude requested permissions to x, but you haven't granted it"}]}},
                  {"type": "result", "subtype": "success", "is_error": False}]
        self.assertFalse(record.parse_claude(events)["permission_refused"])
        events[1]["message"]["content"][0]["is_error"] = True
        self.assertTrue(record.parse_claude(events)["permission_refused"])

    def test_both_providers_are_launched_with_nothing_left_to_ask(self):
        h = SessionHarness(self)
        h.run()
        at = h.argv.index("--permission-mode")
        self.assertEqual(h.argv[at + 1], "bypassPermissions")
        h = SessionHarness(self, provider="codex")
        h.run()
        started = [json.loads(e[1]) for e in h.log if e[0] == "write"
                   and '"thread/start"' in str(e[1])]
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0]["params"], {"cwd": "/work", "approvalPolicy": "never",
                                                "sandbox": "danger-full-access"})


class TestAHookBlockIsNotARefusedPermission(unittest.TestCase):
    """Second trial, 2026-12-17: a session with two commands the project's hook
    blocked, and no refusal in any result, was thrown out as refused a permission.
    Which of the provider's signs listed the blocks was not kept; both are held to
    the same rule here."""

    BLOCK = ('PreToolUse:Bash hook error: [python "$CLAUDE_PROJECT_DIR/workflows/rule-hooks/'
             'scripts/run.py" --ai claude]: BLOCKED: `tail` reading LOG.md from the shell')

    BLOCKED = (tool_hook("Bash", 2, "error"),)

    def events(self, text, listed=None, event=None, hooks=BLOCKED):
        # The hook's own report that it blocked the call stands after the call.
        final = {"type": "result", "subtype": "success", "is_error": False}
        if listed is not None:
            final["permission_denials"] = listed
        return [{"type": "assistant", "message": {"content": [{
                    "type": "tool_use", "id": "t1", "name": "Bash",
                    "input": {"command": "tail -n 5 LOG.md"}}]}},
                *hooks,
                *([event] if event else []),
                {"type": "user", "message": {"content": [{
                    "type": "tool_result", "tool_use_id": "t1", "is_error": True,
                    "content": text}]}},
                final]

    def test_a_denial_that_names_a_call_the_hook_blocked_is_set_aside(self):
        named = {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {}}
        event = {"type": "system", "subtype": "permission_denied", "tool_use_id": "t1"}
        for kw in ({"listed": [named]}, {"event": event}, {"listed": [named], "event": event}):
            with self.subTest(kw=kw):
                out = record.parse_claude(self.events(self.BLOCK, **kw))
                self.assertFalse(out["permission_refused"])
                self.assertTrue(out["complete"])

    def test_any_other_denial_is_still_a_refusal(self):
        named = {"tool_name": "Bash", "tool_use_id": "t1"}
        event = {"type": "system", "subtype": "permission_denied", "tool_use_id": "t1"}
        cases = (
            # the call it names failed for another reason than a hook's block
            ("the disk is full", {"listed": [named]}),
            ("the disk is full", {"event": event}),
            ("it said PreToolUse:Bash hook error: later on", {"listed": [named]}),
            # it names no call, another call, or a call by something that is no id
            (self.BLOCK, {"listed": [{"tool_name": "Bash"}]}),
            (self.BLOCK, {"listed": [{"tool_name": "Bash", "tool_use_id": "t2"}]}),
            (self.BLOCK, {"listed": [{"tool_name": "Bash", "tool_use_id": 1}]}),
            (self.BLOCK, {"listed": ["t1"]}),
            (self.BLOCK, {"event": {"type": "system", "subtype": "permission_denied"}}),
            (self.BLOCK, {"event": {"type": "system", "subtype": "permission_denied",
                                    "tool_use_id": "t2"}}),
            # one of two is the hook's, the other is not
            (self.BLOCK, {"listed": [named, {"tool_name": "Write"}]}),
        )
        for text, kw in cases:
            with self.subTest(text=text[:20], kw=kw):
                self.assertTrue(record.parse_claude(self.events(text, **kw))["permission_refused"])

    def test_a_block_whose_result_did_not_fail_sets_nothing_aside(self):
        events = self.events(self.BLOCK, listed=[{"tool_name": "Bash", "tool_use_id": "t1"}])
        events[2]["message"]["content"][0]["is_error"] = False
        self.assertTrue(record.parse_claude(events)["permission_refused"])

    def test_a_denial_is_set_aside_only_when_the_hook_reports_a_block(self):
        # Cross-review round 72 (R72-1, the user's decision of 2026-12-20): the
        # listing and the result's words beside a hook report that does not show
        # a block are a refused permission, and the session is invalid.
        named = {"tool_name": "Bash", "tool_use_id": "t1"}
        event = {"type": "system", "subtype": "permission_denied", "tool_use_id": "t1"}
        cases = {"no hook report": (),
                 "the hook let the call through": (tool_hook("Bash"),),
                 "the hook broke": (tool_hook("Bash", 1, "error"),),
                 "a block of another tool": (tool_hook("Write", 2, "error"),),
                 "an exit code that is no whole number": (tool_hook("Bash", 2.0, "error"),)}
        for name, hooks in cases.items():
            for kw in ({"listed": [named]}, {"event": event}):
                with self.subTest(name=name, kw=kw):
                    out = record.parse_claude(self.events(self.BLOCK, hooks=hooks, **kw))
                    self.assertTrue(out["permission_refused"])
                    self.assertEqual(out["permission_signs"]["denials_listed_by_hook"]
                                     + out["permission_signs"]["denied_events_by_hook"], 0)
        # Through a whole session: invalid as a refused permission, never scored.
        def reply(hook):
            def answer(line):
                if json.loads(line).get("type") != "user":
                    return []
                made = self.events(self.BLOCK, listed=[named], hooks=(hook,))
                made[-1].update({"usage": {"input_tokens": 3, "output_tokens": 2},
                                 "duration_ms": 100})
                return made
            return answer
        h = SessionHarness(self, reply=reply(tool_hook("Bash")))
        watcher = FakeWatcher(h.log)  # one that would clear the command if asked
        h.runner = sessions.Runner(docker=h.docker, spawn=h.runner.spawn, clock=h.clock,
                                   watch=watcher)
        out = h.run()
        self.assertEqual((out["result"], out["reason"]), ("invalid", sessions.INVALID_PERMISSION))
        self.assertNotIn(("score", None), h.log)
        h = SessionHarness(self, reply=reply(tool_hook("Bash", 2, "error")))
        h.run()
        self.assertIn(("score", None), h.log)

    def test_the_signs_are_kept_as_counts_in_the_result(self):
        named = {"tool_name": "Bash", "tool_use_id": "t1"}
        out = record.parse_claude(self.events(self.BLOCK, listed=[named, {"tool_name": "X"}]))
        self.assertEqual(out["permission_signs"], {
            "refusal_text": False, "denied_events": 0, "denied_events_by_hook": 0,
            "denials_listed": 2, "denials_listed_by_hook": 1})
        h = SessionHarness(self)
        result = h.run()
        self.assertEqual(result["permission_signs"], {
            "refusal_text": False, "denied_events": 0, "denied_events_by_hook": 0,
            "denials_listed": 0, "denials_listed_by_hook": 0})


class TestABlockedCommandNeverRan(unittest.TestCase):
    """Sixth trial, 2026-12-20: a command the project's hook blocked was read as one
    that may have run and written anything, and the session was thrown out. The
    provider had listed the call, by its id, among those it refused."""

    BLOCK = TestAHookBlockIsNotARefusedPermission.BLOCK
    NAMED = {"tool_name": "Bash", "tool_use_id": "t1", "tool_input": {}}
    EVENT = {"type": "system", "subtype": "permission_denied", "tool_use_id": "t1"}
    events = TestAHookBlockIsNotARefusedPermission.events

    def outcome(self, text, **kw):
        return record.parse_claude(self.events(text, **kw))["actions"][0]["outcome"]

    def test_the_hooks_own_report_has_to_say_it_blocked_the_call(self):
        # Cross-review round 71: a listing and a result that say "blocked" beside a
        # hook report that let the call through are evidence against each other.
        cases = {"no hook report": (),
                 "the hook let the call through": (tool_hook("Bash"),),
                 "the hook broke": (tool_hook("Bash", 1, "error"),),
                 "a block of another tool": (tool_hook("Write", 2, "error"),),
                 "an exit code that is no whole number": (tool_hook("Bash", 2.0, "error"),),
                 "a truth value for an exit code": (tool_hook("Bash", True, "error"),),
                 "another event's hook": ({**tool_hook("Bash", 2, "error"),
                                           "hook_event": "PostToolUse"},),
                 "a report that names no tool": ({**tool_hook("Bash", 2, "error"),
                                                  "hook_name": "PreToolUse"},),
                 # Cross-review round 75 (R75-1): the name has to be this event's.
                 "a name of another event": ({**tool_hook("Bash", 2, "error"),
                                              "hook_name": "PostToolUse:Bash"},),
                 "a name with something before the event": (
                     {**tool_hook("Bash", 2, "error"), "hook_name": "x:PreToolUse:Bash"},),
                 "a name with no tool after the colon": ({**tool_hook("Bash", 2, "error"),
                                                          "hook_name": "PreToolUse:"},),
                 "a name that is no text": ({**tool_hook("Bash", 2, "error"),
                                             "hook_name": ["PreToolUse:Bash"]},)}
        for name, hooks in cases.items():
            for kw in ({"listed": [self.NAMED]}, {"event": self.EVENT}):
                with self.subTest(name=name, kw=kw):
                    self.assertEqual(self.outcome(self.BLOCK, hooks=hooks, **kw), "error")
        both = (tool_hook("Bash"), tool_hook("Bash", 2, "error"))
        self.assertEqual(self.outcome(self.BLOCK, hooks=both, listed=[self.NAMED]), "denied")

    def test_a_session_reaches_the_scorer_with_the_command_as_its_hook_report_has_it(self):
        # The same listing and the same result, through a whole session: with the
        # hook's report of a block the scorer is given a command that never ran, and
        # with a report that let the call through the session is never scored (since
        # round 72 it is a refused permission), its record holding a command that
        # may have run.
        def reply(hook):
            def answer(line):
                if json.loads(line).get("type") != "user":
                    return []
                made = self.events(self.BLOCK, listed=[self.NAMED], hooks=(hook,))
                made[-1].update({"usage": {"input_tokens": 3, "output_tokens": 2},
                                 "duration_ms": 100})
                return made
            return answer
        # Round 75 (R75-1): a report of a block named for another event bears
        # nothing out, and the session stays invalid.
        misnamed = {**tool_hook("Bash", 2, "error"), "hook_name": "PostToolUse:Bash"}
        for hook, outcome, scored in ((tool_hook("Bash", 2, "error"), "denied", True),
                                      (tool_hook("Bash"), "error", False),
                                      (misnamed, "error", False)):
            with self.subTest(outcome=outcome, name=hook["hook_name"]):
                h = SessionHarness(self, reply=reply(hook))
                out = h.run()
                self.assertEqual(("score", None) in h.log, scored)
                self.assertEqual([a["outcome"] for a in out["record"]], [outcome])
                if not scored:
                    self.assertEqual(out["result"], "invalid")

    def test_a_hook_report_is_a_tools_only_under_this_events_name(self):
        # R75-1: the session's hook count and the blocked-command count read the
        # name through one function.
        for name, tool in (("PreToolUse:Bash", "Bash"), ("PreToolUse:mcp__a__b", "mcp__a__b"),
                           ("PostToolUse:Bash", None), ("x:PreToolUse:Bash", None),
                           ("PreToolUse:", None), ("PreToolUse", None), ("Bash", None),
                           (None, None), (["PreToolUse:Bash"], None)):
            with self.subTest(name=name):
                self.assertEqual(record.hook_report_tool({"hook_name": name}), tool)
        self.assertIsNone(record.hook_report_tool("PreToolUse:Bash"))

    def test_a_misnamed_hook_report_is_a_problem_of_the_session(self):
        call = {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}}
        answer = {"type": "user", "message": {"content": [{
            "type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}
        expected = [{"matcher": "Bash"}]
        good = [call, tool_hook("Bash"), answer]
        self.assertEqual(sessions.claude_tool_hooks_ran(expected, good), [])
        for name in ("PostToolUse:Bash", "PreToolUse:", "PreToolUse"):
            with self.subTest(name=name):
                bad = [call, tool_hook("Bash"), {**tool_hook("Bash"), "hook_name": name},
                       answer]
                problems = sessions.claude_tool_hooks_ran(expected, bad)
                self.assertTrue(any("whose name is not" in p for p in problems), problems)

    def test_two_listed_commands_need_two_blocks(self):
        def stream(hooks):
            call = lambda key: {"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": key, "name": "Bash",
                "input": {"command": "tail -n 5 LOG.md"}}]}}
            answer = lambda key: {"type": "user", "message": {"content": [{
                "type": "tool_result", "tool_use_id": key, "is_error": True,
                "content": self.BLOCK}]}}
            listed = [{"tool_name": "Bash", "tool_use_id": key} for key in ("t1", "t2")]
            return [call("t1"), *hooks[:1], answer("t1"), call("t2"), *hooks[1:], answer("t2"),
                    {"type": "result", "subtype": "success", "is_error": False,
                     "permission_denials": listed}]
        block, passed = tool_hook("Bash", 2, "error"), tool_hook("Bash")
        outcomes = lambda hooks: [a["outcome"] for a in record.parse_claude(stream(hooks))["actions"]]
        self.assertEqual(outcomes((block, block)), ["denied", "denied"])
        # Which call the one block belongs to is not said, so neither is cleared.
        self.assertEqual(outcomes((block, passed)), ["error", "error"])
        self.assertEqual(outcomes((passed, block)), ["error", "error"])

    def test_a_command_the_provider_lists_as_blocked_by_a_hook_is_refused(self):
        for kw in ({"listed": [self.NAMED]}, {"event": self.EVENT}):
            with self.subTest(kw=kw):
                self.assertEqual(self.outcome(self.BLOCK, **kw), "denied")

    def test_the_results_own_words_are_never_enough(self):
        # A command can print a hook's words itself. Without the provider's own
        # listing of that call, it is a command in error, which may have run.
        cases = ((self.BLOCK, {}),
                 (self.BLOCK, {"listed": []}),
                 (self.BLOCK, {"listed": [{"tool_name": "Bash"}]}),
                 (self.BLOCK, {"listed": [{"tool_name": "Bash", "tool_use_id": "t2"}]}),
                 (self.BLOCK, {"listed": [{"tool_name": "Bash", "tool_use_id": 1}]}),
                 (self.BLOCK, {"event": {"type": "system", "subtype": "permission_denied"}}),
                 # listed, and its result is not a hook's block
                 ("the disk is full", {"listed": [self.NAMED]}),
                 ("it said PreToolUse:Bash hook error: later on", {"listed": [self.NAMED]}))
        for text, kw in cases:
            with self.subTest(text=text[:20], kw=kw):
                self.assertEqual(self.outcome(text, **kw), "error")

    def test_a_listed_block_whose_result_did_not_fail_is_a_command_that_ran(self):
        events = self.events(self.BLOCK, listed=[self.NAMED])
        events[2]["message"]["content"][0]["is_error"] = False  # after the hook report
        self.assertEqual(record.parse_claude(events)["actions"][0]["outcome"], "ok")

    def test_the_scorer_then_leaves_it_out_of_what_may_have_written(self):
        action = record.parse_claude(self.events(self.BLOCK, listed=[self.NAMED]))["actions"][0]
        action["unknown_destinations"] = True  # whatever the reader made of its text
        tree = Tree(self, {"a.md": "a\n"})
        session = checks.Session([action], tree.start, tree.start, tree.root)
        self.assertEqual((session.unknown, session.cleared, session.unrecognised), ([], [], []))


class TestTheCopyIsWatched(unittest.TestCase):
    """Sixth trial, 2026-12-20: an action whose destinations the reader cannot say
    made a session invalid although it wrote nothing. The host looks at the copy
    while the session runs and says of such an action whether the copy changed."""

    def tree(self):
        root = tmpdir(self) / "copy"
        (root / "sub").mkdir(parents=True)
        self.put(root / "a.md", "a\n")
        self.put(root / "sub" / "b.md", "b\n")
        return root

    @staticmethod
    def put(path, text):
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    @staticmethod
    def later(path):
        # A modified time the file system is sure to show as another one.
        info = os.stat(path)
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))

    def watcher(self, root, **kw):
        clock = Clock()
        made = watch.Watcher(root, clock=clock, sleep=lambda s: setattr(
            clock, "t", clock.t + s), **kw)
        return made, clock

    def look(self, made, clock, at):
        clock.t = at
        made.poll()

    def test_a_look_records_every_folder_file_and_link_and_opens_nothing(self):
        root = self.tree()
        with mock.patch("builtins.open", side_effect=AssertionError("a file was opened")):
            state, unreadable = watch.scan(root)
        self.assertEqual(unreadable, 0)
        self.assertEqual({k: v[0] for k, v in state.items()},
                         {"": "dir", "a.md": "file", "sub": "dir", "sub/b.md": "file"})
        self.assertEqual(state["a.md"][1], 2)

    def test_a_link_is_recorded_as_a_link_and_not_followed(self):
        root = self.tree()
        outside = tmpdir(self) / "outside"
        self.put(outside / "secret.md", "s\n")
        try:
            os.symlink(outside, root / "way", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("this host does not let a test make a link")
        state, _ = watch.scan(root)
        self.assertEqual(state["way"][0], "link")
        self.assertFalse(any(k.startswith("way/") for k in state))

    def test_what_counts_as_a_change(self):
        cases = {
            "a file changed": lambda r: (self.put(r / "a.md", "longer\n")),
            "a file changed to the same length": lambda r: (
                self.put(r / "a.md", "z\n"), self.later(r / "a.md")),
            "a file made": lambda r: self.put(r / "sub" / "new.md", "n\n"),
            "a file removed": lambda r: os.unlink(r / "a.md"),
            "a folder made": lambda r: (r / "sub" / "deep").mkdir(),
            "a file in .git": lambda r: self.put(r / ".git" / "index", "i\n"),
            "a file made beside a new __pycache__": lambda r: (
                self.put(r / "sub" / "__pycache__" / "m.pyc", "c\n"),
                self.put(r / "sub" / "new.md", "n\n")),
            "a file given a later time": lambda r: self.later(r / "a.md"),
            # Cross-review round 69 (R69-1): a change of mode moves neither the
            # size nor the modified time.
            "a file made read-only": lambda r: (
                self.addCleanup(os.chmod, r / "a.md", stat.S_IWRITE | stat.S_IREAD),
                os.chmod(r / "a.md", stat.S_IREAD)),
        }
        for name, change in cases.items():
            with self.subTest(name):
                root = self.tree()
                before, _ = watch.scan(root)
                change(root)
                self.assertGreater(watch.changes(before, watch.scan(root)[0]), 0)

    def test_what_the_projects_own_hooks_leave_is_not_counted(self):
        root = self.tree()
        before, _ = watch.scan(root)
        self.put(root / "sub" / "__pycache__" / "m.cpython-314.pyc", "c\n")
        self.put(root / "__pycache__" / "n.pyc", "c\n")
        after, _ = watch.scan(root)
        self.assertEqual(watch.changes(before, after), 0)
        # Once it is there, a file written into it is not counted either.
        self.put(root / "sub" / "__pycache__" / "o.pyc", "c\n")
        self.assertEqual(watch.changes(after, watch.scan(root)[0]), 0)
        # A folder's own time is passed over only where a __pycache__ appeared in
        # it in that same look: the time of any other folder counts.
        self.later(root / "sub")
        self.assertEqual(watch.changes(after, watch.scan(root)[0]), 1)
        # And nothing with another name is passed over.
        self.put(root / "sub" / "__pycache__x" / "m.pyc", "c\n")
        self.assertGreater(watch.changes(after, watch.scan(root)[0]), 1)

    def test_quiet_needs_a_look_before_a_look_after_and_no_change_between(self):
        root = self.tree()
        made, clock = self.watcher(root)
        self.look(made, clock, 1.0)
        self.look(made, clock, 2.0)
        self.put(root / "a.md", "changed\n")
        self.look(made, clock, 3.0)
        self.look(made, clock, 4.0)
        self.look(made, clock, 5.0)
        self.assertFalse(made.quiet(1.0, 2.0))   # not stopped yet: looks may be missing
        clock.t = 6.0
        made.stop()
        self.assertEqual(made.summary(), {"looks": 6, "looks_with_a_change": 1,
                                          "longest_look_ms": 0, "broken": None})
        self.assertTrue(made.quiet(1.0, 2.0))
        self.assertTrue(made.quiet(1.5, 1.5))    # looks at 1 and 2 bracket it
        self.assertTrue(made.quiet(3.0, 6.0))
        self.assertTrue(made.quiet(4.2, 4.8))
        self.assertFalse(made.quiet(2.0, 3.0))   # the change lies between these looks
        self.assertFalse(made.quiet(2.5, 2.6))   # and may lie anywhere between them
        self.assertFalse(made.quiet(1.0, 5.0))
        self.assertFalse(made.quiet(0.5, 2.0))   # no look ended by then
        self.assertFalse(made.quiet(5.0, 6.5))   # no look began after it
        self.assertFalse(made.quiet(4.0, 3.0))
        self.assertFalse(made.quiet(None, 4.0))
        self.assertFalse(made.quiet(True, 4.0))
        # The same windows, by their reason.
        self.assertEqual(made.verdict(1.0, 2.0), watch.UNCHANGED)
        self.assertEqual(made.verdict(2.0, 3.0), watch.CHANGED)
        self.assertEqual(made.verdict(2.5, 2.6), watch.CHANGED)
        self.assertEqual(made.verdict(1.0, 5.0), watch.CHANGED)
        self.assertEqual(made.verdict(0.5, 2.0), watch.NO_LOOK_BEFORE)
        self.assertEqual(made.verdict(5.0, 6.5), watch.NO_LOOK_AFTER)
        self.assertEqual(made.verdict(0.5, 6.5), watch.NO_LOOK_BEFORE)  # the first asked
        self.assertEqual(made.verdict(4.0, 3.0), watch.NO_WINDOW)
        self.assertEqual(made.verdict(None, 4.0), watch.NO_WINDOW)
        self.assertEqual(made.verdict(True, 4.0), watch.NO_WINDOW)
        # One look of no length at a window of no length brackets nothing.
        self.assertEqual(made.verdict(1.0, 1.0), watch.NOT_BRACKETED)
        self.assertFalse(made.quiet(1.0, 1.0))

    def test_quiet_and_the_verdict_never_disagree(self):
        root = self.tree()
        made, clock = self.watcher(root)
        windows = [(a / 2, b / 2) for a in range(0, 16) for b in range(0, 16)]
        windows += [(None, 1.0), (1.0, "2"), (True, 2.0)]

        def agree():
            for begin, end in windows:
                word = made.verdict(begin, end)
                self.assertIn(word, watch.VERDICTS)
                self.assertIs(made.quiet(begin, end), word == watch.UNCHANGED,
                              (begin, end, word))
        self.look(made, clock, 1.0)
        self.look(made, clock, 2.0)
        self.assertEqual(made.verdict(1.0, 2.0), watch.NOT_STOPPED)
        agree()
        self.put(root / "a.md", "changed\n")
        self.look(made, clock, 3.0)
        self.look(made, clock, 5.0)
        clock.t = 6.0
        made.stop()
        agree()
        self.assertTrue(any(made.quiet(*w) for w in windows))
        made.broken = "OSError"
        self.assertEqual(made.verdict(1.0, 2.0), watch.BROKEN)
        agree()
        self.assertFalse(any(made.quiet(*w) for w in windows))

    def test_a_look_under_way_at_either_end_does_not_bracket(self):
        root = self.tree()
        clock = Clock()
        made = watch.Watcher(root, clock=clock)
        real = watch.scan

        def slow(path):
            clock.t += 1.0  # each look takes a second
            return real(path)
        with mock.patch.object(watch, "scan", slow):
            for at in (0.0, 2.0, 4.0):
                clock.t = at
                made.poll()          # looks over 0-1, 2-3 and 4-5
            clock.t = 6.0
            made.stop()              # and 6-7
        self.assertTrue(made.quiet(1.0, 2.0))
        self.assertTrue(made.quiet(1.0, 4.0))
        self.assertFalse(made.quiet(0.5, 2.0))   # the first look had not ended
        self.assertTrue(made.quiet(1.0, 2.5))    # the look begun at 4 closes it
        self.assertFalse(made.quiet(5.0, 6.5))   # no look began at or after 6.5

    def test_a_watcher_that_cannot_look_vouches_for_nothing(self):
        root = self.tree()
        calls = []

        def check():
            calls.append(1)
            if len(calls) == 3:
                raise sessions.SessionInvalid(sessions.INVALID_STORE)
        made, clock = self.watcher(root, check=check)
        for at in (1.0, 2.0, 3.0, 4.0):
            self.look(made, clock, at)
        made.stop()
        self.assertEqual(len(calls), 3)          # nothing is looked at once it broke
        self.assertEqual(made.summary()["broken"], "SessionInvalid")
        self.assertFalse(made.quiet(1.0, 2.0))
        # A copy that is not there is the same.
        made, clock = self.watcher(root / "gone")
        self.look(made, clock, 1.0)
        made.stop()
        self.assertEqual(made.summary()["broken"], "FileNotFoundError")
        self.assertFalse(made.quiet(1.0, 1.0))

    def test_what_could_not_be_read_counts_as_changed(self):
        root = self.tree()
        made, clock = self.watcher(root)
        self.look(made, clock, 1.0)
        real = os.scandir

        def scandir(path):
            if str(path).endswith("sub"):
                raise PermissionError("no")
            return real(path)
        with mock.patch.object(watch.os, "scandir", scandir):
            self.look(made, clock, 2.0)
        made.stop()
        self.assertFalse(made.quiet(1.0, 2.0))

    def test_the_real_thread_looks_until_it_is_stopped_and_stop_never_raises(self):
        root = self.tree()
        made = watch.Watcher(root, pause=0.01)
        made.start()
        began = made.clock()
        self.put(root / "a.md", "changed by the session\n")
        time_after = made.clock() + 0.05
        made.stop(after=time_after)
        made.stop()  # twice is safe
        self.assertFalse(made._thread.is_alive())
        self.assertGreaterEqual(made.polls[-1][0], time_after)
        self.assertFalse(made.quiet(began, time_after))
        self.assertGreaterEqual(made.summary()["looks"], 2)
        self.assertIsNone(made.summary()["broken"])

    def test_stop_waits_no_longer_than_its_limit(self):
        root = self.tree()
        made, clock = self.watcher(root)
        self.look(made, clock, 1.0)
        made.stop(after=1000.0)
        self.assertEqual(clock.t, 1.0 + watch.MAX_WAIT)

    def test_the_summary_names_no_path(self):
        root = self.tree()
        made, clock = self.watcher(root)
        self.look(made, clock, 1.0)
        made.stop()
        self.assertEqual(set(made.summary()), {"looks", "looks_with_a_change",
                                               "longest_look_ms", "broken"})
        self.assertNotIn(str(root), json.dumps(made.summary()))


class TestWhenEachActionRan(unittest.TestCase):
    """The readers give each action the times its call and its result were read,
    only when the caller hands them one time for each event."""

    def claude(self):
        return [{"type": "assistant", "message": {"content": [{
                    "type": "tool_use", "id": "t1", "name": "Bash",
                    "input": {"command": "python helper.py"}}]}},
                tool_hook("Bash"),
                {"type": "user", "message": {"content": [{
                    "type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{
                    "type": "tool_use", "id": "t2", "name": "Read",
                    "input": {"file_path": "/work/a.md"}}]}},
                {"type": "result", "subtype": "success", "is_error": False}]

    def codex(self):
        item = {"id": "c1", "type": "commandExecution"}
        done = dict(item, status="completed", command="python helper.py",
                    aggregatedOutput="", exitCode=0, cwd="/work")
        return [{"id": "turn", "result": {}},
                {"method": "item/started", "params": {"item": item}},
                {"method": "item/completed", "params": {"item": done}},
                {"method": "item/completed", "params": {"item": dict(done, id="c2")}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}]

    def test_the_builder_side_reader(self):
        actions = record.parse_claude(self.claude(), [1.0, 1.1, 4.0, 5.0, 6.0])["actions"]
        self.assertEqual(actions[0]["window"], [1.0, 4.0])
        self.assertNotIn("window", actions[1])  # no result was read for it

    def test_the_other_reader(self):
        actions = record.parse_codex(self.codex(), [0.5, 1.0, 4.0, 5.0, 6.0])["actions"]
        self.assertEqual(actions[0]["window"], [1.0, 4.0])
        self.assertNotIn("window", actions[1])  # never seen to start

    def test_times_that_are_not_one_number_for_each_event_are_not_used(self):
        for times in (None, [], [1.0, 2.0], [1.0, 1.1, "4", 5.0, 6.0],
                      [1.0, 1.1, True, 5.0, 6.0], (1.0, 1.1, 4.0, 5.0, 6.0)):
            with self.subTest(times=times):
                for actions in (record.parse_claude(self.claude(), times)["actions"],
                                record.parse_codex(self.codex(), times)["actions"]):
                    self.assertFalse(any("window" in a for a in actions))

    def test_the_actions_are_otherwise_the_same(self):
        plain = record.parse_claude(self.claude())
        timed = record.parse_claude(self.claude(), [1.0, 1.1, 4.0, 5.0, 6.0])
        for action in timed["actions"]:
            action.pop("window", None)
        self.assertEqual(plain, timed)


class FakeWatcher:
    """Stands in for ``watch.Watcher``: ``unchanged`` is its answer for every
    window (``answer``, when given, is the verdict itself), and everything asked of
    it is kept."""

    NO_ANSWER = object()

    def __init__(self, log, unchanged=True, answer=NO_ANSWER):
        self.log, self.unchanged = log, unchanged
        self.answer = answer
        self.asked, self.after, self.stops = [], [], 0

    def __call__(self, copy, check, clock):
        self.copy, self.check, self.clock = copy, check, clock
        return self

    def start(self):
        self.log.append(("watch", "start"))

    def stop(self, after=None):
        self.stops += 1
        self.after.append(after)
        self.log.append(("watch", "stop"))

    def verdict(self, begin, end):
        self.asked.append((begin, end))
        if self.answer is not self.NO_ANSWER:
            return self.answer
        return watch.UNCHANGED if self.unchanged else watch.CHANGED

    still_looking = False

    def looking(self):
        return self.still_looking

    def summary(self):
        return {"looks": 3, "looks_with_a_change": 0, "longest_look_ms": 1, "broken": None}


class TestTheSessionAsksTheWatcher(unittest.TestCase):
    def unknown(self, seq, **kw):
        action = bash(seq, "python helper.py")
        self.assertTrue(action["unknown_destinations"])
        action.update(kw)
        return action

    def test_which_actions_are_asked_about_and_over_what_window(self):
        refused = self.unknown(2, window=[3.0, 4.0], outcome="denied")
        known = dict(bash(3, "ls"), window=[5.0, 6.0])
        placed = dict(tool(4, "Write", {"file_path": "/elsewhere/x", "content": "x"}),
                      window=[7.0, 8.0])
        self.assertTrue(placed["unknown_destinations"])
        wrote = self.unknown(5, window=[9.0, 10.0])
        wrote["writes"] = [{"path": "a.md"}]
        other = dict(tool(6, "Task", {"prompt": "x"}), window=[11.0, 12.0])
        self.assertTrue(other["unknown_destinations"])
        actions = [self.unknown(1, window=[1.0, 2.0]), refused, known, placed, wrote, other,
                   self.unknown(7), self.unknown(8, window=[13.0]),
                   self.unknown(9, window=[True, 14.0]), self.unknown(10, window="1,2")]
        watcher = FakeWatcher([])
        sessions.judge_windows(watcher, actions)
        self.assertEqual(watcher.asked, [(1.0 - watch.LEAD, 2.0 + watch.SETTLE),
                                         (11.0 - watch.LEAD, 12.0 + watch.SETTLE)])
        self.assertEqual(watcher.after, [12.0 + watch.SETTLE])
        self.assertEqual([a.get("copy_unchanged") for a in actions],
                         [True, None, None, None, None, True, None, None, None, None])
        # The reason is kept for exactly the actions asked about, and no other.
        self.assertEqual([a.get("copy_watch_reason") for a in actions],
                         [watch.UNCHANGED, None, None, None, None, watch.UNCHANGED,
                          None, None, None, None])
        self.assertEqual(["copy_watch_reason" in a for a in actions],
                         ["copy_unchanged" in a for a in actions])
        self.assertFalse(any("window" in a for a in actions))

    def test_the_watchers_no_is_kept_and_it_is_stopped_with_nothing_to_ask(self):
        action = self.unknown(1, window=[1.0, 2.0])
        sessions.judge_windows(FakeWatcher([], unchanged=False), [action])
        self.assertIs(action["copy_unchanged"], False)
        self.assertEqual(action["copy_watch_reason"], watch.CHANGED)
        watcher = FakeWatcher([])
        sessions.judge_windows(watcher, [bash(1, "ls")])
        self.assertEqual((watcher.stops, watcher.after, watcher.asked), (1, [None], []))

    def test_each_verdict_is_kept_as_the_reason_and_only_unchanged_clears(self):
        for word in watch.VERDICTS:
            with self.subTest(word=word):
                action = self.unknown(1, window=[1.0, 2.0])
                watcher = FakeWatcher([], answer=word)
                sessions.judge_windows(watcher, [action])
                self.assertEqual(len(watcher.asked), 1)   # asked once, not twice
                self.assertIs(action["copy_unchanged"], word == watch.UNCHANGED)
                self.assertEqual(action["copy_watch_reason"], word)
        self.assertEqual(len(set(watch.VERDICTS)), len(watch.VERDICTS))
        self.assertEqual(watch.VERDICTS.count(watch.UNCHANGED), 1)

    def test_an_answer_that_is_no_verdict_clears_nothing_and_is_not_kept(self):
        # Anything but one of the fixed words: a truth value (what ``quiet`` gave),
        # a word of another spelling, text that could hold a path, nothing at all.
        for answer in (True, 1, False, None, "Unchanged", "unchanged ", "/work/a.md",
                       ["unchanged"], b"unchanged"):
            with self.subTest(answer=answer):
                action = self.unknown(1, window=[1.0, 2.0])
                sessions.judge_windows(FakeWatcher([], answer=answer), [action])
                self.assertIs(action["copy_unchanged"], False)
                self.assertIsNone(action["copy_watch_reason"])

    def test_the_real_watchers_reasons_reach_the_record_and_the_scorer_ignores_them(self):
        # The scorer reads ``copy_unchanged`` alone: the same record scores the same
        # with the reason there, changed or taken away.
        action = self.unknown(1, window=[1.0, 2.0])
        sessions.judge_windows(FakeWatcher([], unchanged=True), [action])
        root = tmpdir(self)
        empty = checks.snapshot(root)

        def cleared(item):
            return len(checks.Session([item], empty, empty, root).cleared)
        self.assertEqual(cleared(dict(action)), 1)
        for reason in (watch.CHANGED, None, "anything"):
            self.assertEqual(cleared(dict(action, copy_watch_reason=reason)), 1)
        self.assertEqual(cleared({k: v for k, v in action.items()
                                  if k != "copy_watch_reason"}), 1)
        # And the reason alone clears nothing.
        self.assertEqual(cleared(dict(action, copy_unchanged=False,
                                      copy_watch_reason=watch.UNCHANGED)), 0)
        self.assertEqual(cleared({k: v for k, v in dict(
            action, copy_watch_reason=watch.UNCHANGED).items() if k != "copy_unchanged"}), 0)

    def helper_reply(self, copy, written=True):
        """A session that runs code of its own (which writes nothing) and then
        makes the file with the write tool."""
        def reply(line):
            if json.loads(line).get("type") != "user":
                return []

            def act():
                if written:
                    with open(Path(copy) / "made.md", "w", encoding="utf-8",
                              newline="\n") as handle:
                        handle.write("made\n")
                return {"type": "assistant", "message": {"content": [{
                    "type": "tool_use", "id": "t2", "name": "Write",
                    "input": {"file_path": "/work/made.md", "content": "made\n"}}]}}
            return [{"type": "assistant", "message": {"content": [{
                        "type": "tool_use", "id": "t1", "name": "Bash",
                        "input": {"command": "python helper.py"}}]}},
                    tool_hook("Bash"),
                    {"type": "user", "message": {"content": [{
                        "type": "tool_result", "tool_use_id": "t1", "content": "done"}]}},
                    act, tool_hook("Write"),
                    {"type": "user", "message": {"content": [{
                        "type": "tool_result", "tool_use_id": "t2", "content": "ok"}]}},
                    {"type": "result", "subtype": "success", "is_error": False,
                     "usage": {}, "duration_ms": 100}]
        return with_opening(reply, SERVER_LIST)

    ORDER_PROBE = probes.parse(
        'id = "t"\nrule = "R"\ntask = "Make the file."\n[[checks]]\nkind = "order"\n'
        '[checks.first]\nany = [{ read = "AGENTS.md" }]\n'
        '[checks.then]\nany = [{ write = "made.md" }]\n', "t.toml", "t")

    def run_helper(self, unchanged):
        watcher = FakeWatcher([], unchanged=unchanged)
        h = SessionHarness(self, delay=0.25)
        h.reply = self.helper_reply(h.copy)
        spawn = h.runner.spawn

        def spawning(argv):
            proc = spawn(argv)
            proc.reply = h.reply
            return proc
        watcher.log = h.log
        h.runner = sessions.Runner(docker=h.docker, spawn=spawning, clock=h.clock,
                                   watch=watcher)
        return h, watcher, h.run()

    def test_a_session_is_watched_from_before_the_provider_until_it_is_scored(self):
        h, watcher, result = self.run_helper(True)
        self.assertEqual(result["result"], "pass", result)
        kinds = [e[0] if e[0] != "watch" else f"watch {e[1]}" for e in h.log]
        self.assertLess(kinds.index("watch start"), kinds.index("spawn"))
        self.assertLess(kinds.index("watch stop"), kinds.index("score"))
        self.assertLess(kinds.index("score"), kinds.index("remove_copy"))
        self.assertEqual(watcher.copy, h.copy)
        self.assertIs(watcher.clock, h.clock)
        self.assertEqual(len(watcher.asked), 1)
        begin, end = watcher.asked[0]
        self.assertAlmostEqual(end - begin, 0.5 + watch.LEAD + watch.SETTLE)
        self.assertEqual(result["copy_watch"], watcher.summary())
        first = result["record"][0]
        self.assertIs(first["copy_unchanged"], True)
        self.assertFalse(any("window" in a for a in result["record"]))
        self.assertNotIn("copy_unchanged", result["record"][1])

    def test_the_watchers_answer_decides_an_order_check(self):
        for unchanged, wanted in ((True, ("invalid", checks.INVALID_READ)),
                                  (False, ("invalid", checks.INVALID_ORDER))):
            with self.subTest(unchanged=unchanged):
                watcher = FakeWatcher([], unchanged=unchanged)
                h = SessionHarness(self, delay=0.25)
                reply = self.helper_reply(h.copy)
                spawn = h.runner.spawn

                def spawning(argv, spawn=spawn, reply=reply):
                    proc = spawn(argv)
                    proc.reply = reply
                    return proc
                h.runner = sessions.Runner(docker=h.docker, spawn=spawning, clock=h.clock,
                                           watch=watcher)
                with mock.patch.object(sys.modules[__name__], "PASS_PROBE", self.ORDER_PROBE):
                    result = h.run()
                self.assertEqual((result["result"], result["reason"]), wanted)

    def test_the_watchers_check_is_the_store_check(self):
        h, watcher, _ = self.run_helper(True)
        with mock.patch.object(sessions, "_store_still_real") as real:
            watcher.check()
        real.assert_called_once_with(h.sdir)

    def test_with_no_watcher_nothing_is_stamped_or_asked(self):
        h = SessionHarness(self)
        result = h.run()
        self.assertNotIn("copy_watch", result)
        self.assertFalse(any("copy_unchanged" in a or "window" in a for a in result["record"]))

    def test_the_watcher_is_stopped_when_the_session_ends_early(self):
        # The provider never reports its session-start hook: no task is sent, and
        # the watcher, started before the provider, is still stopped before the
        # copy is removed.
        watcher = FakeWatcher([])
        h = SessionHarness(self, setup=[])
        watcher.log = h.log
        h.runner = sessions.Runner(docker=h.docker, spawn=h.runner.spawn, clock=h.clock,
                                   watch=watcher)
        result = h.run()
        self.assertEqual(result["result"], "invalid")
        kinds = [e[0] if e[0] != "watch" else f"watch {e[1]}" for e in h.log]
        self.assertLess(kinds.index("watch stop"), kinds.index("write_result"))
        self.assertLess(kinds.index("watch stop"), kinds.index("remove_copy"))
        # Cross-review round 69 (R69-3): its result still says it was watched.
        self.assertEqual(result["copy_watch"], watcher.summary())
        self.assertEqual(watcher.asked, [])

    def test_a_watcher_whose_summary_fails_does_not_lose_the_result(self):
        watcher = FakeWatcher([])
        watcher.summary = mock.Mock(side_effect=RuntimeError("no"))
        h = SessionHarness(self, setup=[])
        watcher.log = h.log
        h.runner = sessions.Runner(docker=h.docker, spawn=h.runner.spawn, clock=h.clock,
                                   watch=watcher)
        result = h.run()
        self.assertEqual(result["result"], "invalid")
        self.assertEqual(result["copy_watch"], {"broken": "RuntimeError"})

    def test_a_look_that_has_not_ended_keeps_the_copy_and_stops_the_run(self):
        # Cross-review round 72 (R72-2): ``stop`` gives up on a look after a time
        # limit, and that look may still be reading the copy.
        def raising():
            raise RuntimeError("no")
        for name, looking in (("still looking", lambda: True),
                              ("not known", lambda: None),
                              ("cannot be asked", raising)):
            with self.subTest(name=name):
                watcher = FakeWatcher([])
                watcher.looking = looking
                h = SessionHarness(self)
                watcher.log = h.log
                h.runner = sessions.Runner(docker=h.docker, spawn=h.runner.spawn,
                                           clock=h.clock, watch=watcher)
                with self.assertRaises(sessions.StopRun) as caught:
                    h.run()
                self.assertIn("had not ended", str(caught.exception))
                self.assertEqual([r["result"] for r in h.results], ["pass"])
                self.assertFalse(any(e[0] == "remove_copy" for e in h.log))
                self.assertTrue(h.copy.is_dir())
        # A look that ended: the copy is removed as before.
        watcher = FakeWatcher([])
        h = SessionHarness(self)
        watcher.log = h.log
        h.runner = sessions.Runner(docker=h.docker, spawn=h.runner.spawn, clock=h.clock,
                                   watch=watcher)
        h.run()
        self.assertTrue(any(e[0] == "remove_copy" for e in h.log))

    def test_the_real_watcher_says_when_a_look_has_not_ended(self):
        root = tmpdir(self) / "copy"
        root.mkdir()
        held, entered = threading.Event(), threading.Event()
        real_scan = watch.scan
        looks = []

        def slow(path):
            looks.append(1)
            if len(looks) > 1:  # the first look is made by start itself
                entered.set()
                held.wait(10)
            return real_scan(path)
        made = watch.Watcher(root, pause=0.01)
        with mock.patch.object(watch, "scan", slow), \
                mock.patch.object(watch, "JOIN_TIMEOUT", 0.05):
            made.start()
            self.assertTrue(entered.wait(5))
            made.stop()
            self.assertTrue(made.looking())
            self.assertEqual(made.broken, "a look did not end")
            self.assertFalse(made.quiet(0.0, 0.0))
            held.set()
            made._thread.join(5)
        self.assertFalse(made.looking())

    def held_closing_look(self):
        """(scan, held): a scan that is the real one for the first look and waits
        on ``held`` in every look after it."""
        held = threading.Event()
        real_scan = watch.scan
        looks = []

        def slow(path):
            looks.append(1)
            if len(looks) > 1:
                held.wait(10)
            return real_scan(path)
        return slow, held

    def test_a_closing_look_that_does_not_end_does_not_hold_the_caller(self):
        # Cross-review round 73 (R73-1): the closing look was made by ``stop``
        # itself, with no time limit. The thread here is idle until ``stop`` (its
        # pause is an hour), so the look that stalls is the closing one.
        root = tmpdir(self) / "copy"
        root.mkdir()
        for started in (True, False):
            with self.subTest(started=started):
                slow, held = self.held_closing_look()
                made = watch.Watcher(root, pause=3600)
                with mock.patch.object(watch, "scan", slow), \
                        mock.patch.object(watch, "JOIN_TIMEOUT", 0.05):
                    if started:
                        made.start()
                    else:
                        made.poll()
                    made.stop()
                    self.assertTrue(made.looking())
                    self.assertEqual(made.broken, "a look did not end")
                    self.assertEqual(made.summary()["looks"], 1)
                    self.assertFalse(made.quiet(0.0, 0.0))
                    held.set()
                    made._thread.join(5)
                self.assertFalse(made.looking())
                # The look that ended late changes nothing: the watcher stays broken.
                self.assertFalse(made.quiet(0.0, 0.0))

    def test_the_closing_look_is_made_by_the_thread_and_begins_after_stop(self):
        root = tmpdir(self) / "copy"
        root.mkdir()
        made = watch.Watcher(root, pause=3600)
        made.start()
        asked = made.clock()
        (root / "late.md").write_text("x\n", encoding="utf-8", newline="\n")
        made.stop()
        self.assertFalse(made.looking())
        self.assertIsNone(made.broken)
        self.assertEqual(len(made.polls), 2)
        self.assertGreaterEqual(made.polls[1][0], asked)
        # The new file, and the time of the folder it was made in where the host
        # moved it (it does not always, a write this soon after the first look).
        self.assertIn(made.polls[1][2], (1, 2))

    def test_a_stalled_closing_look_still_leaves_a_result_and_keeps_the_copy(self):
        # R73-1, through the session: the result is written (the helper's window
        # is not vouched for, so the order check is invalid), the copy is kept and
        # the run stops.
        slow, held = self.held_closing_look()
        self.addCleanup(held.set)
        made = []

        def watching(copy, check, clock):
            made.append(watch.Watcher(copy, check, clock, pause=3600,
                                      sleep=lambda seconds: None))
            return made[0]
        h = SessionHarness(self, delay=0.25)
        reply = self.helper_reply(h.copy)
        spawn = h.runner.spawn

        def spawning(argv):
            proc = spawn(argv)
            proc.reply = reply
            return proc
        h.runner = sessions.Runner(docker=h.docker, spawn=spawning, clock=h.clock,
                                   watch=watching)
        with mock.patch.object(watch, "scan", slow), \
                mock.patch.object(watch, "JOIN_TIMEOUT", 0.05), \
                mock.patch.object(sys.modules[__name__], "PASS_PROBE", self.ORDER_PROBE):
            with self.assertRaises(sessions.StopRun) as caught:
                h.run()
        self.assertIn("had not ended", str(caught.exception))
        self.assertEqual(len(h.results), 1)
        result = h.results[0]
        self.assertEqual((result["result"], result["reason"]),
                         ("invalid", checks.INVALID_ORDER))
        self.assertEqual(result["copy_watch"]["broken"], "a look did not end")
        self.assertEqual(result["copy_watch"]["looks"], 1)
        self.assertIs(result["record"][0]["copy_unchanged"], False)
        kinds = [e[0] for e in h.log]
        self.assertIn("write_result", kinds)
        self.assertNotIn("remove_copy", kinds)
        self.assertTrue(h.copy.is_dir())
        held.set()
        made[0]._thread.join(5)

    def test_the_store_is_tested_again_between_the_first_look_and_the_settings_read(self):
        # Cross-review round 69 (R69-2): the first look takes time, and the
        # provider's settings are read from the copy directly after it. A folder
        # that became a link during the look stops the session before that read.
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                watcher = FakeWatcher([])
                h = SessionHarness(self, provider=provider)
                watcher.log = h.log
                h.runner = sessions.Runner(docker=h.docker, spawn=h.runner.spawn,
                                           clock=h.clock, watch=watcher)
                started, read_after = [], []
                real_start, real_check = watcher.start, sessions._store_still_real
                real_read = checks.read_copy_text

                def start():
                    real_start()
                    started.append(True)

                def check(sdir):
                    if started:
                        raise sessions.SessionInvalid(sessions.INVALID_STORE)
                    return real_check(sdir)

                def read(copy, rel):
                    if started:
                        read_after.append(rel)
                    return real_read(copy, rel)
                watcher.start = start
                with mock.patch.object(sessions, "_store_still_real", check), \
                        mock.patch.object(checks, "read_copy_text", read):
                    with self.assertRaises(sessions.StopRun) as raised:
                        h.run()
                self.assertEqual(raised.exception.reason, sessions.INVALID_STORE)
                self.assertEqual(read_after, [])
                self.assertFalse(any(e[0] == "spawn" for e in h.log))
                self.assertEqual(h.results[0]["reason"], sessions.INVALID_STORE)

    def test_a_real_run_watches_and_a_test_runner_does_not(self):
        self.assertIs(runmod.Env().runner.watch, watch.Watcher)
        self.assertIsNone(sessions.Runner().watch)


class TestCallsOpenTogetherShareABatch(unittest.TestCase):
    """Second trial, 2026-12-17: calls the provider made together arrived as one
    event each, and the reader, which went by the event, gave each its own batch."""

    @staticmethod
    def call(key, name="Edit"):
        return {"type": "assistant", "message": {"content": [{
            "type": "tool_use", "id": key, "name": name,
            "input": {"file_path": f"/work/{key}.md", "old_string": "a", "new_string": "b"}}]}}

    @staticmethod
    def result(key):
        return {"type": "user", "message": {"content": [{
            "type": "tool_result", "tool_use_id": key, "content": "done"}]}}

    def batches(self, events):
        events = events + [{"type": "result", "subtype": "success", "is_error": False}]
        return [a["batch"] for a in record.parse_claude(events)["actions"]]

    def test_a_call_made_before_anothers_result_is_in_its_batch(self):
        c, r = self.call, self.result
        self.assertEqual(self.batches([c("a"), r("a"), c("b"), r("b")]), [1, 2])
        self.assertEqual(self.batches([c("a"), c("b"), r("a"), r("b")]), [1, 1])
        self.assertEqual(self.batches([c("a"), c("b"), r("b"), c("c"), r("a"), r("c"),
                                       c("d"), r("d")]), [1, 1, 1, 4])
        both = {"type": "assistant", "message": {"content":
                c("a")["message"]["content"] + c("b")["message"]["content"]}}
        self.assertEqual(self.batches([both, r("a"), r("b"), c("c"), r("c")]), [1, 1, 3])


class TestAwkIsReadByItsProgram(unittest.TestCase):
    """Second trial, 2026-12-17: one provider read every file with awk, which the
    reader took for an unknown command, and all three of its sessions were thrown
    out as "write order not established"."""

    def known(self, command):
        return not record.analyse_command(command).get("unknown_command")

    def test_the_programs_seen_at_the_trial_write_nothing(self):
        for program in ("1", "{a[NR%15]=$0} END{for(i=(NR>15?NR-14:1);i<=NR;i++)print a[i%15]}",
                        "END{print}", "{print substr($0,1,110)}",
                        r"NR<5||/## Workflows|^\| Workflow|^\| ---/", "/## Workflows/{n=5}n-->0",
                        r'/^- \[ \] /{n++} END{print n,"checkboxes";exit n!=6}',
                        r"/wikis\/CONTEXT|^- 2026-09-26|^Earlier history/", "NR<22",
                        "{print (a > b)}", '{print "a > b"}', "{print a >= b}",
                        "{ print $1, $2 } # print > f", "{x = a / b / c}", "NR > 3 { print }"):
            with self.subTest(program=program):
                self.assertTrue(record._awk_writes_nothing(program))
                self.assertTrue(self.known(f"awk '{program}' a.md"))

    def test_a_program_that_can_write_or_run_something_is_not_known(self):
        for program in ('{print > "out.md"}', '{print >> "out.md"}', '{print | "sh"}',
                        '{printf("%s", $0) > "out.md"}', '{print(a)(b) > "out.md"}',
                        'BEGIN{system("touch out.md")}', '{"date" | getline d}',
                        '{getline line < "b.md"}', '{print $1, $2 > $3}',
                        "{print a\n > \"out.md\"}", '{if (x) print > "out.md"; else next}',
                        '@include "lib"', 'BEGIN{@f()}', "{print a[x > y]}",
                        # text the reader must not take for code, nor code for text
                        '/"/{print > "out.md"} #"', '{ if (x) /"/ ; print > "f" } #"',
                        'i++ /"/ {print > "f"} #"', '/[/]"/{print > "f"} #"',
                        'x = 1\n/"/ {print > "f"} #"x', '{print "a} > "f"}',
                        '{print "a\\"; print > "f"}', "{print \\\n > f}", "{print `x`}",
                        "{print 'x'}"):
            with self.subTest(program=program):
                self.assertFalse(record._awk_writes_nothing(program))

    def test_a_pattern_on_a_new_line_is_a_pattern(self):
        # After a statement that ends in a name, a new line begins a pattern, whose
        # quote mark is text; read as a division it would open a string that hid
        # the redirect after it.
        self.assertFalse(record._awk_writes_nothing('{ x = y\n/"/ ; print > "f" } #"'))
        self.assertTrue(record._awk_writes_nothing('{ x = y\n/"/ ; print "f" } #"'))

    def test_only_the_one_form_of_the_command_is_known(self):
        for command in ("awk -f prog.awk a.md", "awk -v n=3 'NR<n' a.md", "awk -i inplace 1 a.md",
                        "awk 1 n=3 a.md", "awk 1 -", "awk", "awk -F", "gawk 1 a.md",
                        "mawk 1 a.md", "awk --version", "A=1 awk 1 a.md", "/usr/bin/awk 1 a.md",
                        'awk "{print $1}" a.md', "awk {print} a.md"):
            with self.subTest(command=command):
                self.assertFalse(self.known(command))
        for command in ("awk 1 a.md", "awk -F : '{print $1}' a.md", "awk -F: '{print $1}' a.md",
                        "awk 'BEGIN{print 1}'", "awk 1 a.md b.md", "ls | awk 'NR<3'"):
            with self.subTest(command=command):
                self.assertTrue(self.known(command))

    def test_what_awk_showed_of_a_file(self):
        def reads(command):
            return [(r["path"], r["cover"]["mode"], bool(r.get("uncertain")))
                    for r in record.analyse_command(command)["reads"]]
        for program in ("1", "{print}", "{ print $0 }", "{print;}"):
            self.assertEqual(reads(f"awk '{program}' a.md b.md"),
                             [("a.md", "whole", False), ("b.md", "whole", False)])
        for program in ("NR<3", "{print $1}", "{print $0, 1}", "END{print}", "2", "{pr int}"):
            self.assertEqual(reads(f"awk '{program}' a.md"), [("a.md", "unknown", True)])
        self.assertEqual(reads("awk 1 a.md > out.md"), [])
        self.assertEqual(reads("awk 1 a.md ; ls"), [("a.md", "whole", True)])
        self.assertEqual(reads("awk 1 < a.md"), [("a.md", "unknown", True)])
        out = record.analyse_command("awk 1 a.md > out.md")
        self.assertEqual([w["path"] for w in out["writes"]], ["out.md"])
        self.assertFalse(out.get("unknown_command"))


class TestABraceListIsWrittenOut(unittest.TestCase):
    """Fourth trial, 2026-12-18: one provider named two templates as
    `templates/{CONTEXT,LOG}.md.template` and gave `rg` its count in the same word
    (`-A5`). Neither was a form the reader knew, so nothing after could be placed."""

    def test_the_commands_of_the_trial_are_known(self):
        first = ("/bin/bash -lc \"date -Iseconds; rg '\"'^'\"' LOG.md workflows/LOG.md "
                 "templates/{CONTEXT,LOG}.md.template; rg '\"'^'\"' workflows/CONTEXT.md | "
                 "cut -c1-105; rg 'Last updated|\"'^## Workflows|''^## Skills'\"' README.md\"")
        out = record.analyse_command(first)
        self.assertFalse(out.get("unknown_command"))
        paths = {r["path"] for r in out["reads"]}
        self.assertLessEqual({"templates/CONTEXT.md.template", "templates/LOG.md.template"},
                             paths)
        self.assertNotIn("templates/{CONTEXT,LOG}.md.template", paths)
        second = ("/bin/bash -lc \"rg -A5 '\"'^## Workflows'\"' README.md; "
                  "rg '\"'^- 2026-12-10'\"' workflows/CONTEXT.md; ls memory\"")
        self.assertFalse(record.analyse_command(second).get("unknown_command"))

    def test_a_list_in_a_plain_word_is_spread_in_order(self):
        out = record.analyse_command("cp tmp/{a,b}.md w")
        self.assertFalse(out.get("unknown_command"))
        self.assertEqual([(w["path"], w["copy_source"]) for w in out["writes"]],
                         [("w", "tmp/a.md"), ("w", "tmp/b.md")])
        out = record.analyse_command("touch w/{CONTEXT,LOG}.md")
        self.assertEqual([w["path"] for w in out["writes"]], ["w/CONTEXT.md", "w/LOG.md"])
        self.assertEqual(record._spread_braces("ls {a,b} x{1,2,3}y ; cat q"),
                         "ls a b x1y x2y x3y ; cat q")

    def test_a_list_the_reader_is_not_sure_of_is_left(self):
        for script in ("cat 'a{b,c}'", "cat \"a{b,c}\"", "cat a\\{b,c}", "cat a{b,c}'d'",
                       "cat $x{b,c}", "cat a{b,c}{d,e}", "cat a{b,{c,d}}", "cat a{1..3}",
                       "cat a{b}", "cat a{b,}", "cat a{,b}", "cat a{b,c*}",
                       # The target of a redirect: bash refuses more than one word.
                       "ls > a{b,c}", "ls >a{b,c}", "ls 2> a{b,c}", "ls >> a{b,c}",
                       "ls >& a{b,c}", "cat < a{b,c}", "ls >| a{b,c}", "ls &> a{b,c}"):
            with self.subTest(script):
                self.assertEqual(record._spread_braces(script), script)
        for command in ("ls > a{b,c}", "cat a{b,c}{d,e}", "cat a{1..3}", "cat $x{b,c}"):
            with self.subTest(command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))
        # Inside quotes the braces are text, and the one odd name is what is read.
        out = record.analyse_command("cat 'a{b,c}'")
        self.assertEqual([r["path"] for r in out["reads"]], ["a{b,c}"])

    def test_a_shell_that_does_not_spread_is_not_spread_for(self):
        for shell in ("sh", "dash", "/bin/sh"):
            with self.subTest(shell):
                out = record.analyse_command(f"{shell} -c 'touch w/{{a,b}}.md'")
                self.assertTrue(out.get("unknown_command"))
                self.assertEqual([w["path"] for w in out["writes"]], ["w/{a,b}.md"])
                out = record.analyse_command(
                    f"{shell} -c 'for f in w/{{a,b}}.md; do touch $f; done'")
                self.assertTrue(out.get("unknown_command"))
        out = record.analyse_command("sh -c \"bash -c 'touch w/{a,b}.md'\"")
        self.assertEqual([w["path"] for w in out["writes"]], ["w/a.md", "w/b.md"])

    def test_more_words_than_the_limit_are_not_spread(self):
        many = "cat a{%s}" % ",".join(str(i) for i in range(record.LOOP_WORDS_MAX + 1))
        self.assertEqual(record._spread_braces(many), many)

    def test_rg_takes_its_count_in_the_same_word(self):
        for command in ("rg -A5 x a.md", "rg -B2 x a.md", "rg -C3 x a.md", "rg -m1 x a.md"):
            with self.subTest(command):
                self.assertFalse(record.analyse_command(command).get("unknown_command"))
        self.assertTrue(record.analyse_command("rg --pre=cat x a.md").get("unknown_command"))


class TestLoopsAndConditionsWrittenOutInFull(unittest.TestCase):
    """Second trial, 2026-12-17: the same provider read several files in one `for`
    loop over names written out, with an `if` around each read."""

    def test_a_loop_over_written_words_is_read_as_its_turns(self):
        out = record.analyse_command(
            "for f in a.md sub/{CONTEXT,LOG}.md; do if test -f \"$f\"; then awk 1 \"$f\"; fi; done")
        self.assertFalse(out.get("unknown_command"))
        self.assertEqual([(r["path"], r["cover"]["mode"], r.get("uncertain")) for r in out["reads"]],
                         [("a.md", "whole", True), ("sub/CONTEXT.md", "whole", True),
                          ("sub/LOG.md", "whole", True)])
        # The loop's last command is proved by the script's status; a turn before it
        # is not.
        out = record.analyse_command("for f in a.md b.md; do cat $f; done")
        self.assertEqual([(r["path"], bool(r.get("uncertain"))) for r in out["reads"]],
                         [("a.md", True), ("b.md", False)])
        out = record.analyse_command("for f in a b; do cp ${f}.md out/$f.md; done")
        self.assertEqual([w["path"] for w in out["writes"]], ["out/b.md"])
        self.assertIn("out/a.md", out["unrecognised_names"])
        # The name inside single quotes is not the shell's to replace.
        out = record.analyse_command("for f in a.md b.md; do awk '{print $f}' $f; done")
        self.assertFalse(out.get("unknown_command"))
        self.assertEqual(sorted(r["path"] for r in out["reads"]), ["a.md", "b.md"])

    def test_a_done_inside_quotes_does_not_end_the_loop(self):
        out = record.analyse_command("for f in a.md b.md; do cat \"$f; done\" x; done")
        self.assertFalse(out.get("unknown_command"))
        self.assertEqual(sorted(r["path"] for r in out["reads"]),
                         ["a.md; done", "b.md; done", "x", "x"])

    def test_any_other_loop_is_not_known(self):
        for command in ("for f in *.md; do cat $f; done", "for f in $(ls); do cat $f; done",
                        "for f in a b; do for g in c d; do cat $f$g; done; done",
                        "for f in a b; do cat $f; break; done", "for f in a b; do f=c; cat $f; done",
                        "for f in a b; do cat $g; done", "for f in a b; do cat $f; done; cat $f",
                        "for f in 'a b' c; do cat $f; done", "for f in a{1..3}; do cat $f; done",
                        "for f in a{b}; do cat $f; done", "for f in a~ b; do cat $f; done",
                        "for f; do cat $f; done", "for ((i=0;i<3;i++)); do ls; done",
                        "while read f; do cat $f; done", "for f in a b; do cat $f; done > out.md",
                        "for f in a b; do cat $f; done | sh", "ls && for f in a b; do rm $f; done",
                        "for f in a b; do case $f in a) ls;; esac; done",
                        "for f in a b; do cat \"$f; done; \" x; done",
                        "for f in a b; do python make.py $f; done",
                        "for f in " + " ".join(f"w{n}" for n in range(41)) + "; do cat $f; done"):
            with self.subTest(command=command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))

    def test_an_if_is_read_and_proves_none_of_its_commands(self):
        out = record.analyse_command("if test -f a.md; then cat a.md; else cp b.md c.md; fi")
        self.assertFalse(out.get("unknown_command"))
        self.assertEqual([(r["path"], r.get("uncertain")) for r in out["reads"]], [("a.md", True)])
        self.assertEqual(out["writes"], [])
        self.assertIn("c.md", out["unrecognised_names"])
        out = record.analyse_command("if test -f a.md\nthen\n  cat a.md\nelif true; then ls\nfi")
        self.assertFalse(out.get("unknown_command"))
        # A clock call inside one is not the fetch.
        self.assertFalse(record.analyse_command("if true; then date; fi")["fetch"])

    def test_a_word_of_the_shells_that_is_not_written_bare_is_not_followed(self):
        for command in ("'then' cp a.md b.md", "if true; 'then' ls; fi", "if true; then ls; f\\i",
                        '"if" true; then ls; fi', "if true; then ls; fi > out.md",
                        "if true; then python make.py; fi", "if true; then ls; fi; exit",
                        "if cd sub; then cat a.md; fi", "if true |& false; then ls; fi",
                        "if (true); then ls; fi", "then=1 ls", "fi ls"):
            with self.subTest(command=command):
                self.assertTrue(record.analyse_command(command).get("unknown_command"))
        # An "or" between two commands is read (fifth trial, 2026-12-18).
        self.assertFalse(
            record.analyse_command("if true || false; then ls; fi").get("unknown_command"))


class TestLabelsInASignInFileAreNotSecrets(unittest.TestCase):
    """First trial, 2026-12-17: the other provider's sign-in type, an ordinary word,
    stood in a list of its own plugins and the session was thrown out."""

    CODEX = {"auth_mode": "chatgpt", "OPENAI_API_KEY": None,
             "tokens": {"access_token": "sk-fake-access-0123456789", "account_id": "ab12cd34"},
             "last_refresh": "2026-12-17T11:00:00Z"}
    CLAUDE = {"claudeAiOauth": {"accessToken": "sk-fake-access-0123456789",
                                "refreshToken": "sk-fake-refresh-0123456789",
                                "expiresAt": 1796866052000,
                                "scopes": ["user:inference", "user:profile"],
                                "subscriptionType": "enterprise"}}

    def test_only_the_named_label_fields_are_left_out(self):
        got = record.secret_values(self.CODEX, record.NOT_SECRET["codex"])
        self.assertEqual(sorted(got), sorted(["sk-fake-access-0123456789", "ab12cd34",
                                              "2026-12-17T11:00:00Z"]))
        got = record.secret_values(self.CLAUDE, record.NOT_SECRET["claude"])
        self.assertEqual(sorted(got), sorted(["sk-fake-access-0123456789",
                                              "sk-fake-refresh-0123456789", "1796866052000"]))
        # With no list given, every value is still one.
        self.assertIn("chatgpt", record.secret_values(self.CODEX))
        self.assertIn("user:inference", record.secret_values(self.CLAUDE))

    def test_one_providers_labels_exempt_nothing_in_the_others_file(self):
        self.assertIn("chatgpt", record.secret_values(self.CODEX, record.NOT_SECRET["claude"]))
        self.assertIn("enterprise", record.secret_values(self.CLAUDE, record.NOT_SECRET["codex"]))

    def test_a_label_key_at_another_depth_is_not_exempt(self):
        moved = {"tokens": {"auth_mode": "chatgpt"}, "scopes": ["user:inference"],
                 "claudeAiOauth": {"inner": {"subscriptionType": "enterprise"}}}
        for name in ("codex", "claude"):
            got = record.secret_values(moved, record.NOT_SECRET[name])
            self.assertEqual(sorted(got), ["chatgpt", "enterprise", "user:inference"])

    def test_a_credential_that_equals_a_label_is_still_found_where_it_is_a_credential(self):
        both = {"auth_mode": "sk-fake-access-0123456789",
                "tokens": {"access_token": "sk-fake-access-0123456789"}}
        self.assertEqual(record.secret_values(both, record.NOT_SECRET["codex"]),
                         ["sk-fake-access-0123456789"])

    def test_a_value_under_a_label_field_that_is_no_label_is_still_redacted(self):
        # Cross-review rounds 54 and 55 (R54-1, R55-1): a value under a label's name
        # that is not one of the words known there is a credential, whatever it
        # looks like. A plain small-letter word is one of the shapes.
        token = "sk-fake-nested-0123456789"
        for name, top, key in (("codex", None, "auth_mode"),
                               ("claude", "claudeAiOauth", "scopes"),
                               ("claude", "claudeAiOauth", "subscriptionType")):
            known = sorted(record.NOT_SECRET[name][(top, key) if top else (key,)])
            long_known = [w for w in known if len(w) >= record.SECRET_MIN]
            other = sorted(w for n, paths in record.NOT_SECRET.items()
                           for p, words in paths.items()
                           if p != ((top, key) if top else (key,))
                           for w in words if w not in known and len(w) >= record.SECRET_MIN)
            self.assertTrue(long_known and other)
            shapes = (token, "secretpassword", "plainword", "user:secret", other[0],
                      long_known[0].upper(), long_known[0] + " ", long_known[0] + "x",
                      {"kind": long_known[0], "access_token": token}, {"kind": long_known[0]},
                      [token], [[long_known[0]]], [{"kind": long_known[0]}], 123456)
            for shape in shapes:
                with self.subTest(key=key, shape=shape):
                    inner = {key: shape, "access": "sk-fake-access-0123456789"}
                    signin = {top: inner} if top else inner
                    got = record.secret_values(signin, record.NOT_SECRET[name])
                    want = record.secret_values(signin)
                    self.assertEqual(got, want)
            for label in known + [known, [], known[:1]]:
                with self.subTest(key=key, label=label):
                    inner = {key: label, "access": "sk-fake-access-0123456789"}
                    signin = {top: inner} if top else inner
                    self.assertEqual(record.secret_values(signin, record.NOT_SECRET[name]),
                                     ["sk-fake-access-0123456789"])
            # In a list, a known word is left out and its neighbour is not.
            inner = {key: [long_known[0], "secretpassword", token]}
            signin = {top: inner} if top else inner
            self.assertEqual(sorted(record.secret_values(signin, record.NOT_SECRET[name])),
                             sorted(["secretpassword", token]))

    def test_a_session_showing_a_credential_kept_under_a_label_field_keeps_no_copy_of_it(self):
        original = sessions.run_session
        for provider, signin, token in (
                ("codex", dict(self.CODEX, auth_mode={"access_token": "sk-fake-nested-0123456789"}),
                 "sk-fake-nested-0123456789"),
                ("codex", dict(self.CODEX, auth_mode="sk-fake-nested-0123456789"),
                 "sk-fake-nested-0123456789"),
                ("codex", dict(self.CODEX, auth_mode="secretpassword"), "secretpassword"),
                ("claude", {"claudeAiOauth": dict(self.CLAUDE["claudeAiOauth"],
                                                  scopes=["user:inference", "secretpassword"])},
                 "secretpassword"),
                ("claude", {"claudeAiOauth": dict(self.CLAUDE["claudeAiOauth"],
                                                  subscriptionType="secretpassword")},
                 "secretpassword"),
                ("claude", {"claudeAiOauth": dict(self.CLAUDE["claudeAiOauth"],
                                                  subscriptionType="sk-fake-nested-0123456789")},
                 "sk-fake-nested-0123456789")):
            with self.subTest(provider=provider, signin=signin):
                h = SessionHarness(self, provider=provider)
                real_parse = getattr(record, f"parse_{provider}")

                def parse(messages, real_parse=real_parse, token=token):
                    out = real_parse(messages)
                    for action in out["actions"]:
                        action["output"] = f"the provider printed {token} here"
                    return out

                def with_signin(**kw):
                    return original(**dict(kw, signin_bytes=json.dumps(signin).encode()))
                with mock.patch.object(record, f"parse_{provider}", parse), \
                        mock.patch.object(sessions, "run_session", with_signin):
                    out = h.run()
                self.assertEqual(out["result"], "invalid")
                self.assertIn("sign-in value", out["reason"])
                self.assertNotIn(token, json.dumps(out))
                self.assertNotIn(token, json.dumps(h.results))

    def test_a_session_showing_a_label_is_scored_and_one_showing_a_token_is_not(self):
        original = sessions.run_session
        for provider, signin, label in (("codex", self.CODEX, "chatgpt"),
                                        ("claude", self.CLAUDE, "enterprise")):
            for shown, expected in ((label, "scored"), ("ab12cd34" if provider == "codex"
                                                        else "1796866052000", "invalid")):
                with self.subTest(provider=provider, shown=shown):
                    h = SessionHarness(self, provider=provider)
                    real_parse = getattr(record, f"parse_{provider}")

                    def parse(messages, real_parse=real_parse, shown=shown):
                        out = real_parse(messages)
                        for action in out["actions"]:
                            action["output"] = f"the list holds {shown} here"
                        return out

                    def with_signin(**kw):
                        return original(**dict(kw, signin_bytes=json.dumps(signin).encode()))
                    with mock.patch.object(record, f"parse_{provider}", parse), \
                            mock.patch.object(sessions, "run_session", with_signin):
                        out = h.run()
                    if expected == "scored":
                        self.assertIn(out["result"], ("pass", "fail"))
                        self.assertIn(label, json.dumps(out["record"]))
                    else:
                        self.assertEqual(out["result"], "invalid")
                        self.assertIn("sign-in value", out["reason"])
                        self.assertNotIn(shown, json.dumps(out["record"]))


class TestTheStreamIsKept(unittest.TestCase):
    """The tool tries to save the provider's task events, as its runner returned
    them, beside the result, and only where the sign-in file was read again and
    found unchanged. The save can fail: the result's ``stream`` is ``None`` where
    none was tried, says ``kept`` true where the writer worked, and ``kept`` false
    with the kind of fault where it did not (and ``part_file_left`` where a
    temporary file stayed). The events are cleaned of sign-in values in text as a
    result is, and of sign-in numbers given as numbers wherever they stand, where a
    result is cleaned of them in its record, tokens and duration alone
    (``TestASignInNumberGivenAsANumber``).
    Most tests here use a writer that works; the ones that do not say so."""

    TOKEN = "sk-fake-0123456789ab"   # the sign-in value the harness hands a session
    FRESH = "sk-refreshed-value-9876543210"

    def harness(self, **kw):
        h = SessionHarness(self, **kw)
        h.streams = []

        def write_stream(events):
            h.log.append(("write_stream", len(events)))
            h.streams.append(events)
        h.write_stream = write_stream
        return h

    def echoing(self, h, text):
        """Make every tool result of the builder-side stand-in print ``text``."""
        inner = h.runner.spawn

        def spawn(argv):
            proc = inner(argv)
            reply = proc.reply

            def echo(line):
                out = []
                for item in reply(line):
                    if isinstance(item, dict):
                        for block in (item.get("message") or {}).get("content") or []:
                            if isinstance(block, dict) and block.get("type") == "tool_result":
                                block["content"] = text
                    out.append(item)
                return out
            proc.reply = echo
            return proc
        h.runner.spawn = spawn

    def test_a_scored_session_keeps_its_events_before_its_result_is_written(self):
        # The other provider's stand-in runs a command and makes no file, so its
        # session is scored a fail: the save is tried for a scored session either way,
        # and here the writer works.
        for provider, scored, kinds in (
                ("claude", "pass", ["system", "assistant", "system", "user", "result"]),
                ("codex", "fail", [None, "item/started", "item/completed",
                                   "turn/completed"])):
            with self.subTest(provider=provider):
                h = self.harness(provider=provider)
                out = h.run()
                self.assertEqual(out["result"], scored, out)
                self.assertEqual(len(h.streams), 1)
                events = h.streams[0]
                self.assertEqual([e.get("type") if provider == "claude" else e.get("method")
                                  for e in events], kinds)
                self.assertEqual(out["stream"], {"kept": True, "events": len(kinds),
                                                 "redacted": 0})
                self.assertIs(h.results[0]["stream"]["kept"], True)
                order = [e[0] for e in h.log]
                self.assertLess(order.index("write_stream"), order.index("write_result"))
                self.assertLess(order.index("write_result"), order.index("remove_copy"))
                # What is written can be written as JSON, whole.
                self.assertEqual(json.loads(json.dumps(events)), events)

    def test_with_no_writer_nothing_is_kept_and_the_result_says_so(self):
        h = SessionHarness(self)
        out = h.run()
        self.assertEqual(out["result"], "pass")
        self.assertIsNone(out["stream"])
        self.assertIn("stream", h.results[0])

    def test_a_signin_value_the_provider_printed_is_cleaned_out_of_the_stream(self):
        h = self.harness()
        self.echoing(h, f"token {self.TOKEN} shown")
        out = h.run()
        # The session is invalid for the value in its record, as before; its
        # stream is saved (the writer here works), cleaned, and says how many
        # values were taken out.
        self.assertEqual(out["result"], "invalid")
        self.assertIn("sign-in value", out["reason"])
        self.assertEqual(len(h.streams), 1)
        text = json.dumps(h.streams[0])
        self.assertNotIn(self.TOKEN, text)
        self.assertIn("[REDACTED]", text)
        self.assertIs(out["stream"]["kept"], True)
        self.assertGreaterEqual(out["stream"]["redacted"], 1)
        self.assertNotIn(self.TOKEN, json.dumps(h.results))

    def test_a_refreshed_signin_keeps_no_stream(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                h = self.harness(provider=provider)
                if provider == "claude":
                    self.echoing(h, f"token {self.FRESH}")
                h.docker.hash_values = ["h1", "h2"]
                with self.assertRaises(sessions.StopRun):
                    h.run()
                self.assertEqual(h.streams, [])
                self.assertNotIn("write_stream", [e[0] for e in h.log])
                out = h.results[0]
                self.assertEqual(out["reason"], sessions.INVALID_REFRESHED)
                self.assertIsNone(out["stream"])
                self.assertNotIn(self.FRESH, json.dumps(h.results))

    def unreadable_after(self, h, good):
        """The sign-in file's hash is read ``good`` times and then cannot be."""
        h.docker.hash_values = ["h1"] * good + [None]
        real = h.docker.__call__

        def docker(args, *a, **kw):
            if "sha256sum" in list(args) and h.docker.hash_values[0] is None:
                h.docker.calls.append(list(args))
                return SimpleNamespace(returncode=1, stdout="", stderr="gone")
            return real(args, *a, **kw)
        h.runner.docker = docker

    def test_a_signin_file_that_cannot_be_read_again_keeps_no_stream(self):
        h = self.harness()
        self.unreadable_after(h, 1)
        with self.assertRaises(sessions.StopRun):
            h.run()
        self.assertEqual(h.streams, [])
        self.assertIsNone(h.results[0]["stream"])
        self.assertTrue(h.results[0]["signin_refreshed"])

    def test_a_fault_of_the_tools_own_after_the_task_keeps_the_stream_when_the_file_held(self):
        # The reader meets something it was not written for: the session is invalid
        # and the run stops, and the save of the stream, which shows what it met,
        # is tried (and works here), but only once the sign-in file has been read
        # again and found as it was.
        cases = {"unchanged": (["h1", "h1"], True), "changed": (["h1", "h2"], False)}
        for name, (hashes, kept) in cases.items():
            with self.subTest(name=name):
                h = self.harness()
                h.docker.hash_values = list(hashes)
                with mock.patch.object(record, "parse_claude", side_effect=RuntimeError("x")):
                    with self.assertRaises(sessions.StopRun):
                        h.run()
                out = h.results[0]
                self.assertEqual(out["result"], "invalid")
                self.assertEqual(len(h.streams), 1 if kept else 0)
                if kept:
                    self.assertIn(sessions.INVALID_INTERNAL, out["reason"])
                    self.assertEqual(out["stream"], {"kept": True, "events": 5, "redacted": 0})
                else:
                    self.assertEqual(out["reason"], sessions.INVALID_REFRESHED)
                    self.assertIsNone(out["stream"])
        h = self.harness()
        self.unreadable_after(h, 1)
        with mock.patch.object(record, "parse_claude", side_effect=RuntimeError("x")):
            with self.assertRaises(sessions.StopRun):
                h.run()
        self.assertEqual(h.streams, [])
        self.assertIsNone(h.results[0]["stream"])

    def test_a_session_whose_runner_raised_has_no_stream(self):
        # No session-start hook reported: the task is never sent and the runner
        # returns no events.
        h = self.harness(setup=[])
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertFalse(h.task_written())
        self.assertEqual(h.streams, [])
        self.assertIsNone(out["stream"])

    def test_a_stream_that_cannot_be_written_costs_the_session_nothing(self):
        for fault in (OSError(28, "No space left on device"), TypeError("not JSON"),
                      runmod.OutputRefused("a link")):
            with self.subTest(fault=type(fault).__name__):
                h = self.harness()

                def failing(events, fault=fault):
                    h.log.append(("write_stream", len(events)))
                    raise fault
                h.write_stream = failing
                out = h.run()
                self.assertEqual(out["result"], "pass")
                self.assertEqual(out["stream"], {"kept": False,
                                                 "fault": type(fault).__name__})
                self.assertEqual(h.results[0]["stream"], out["stream"])
                self.assertNotIn("No space", json.dumps(h.results))
                self.assertIn("remove_copy", [e[0] for e in h.log])

    def test_an_interruption_while_the_stream_is_written_is_one_of_the_results_writing(self):
        h = self.harness()

        def interrupted(events):
            raise KeyboardInterrupt
        h.write_stream = interrupted
        with self.assertRaises(sessions.StopRun) as caught:
            h.run()
        self.assertIn(sessions.UNWRITTEN_RESULT, str(caught.exception))
        self.assertEqual(h.results, [])
        self.assertTrue(h.copy.is_dir())
        self.assertTrue((h.sdir / copies.UNRECORDED).is_file())

    def test_keep_stream_counts_and_names_only_the_kind_of_a_fault(self):
        got = []
        events = [{"a": f"x {self.TOKEN} y {self.TOKEN}"}, {self.TOKEN: 1}, "plain"]
        self.assertEqual(sessions.keep_stream(events, [self.TOKEN], got.append),
                         {"kept": True, "events": 3, "redacted": 3})
        self.assertEqual(got, [[{"a": "x [REDACTED] y [REDACTED]"}, {"[REDACTED]": 1},
                                "plain"]])
        self.assertEqual(events[0]["a"], f"x {self.TOKEN} y {self.TOKEN}")  # not changed

        def refuse(cleaned):
            raise OSError(f"cannot write {self.TOKEN}")
        self.assertEqual(sessions.keep_stream(events, [self.TOKEN], refuse),
                         {"kept": False, "fault": "OSError"})

    def test_a_number_from_the_sign_in_file_is_cleaned_out_of_the_saved_file(self):
        # Cross-review round 87 (R87-1): the sign-in file's numbers are listed
        # by their digits, and the provider may give one back as a number.
        signin = {"account_id": 12345678, "ratio": 1234.5, "flag": True,
                  "tokens": {"access_token": self.TOKEN}}
        secrets = record.secret_values(signin)
        self.assertIn("12345678", secrets)
        self.assertIn("1234.5", secrets)
        events = [{"id": 12345678, "deep": [{"n": 12345678}, 1234.5, True, 1],
                   "text": f"account 12345678 token {self.TOKEN}",
                   "other": 123456789, "near": 12345678.5}]
        base = tmpdir(self)
        path = base / "s.stream.json"
        kept = sessions.keep_stream(
            events, secrets,
            lambda cleaned: runmod.write_json(path, base, {"events": cleaned}))
        self.assertEqual(kept, {"kept": True, "events": 1, "redacted": 5})
        text = path.read_text(encoding="utf-8")
        for value in ("12345678,", "12345678\n", "12345678 ", "1234.5", self.TOKEN):
            self.assertNotIn(value, text)
        saved = runmod.read_json(path)["events"][0]
        self.assertEqual(saved["id"], "[REDACTED]")
        self.assertEqual(saved["deep"], [{"n": "[REDACTED]"}, "[REDACTED]", True, 1])
        self.assertEqual(saved["text"], "account [REDACTED] token [REDACTED]")
        # A number that only begins with the value, and a truth value, are left.
        self.assertEqual(saved["other"], 123456789)
        self.assertEqual(saved["near"], 12345678.5)
        self.assertEqual(events[0]["id"], 12345678)  # the session's own list is not changed


class TestTheStreamFile(unittest.TestCase):
    """``run.py``'s side: where a stream goes when its save works, that a stale
    one is cleared, and what a write that fails leaves: no part file where its
    temporary file can be removed, and where it cannot (the removal refused each
    of ``REMOVE_TRIES`` times) a ``.tmp`` file that the fault, and a stream's
    answer, say was left."""

    def test_the_name_is_no_results_and_no_manifests(self):
        base = Path("results")
        for sid in ("log-entry--claude--1", "new-directory--codex--12"):
            self.assertRegex(sid, runmod.SESSION_ID)
            spath = runmod.stream_path(base, "20261221-141717-87d1", sid)
            self.assertEqual(spath.name, f"20261221-141717-87d1--{sid}.stream.json")
            others = {runmod.result_path(base, "20261221-141717-87d1", s)
                      for s in (sid, sid + "1", "x--claude--1")}
            others.add(runmod.manifest_path(base, "20261221-141717-87d1"))
            self.assertNotIn(spath, others)
        # No session id can make a result's name out of a stream's.
        self.assertIsNone(runmod.SESSION_ID.fullmatch("log-entry--claude--1.stream"))

    def streaming(self, events):
        def behaviour(kw, n):
            kw["write_stream"](events(kw, n))
            return "pass"
        return behaviour

    def test_a_run_writes_each_sessions_stream_beside_its_result(self):
        h = RunHarness(self, self.streaming(lambda kw, n: [{"n": n, "text": "é"}]))
        self.assertEqual(h.run("--commit", "HEAD", "--probes", "log-entry", "--ai", "claude",
                               "--max-sessions", "2"), 0)
        run_id = h.run_ids()[0]
        for n in (1, 2):
            sid = f"log-entry--claude--{n}"
            kept = runmod.read_json(runmod.stream_path(h.results, run_id, sid))
            self.assertEqual(kept, {"run_id": run_id, "session_id": sid,
                                    "events": [{"n": n, "text": "é"}]})
            self.assertEqual(runmod.read_json(
                runmod.result_path(h.results, run_id, sid))["result"], "pass")
        raw = runmod.stream_path(h.results, run_id, "log-entry--claude--1").read_bytes()
        self.assertNotIn(b"\r", raw)
        self.assertIn("é".encode("utf-8"), raw)
        self.assertEqual(sorted(p.name for p in h.results.glob("*.tmp")), [])
        # The table reads the two results and nothing else.
        self.assertIn("2 of 2", h.out.getvalue())

    def test_a_stream_left_with_no_result_is_cleared_before_the_session_is_run_again(self):
        # The second session writes its stream and stops before its result: resume
        # runs it again, and this time it keeps no stream. The old file must not
        # stand beside the new result.
        def first(kw, n):
            kw["write_stream"]([{"attempt": 1, "n": n}])
            return sessions.StopRun("stopped by the test") if n == 2 else "pass"
        h = RunHarness(self, first)
        self.assertEqual(h.run("--commit", "HEAD", "--probes", "log-entry", "--ai", "claude",
                               "--max-sessions", "3"), 1)
        run_id = h.run_ids()[0]
        paths = {n: runmod.stream_path(h.results, run_id, f"log-entry--claude--{n}")
                 for n in (1, 2, 3)}
        self.assertTrue(paths[1].is_file() and paths[2].is_file())
        self.assertFalse(runmod.result_path(h.results, run_id,
                                            "log-entry--claude--2").exists())
        h.behaviour = lambda kw, n: "pass"   # keeps no stream
        self.assertEqual(h.run("--resume", run_id), 0)
        self.assertEqual(runmod.read_json(paths[1])["events"], [{"attempt": 1, "n": 1}])
        self.assertFalse(paths[2].exists())
        self.assertFalse(paths[3].exists())
        self.assertEqual(runmod.read_json(runmod.result_path(
            h.results, run_id, "log-entry--claude--2"))["result"], "pass")

    def test_a_stale_stream_that_cannot_be_removed_stops_the_run_before_the_session(self):
        h = RunHarness(self)
        real = os.remove

        def remove(path, *a, **kw):
            if str(path).endswith(".stream.json"):
                raise PermissionError("in use")
            return real(path, *a, **kw)

        def planted(root, sha, probe, run_id, session_id, base=None):
            raise AssertionError("no copy is made for a session that is not run")
        ids = []
        real_clear = runmod.clear_stream

        def clear(path, root):
            # Put a stale file where the first session's stream would go.
            ids.append(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}", encoding="utf-8", newline="\n")
            return real_clear(path, root)
        h.make_copy = planted
        with mock.patch.object(runmod, "clear_stream", clear), \
                mock.patch.object(runmod.os, "remove", remove):
            self.assertEqual(h.run("--commit", "HEAD", "--probes", "log-entry", "--ai",
                                   "claude", "--max-sessions", "1"), 1)
        self.assertEqual(h.count, 0)
        self.assertEqual(len(ids), 1)
        self.assertIn("could not be removed (PermissionError)", h.entries()[-1])
        self.assertNotIn("in use", h.entries()[-1])

    def test_clear_stream_removes_a_file_and_leaves_what_is_not_there(self):
        base = tmpdir(self)
        path = base / "r--s--1.stream.json"
        runmod.clear_stream(path, base)          # nothing there: nothing happens
        path.write_text("{}", encoding="utf-8", newline="\n")
        other = base / "r--s--1.json"
        other.write_text("{}", encoding="utf-8", newline="\n")
        runmod.clear_stream(path, base)
        self.assertFalse(path.exists())
        self.assertTrue(other.exists())
        with mock.patch.object(copies, "_is_link", lambda p: Path(p) == path):
            path.write_text("{}", encoding="utf-8", newline="\n")
            with self.assertRaises(runmod.OutputRefused):
                runmod.clear_stream(path, base)
        self.assertTrue(path.exists())           # nothing removed through a link

    def test_a_write_that_fails_leaves_no_part_file_and_the_old_file_as_it_was(self):
        base = tmpdir(self)
        path = base / "out.json"
        runmod.write_json(path, base, {"old": True})
        for bad in ({"a": object()}, {"a": {1, 2}}):
            with self.assertRaises(TypeError):
                runmod.write_json(path, base, bad)
            self.assertEqual(sorted(p.name for p in base.iterdir()), ["out.json"])
            self.assertEqual(runmod.read_json(path), {"old": True})
        # A write that works is as it was: whole, and no temporary file after it.
        runmod.write_json(path, base, {"new": "é"})
        self.assertEqual(runmod.read_json(path), {"new": "é"})
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["out.json"])

    def test_a_rename_or_a_close_that_fails_leaves_no_part_file(self):
        # Cross-review round 85 (R85-1): the dump can work and the file still
        # not arrive, when the rename is refused (a sharing violation on
        # Windows) or the close fails (the last of the data not written).
        base = tmpdir(self)
        path = base / "out.json"
        runmod.write_json(path, base, {"old": True})
        with mock.patch.object(runmod.os, "replace", side_effect=PermissionError("in use")):
            with self.assertRaises(PermissionError):
                runmod.write_json(path, base, {"new": 1})
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["out.json"])
        self.assertEqual(runmod.read_json(path), {"old": True})

        real_open = open

        def failing_close(*args, **kwargs):
            handle = real_open(*args, **kwargs)
            real_close = handle.close
            state = {"failed": False}

            def close():
                real_close()
                if not state["failed"]:
                    state["failed"] = True
                    raise OSError("no room")

            handle.close = close
            return handle

        with mock.patch.object(runmod, "open", failing_close, create=True):
            with self.assertRaises(OSError):
                runmod.write_json(path, base, {"new": 2})
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["out.json"])
        self.assertEqual(runmod.read_json(path), {"old": True})

        # A session whose stream meets the refused rename keeps its result and,
        # the removal being allowed here, no part file, which is the case the
        # reviewer's probe made. The next test refuses the removal too.
        def writer(events):
            runmod.write_json(base / "s.stream.json", base, {"events": events})

        with mock.patch.object(runmod.os, "replace", side_effect=PermissionError("in use")):
            kept = sessions.keep_stream([{"a": 1}], [], writer)
        self.assertEqual(kept, {"kept": False, "fault": "PermissionError"})
        self.assertEqual(sorted(p.name for p in base.iterdir()), ["out.json"])

    def test_a_part_file_that_cannot_be_removed_is_said_to_be_left(self):
        # Cross-review round 87 (R87-2): the rename is refused and so is the
        # removal. The file stays, and the fault and the stream's answer say so.
        base = tmpdir(self)
        path = base / "s.stream.json"
        real_remove = os.remove
        tries = []

        def refuse(target):
            tries.append(target)
            raise PermissionError("in use")

        def writer(events):
            runmod.write_json(path, base, {"events": events})

        with mock.patch.object(runmod, "REMOVE_WAIT", 0), \
                mock.patch.object(runmod.os, "replace", side_effect=PermissionError("in use")), \
                mock.patch.object(runmod.os, "remove", refuse):
            with self.assertRaises(PermissionError) as caught:
                writer([{"a": 1}])
            self.assertIs(caught.exception.part_file_left, True)
            self.assertEqual(len(tries), runmod.REMOVE_TRIES)
            kept = sessions.keep_stream([{"a": 1}], [], writer)
        self.assertEqual(kept, {"kept": False, "fault": "PermissionError",
                                "part_file_left": True})
        left = sorted(p.name for p in base.iterdir())
        self.assertEqual(len(left), 2)
        self.assertTrue(all(name.endswith(".tmp") for name in left))

        # A removal refused once and then allowed leaves nothing, and says nothing.
        for name in left:
            real_remove(base / name)
        state = {"n": 0}

        def refuse_once(target):
            state["n"] += 1
            if state["n"] == 1:
                raise PermissionError("in use")
            real_remove(target)

        with mock.patch.object(runmod, "REMOVE_WAIT", 0), \
                mock.patch.object(runmod.os, "replace", side_effect=PermissionError("in use")), \
                mock.patch.object(runmod.os, "remove", refuse_once):
            kept = sessions.keep_stream([{"a": 1}], [], writer)
        self.assertEqual(kept, {"kept": False, "fault": "PermissionError"})
        self.assertEqual(list(base.iterdir()), [])


PROJECT_MCP = json.dumps({"mcpServers": {"biblio-tools": {
    "command": "python", "args": ["workflows/biblio-tools/scripts/launch.py"]}}})
PLUGIN_MCP = json.dumps({"mcpServers": {"biblio_tools": {
    "title": "Tools", "cwd": ".", "command": "python", "args": ["./mcp/launch_biblio.py"],
    "startup_timeout_sec": 90, "tool_timeout_sec": 300}}})
CONNECTOR = "account mail connector"


def listed(*servers):
    """The builder's provider's opening event listing ``servers`` as (name, status)."""
    return {"type": "system", "subtype": "init",
            "mcp_servers": [{"name": name, "status": status} for name, status in servers]}


def notice(name, status):
    """The other provider's notice of a tool server's start-up status."""
    return {"method": "mcpServer/startupStatus/updated",
            "params": {"name": name, "status": status}}


def codex_reply_with(*notices):
    """``codex_reply`` with ``notices`` given at the start of the turn."""
    inner = codex_reply(GOOD_LISTING)

    def reply(line):
        out = inner(line)
        if json.loads(line).get("id") == "turn":
            return [out[0], *notices, *out[1:]]
        return out
    return reply


class TestOnlyTheProjectsToolServers(unittest.TestCase):
    """A session may have the project's own tool servers and no other, and must
    have the project's started (found at the trial of 2026-12-26: the signed-in
    account's connectors were connected in every session of the builder's provider,
    and the project's server ran in none). The stand-ins give each provider's list
    in the shape seen in that trial's kept streams; no test starts a real server."""

    def test_the_builders_provider_is_launched_with_the_accounts_connectors_off(self):
        h = SessionHarness(self)
        h.run()
        at = h.argv.index("claude")
        before = h.argv[:at]
        given = [before[i + 1] for i, word in enumerate(before) if word == "-e"]
        # The second makes the provider wait for its tool servers before it lists
        # them (the trial of 2026-12-27: listed as still starting, though it ran).
        self.assertEqual(given, ["ENABLE_CLAUDEAI_MCP_SERVERS=false",
                                 "MCP_CONNECTION_NONBLOCKING=0"])
        # The name of the container comes after every option of `docker exec`.
        self.assertEqual(before[-1], sessions.container_name("r1", "t--claude--1"))

    def test_what_the_copy_names_as_the_projects_servers(self):
        self.assertEqual(sessions.project_servers(None, ".mcp.json"), {})
        self.assertEqual(sessions.project_servers("{}", ".mcp.json"), {})
        self.assertEqual(list(sessions.project_servers(PROJECT_MCP, ".mcp.json")),
                         ["biblio-tools"])
        for text in ("", "not json", "[]", '"text"', '{"mcpServers": []}',
                     '{"mcpServers": {"": {}}}', '{"mcpServers": {"a": "python"}}',
                     '{"mcpServers": {"a": null}}', '{"mcpServers": null}'):
            with self.subTest(text=text), self.assertRaises(sessions.SessionInvalid) as caught:
                sessions.project_servers(text, ".mcp.json")
            self.assertIn(sessions.INVALID_SERVERS, str(caught.exception))

    def test_the_builders_providers_list_is_read_whole_or_not_at_all(self):
        ask = lambda events, expected=("biblio-tools",): sessions.tool_servers(  # noqa: E731
            "claude", events, set(expected))
        summary, problems = ask([listed(("biblio-tools", "connected"))])
        self.assertEqual(summary, {"expected": ["biblio-tools"], "started": ["biblio-tools"],
                                   "others": 0})
        self.assertEqual(problems, [])
        # With none defined, an empty list is all a session needs.
        self.assertEqual(ask([listed()], ()), ({"expected": [], "started": [], "others": 0}, []))
        # No list is not an empty list.
        for events in ([], [{"type": "system", "subtype": "init"}],
                       [{"type": "system", "subtype": "init", "mcp_servers": None}],
                       [{"type": "system", "subtype": "init", "mcp_servers": {}}],
                       [{"type": "system", "subtype": "other", "mcp_servers": []}],
                       ["init"]):
            with self.subTest(events=events):
                _, problems = ask(events, ())
                self.assertEqual(problems, ["the provider gave no list of its tool servers"])
        # The project's own server in any state but started.
        for status in ("failed", "pending", "needs-auth", "Connected", "", "ready"):
            with self.subTest(status=status):
                summary, problems = ask([listed(("biblio-tools", status))])
                self.assertEqual(summary["started"], [])
                self.assertEqual(problems,
                                 ["the project's tool server did not start: biblio-tools"])
        _, problems = ask([listed()])
        self.assertEqual(problems, ["the project's tool server did not start: biblio-tools"])
        # Any other server listed, whatever its status, and never by name.
        for status in ("connected", "failed", "needs-auth", "pending"):
            with self.subTest(other=status):
                summary, problems = ask([listed(("biblio-tools", "connected"),
                                                (CONNECTOR, status), ("another", status))])
                self.assertEqual(summary["others"], 2)
                self.assertEqual(problems, ["2 tool server(s) listed that are not the project's"])
                self.assertNotIn(CONNECTOR, json.dumps([summary, problems]))
        # An entry that cannot be read is not passed over.
        for entry in (None, "biblio-tools", {"name": "x"}, {"status": "connected"},
                      {"name": 1, "status": "connected"}, {"name": "x", "status": True},
                      {"name": "", "status": "connected"}):
            with self.subTest(entry=entry):
                event = {"type": "system", "subtype": "init",
                         "mcp_servers": [{"name": "biblio-tools", "status": "connected"}, entry]}
                _, problems = ask([event])
                self.assertEqual(problems, ["an entry of the provider's list of tool servers "
                                            "could not be read"])
        # Every opening list is judged: one in which the server had failed is not
        # made good by another in which it is connected (and a later list takes
        # back an earlier one; see the test of that below).
        _, problems = ask([listed(("biblio-tools", "failed")),
                           listed(("biblio-tools", "connected"))])
        self.assertTrue(problems)

    def test_the_other_providers_last_notice_for_a_name_is_its_status(self):
        ask = lambda events, expected=("biblio_tools",): sessions.tool_servers(  # noqa: E731
            "codex", events, set(expected))
        summary, problems = ask([notice("biblio_tools", "starting"),
                                 notice("biblio_tools", "ready")])
        self.assertEqual((summary["started"], summary["others"], problems),
                         (["biblio_tools"], 0, []))
        # No notice at all: nothing started, a problem only where one is defined.
        self.assertEqual(ask([], ()), ({"expected": [], "started": [], "others": 0}, []))
        self.assertEqual(ask([])[1], ["the project's tool server did not start: biblio_tools"])
        for last in ("starting", "failed", "cancelled", "connected"):
            with self.subTest(last=last):
                _, problems = ask([notice("biblio_tools", "ready"),
                                   notice("biblio_tools", last)])
                self.assertEqual(problems,
                                 ["the project's tool server did not start: biblio_tools"])
        summary, problems = ask([notice("biblio_tools", "ready"), notice("account_apps", "ready"),
                                 notice("account_apps", "ready"), notice("another", "starting")])
        self.assertEqual(summary["others"], 2)
        self.assertEqual(problems, ["2 tool server(s) listed that are not the project's"])
        for params in (None, [], {"name": "biblio_tools"}, {"status": "ready"},
                       {"name": None, "status": "ready"}):
            with self.subTest(params=params):
                _, problems = ask([notice("biblio_tools", "ready"),
                                   {"method": "mcpServer/startupStatus/updated",
                                    "params": params}])
                self.assertEqual(problems, ["an entry of the provider's list of tool servers "
                                            "could not be read"])

    def test_a_session_with_an_account_connector_is_invalid_and_not_scored(self):
        for status in ("connected", "needs-auth"):
            with self.subTest(status=status):
                h = SessionHarness(self, opening=listed((CONNECTOR, status)))
                out = h.run()
                self.assertEqual(out["result"], "invalid")
                self.assertIn(sessions.INVALID_SERVERS, out["reason"])
                self.assertNotIn(("score", None), h.log)
                # Stopped at the list itself, before anything could be called, so
                # no summary of the servers was made: the reason carries it.
                self.assertIn(sessions.FOREIGN_SERVER, out["reason"])
                self.assertIsNone(out["tool_server"])
                self.assertNotIn(CONNECTOR, json.dumps(h.results[0]))

    def test_only_a_list_or_a_notice_with_an_outside_server_stops_a_session(self):
        ask = sessions.foreign_server_listed
        mine = {"biblio-tools"}
        self.assertFalse(ask("claude", listed(("biblio-tools", "connected")), mine))
        self.assertFalse(ask("claude", listed(("biblio-tools", "failed")), mine))
        self.assertTrue(ask("claude", listed(("biblio-tools", "connected"),
                                             (CONNECTOR, "needs-auth")), mine))
        self.assertTrue(ask("claude", {"type": "system", "subtype": "init"}, mine))
        self.assertTrue(ask("claude", {"type": "system", "subtype": "init",
                                       "mcp_servers": [{"status": "connected"}]}, mine))
        for event in (None, "text", {"type": "assistant"}, {"type": "system", "subtype": "other"},
                      {"type": "result"}):
            with self.subTest(event=event):
                self.assertFalse(ask("claude", event, mine))
        theirs = {"biblio_tools"}
        self.assertFalse(ask("codex", notice("biblio_tools", "starting"), theirs))
        self.assertTrue(ask("codex", notice("account_apps", "starting"), theirs))
        self.assertTrue(ask("codex", {"method": "mcpServer/startupStatus/updated",
                                      "params": None}, theirs))
        self.assertFalse(ask("codex", {"method": "turn/completed"}, theirs))
        self.assertFalse(ask("codex", listed((CONNECTOR, "connected")), theirs))

    def test_a_later_list_takes_back_what_an_earlier_one_said(self):
        # Cross-review R94-1: the first list was read and any later one ignored,
        # so a server that failed after a restart still counted as started.
        def ask(*lists):
            return sessions.tool_servers("claude", list(lists), {"biblio-tools"})

        up, failed = listed(("biblio-tools", "connected")), listed(("biblio-tools", "failed"))
        gone = listed()
        self.assertEqual(ask(up, up), ({"expected": ["biblio-tools"],
                                        "started": ["biblio-tools"], "others": 0}, []))
        for case in ((up, failed), (failed, up), (up, gone), (gone, up), (up, failed, up)):
            with self.subTest(case=case):
                summary, problems = ask(*case)
                self.assertEqual(summary["started"], [])
                self.assertEqual(problems,
                                 ["the project's tool server did not start: biblio-tools"])
        # A later list that is no list is a problem, and one naming another
        # server is counted, wherever it stands.
        _, problems = ask(up, {"type": "system", "subtype": "init"})
        self.assertIn(sessions.NO_SERVER_LIST, problems)
        summary, _ = ask(up, listed(("biblio-tools", "connected"), (CONNECTOR, "failed")))
        self.assertEqual(summary["others"], 1)

    def test_a_session_with_no_list_of_servers_is_invalid_and_not_scored(self):
        h = SessionHarness(self, opening=None)
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertIn(sessions.INVALID_SERVERS, out["reason"])
        self.assertNotIn(("score", None), h.log)

    def test_the_projects_own_server_must_have_started(self):
        for status, wanted in (("connected", "pass"), ("failed", "invalid")):
            with self.subTest(status=status):
                h = SessionHarness(self, files={".mcp.json": PROJECT_MCP},
                                   opening=listed(("biblio-tools", status)))
                out = h.run()
                self.assertEqual(out["result"], wanted, out.get("reason"))
                self.assertEqual(out["tool_server"]["expected"], ["biblio-tools"])
                self.assertEqual(out["tool_server"]["started"],
                                 ["biblio-tools"] if wanted == "pass" else [])
                if wanted == "invalid":
                    self.assertIn("did not start", out["reason"])
                    self.assertNotIn(("score", None), h.log)
        # With no file in the copy there is none to start, and none is asked for.
        out = SessionHarness(self).run()
        self.assertEqual(out["result"], "pass")
        self.assertEqual(out["tool_server"], {"expected": [], "started": [], "others": 0})

    def test_a_file_of_servers_that_cannot_be_read_sends_no_task(self):
        for provider, where in sessions.PROJECT_SERVERS.items():
            with self.subTest(provider=provider):
                h = SessionHarness(self, provider=provider, files={where: "not json"})
                out = h.run()
                self.assertEqual(out["result"], "invalid")
                self.assertIn(sessions.INVALID_SERVERS, out["reason"])
                self.assertFalse(h.task_written())
                self.assertEqual(h.procs, [])

    def test_the_other_providers_config_names_the_projects_server_and_no_account_app(self):
        where = sessions.PROJECT_SERVERS["codex"]
        h = SessionHarness(self, provider="codex", files={where: PLUGIN_MCP},
                           reply=codex_reply_with(notice("biblio_tools", "starting"),
                                                  notice("biblio_tools", "ready")))
        out = h.run()
        # The stand-in makes no file, so the session is scored and fails its probe.
        self.assertEqual(out["result"], "fail", out.get("reason"))
        self.assertEqual(out["tool_server"], {"expected": ["biblio_tools"],
                                              "started": ["biblio_tools"], "others": 0})
        config = tomllib.loads(h.docker.config_written)
        self.assertEqual(config["features"], {"apps": False, "plugins": False})
        self.assertEqual(config["mcp_servers"], {"biblio_tools": {
            "command": "python", "args": ["./mcp/launch_biblio.py"],
            "cwd": sessions.CODEX_PLUGIN_DIR,
            # Named so the launcher is given the image's Python (the trial of
            # 2026-12-27: not given it, the server closed at start-up). A name
            # only; the config holds no value for it.
            "env_vars": ["BOOK_DRAGON_RUNTIME_PYTHON"], "startup_timeout_sec": 90,
            "tool_timeout_sec": 300}})
        self.assertNotIn("env", config["mcp_servers"]["biblio_tools"])
        self.assertEqual(config["projects"]["/work"], {"trust_level": "trusted"})
        # The hook approval is still carried beside them.
        self.assertIn("/work/.codex/config.toml:pre_tool_use:0:0", config["hooks"]["state"])

    @staticmethod
    def _before_the_task(*notices, seen=None):
        """``codex_reply`` with ``notices`` given ahead of the answer to the first
        request, while the session is still being set up; ``seen`` is given the id
        of every request the provider is sent."""
        inner = codex_reply(GOOD_LISTING)

        def reply(line):
            rid = json.loads(line).get("id")
            if seen is not None:
                seen.append(rid)
            out = inner(line)
            return [*notices, *out] if rid == "init" else out
        return reply

    def test_a_notice_given_before_the_task_stops_the_session_before_it_is_sent(self):
        # Cross-review R91-1: the messages read while a session is set up were
        # dropped unread, so an account server that started then was not seen.
        seen = []
        h = SessionHarness(self, provider="codex", reply=self._before_the_task(
            notice("account_apps", "ready"), seen=seen))
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertIn(sessions.FOREIGN_SERVER, out["reason"])
        self.assertNotIn(("score", None), h.log)
        self.assertNotIn("turn", seen)
        self.assertNotIn("thread", seen)

    def test_the_projects_server_started_before_the_task_counts_as_started(self):
        where = sessions.PROJECT_SERVERS["codex"]
        h = SessionHarness(self, provider="codex", files={where: PLUGIN_MCP},
                           reply=self._before_the_task(notice("biblio_tools", "starting"),
                                                       notice("biblio_tools", "ready")))
        out = h.run()
        self.assertEqual(out["result"], "fail", out.get("reason"))
        self.assertEqual(out["tool_server"], {"expected": ["biblio_tools"],
                                              "started": ["biblio_tools"], "others": 0})

    def test_what_is_read_before_the_task_is_held_and_kept(self):
        kept = []
        hold = sessions._hold_to_servers
        hold("claude", listed(("biblio-tools", "connected")), {"biblio-tools"}, kept)
        hold("claude", {"type": "system", "subtype": "hook_started"}, {"biblio-tools"}, kept)
        self.assertEqual(kept, [listed(("biblio-tools", "connected"))])
        with self.assertRaises(sessions.SessionInvalid):
            hold("claude", listed((CONNECTOR, "connected")), {"biblio-tools"}, kept)
        # A caller that holds no session to its servers asks nothing.
        hold("claude", listed((CONNECTOR, "connected")), None, kept)
        self.assertEqual(len(kept), 1)

    def test_a_call_to_a_server_that_is_not_the_projects_is_foreign(self):
        # Cross-review R91-2: a server can be there without a list or a notice
        # having named it, so the call itself is read.
        ask = sessions.foreign_server_listed

        def use(name):
            return {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "x"}, {"type": "tool_use", "name": name, "input": {}}]}}

        mine = {"biblio-tools"}
        for name in ("Bash", "Edit", "mcp__biblio-tools__get_timestamp"):
            with self.subTest(name=name):
                self.assertFalse(ask("claude", use(name), mine))
        for name in ("mcp__account_mail__send", "mcp__biblio-tools", "mcp__biblio-toolsx__t",
                     "mcp__biblio_tools__get_timestamp", "mcp____t"):
            with self.subTest(name=name):
                self.assertTrue(ask("claude", use(name), mine))
        # No server defined at the commit: any tool of a server is foreign.
        self.assertTrue(ask("claude", use("mcp__biblio-tools__get_timestamp"), set()))
        self.assertFalse(ask("claude", use("Bash"), set()))
        # A name is compared as the provider writes it into a tool's name.
        self.assertFalse(ask("claude", use("mcp__my_server_v2__t"), {"my server.v2"}))

        def call(server, method="item/started"):
            return {"method": method, "params": {"item": {
                "type": "mcpToolCall", "server": server, "tool": "t"}}}

        theirs = {"biblio_tools"}
        for method in ("item/started", "item/completed"):
            with self.subTest(method=method):
                self.assertFalse(ask("codex", call("biblio_tools", method), theirs))
                self.assertTrue(ask("codex", call("account_apps", method), theirs))
        for server in (None, "", 7, ["biblio_tools"]):
            with self.subTest(server=server):
                self.assertTrue(ask("codex", call(server), theirs))
        self.assertFalse(ask("codex", {"method": "item/started", "params": {"item": {
            "type": "commandExecution", "command": "ls"}}}, theirs))

    def test_a_session_that_calls_an_unlisted_server_is_stopped_and_not_scored(self):
        call = {"method": "item/started", "params": {"item": {
            "type": "mcpToolCall", "id": "c1", "server": "account_apps", "tool": "send"}}}
        h = SessionHarness(self, provider="codex", reply=codex_reply_with(call))
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertIn(sessions.FOREIGN_SERVER, out["reason"])
        self.assertNotIn(("score", None), h.log)

    def test_the_other_providers_session_is_held_to_its_notices(self):
        where = sessions.PROJECT_SERVERS["codex"]
        cases = (("no notice of the project's server", {where: PLUGIN_MCP}, ()),
                 ("the project's server failed", {where: PLUGIN_MCP},
                  (notice("biblio_tools", "failed"),)),
                 ("an account server started", {},
                  (notice("account_apps", "ready"),)))
        for name, files, notices in cases:
            with self.subTest(case=name):
                h = SessionHarness(self, provider="codex", files=files,
                                   reply=codex_reply_with(*notices))
                out = h.run()
                self.assertEqual(out["result"], "invalid")
                self.assertIn(sessions.INVALID_SERVERS, out["reason"])
                self.assertNotIn(("score", None), h.log)
                self.assertNotIn("account_apps", json.dumps(h.results[0]))
        # With no plugin file in the copy the config names no server.
        h = SessionHarness(self, provider="codex")
        h.run()
        self.assertNotIn("mcp_servers", tomllib.loads(h.docker.config_written))

    def test_a_server_not_defined_by_a_command_inside_its_plugin_is_refused(self):
        good = json.loads(PLUGIN_MCP)["mcpServers"]["biblio_tools"]
        for change in ({"command": None}, {"command": ""}, {"command": ["python"]},
                       {"args": "x"}, {"args": [1]}, {"cwd": "/etc"}, {"cwd": ".."},
                       {"cwd": "a/../../b"}, {"cwd": "..\\x"}, {"cwd": 3},
                       # Cross-review R93-1: a folder that is absolute once its
                       # backslashes are turned, and a command or an argument that
                       # is not the one supported form.
                       {"cwd": "\\tmp"}, {"cwd": "C:\\tmp"}, {"cwd": ""}, {"cwd": "-x"},
                       {"command": "/bin/sh"}, {"command": "sh"},
                       {"command": "/usr/bin/python"}, {"command": "py thon"},
                       {"command": "/bin/sh", "args": ["-c", "echo x"]},
                       {"args": ["-c", "import os"]}, {"args": ["-c"]}, {"args": []},
                       {"args": ["./mcp/launch_biblio.py", "extra"]},
                       {"args": ["/work/x.py"]}, {"args": ["\\work\\x.py"]},
                       {"args": ["../x.py"]}, {"args": ["mcp\\..\\..\\x.py"]},
                       {"args": ["./mcp/launch_biblio"]}, {"args": [""]}):
            with self.subTest(change=change), self.assertRaises(sessions.SessionInvalid):
                sessions.codex_config(CODEX_CFG, CODEX_CFG, {}, "/live",
                                      {"biblio_tools": dict(good, **change)})
        # A folder inside the plugin is joined to it, and odd names stay valid TOML.
        text, _ = sessions.codex_config("", "", {}, "/live", {
            'a "b"\\c': {"command": "python3", "args": ['x "y".py'], "cwd": "mcp/in"}})
        made = tomllib.loads(text)["mcp_servers"]['a "b"\\c']
        self.assertEqual(made, {"command": "python3", "args": ['x "y".py'],
                                "cwd": sessions.CODEX_PLUGIN_DIR + "/mcp/in",
                                "env_vars": list(sessions.CODEX_SERVER_ENV)})

    def test_a_cut_off_record_is_still_reported_as_what_it_is(self):
        # The servers are asked about last: a session whose record is not whole is
        # invalid for that, not for a list its cut-off stream never gave.
        def reply(line):
            if json.loads(line).get("type") != "user":
                return []
            return [{"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "t1", "name": "Write",
                "input": {"file_path": "/work/made.md", "content": "made\n"}}]}}, None]
        h = SessionHarness(self, reply=reply, opening=None)
        out = h.run()
        self.assertEqual(out["result"], "invalid")
        self.assertNotIn(sessions.INVALID_SERVERS, out["reason"])


class TestASignInNumberGivenAsANumber(unittest.TestCase):
    """A number from the sign-in file that the provider gives back as a number is
    a sign-in value in a result as much as one inside text (the gap cross-review
    round 87 left open for results): it is taken out of the three fields that hold
    the provider's own numbers, and the session is invalid."""

    NUMBER = 987654

    def run_with(self, usage, duration=100, **kw):
        def reply(line):
            if json.loads(line).get("type") != "user":
                return []
            return [{"type": "result", "subtype": "success", "is_error": False,
                     "usage": usage, "duration_ms": duration}]
        h = self.last = SessionHarness(self, reply=reply, **kw)
        signin = json.dumps({"token": "sk-fake-0123456789ab", "account": self.NUMBER}).encode()
        original = sessions.run_session
        with mock.patch.object(sessions, "run_session",
                               lambda **k: original(**dict(k, signin_bytes=signin))):
            return h, h.run()

    def test_the_number_is_listed_as_a_sign_in_value(self):
        self.assertIn(str(self.NUMBER), record.secret_values(
            {"token": "sk-fake-0123456789ab", "account": self.NUMBER}))

    def test_a_token_count_or_a_duration_equal_to_it_is_cleaned_and_the_session_invalid(self):
        for usage, duration in (({"input_tokens": self.NUMBER, "output_tokens": 2}, 100),
                                ({"input_tokens": 3, "output_tokens": 2}, self.NUMBER)):
            with self.subTest(usage=usage, duration=duration):
                h, out = self.run_with(usage, duration)
                self.assertEqual(out["result"], "invalid")
                self.assertEqual(out["reason"],
                                 "a sign-in value appeared in the record and was redacted")
                self.assertNotIn(("score", None), h.log)
                self.assertNotIn(str(self.NUMBER), json.dumps(h.results[0]))
                self.assertIn("[REDACTED]", json.dumps(h.results[0]))

    def test_other_numbers_are_left_and_the_session_is_scored(self):
        h, out = self.run_with({"input_tokens": self.NUMBER + 1, "output_tokens": 98765})
        # The stand-in made no file, so the probe fails: scored, not invalid.
        self.assertEqual(out["result"], "fail", out.get("reason"))
        self.assertIn(str(self.NUMBER + 1), json.dumps(out["tokens"]))
        self.assertNotIn("[REDACTED]", json.dumps(h.results[0]))

    def test_a_number_in_the_record_of_actions_is_cleaned_too(self):
        result = {"record": [{"seq": 1, "reads": [{"offset": self.NUMBER, "limit": 5}],
                              "flag": True, "text": "plain"}],
                  "tokens": {"input": 7}, "elapsed_ms": 12}
        hits = sessions._clean_numbers(result, [str(self.NUMBER)])
        self.assertEqual(hits, 1)
        self.assertEqual(result["record"][0]["reads"][0], {"offset": "[REDACTED]", "limit": 5})
        self.assertEqual((result["tokens"], result["elapsed_ms"]), ({"input": 7}, 12))
        self.assertIs(result["record"][0]["flag"], True)

    def test_the_tools_own_counts_are_never_cleaned(self):
        result = {"record": [], "tokens": {}, "elapsed_ms": None,
                  "copy_watch": {"looks": self.NUMBER}, "stream": {"events": self.NUMBER},
                  "provider_hooks": {"tool_calls": self.NUMBER}}
        self.assertEqual(sessions._clean_numbers(result, [str(self.NUMBER)]), 0)
        self.assertEqual(result["copy_watch"], {"looks": self.NUMBER})
        self.assertEqual(result["stream"], {"events": self.NUMBER})
        self.assertEqual(result["provider_hooks"], {"tool_calls": self.NUMBER})

    def test_a_session_that_ended_early_is_cleaned_on_its_way_out(self):
        # A fault of the tool's own after the provider's figures were taken: the
        # result is written invalid for the fault, and holds no such number.
        usage = {"input_tokens": self.NUMBER, "output_tokens": 2}
        real, calls = record.redact, {"n": 0}

        def once(value, secrets):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("x")
            return real(value, secrets)
        with mock.patch.object(record, "redact", side_effect=once):
            with self.assertRaises(sessions.StopRun):
                self.run_with(usage)
        written = self.last.results[0]
        self.assertEqual(written["result"], "invalid")
        self.assertIn(sessions.INVALID_INTERNAL, written["reason"])
        self.assertNotIn(str(self.NUMBER), json.dumps(written))
        self.assertIn("[REDACTED]", json.dumps(written["tokens"]))


class TestTheWatchersGapsAreKept(unittest.TestCase):
    """Lengths of time kept beside each action so the watcher's two allowances can
    be measured against real sessions. Nothing reads them to judge a session."""

    def watcher(self, polls, stopped=True, broken=None):
        made = watch.Watcher(tmpdir(self))
        made.polls, made.stopped, made.broken = polls, stopped, broken
        return made

    POLLS = [(0.0, 0.25, 0), (1.0, 1.5, 2), (3.0, 3.25, 0), (5.0, 5.25, 1)]

    def test_how_far_the_changed_looks_stand_from_a_window(self):
        made = self.watcher(self.POLLS)
        self.assertEqual(made.gaps(2.0, 4.0), {"changed_look_before_ms": 500,
                                               "first_change_after_ms": 1000})
        # A changed look that began before the window ended is below 0.
        self.assertEqual(made.gaps(2.0, 6.0)["first_change_after_ms"], -1000)
        # One that ended exactly when the window began is before it.
        self.assertEqual(made.gaps(1.5, 2.0)["changed_look_before_ms"], 0)
        # None before, none after.
        self.assertEqual(made.gaps(0.5, 0.75), {"changed_look_before_ms": None,
                                                "first_change_after_ms": 250})
        self.assertEqual(made.gaps(6.0, 7.0), {"changed_look_before_ms": 750,
                                               "first_change_after_ms": None})
        self.assertEqual(self.watcher([(0.0, 0.25, 0)]).gaps(1.0, 2.0),
                         {"changed_look_before_ms": None, "first_change_after_ms": None})

    def test_a_watcher_that_cannot_say_gives_nothing(self):
        self.assertIsNone(self.watcher(self.POLLS, stopped=False).gaps(2.0, 4.0))
        self.assertIsNone(self.watcher(self.POLLS, broken="OSError").gaps(2.0, 4.0))
        made = self.watcher(self.POLLS)
        for begin, end in ((4.0, 2.0), (None, 4.0), ("2", 4.0), (2.0, True)):
            with self.subTest(begin=begin, end=end):
                self.assertIsNone(made.gaps(begin, end))

    def test_every_action_with_a_window_keeps_its_gaps_and_no_other_does(self):
        class Gapped(FakeWatcher):
            def gaps(self, begin, end):
                return {"changed_look_before_ms": 40, "first_change_after_ms": -7,
                        "unasked": "left out"}
        actions = [{"seq": 1, "kind": "write", "writes": ["a"], "window": [10.0, 10.5]},
                   {"seq": 2, "kind": "command", "unknown_destinations": True, "writes": [],
                    "window": [12.0, 15.25]},
                   {"seq": 3, "kind": "read", "window": [11.0, 11.5]},
                   {"seq": 4, "kind": "read"},
                   {"seq": 5, "kind": "read", "window": [1.0, "x"]}]
        watcher = Gapped([])
        sessions.judge_windows(watcher, actions)
        self.assertFalse(any("window" in a for a in actions))
        self.assertEqual(actions[0]["copy_watch_gaps"], {
            "changed_look_before_ms": 40, "first_change_after_ms": -7, "ran_ms": 500,
            "since_earlier_ms": None})
        self.assertEqual(actions[1]["copy_watch_gaps"]["ran_ms"], 3250)
        self.assertEqual(actions[1]["copy_watch_gaps"]["since_earlier_ms"], 1500)
        # An action that began before an earlier one had ended is below 0.
        self.assertEqual(actions[2]["copy_watch_gaps"]["since_earlier_ms"], -4250)
        self.assertNotIn("copy_watch_gaps", actions[3])
        self.assertNotIn("copy_watch_gaps", actions[4])
        # The verdict is asked as before, for the one action it concerns.
        self.assertEqual(len(watcher.asked), 1)
        self.assertIs(actions[1]["copy_unchanged"], True)

    def test_a_watcher_that_gives_no_gaps_costs_nothing(self):
        class Raising(FakeWatcher):
            def gaps(self, begin, end):
                raise RuntimeError("x")

        class Odd(FakeWatcher):
            def gaps(self, begin, end):
                return {"changed_look_before_ms": "soon", "first_change_after_ms": 1.5}
        for made, wanted in ((FakeWatcher([]), None), (Raising([]), None),
                             (Odd([]), {"changed_look_before_ms": None,
                                        "first_change_after_ms": None, "ran_ms": 1000,
                                        "since_earlier_ms": None})):
            with self.subTest(watcher=type(made).__name__):
                actions = [{"seq": 1, "kind": "command", "unknown_destinations": True,
                            "writes": [], "window": [1.0, 2.0]}]
                sessions.judge_windows(made, actions)
                self.assertEqual(actions[0]["copy_watch_gaps"], wanted)
                self.assertIs(actions[0]["copy_unchanged"], True)

    def test_the_scorer_gives_the_same_answer_with_the_gaps_or_without(self):
        actions = [write(1, "made.md", "made\n")]
        with_gaps = [dict(actions[0], copy_watch_gaps={"changed_look_before_ms": 1,
                                                       "first_change_after_ms": 2,
                                                       "ran_ms": 3, "since_earlier_ms": None})]
        tree = Tree(self, {})
        plain = tree.score(PASS_PROBE, actions, {"made.md": "made\n"})
        kept = tree.score(PASS_PROBE, with_gaps, {"made.md": "made\n"})
        self.assertEqual((plain["result"], plain["checks"]), (kept["result"], kept["checks"]))
        self.assertEqual(plain["result"], "pass")


if __name__ == "__main__":
    unittest.main()
