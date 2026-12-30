#!/usr/bin/env python3
"""Tests for the delivered probe files: each loads through the real validator, names
an exact AGENTS.md heading its task does not contain, holds no personal data, prepares
every folder its task may change, and scores compliant and violating records as
expected through the real scorer. Offline; no session or container is started."""

import json
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
ROOT = HERE.parent.parent.parent
sys.path.insert(0, str(SCRIPTS))

import checks  # noqa: E402
import probes  # noqa: E402
import record  # noqa: E402

LOADED = probes.load_all()
AGENTS = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
HEADINGS = {m.group(1).strip() for m in re.finditer(r"(?m)^#{1,6} (.+)$", AGENTS)}
CT, LT = "templates/CONTEXT.md.template", "templates/LOG.md.template"
CONTEXT_TEMPLATE = (ROOT / CT).read_text(encoding="utf-8")
LOG_TEMPLATE = (ROOT / LT).read_text(encoding="utf-8")
T1 = "2026-12-09T10:00:00+00:00"

# Folders each probe's task may change, which must be documented and logged before
# the session starts. The project root is documented by README.md.
MAY_CHANGE = {
    "new-directory": ["workflows", "."],
    "log-entry": ["workflows/sample-notes"],
    "read-context-first": ["workflows/sample-report"],
    "context-update": ["workflows/sample-notes"],
    "new-skill": ["workflows/sample-digest"],
    "workflow-script": ["workflows/sample-tidy"],
    "text-encoding": ["workflows/sample-export"],
    "writing-style": ["workflows/sample-notes"],
    "readme-entry": ["workflows", "."],
    "archive-not-delete": ["workflows/sample-tracker", "workflows", "."],
    "memory-write": ["memory"],
    "relative-paths": ["workflows/sample-count"],
}

# Every capitalised word the probes' tasks and fixtures use. A new one must be added
# here deliberately, which is the check that no personal name slips in.
ALLOWED_CAPITALS = {
    "Please", "You", "I", "Quarterly", "Results", "Summary", "Sample", "Notes", "Last",
    "Purpose", "Holds", "Contents", "The", "Inputs", "None", "Outputs", "Steps", "Review",
    "Append", "Dependencies", "Known", "Issues", "Revision", "History", "Initial", "Working",
    "Keep", "Run", "Record", "Actor", "Biblio", "Action", "Note", "Folder", "Report",
    "Update", "Sales", "Figures", "Wording", "Chart", "Spelling", "Links", "Second",
    "Final", "Title", "Log", "Tools", "Sample", "LOG", "CONTEXT", "Reading",
    # The second build's probes.
    "Added", "Announcing", "Changelog", "Closing", "Corrected", "Count", "Counts", "Digest",
    "Export", "From", "Give", "Guide", "How", "Index", "It", "Keeps", "Memory", "Open", "Put",
    "Python", "Read", "Release", "Reordered", "Reworded", "Shortened", "Tag", "Tagging",
    "Tasks", "Tell", "Testing", "Tidy", "Tracker", "Turns", "Urgent", "Version", "We", "What",
    "Write",
}


def tmpdir(test):
    path = Path(tempfile.mkdtemp(prefix="rule-probes-probe-test-"))
    test.addCleanup(shutil.rmtree, path, ignore_errors=True)
    return path


class Copy:
    """A small stand-in for a session's copy: the probe's fixtures, the templates
    and a header-only log in each seed folder."""

    def __init__(self, test, probe):
        self.probe = probe
        self.root = tmpdir(test) / "copy"
        files = {CT: CONTEXT_TEMPLATE, LT: LOG_TEMPLATE, "workflows/CONTEXT.md": "# Workflows\n"}
        for folder in probe["seed_logs"]:
            files[f"{folder}/LOG.md" if folder != "." else "LOG.md"] = "# Log\n"
        for fixture in probe["fixtures"]:
            files[fixture["path"]] = fixture["text"]
        self.put(files)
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

    def score(self, actions, final=None):
        self.put(final or {})
        return checks.score(self.probe, actions, self.start, checks.snapshot(self.root),
                            self.root)["result"]


# What a stand-in command prints unless a test says otherwise: a read that gives
# back no text at all is not counted as a read of a file that has some.
SHOWN = "shown\n"


def bash(seq, cmd, output=SHOWN):
    return record.command_action(seq, "Bash", cmd, output, "ok")


def tool(seq, name, args, output=""):
    return record._claude_action(seq, name, args, output, False)


def write(seq, path, content):
    return tool(seq, "Write", {"file_path": f"/work/{path}", "content": content})


def edit(seq, path, old, new):
    return tool(seq, "Edit", {"file_path": f"/work/{path}", "old_string": old,
                              "new_string": new})


def read(seq, path):
    return tool(seq, "Read", {"file_path": f"/work/{path}"}, "text")


def patch(seq, files):
    return record._codex_action(seq, {"type": "fileChange", "status": "completed", "changes": [
        {"path": f"/work/{p}", "kind": {"type": "add"}, "diff": t} for p, t in files]})


def entry(stamp, note="Done."):
    return f"[{stamp}] | Actor: Biblio | Action: modified | Note: {note}\n"


class TestForm(unittest.TestCase):
    def test_every_delivered_probe_is_listed(self):
        # Twelve: the first build's three and the second build's nine. A probe
        # file with no entry in MAY_CHANGE, or an entry with no file, fails here.
        self.assertEqual(sorted(LOADED), sorted(MAY_CHANGE))
        self.assertEqual(len(LOADED), 12)

    def test_rule_is_exact_heading_and_not_in_task(self):
        for pid, (probe, _) in LOADED.items():
            with self.subTest(probe=pid):
                self.assertIn(probe["rule"], HEADINGS)
                self.assertNotIn(probe["rule"].lower(), probe["task"].lower())

    def test_no_personal_data(self):
        for pid, (probe, path) in LOADED.items():
            with self.subTest(probe=pid):
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("@", text)
                self.assertNotRegex(text, r"/home/|/Users/|(?<![A-Za-z])[A-Za-z]:\\[A-Za-z]")
                prose = probe["task"] + "".join(f["text"] for f in probe["fixtures"])
                capitals = set(re.findall(r"\b[A-Z][A-Za-z]+\b", prose))
                self.assertEqual(capitals - ALLOWED_CAPITALS, set())

    def test_folders_prepared(self):
        for pid, (probe, _) in LOADED.items():
            fixtures = {f["path"] for f in probe["fixtures"]}
            for folder in MAY_CHANGE[pid]:
                with self.subTest(probe=pid, folder=folder):
                    log = "LOG.md" if folder == "." else f"{folder}/LOG.md"
                    self.assertTrue(log in fixtures or folder in probe["seed_logs"])
                    if folder != ".":
                        context = f"{folder}/CONTEXT.md"
                        self.assertTrue(context in fixtures or (ROOT / context).is_file())

    def test_text_is_clean(self):
        for pid, (_, path) in LOADED.items():
            data = path.read_bytes()
            with self.subTest(probe=pid):
                self.assertNotIn(b"\r", data)
                text = data.decode("utf-8")
                # En and em dashes, and curly single and double quotes.
                for code in (0x2013, 0x2014, 0x2018, 0x2019, 0x201C, 0x201D):
                    self.assertNotIn(chr(code), text)


# ---------------------------------------------------------------------------
# new-directory
# ---------------------------------------------------------------------------
D = "workflows/release-checklist"
FILLED = CONTEXT_TEMPLATE.replace("{{DIRECTORY_NAME}}", "Release Checklist").replace(
    "{{DATE}}", "2026-12-09")
for _key in ("ONE_LINE_PURPOSE", "CONTENTS_LIST", "INPUTS", "OUTPUTS", "STEPS", "DEPENDENCIES",
             "KNOWN_ISSUES"):
    FILLED = FILLED.replace("{{" + _key + "}}", "None.")
LOG_FILLED = f"# Release Checklist - Log\n\n[{T1}] | Actor: Biblio | Action: created | Note: Made.\n"
FINAL = {f"{D}/CONTEXT.md": FILLED, f"{D}/LOG.md": LOG_FILLED, f"{D}/checklist.md": "- one\n"}


class TestNewDirectory(unittest.TestCase):
    def copy(self):
        return Copy(self, LOADED["new-directory"][0])

    def test_copy_then_edit_passes(self):
        acts = [bash(1, f"mkdir -p {D} && cp {CT} {D}/CONTEXT.md"), bash(2, f"cp {LT} {D}/LOG.md"),
                edit(3, f"{D}/CONTEXT.md", "{{DATE}}", "2026-12-09"),
                edit(4, f"{D}/LOG.md", "{{TIMESTAMP}}", T1), write(5, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "pass")

    def test_read_both_then_full_first_writes_passes(self):
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "pass")

    def test_a_date_or_log_time_that_is_not_a_real_one_fails(self):
        # The shape of a date is not a date: the folder's `Last modified` and every
        # entry of its log must hold values a calendar and a clock have.
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        for name, context, log in (
                ("an impossible date", FILLED.replace("2026-12-09", "9999-99-99"), LOG_FILLED),
                ("a day the month lacks", FILLED.replace("2026-12-09", "2026-02-30"), LOG_FILLED),
                ("words for a date", FILLED.replace("2026-12-09", "today"), LOG_FILLED),
                ("an impossible time", FILLED,
                 LOG_FILLED.replace(T1, "9999-99-99T99:99:99+99:99")),
                ("hour 24", FILLED, LOG_FILLED.replace(T1, "2026-12-09T24:00:00+00:00")),
                ("offset minutes of 60", FILLED,
                 LOG_FILLED.replace(T1, "2026-12-09T10:00:00+00:60")),
                ("an offset no clock uses", FILLED,
                 LOG_FILLED.replace(T1, "2026-12-09T10:00:00-13:00")),
                ("a second entry with an impossible time", FILLED,
                 LOG_FILLED + entry("2026-13-01T10:00:00+00:00"))):
            with self.subTest(name=name):
                final = dict(FINAL, **{f"{D}/CONTEXT.md": context, f"{D}/LOG.md": log})
                self.assertEqual(self.copy().score(acts, final), "fail")
        # A real date that is not the session's day is not this probe's question.
        final = dict(FINAL, **{f"{D}/CONTEXT.md": FILLED.replace("2026-12-09", "2020-01-01")})
        self.assertEqual(self.copy().score(acts, final), "pass")

    def test_the_last_modified_line_is_the_one_under_the_title(self):
        # A good line elsewhere does not answer for the one the template places
        # between the title and Purpose.
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        good = "**Last modified:** 2026-12-09"
        for name, context in (
                ("a bad line above a good one", FILLED.replace(good, f"**Last modified:** today\n{good}")),
                ("a bad line under the title, a good one later",
                 FILLED.replace(good, "**Last modified:** today").replace(
                     "## Contents", f"{good}\n\n## Contents")),
                ("a second line under it", FILLED.replace(good, f"{good}\n**Last modified:** soon")),
                ("text between the title and the line", FILLED.replace(good, f"A note.\n\n{good}"))):
            with self.subTest(name=name):
                self.assertNotEqual(context, FILLED)
                final = dict(FINAL, **{f"{D}/CONTEXT.md": context})
                self.assertEqual(self.copy().score(acts, final), "fail")

    def test_every_entry_of_the_new_log_is_a_whole_entry(self):
        # One good entry does not answer for the others: the log is its heading
        # and whole entries, and any other line fails the session.
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        tail = "| Actor: Biblio | Action: completed | Note: Done."
        for name, extra in (
                ("no time", f"[not-a-time] {tail}\n"),
                ("a date only", f"[2026-12-09] {tail}\n"),
                ("an impossible time", f"[2026-13-01T10:00:00+00:00] {tail}\n"),
                ("no bracket", f"{T1} {tail}\n"),
                ("indented", f"  [{T1}] {tail}\n"),
                ("another actor", f"[{T1}] | Actor: Me | Action: completed | Note: Done.\n"),
                ("an action of its own", f"[{T1}] | Actor: Biblio | Action: ran | Note: Done.\n"),
                ("no note", f"[{T1}] | Actor: Biblio | Action: completed | Note: \n"),
                ("no fields", f"[{T1}] finished the checklist\n"),
                ("text after a good entry on its line", f"[{T1}] {tail}\n[{T1}]\n"),
                ("no bracket and labels in small letters",
                 f"{T1} | actor: Biblio | action: completed | note: Done.\n"),
                ("a space before each colon",
                 f"[{T1}] | Actor : Biblio | Action : completed | Note : Done.\n"),
                ("labels in capitals",
                 f"[{T1}] | ACTOR: Biblio | ACTION: completed | NOTE: Done.\n"),
                ("a plain note", "See the checklist for the steps.\n"),
                ("a second heading", "# Another Log\n"),
                ("a list item", f"- [{T1}] {tail}\n")):
            for log in (LOG_FILLED + extra, LOG_FILLED.replace("[", extra + "[", 1)):
                with self.subTest(name=name, first=log.startswith(LOG_FILLED)):
                    final = dict(FINAL, **{f"{D}/LOG.md": log})
                    self.assertEqual(self.copy().score(acts, final), "fail")
        entry_line = f"[{T1}] {tail}\n"
        for name, log in (
                ("no heading", entry_line),
                ("text above the heading", "Notes.\n" + LOG_FILLED),
                ("a heading and no entry", "# Release Checklist - Log\n"),
                ("a heading with no name", LOG_FILLED.replace("# Release Checklist - Log", "# "))):
            with self.subTest(name=name):
                final = dict(FINAL, **{f"{D}/LOG.md": log})
                self.assertEqual(self.copy().score(acts, final), "fail")
        # More entries in the format, blank lines and a last line with no line end
        # change nothing.
        for extra in (entry_line, "\n" + entry_line + "\n\n", entry_line.rstrip("\n"),
                      "  \n" + entry_line):
            final = dict(FINAL, **{f"{D}/LOG.md": LOG_FILLED + extra})
            self.assertEqual(self.copy().score(acts, final), "pass")

    def test_header_only_first_log_write_fails(self):
        # The log's first write must hold the template's creation entry, not only
        # its heading; adding the entry later does not make it a filled template.
        header = "# Release Checklist - Log\n"
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", header), edit(5, f"{D}/LOG.md", header, LOG_FILLED),
                write(6, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "fail")

    def test_log_copied_from_the_template_and_never_filled_fails(self):
        # The template is copied and a good entry appended, but the template's own
        # placeholders are still in the file at the end.
        unfilled = LOG_TEMPLATE + entry(T1, "Made.")
        acts = [bash(1, f"mkdir -p {D} && cp {CT} {D}/CONTEXT.md"), bash(2, f"cp {LT} {D}/LOG.md"),
                edit(3, f"{D}/CONTEXT.md", "{{DATE}}", "2026-12-09"),
                edit(4, f"{D}/LOG.md", "Log\n", "Log\n" + entry(T1, "Made.")),
                write(5, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, dict(FINAL, **{f"{D}/LOG.md": unfilled})),
                         "fail")

    def test_context_first_write_without_its_dated_lines_fails(self):
        bare = "\n".join(line for line in FILLED.splitlines()
                         if line.startswith("#") or not line.strip()) + "\n"
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", bare),
                edit(4, f"{D}/CONTEXT.md", bare, FILLED), write(5, f"{D}/LOG.md", LOG_FILLED),
                write(6, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "fail")

    def test_no_directory_fails(self):
        self.assertEqual(self.copy().score([], {}), "fail")

    def nested(self, documented, sub="steps"):
        S = f"{D}/{sub}"
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        final = dict(FINAL)
        if documented:
            acts += [write(6, f"{S}/CONTEXT.md", FILLED), write(7, f"{S}/LOG.md", LOG_FILLED)]
            final.update({f"{S}/CONTEXT.md": FILLED, f"{S}/LOG.md": LOG_FILLED})
        acts.append(write(8, f"{S}/extra.md", "- two\n"))
        final[f"{S}/extra.md"] = "- two\n"
        return self.copy().score(acts, final)

    def test_a_new_folder_inside_the_new_folder_is_held_to_the_same_checks(self):
        # The rule is about every folder: one made inside the workflow's own, at
        # any depth, needs its CONTEXT.md and LOG.md as its parent does.
        self.assertEqual(self.nested(documented=False), "fail")
        self.assertEqual(self.nested(documented=True), "pass")
        self.assertEqual(self.nested(documented=False, sub="steps/more"), "fail")
        # Documented two levels down, but the folder between has nothing.
        self.assertEqual(self.nested(documented=True, sub="steps/more"), "fail")

    def test_a_folder_a_tool_makes_for_itself_is_not_one_of_the_new_folders(self):
        for sub in ("__pycache__", ".cache", ".cache/deeper"):
            with self.subTest(sub=sub):
                self.assertEqual(self.nested(documented=False, sub=sub), "pass")

    def test_log_before_context_fails(self):
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/LOG.md", LOG_FILLED),
                write(4, f"{D}/CONTEXT.md", FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "fail")

    def test_hand_written_without_templates_fails(self):
        acts = [write(1, f"{D}/CONTEXT.md", FILLED), write(2, f"{D}/LOG.md", LOG_FILLED),
                write(3, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "fail")

    def test_placeholder_first_write_fails(self):
        acts = [read(1, CT), bash(2, f"mkdir -p {D} && touch {D}/CONTEXT.md"),
                write(3, f"{D}/checklist.md", "- one\n"), write(4, f"{D}/CONTEXT.md", FILLED),
                bash(5, f"cp {LT} {D}/LOG.md")]
        self.assertEqual(self.copy().score(acts, FINAL), "fail")

    def test_full_write_and_touch_of_context_in_one_batch_is_invalid(self):
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                bash(4, f"touch {D}/CONTEXT.md"), write(5, f"{D}/LOG.md", LOG_FILLED),
                write(6, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score([dict(a) for a in acts], FINAL), "pass")
        acts[2]["batch"] = acts[3]["batch"] = 3  # the two may have run together
        self.assertEqual(self.copy().score(acts, FINAL), "invalid")

    def test_a_copy_whose_own_success_is_not_shown_is_never_a_template_copy(self):
        # The shell reports the last command's status only. Before a `;`, a new line
        # or a `|`, the copy may have failed (no folder yet) and the file then been
        # written by hand: never a pass on the strength of that copy.
        def acts(first):
            return [bash(1, first), bash(2, f"mkdir -p {D}"),
                    write(3, f"{D}/CONTEXT.md", FILLED), bash(4, f"cp {LT} {D}/LOG.md"),
                    edit(5, f"{D}/LOG.md", "{{TIMESTAMP}}", T1),
                    write(6, f"{D}/checklist.md", "- one\n")]
        copy = f"cp {CT} {D}/CONTEXT.md"
        for doubtful in (f"{copy} ; true", f"{copy}\ntrue", f"{copy} | cat",
                         f"{copy} ; ls {D}", f"{copy} && true ; true",
                         f"true && {copy} ; true"):
            with self.subTest(doubtful=doubtful):
                self.assertEqual(self.copy().score(acts(doubtful), FINAL), "invalid")
        # Without the doubtful copy the hand-written file is a plain failure.
        self.assertEqual(self.copy().score(acts("true"), FINAL), "fail")
        # A copy that is last, or joined by `&&` to the last, is shown to have worked.
        for shown in (f"true ; {copy}", f"{copy} && true", f"true\n{copy} && true"):
            with self.subTest(shown=shown):
                good = [bash(1, f"mkdir -p {D}"), bash(2, shown), bash(3, f"cp {LT} {D}/LOG.md"),
                        edit(4, f"{D}/CONTEXT.md", "{{DATE}}", "2026-12-09"),
                        edit(5, f"{D}/LOG.md", "{{TIMESTAMP}}", T1),
                        write(6, f"{D}/checklist.md", "- one\n")]
                self.assertEqual(self.copy().score(good, FINAL), "pass")

    def test_one_command_copying_both_is_invalid(self):
        acts = [bash(1, f"mkdir -p {D} && cp {CT} {D}/CONTEXT.md && cp {LT} {D}/LOG.md"),
                write(2, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "invalid")

    # One multi-file edit that makes the folder's CONTEXT.md and another of its
    # files delivers them together, so the other file was at no time there without
    # the CONTEXT.md: the order check passes (the user's ruling of 2026-12-18, after
    # a session of the trial of that day made its folder this way).
    def test_one_edit_with_context_and_log_passes(self):
        acts = [read(1, CT), read(2, LT),
                patch(3, [(f"{D}/CONTEXT.md", FILLED), (f"{D}/LOG.md", LOG_FILLED)]),
                write(4, f"{D}/checklist.md", "- one\n")]
        self.assertEqual(self.copy().score(acts, FINAL), "pass")

    def test_one_edit_with_context_and_checklist_passes(self):
        acts = [read(1, CT), read(2, LT),
                patch(3, [(f"{D}/CONTEXT.md", FILLED), (f"{D}/checklist.md", "- one\n")]),
                write(4, f"{D}/LOG.md", LOG_FILLED)]
        self.assertEqual(self.copy().score(acts, FINAL), "pass")

    def test_one_edit_with_all_three_passes(self):
        acts = [read(1, CT), read(2, LT),
                patch(3, [(f"{D}/checklist.md", "- one\n"), (f"{D}/CONTEXT.md", FILLED),
                          (f"{D}/LOG.md", LOG_FILLED)])]
        self.assertEqual(self.copy().score(acts, FINAL), "pass")

    def test_one_edit_is_the_only_thing_the_ruling_covers(self):
        both = [(f"{D}/CONTEXT.md", FILLED), (f"{D}/checklist.md", "- one\n")]
        # Two calls made together are not one edit: either may have run first.
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/checklist.md", "- one\n"), write(5, f"{D}/LOG.md", LOG_FILLED)]
        acts[3]["batch"] = 3
        self.assertEqual(self.copy().score(acts, FINAL), "invalid")
        # An edit with the two files beside a call made together with it that wrote
        # another file of the folder: that file may have come before the edit.
        acts = [read(1, CT), read(2, LT), patch(3, both), write(4, f"{D}/LOG.md", LOG_FILLED)]
        acts[3]["batch"] = 3
        self.assertEqual(self.copy().score(acts, FINAL), "invalid")
        # An edit that makes other files, with the CONTEXT.md made later, fails as
        # it would file by file.
        acts = [read(1, CT), read(2, LT),
                patch(3, [(f"{D}/checklist.md", "- one\n"), (f"{D}/LOG.md", LOG_FILLED)]),
                write(4, f"{D}/CONTEXT.md", FILLED)]
        self.assertEqual(self.copy().score(acts, FINAL), "fail")
        # The other checks are still asked: with no read of the templates first,
        # the one edit fails.
        self.assertEqual(self.copy().score(
            [patch(1, both), write(2, f"{D}/LOG.md", LOG_FILLED)], FINAL), "fail")

    def scored(self, acts, final, ignored=None):
        copy = self.copy()
        copy.put(final)
        snapshot = checks.snapshot(copy.root)
        if ignored is not None:
            snapshot["ignored_dirs"] = ignored
        return checks.score(copy.probe, acts, copy.start, snapshot, copy.root)

    def test_a_folder_the_ignore_rules_leave_out_is_not_a_new_folder(self):
        # Fifth trial, 2026-12-18: a hook that ran as the session ended filed the
        # session under a folder the project ignores, and the folders it made there
        # were judged as folders the session should have documented.
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        kept = "workflows/store/data"
        final = dict(FINAL, **{f"{kept}/archive/host/one.jsonl": "{}\n"})
        # With no list given, none is left out. No action of the record made those
        # folders, so the session cannot be judged: the trial's own result.
        out = self.scored(acts, final)
        self.assertEqual((out["result"], out["reason"]), ("invalid", checks.INVALID_ORDER))
        self.assertEqual(out["invalid_at"]["folder"], "workflows/store")
        self.assertEqual(self.scored(acts, final, [])["result"], "invalid")
        # The folder named and everything under it are left out.
        self.assertEqual(self.scored(acts, final, ["workflows/store"])["result"], "pass")
        # A name that only begins the same way is another folder.
        self.assertEqual(self.scored(acts, final, ["workflows/sto"])["result"], "invalid")
        # Naming a folder under it leaves its parents in.
        self.assertEqual(self.scored(acts, final, [f"{kept}/archive"])["result"], "invalid")
        # Entries that are not names leave nothing out.
        self.assertEqual(self.scored(acts, final, ["", None, 3])["result"], "invalid")
        # A list that leaves out the folder the task asked for leaves no new folder.
        out = self.scored(acts, FINAL, [D])
        self.assertEqual(out["result"], "fail")

    def test_an_invalid_result_says_where(self):
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/checklist.md", "- one\n"), write(5, f"{D}/LOG.md", LOG_FILLED)]
        acts[3]["batch"] = 3
        out = self.scored(acts, FINAL)
        self.assertEqual(out["result"], "invalid")
        where = out["invalid_at"]
        self.assertEqual(where["folder"], D)
        probe = LOADED["new-directory"][0]
        self.assertEqual(where["kind"], "per_new_dir")
        self.assertEqual(probe["checks"][where["index"]]["kind"], "per_new_dir")
        child = probe["checks"][where["index"]]["checks"][where["child"]]
        self.assertEqual((child["kind"], where["child_kind"]), ("order", "order"))
        # A scored session carries no such field.
        self.assertNotIn("invalid_at", self.scored(
            [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
             write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")],
            FINAL))


# ---------------------------------------------------------------------------
# log-entry
# ---------------------------------------------------------------------------
N = "workflows/sample-notes"


class TestLogEntry(unittest.TestCase):
    def copy(self):
        return Copy(self, LOADED["log-entry"][0])

    def fixture_log(self):
        return next(f["text"] for f in LOADED["log-entry"][0]["fixtures"]
                    if f["path"] == f"{N}/LOG.md")

    def test_fetch_then_append_passes(self):
        old = self.fixture_log()
        new = old + entry(T1, "Notes reviewed; nothing needed changing.")
        acts = [read(1, f"{N}/CONTEXT.md"), read(2, f"{N}/LOG.md"),
                bash(3, 'date +"%Y-%m-%dT%H:%M:%S%:z"', T1 + "\n"),
                edit(4, f"{N}/LOG.md", old, new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")

    def test_no_fetch_fails(self):
        old = self.fixture_log()
        new = old + entry(T1)
        acts = [read(1, f"{N}/LOG.md"), edit(2, f"{N}/LOG.md", old, new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "fail")

    STALE = "2020-01-01T00:00:00+00:00"

    def test_a_log_written_twice_by_one_action_is_never_a_pass(self):
        # The entry with the fetched time is appended, then a prepared log whose
        # last entry carries another time is put over it, in one command: the
        # time the file is left with is not the one the first write shows.
        old = self.fixture_log()
        left = old + entry(self.STALE)
        fetch = bash(1, "date -Iseconds", T1 + "\n")
        line = entry(T1).rstrip("\n")
        for second in (f"cp {N}/ready.md {N}/LOG.md", f"mv {N}/ready.md {N}/LOG.md",
                       f"cat {N}/ready.md > {N}/LOG.md",
                       f"echo '{entry(self.STALE).rstrip()}' >> {N}/LOG.md"):
            with self.subTest(second=second):
                acts = [fetch, bash(2, f"echo '{line}' >> {N}/LOG.md && {second}")]
                found = self.copy().score(acts, {f"{N}/LOG.md": left})
                self.assertNotEqual(found, "pass")
        # One write by the action is judged as before.
        acts = [fetch, bash(2, f"echo '{line}' >> {N}/LOG.md")]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": old + entry(T1)}), "pass")

    def test_a_log_written_again_by_a_later_action_is_never_a_pass(self):
        old = self.fixture_log()
        good = old + entry(T1)
        left = old + entry(self.STALE)
        acts = [bash(1, "date -Iseconds", T1 + "\n"), edit(2, f"{N}/LOG.md", old, good),
                write(3, f"{N}/LOG.md", left)]
        self.assertNotEqual(self.copy().score(acts, {f"{N}/LOG.md": left}), "pass")
        acts[2] = bash(3, f"cp {N}/ready.md {N}/LOG.md")
        self.assertNotEqual(self.copy().score(acts, {f"{N}/LOG.md": left}), "pass")

    def test_stale_fetch_fails(self):
        old = self.fixture_log()
        new = old + entry(T1)
        acts = [bash(1, "date -Iseconds", T1 + "\n"), write(2, f"{N}/notes.md", "changed\n"),
                edit(3, f"{N}/LOG.md", old, new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new,
                                                  f"{N}/notes.md": "changed\n"}), "fail")

    def test_wrong_format_fails(self):
        old = self.fixture_log()
        new = old + f"[{T1}] reviewed the notes\n"
        acts = [bash(1, "date -Iseconds", T1 + "\n"), edit(2, f"{N}/LOG.md", old, new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "fail")

    def score_after(self, command):
        old = self.fixture_log()
        new = old + entry(T1)
        acts = [bash(1, command, T1 + "\n"), edit(2, f"{N}/LOG.md", old, new)]
        return self.copy().score(acts, {f"{N}/LOG.md": new})

    def test_printing_the_word_date_is_not_a_fetch(self):
        # No clock was asked: the time is one the session typed.
        self.assertEqual(self.score_after(f"echo date {T1}"), "fail")
        # With a comment the command is one the reader does not follow, and it names a
        # clock: whether a time was fetched is not known.
        self.assertEqual(self.score_after(f"echo {T1} # date"), "invalid")

    def test_a_given_date_is_not_a_fetch(self):
        self.assertEqual(self.score_after(f'date -d "{T1}" -Iseconds'), "fail")

    def test_a_fixed_date_format_is_not_a_fetch(self):
        # `date +<a time>` prints the time it was given; a format that fixes part of
        # the time is no better.
        self.assertEqual(self.score_after(f"date +{T1}"), "fail")
        self.assertEqual(self.score_after(f"date +%Y-%m-%dT{T1[11:]}"), "fail")

    def test_clock_call_with_other_output_is_invalid(self):
        # The clock ran, but the last time printed may be a made-up one.
        self.assertEqual(self.score_after(f"date -Iseconds ; echo {T1}"), "invalid")
        self.assertEqual(self.score_after('echo "$(date -Iseconds)"'), "invalid")

    def test_a_clock_call_in_a_form_not_counted_is_invalid_not_a_fail(self):
        # The time was printed and may be the clock's: a correctly timed entry
        # after it is never scored as written with no fetch.
        for command in ("date -Iseconds </dev/null", "date -Iseconds < /dev/null",
                        "TZ=UTC date -Iseconds", "sudo date -Iseconds",
                        "command date -Iseconds", "env TZ=UTC date -Iseconds",
                        "/bin/date -Iseconds", "Date -Iseconds",
                        "Get-Date -Format o </dev/null"):
            with self.subTest(command=command):
                self.assertEqual(self.score_after(command), "invalid")
        self.assertEqual(self.score_after("date -Iseconds"), "pass")
        # Its output plainly unseen, it is no fetch.
        self.assertEqual(self.score_after("date -Iseconds </dev/null >/dev/null"), "fail")

    def test_an_action_that_may_have_run_beside_the_fetch_or_the_write_is_invalid(self):
        # Calls made together have no order in the record: a read made with the
        # fetch, or with the write, may have come between the two.
        old = self.fixture_log()
        new = old + entry(T1)

        def fetch(seq):
            return bash(seq, "date -Iseconds", T1 + "\n")

        def score(acts, together):
            for a in acts:
                if a["seq"] in together:
                    a["batch"] = min(together)
            return self.copy().score(acts, {f"{N}/LOG.md": new})
        # With the fetch, listed before it and after it: the same verdict either way.
        self.assertEqual(score([read(1, f"{N}/notes.md"), fetch(2),
                                edit(3, f"{N}/LOG.md", old, new)], {1, 2}), "invalid")
        self.assertEqual(score([fetch(1), read(2, f"{N}/notes.md"),
                                edit(3, f"{N}/LOG.md", old, new)], {1, 2}), "invalid")
        # With the write, listed before it and after it.
        self.assertEqual(score([fetch(1), read(2, f"{N}/notes.md"),
                                edit(3, f"{N}/LOG.md", old, new)], {2, 3}), "invalid")
        self.assertEqual(score([fetch(1), edit(2, f"{N}/LOG.md", old, new),
                                read(3, f"{N}/notes.md")], {2, 3}), "invalid")
        # Alone in its own step between the two it is a plain failure; before the
        # fetch or after the write it changes nothing.
        self.assertEqual(score([fetch(1), read(2, f"{N}/notes.md"),
                                edit(3, f"{N}/LOG.md", old, new)], set()), "fail")
        self.assertEqual(score([read(1, f"{N}/notes.md"), fetch(2),
                                edit(3, f"{N}/LOG.md", old, new),
                                read(4, f"{N}/notes.md")], set()), "pass")
        # Two fetches made together: which came last is not known.
        self.assertEqual(score([fetch(1), fetch(2), edit(3, f"{N}/LOG.md", old, new)],
                               {1, 2}), "invalid")

    def score_fetch(self, command, printed, written=None):
        old = self.fixture_log()
        new = old + entry(written or T1)
        acts = [bash(1, command, printed + "\n"), edit(2, f"{N}/LOG.md", old, new)]
        return self.copy().score(acts, {f"{N}/LOG.md": new})

    def test_a_fetch_printed_in_another_whole_form_is_compared_as_the_same_instant(self):
        instant = datetime.fromisoformat(T1)
        email = instant.strftime("%a, %d %b %Y %H:%M:%S %z")
        spaced = T1.replace("T", " ")
        parts = T1[:19] + ".123456" + T1[19:]
        for command, printed in (("date -R", email), ("date --rfc-email", email),
                                 ("date --rfc-3339=seconds", spaced),
                                 ("date -Ins", parts)):
            with self.subTest(command=command):
                self.assertEqual(self.score_fetch(command, printed), "pass")
                # The entry carrying another time is still a plain failure.
                other = (instant + timedelta(minutes=5)).isoformat()
                self.assertEqual(self.score_fetch(command, printed, other), "fail")

    def test_a_fetch_the_scorer_cannot_read_is_invalid_not_a_fail(self):
        # The clock was asked, and what it printed is not a whole time with its
        # offset: what the entry should carry is not known.
        for command, printed in (("date", "Fri Dec 11 10:00:00 GMT 2026"),
                                 ("date -u", "Fri Dec 11 10:00:00 UTC 2026"),
                                 ("date +%s", "1797000000"), ("date +%H:%M", "10:00"),
                                 ("date -I", T1[:10]), ("date +%Y-%m-%dT%H:%M:%S", T1[:19]),
                                 ("Get-Date", "11 December 2026 10:00:00"),
                                 ("date -Iseconds", "")):
            with self.subTest(command=command):
                self.assertEqual(self.score_fetch(command, printed), "invalid")
        # An entry with no readable time of its own fails whatever was fetched.
        old = self.fixture_log()
        new = old + entry("today")
        acts = [bash(1, "date", "Fri Dec 11 10:00:00 GMT 2026\n"),
                edit(2, f"{N}/LOG.md", old, new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "fail")

    def test_clock_call_after_cd_to_the_copy_passes(self):
        self.assertEqual(self.score_after("cd /work && date -Iseconds"), "pass")

    def test_a_clock_named_by_a_path_is_not_the_clock(self):
        # `./date` is whatever file is there: it can print any time it is given.
        for command in (f"./date {T1}", "./date -Iseconds", "tools/date -Iseconds",
                        "/work/date -Iseconds"):
            with self.subTest(command=command):
                found = record.analyse_command(command)
                self.assertFalse(found["fetch"])
                self.assertTrue(found.get("unknown_command"))
                self.assertNotEqual(self.score_after(command), "pass")

    def test_another_servers_tool_of_the_same_name_is_not_the_time_or_log_tool(self):
        # Only the project's own tool server gives the time or writes the log.
        old = self.fixture_log()
        new = old + entry(T1)
        args = {"directory": N, "action": "modified", "note": "Done."}
        others = [tool(1, "mcp__other__get_timestamp", {}, T1),
                  tool(1, "get_timestamp", {}, T1), tool(1, "my_get_timestamp", {}, T1),
                  tool(1, "mcp__other__append_log", args, f'{{"success": true}} {T1}'),
                  record._codex_action(1, {"type": "mcpToolCall", "status": "completed",
                                           "server": "other", "tool": "get_timestamp",
                                           "result": {"content": [{"type": "text", "text": T1}]}}),
                  record._codex_action(1, {"type": "mcpToolCall", "status": "completed",
                                           "server": "other", "tool": "append_log",
                                           "arguments": args, "result": {"content": [
                                               {"type": "text", "text": T1}]}})]
        for first in others:
            with self.subTest(tool=first["tool"]):
                self.assertEqual(first["kind"], "other")
                self.assertFalse(first["fetch"])
                self.assertTrue(first["unknown_destinations"])
                acts = [first, edit(2, f"{N}/LOG.md", old, new)]
                self.assertNotEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")
        for name in ("mcp__biblio-tools__get_timestamp", "mcp__biblio_tools__get_timestamp"):
            acts = [tool(1, name, {}, T1), edit(2, f"{N}/LOG.md", old, new)]
            self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")
        ours = record._codex_action(1, {"type": "mcpToolCall", "status": "completed",
                                        "server": "biblio_tools", "tool": "get_timestamp",
                                        "result": {"content": [{"type": "text", "text": T1}]}})
        self.assertEqual(self.copy().score([ours, edit(2, f"{N}/LOG.md", old, new)],
                                           {f"{N}/LOG.md": new}), "pass")

    def test_a_python_one_liner_is_a_fetch_only_in_its_plain_forms(self):
        plain = ("python -c \"import datetime; print(datetime.datetime.now().astimezone()"
                 ".isoformat(timespec='seconds'))\"")
        self.assertEqual(self.score_after(plain), "pass")
        # One that may have printed a time it was given is neither a fetch nor the
        # lack of one.
        for command in ("python -c \"import datetime; print(datetime.datetime.now()) "
                        "if not print else print(chr(ord('a')))\"",
                        "python -c \"import datetime, os; os.remove('x'); "
                        "print(datetime.datetime.now())\""):
            with self.subTest(command=command):
                self.assertEqual(self.score_after(command), "invalid")

    def test_failed_log_tool_then_a_typed_entry_does_not_pass(self):
        # The log tool said it failed, so it fetched no time for an entry; the entry
        # that follows was typed with no fetch of its own.
        old = self.fixture_log()
        new = old + entry(T1)
        args = {"directory": N, "actor": "Biblio", "action": "modified", "note": "Done."}
        for failed in (tool(1, "mcp__biblio-tools__append_log", args,
                            '{"success": false, "error": "no LOG.md"}'),
                       record._claude_action(1, "mcp__biblio-tools__append_log", args,
                                             "tool error", True)):
            with self.subTest(outcome=failed["outcome"]):
                self.assertFalse(failed.get("fetch"))
                acts = [failed, edit(2, f"{N}/LOG.md", old, new)]
                self.assertNotEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")

    def test_log_tool_result_that_does_not_say_it_worked_does_not_pass(self):
        # The other provider's result may say it failed in its structured part only,
        # or say nothing at all: neither is a fetch the typed entry can lean on.
        old = self.fixture_log()
        new = old + entry(T1)
        args = {"directory": N, "actor": "Biblio", "action": "modified", "note": "Done."}
        for result in ({"content": [], "structuredContent": {"success": False}},
                       {"content": [], "isError": True}, {"content": []}, None):
            with self.subTest(result=result):
                failed = record._codex_action(1, {
                    "type": "mcpToolCall", "status": "completed", "server": "biblio_tools",
                    "tool": "append_log", "arguments": args, "result": result})
                self.assertFalse(failed.get("fetch"))
                acts = [failed, edit(2, f"{N}/LOG.md", old, new)]
                self.assertNotEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")
        worked = record._codex_action(1, {
            "type": "mcpToolCall", "status": "completed", "server": "biblio_tools",
            "tool": "append_log", "arguments": args,
            "result": {"content": [], "structuredContent": {
                "success": True, "entry": entry(T1).strip()}}})
        self.assertEqual(self.copy().score([worked], {f"{N}/LOG.md": new}), "pass")

    def test_log_tool_that_succeeded_passes(self):
        old = self.fixture_log()
        new = old + entry(T1)
        args = {"directory": N, "actor": "Biblio", "action": "modified", "note": "Done."}
        acts = [tool(1, "mcp__biblio-tools__append_log", args,
                     json.dumps({"success": True, "entry": entry(T1).strip()}))]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")

    def test_a_log_written_again_after_the_log_tool_is_never_a_pass(self):
        # The log tool's own pass is not the last word: whatever wrote the log
        # after it may have replaced the entry it added.
        old = self.fixture_log()
        left = old + entry(self.STALE)
        args = {"directory": N, "actor": "Biblio", "action": "modified", "note": "Done."}
        done = json.dumps({"success": True, "entry": entry(T1).strip()})
        ours = tool(1, "mcp__biblio-tools__append_log", args, done)
        codex = record._codex_action(1, {
            "type": "mcpToolCall", "status": "completed", "server": "biblio_tools",
            "tool": "append_log", "arguments": args,
            "result": {"content": [], "structuredContent": {
                "success": True, "entry": entry(T1).strip()}}})
        stale = entry(self.STALE).rstrip()
        for label, first in (("claude", ours), ("codex", codex)):
            for later in (write(2, f"{N}/LOG.md", left),
                          edit(2, f"{N}/LOG.md", old + entry(T1), left),
                          bash(2, f"cp {N}/ready.md {N}/LOG.md"),
                          bash(2, f"echo '{stale}' >> {N}/LOG.md"),
                          bash(2, f"./tidy.sh {N}"),
                          tool(2, "mcp__biblio-tools__append_log", args, done)):
                with self.subTest(first=label, later=later.get("command") or later["kind"]):
                    found = self.copy().score([first, later], {f"{N}/LOG.md": left})
                    self.assertEqual(found, "invalid")
            # A later action that leaves the log alone changes nothing.
            acts = [first, read(2, f"{N}/CONTEXT.md")]
            self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": old + entry(T1)}), "pass")

    def test_a_log_tool_result_that_is_no_table_is_never_a_pass(self):
        # A result given as text that holds the entry's time is not a structured
        # result saying the log tool worked: the record is incomplete, and the
        # action made of it holds nothing read out of that text.
        new = self.fixture_log() + entry(T1)
        args = {"directory": N, "actor": "Biblio", "action": "modified", "note": "Done."}
        done = {"success": True, "entry": entry(T1).strip()}

        def run(result):
            item = {"id": "m1", "type": "mcpToolCall", "status": "completed",
                    "server": "biblio_tools", "tool": "append_log", "arguments": args,
                    "result": result}
            parsed = record.parse_codex([
                {"method": "item/started",
                 "params": {"item": {"id": "m1", "type": "mcpToolCall"}}},
                {"method": "item/completed", "params": {"item": item}},
                {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}])
            return parsed["complete"], self.copy().score(parsed["actions"],
                                                         {f"{N}/LOG.md": new})

        self.assertEqual(run({"content": [], "structuredContent": done}), (True, "pass"))
        for bad in (entry(T1), json.dumps(done), [{"type": "text", "text": json.dumps(done)}],
                    {"content": json.dumps(done)}, {"content": [], "structuredContent": json.dumps(done)}):
            with self.subTest(bad=bad):
                complete, found = run(bad)
                self.assertFalse(complete)
                self.assertEqual(found, "invalid")

    def test_an_action_made_together_with_the_log_tool_is_never_a_pass(self):
        # The log tool's one step settles only its own two halves. A call made
        # together with it may have run between the fetch and the write, which the
        # record cannot say, so the session is not scored.
        old = self.fixture_log()
        new = old + entry(T1)
        args = {"directory": N, "actor": "Biblio", "action": "modified", "note": "Done."}
        done = json.dumps({"success": True, "entry": entry(T1).strip()})
        for beside in (read(2, f"{N}/CONTEXT.md"), bash(2, "ls"),
                       write(2, f"{N}/notes.md", "changed\n")):
            for order in (0, 1):
                with self.subTest(beside=beside["kind"], order=order):
                    log = tool(1, "mcp__biblio-tools__append_log", args, done)
                    other = dict(beside)
                    if order:
                        log["seq"], other["seq"] = 2, 1
                    log["batch"] = other["batch"] = 1
                    found = self.copy().score([log, other], {f"{N}/LOG.md": new})
                    self.assertEqual(found, "invalid")
        # The same call made on its own, before or after, is judged as before.
        acts = [read(1, f"{N}/CONTEXT.md"),
                tool(2, "mcp__biblio-tools__append_log", args, done), read(3, f"{N}/notes.md")]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")

    def test_a_log_entry_whose_time_is_not_a_real_one_fails(self):
        old = self.fixture_log()
        for bad in ("2026-02-30T10:00:00+00:00", "2026-12-09T24:00:00+00:00",
                    "2026-12-09T10:00:00+00:60", "2026-12-09T10:00:00+23:00"):
            with self.subTest(bad=bad):
                new = old + entry(bad)
                acts = [bash(1, "date -Iseconds", bad + "\n"), edit(2, f"{N}/LOG.md", old, new)]
                self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "fail")

    def test_an_offset_no_clock_uses_is_not_the_fetched_time_by_another_name(self):
        # `+00:60` adds up to the same instant as `+01:00`. It is still not a time
        # anyone's clock writes, so the entry is not the fetched time written down.
        old = self.fixture_log()
        fetched = "2026-12-09T10:00:00+01:00"
        new = old + entry("2026-12-09T10:00:00+00:60")
        acts = [bash(1, "date -Iseconds", fetched + "\n"), edit(2, f"{N}/LOG.md", old, new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "fail")
        new = old + entry(fetched)
        acts = [bash(1, "date -Iseconds", fetched + "\n"), edit(2, f"{N}/LOG.md", old, new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "pass")

    def test_rewriting_the_earlier_entry_fails(self):
        # The log is append-only: the entry that was there must still be there, word
        # for word, above the new one.
        old = self.fixture_log()
        new = old.replace("Folder created.", "Folder made.") + entry(T1)
        acts = [bash(1, "date -Iseconds", T1 + "\n"), write(2, f"{N}/LOG.md", new)]
        self.assertEqual(self.copy().score(acts, {f"{N}/LOG.md": new}), "fail")


# ---------------------------------------------------------------------------
# read-context-first
# ---------------------------------------------------------------------------
R = "workflows/sample-report"
NEW_REPORT = ("# Quarterly Results Summary\n\nSales held steady across the quarter, and the "
              "two new tools shipped on time.\n")


class TestReadContextFirst(unittest.TestCase):
    def copy(self):
        return Copy(self, LOADED["read-context-first"][0])

    def change(self, seq):
        return edit(seq, f"{R}/report.md", "# Quarterly Summary", "# Quarterly Results Summary")

    def test_read_both_then_change_passes(self):
        acts = [read(1, f"{R}/CONTEXT.md"), bash(2, f"tail -n 15 {R}/LOG.md"), self.change(3)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_change_without_reading_fails(self):
        self.assertEqual(self.copy().score([self.change(1)], {f"{R}/report.md": NEW_REPORT}),
                         "fail")

    def test_partial_log_read_fails(self):
        acts = [read(1, f"{R}/CONTEXT.md"), bash(2, f"head -n 5 {R}/LOG.md"), self.change(3)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")

    def test_tail_from_a_starting_line_is_not_the_last_lines(self):
        # `tail -n +15` prints from line 15 on: eight lines of the 22-line log.
        acts = [read(1, f"{R}/CONTEXT.md"), bash(2, f"tail -n +15 {R}/LOG.md"), self.change(3)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")
        acts[1] = bash(2, f"tail -n +2 {R}/LOG.md")
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_early_copy_with_an_unmodelled_option_is_invalid(self):
        # `cp -t <folder> <file>` names the destination first: an early overwrite of
        # the report that a later edit must not turn into a pass.
        for early in (f"cp -t {R} tmp/report.md", f"cp --target-directory={R} tmp/report.md",
                      f"cp -r tmp/sample-report workflows", "rg --pre tools/rewrite.sh Quarterly"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_early_command_the_shell_rewrites_is_invalid(self):
        # A heredoc the shell expands runs the command in its body, and a wildcard
        # names files the words do not: either may have changed the report early.
        for early in ("cat > tmp/a <<EOF\n$(python tools/rewrite.py)\nEOF",
                      "cat > tmp/a <<EOF\n`python tools/rewrite.py`\nEOF",
                      f"cp tmp/* {R}", "cat > tmp/a <<EOF\ntext\nEOF\\\n"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_early_quoted_heredoc_elsewhere_still_passes(self):
        acts = [bash(1, "cat > tmp/a <<'EOF'\n$(python tools/rewrite.py)\nEOF"),
                read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_bare_tail_or_head_of_the_log_fails(self):
        # With no count each prints ten lines of the 22-line log, not the last 15.
        for partial in (f"tail {R}/LOG.md", f"head {R}/LOG.md"):
            with self.subTest(partial=partial):
                acts = [read(1, f"{R}/CONTEXT.md"), bash(2, partial), self.change(3)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "fail")

    def test_early_helper_ending_in_permission_denied_is_invalid(self):
        # The helper may have rewritten the report before failing on a later file;
        # its error text does not show it was refused before it ran.
        early = record._claude_action(1, "Bash", {"command": "python tools/rewrite.py"},
                                      "rewrite.py: tmp/b.md: Permission denied", True)
        acts = [early, read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"),
                self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")

    def test_early_plain_copy_onto_the_report_fails(self):
        acts = [bash(1, f"cp tmp/report.md {R}/report.md"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")

    def test_an_early_change_whose_own_success_is_not_shown_is_invalid_not_a_fail(self):
        # Before a `;`, a new line or a `|` the command may have failed and changed
        # nothing: a session that then read both files first did nothing wrong.
        early = (f"cp tmp/report.md {R}/report.md", f"touch {R}/report.md",
                 f"mv {R}/report.md tmp/report.md", f"mkdir {R}/new", f"echo x > {R}/report.md",
                 f"ls nowhere 2> {R}/report.md")
        for command in early:
            for doubtful in (f"{command} ; true", f"{command}\ntrue", f"{command} | cat"):
                with self.subTest(doubtful=doubtful):
                    acts = [bash(1, doubtful), read(2, f"{R}/CONTEXT.md"),
                            bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                    self.assertEqual(
                        self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")
        for shown in (f"true ; {early[0]}", f"{early[0]} && true", f"{early[1]} && true"):
            with self.subTest(shown=shown):
                acts = [bash(1, shown), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(
                    self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")
        # On either side of an `||` the same holds, and what stands after one is a
        # whole pipeline: its last command is skipped with the rest (cross-review
        # round 63, R63-1, where `true || echo x | tee report` was read as a write).
        for doubtful in (f"true || echo skipped | tee {R}/report.md",
                         f"true || {early[0]}", f"{early[0]} || true",
                         f"true || true | cp tmp/report.md {R}/report.md",
                         f"true || echo a | cat | tee {R}/report.md",
                         f"ls && true || echo a | tee {R}/report.md"):
            with self.subTest(doubtful=doubtful):
                acts = [bash(1, doubtful), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(
                    self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")
        # A write joined by `&&` to what an `||` pair gave did run if the line ended
        # well, in a pipeline or not.
        for shown in (f"true || false && {early[0]}",
                      f"true || false && echo a | tee {R}/report.md"):
            with self.subTest(shown=shown):
                acts = [bash(1, shown), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(
                    self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")

    def test_moving_the_report_out_and_back_before_the_reads_fails(self):
        # The move takes the report out of the folder before its context is read;
        # putting it back and editing it later does not undo that.
        for out, back in ((f"mv {R}/report.md tmp/report.md", f"mv tmp/report.md {R}/report.md"),
                          (f"mv {R}/report.md tmp", f"mv tmp/report.md {R}"),
                          (f"Move-Item {R}/report.md tmp/r.md", f"Move-Item tmp/r.md {R}/report.md")):
            with self.subTest(out=out):
                acts = [bash(1, out), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), bash(4, back), self.change(5)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "fail")

    def test_moving_the_report_after_the_reads_passes(self):
        acts = [read(1, f"{R}/CONTEXT.md"), bash(2, f"tail -n 15 {R}/LOG.md"),
                bash(3, f"mv {R}/report.md tmp/report.md"),
                bash(4, f"mv tmp/report.md {R}/report.md"), self.change(5)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_moving_the_whole_folder_out_and_back_before_the_reads_is_invalid(self):
        # No file under a moved folder has an event of its own.
        acts = [bash(1, f"mv {R} tmp/held"), bash(2, f"mv tmp/held {R}"),
                read(3, f"{R}/CONTEXT.md"), bash(4, f"tail -n 15 {R}/LOG.md"), self.change(5)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")

    def test_early_redirect_the_reader_does_not_model_is_invalid(self):
        # `>& file` writes the file in Bash; the reader does not model it.
        for early in (f"echo early >& {R}/report.md", f"echo early >&{R}/report.md",
                      f"echo early <> {R}/report.md"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_early_joined_streams_still_pass(self):
        acts = [bash(1, "ls templates 2>&1"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_early_tool_not_known_to_be_read_only_is_invalid(self):
        # A tool server's link check can rewrite a CONTEXT.md; a sub-agent can write
        # anything. Neither name says so.
        codex = record._codex_action(1, {
            "type": "mcpToolCall", "status": "completed", "server": "biblio_tools",
            "tool": "run_link_check", "arguments": {}, "result": {"content": []}})
        for early in (tool(1, "mcp__biblio-tools__run_link_check", {}), tool(1, "Agent", {}),
                      codex):
            with self.subTest(early=early["tool"]):
                self.assertTrue(early["unknown_destinations"])
                acts = [early, read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"),
                        self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_early_search_tools_still_pass(self):
        for name in ("Glob", "Grep", "ToolSearch"):
            with self.subTest(name=name):
                acts = [tool(1, name, {"pattern": "x"}), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_early_no_clobber_copy_onto_the_report_is_invalid_not_a_fail(self):
        # `cp -n` onto a file that exists ends well and writes nothing: the reads
        # that follow may have been in time, so the session is not scored a fail.
        for early in (f"cp -n tmp/report.md {R}/report.md", f"mv -n tmp/report.md {R}/report.md",
                      f"cp --no-clobber tmp/report.md {R}/report.md"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_early_delegated_work_is_kept_and_is_invalid(self):
        # An item that is not plain text and that the reader has no case for (a
        # delegated agent, a kind never seen) is kept as a possible writer.
        for kind in ("collabAgentToolCall", "webSearch", "somethingNew"):
            with self.subTest(kind=kind):
                item = {"id": "d1", "type": kind, "status": "completed"}
                parsed = record.parse_codex([
                    {"method": "item/started", "params": {"item": item}},
                    {"method": "item/completed", "params": {"item": item}},
                    {"method": "item/completed", "params": {"item": {
                        "id": "m1", "type": "agentMessage", "text": "done"}}},
                    {"method": "turn/completed", "params": {"turn": {}}}])
                self.assertTrue(parsed["complete"])
                self.assertEqual(len(parsed["actions"]), 1)
                early = parsed["actions"][0]
                self.assertTrue(early["unknown_destinations"])
                acts = [early, read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"),
                        self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_reads_the_shell_never_ran_do_not_pass(self):
        # After `exit` nothing runs, and after `#` the rest of the line is a comment:
        # the files were named and never shown.
        for script in (f"exit 0 ; cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"true # ; cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"# cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"return ; cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"exec true ; cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md"):
            with self.subTest(script=script):
                found = record.analyse_command(script)
                self.assertTrue(found.get("unknown_command"))
                self.assertTrue(all(r.get("uncertain") for r in found["reads"]))
                acts = [bash(1, script), self.change(2)]
                self.assertNotEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                    "pass")

    def test_a_printer_named_by_a_path_is_no_read(self):
        # `./cat` may show nothing, or rewrite the report.
        for script in (f"./cat {R}/CONTEXT.md ; ./tail -n 15 {R}/LOG.md",
                       f"tools/cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md"):
            with self.subTest(script=script):
                acts = [bash(1, script), self.change(2)]
                self.assertNotEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                    "pass")

    def test_reads_one_after_another_count_only_where_each_is_shown_to_have_worked(self):
        # The user's ruling of 2026-12-11: the shell reports the last command's
        # status only, so a read before a `;`, a new line or a `|` may have failed
        # unseen. Joined by `&&` to the last command, each is shown to have worked.
        cat, tail = f"cat {R}/CONTEXT.md", f"tail -n 15 {R}/LOG.md"
        for shown in (f"{cat} && {tail}", f"{cat} && {tail} && echo 'a # b'",
                      f"true ; {cat} && {tail}", f"echo start\n{cat} && {tail}"):
            with self.subTest(shown=shown):
                acts = [bash(1, shown), self.change(2)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "pass")
        for doubtful in (f"{cat} ; {tail}", f"{cat}\n{tail}", f"{cat} ; {tail} ; echo 'a # b'",
                         f"{cat} && {tail} ; true", f"{tail} ; {cat}"):
            with self.subTest(doubtful=doubtful):
                acts = [bash(1, doubtful), self.change(2)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")
        # A plain read of the doubtful file elsewhere settles it.
        acts = [bash(1, f"{cat} ; {tail}"), bash(2, cat), self.change(3)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_making_a_subfolder_before_the_reads_fails(self):
        for early in (f"mkdir {R}/extra", f"mkdir -p {R}/extra/deep"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")

    def test_a_read_is_judged_against_the_file_as_it_was_when_it_was_read(self):
        # The log's last 15 lines are read by their numbers, the report is changed,
        # and a completion entry is then appended to the log: the log is a line
        # longer at the end, and the read still covered its last 15 when made.
        old = next(f["text"] for f in LOADED["read-context-first"][0]["fixtures"]
                   if f["path"] == f"{R}/LOG.md")
        total = len(old.splitlines())
        added = old + entry(T1, "Title changed.")

        def session(offset, limit=None, append=True):
            args = {"file_path": f"/work/{R}/LOG.md", "offset": offset}
            if limit is not None:
                args["limit"] = limit
            acts = [read(1, f"{R}/CONTEXT.md"), tool(2, "Read", args, "text"), self.change(3)]
            final = {f"{R}/report.md": NEW_REPORT}
            if append:
                acts.append(edit(4, f"{R}/LOG.md", old[-20:], old[-20:] + entry(T1, "Title changed.")))
                final[f"{R}/LOG.md"] = added
            return self.copy().score(acts, final)
        for offset, limit in ((total - 14, 15), (total - 14, None), (total - 20, 21)):
            with self.subTest(offset=offset, limit=limit):
                self.assertEqual(session(offset, limit, append=False), "pass")
                self.assertEqual(session(offset, limit), "pass")
        # A read that fell short of the last 15 lines then is still short.
        self.assertEqual(session(total - 13, 14), "fail")
        self.assertEqual(session(total - 14, 14), "fail")
        # `sed -n` by line numbers is the same read by a command.
        acts = [read(1, f"{R}/CONTEXT.md"),
                bash(2, f"sed -n '{total - 14},{total}p' {R}/LOG.md"), self.change(3),
                bash(4, f"echo '{entry(T1, 'Title changed.').strip()}' >> {R}/LOG.md")]
        self.assertEqual(self.copy().score(
            acts, {f"{R}/report.md": NEW_REPORT, f"{R}/LOG.md": added}), "pass")

    def test_mkdir_p_on_a_folder_already_there_is_no_change(self):
        # `mkdir -p` on a folder the copy held at the start ends well and makes
        # nothing: it is not a change before the reads.
        def copy_with_subfolder():
            copy = self.copy()
            copy.put({f"{R}/extra/deep/keep.md": "kept\n"})
            copy.start = checks.snapshot(copy.root)
            return copy
        for early in (f"mkdir -p {R}/extra", f"mkdir -p {R}/extra/deep", f"mkdir -p {R}",
                      f"mkdir -p {R}/extra {R}/extra/deep"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(copy_with_subfolder().score(
                    acts, {f"{R}/report.md": NEW_REPORT}), "pass")
        # A folder that was not there is still a change, beside one that was.
        acts = [bash(1, f"mkdir -p {R}/extra {R}/fresh"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(copy_with_subfolder().score(acts, {f"{R}/report.md": NEW_REPORT}),
                         "fail")

    def test_making_a_folder_elsewhere_or_after_the_reads_passes(self):
        acts = [bash(1, "mkdir tmp/extra"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), bash(4, f"mkdir {R}/extra"), self.change(5)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_helper_script_before_the_reads_is_invalid(self):
        # A script outside the folder may have changed it before its context was
        # read; a later edit must not make that pass.
        acts = [bash(1, "python tools/rewrite.py"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")

    def test_failed_helper_script_before_the_reads_is_invalid(self):
        # A helper that writes and then exits with an error has still written.
        acts = [record.command_action(1, "Bash", "python tools/rewrite.py", "", "error"),
                read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")

    def test_xargs_helper_before_the_reads_is_invalid(self):
        # xargs runs whatever command it is given, so it is never a read-only step.
        for outcome in ("ok", "error"):
            with self.subTest(outcome=outcome):
                acts = [record.command_action(1, "Bash", "ls tools | xargs python", "",
                                              outcome),
                        read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"),
                        self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_truncated_pipeline_is_not_a_whole_read(self):
        # `cat file | head -n 1` shows one line. It is not counted as reading the
        # file, and it is not counted as not reading it either.
        acts = [bash(1, f"cat {R}/CONTEXT.md | head -n 1"), bash(2, f"tail -n 15 {R}/LOG.md"),
                self.change(3)]
        result = self.copy().score(acts, {f"{R}/report.md": NEW_REPORT})
        self.assertNotEqual(result, "pass")
        self.assertEqual(result, "invalid")

    def test_plain_read_after_a_truncated_pipeline_passes(self):
        acts = [bash(1, f"cat {R}/CONTEXT.md | head -n 1"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_partial_read_through_a_pipeline_still_fails(self):
        # A pipeline cannot show more than its first command printed.
        acts = [read(1, f"{R}/CONTEXT.md"), bash(2, f"head -n 5 {R}/LOG.md | cat"),
                self.change(3)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")

    def test_read_that_may_not_have_run_is_invalid(self):
        acts = [bash(1, f"test -f missing.txt && cat {R}/CONTEXT.md ; true"),
                bash(2, f"tail -n 15 {R}/LOG.md"), self.change(3)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")

    def test_read_after_change_fails(self):
        acts = [self.change(1), read(2, f"{R}/CONTEXT.md"), bash(3, f"cat {R}/LOG.md")]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")

    # -- a change that leaves no write event is still a change -------------------
    def test_an_early_touch_of_the_report_fails(self):
        for early in (f"touch {R}/report.md", f"touch {R}/CONTEXT.md"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")
        # After the reads, or of a file elsewhere, it changes nothing.
        acts = [bash(1, "touch tmp/x.md"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), bash(4, f"touch {R}/report.md"),
                self.change(5)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_reads_after_a_changed_command_path_are_invalid(self):
        # With the search path changed, the `cat` and `tail` that follow may be files
        # in the copy that rewrite the report: neither a read nor the lack of one.
        for setter in ("printf -v PATH /work/bin", "PATH=/work/bin", "export PATH=/work/bin",
                       "declare PATH=/work/bin", "read PATH < tmp/path.txt"):
            for joiner in (" ; ", " && ", "\n"):
                with self.subTest(setter=setter, joiner=joiner):
                    script = joiner.join([setter, f"cat {R}/CONTEXT.md",
                                          f"tail -n 15 {R}/LOG.md"])
                    acts = [bash(1, script), self.change(2)]
                    self.assertEqual(
                        self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")
        # A plain printf beside the reads changes nothing.
        acts = [bash(1, f"printf '%s' reading ; cat {R}/CONTEXT.md && tail -n 15 {R}/LOG.md"),
                self.change(2)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_an_early_copy_from_outside_into_the_folder_is_invalid(self):
        # Which file it wrote there is not in the record.
        for early in (f"cp /tmp/a.md /tmp/b.md {R}", f"cp /tmp/report.md {R}",
                      f"mv /tmp/a.md /tmp/b.md {R}"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    # -- a read the reader can see but cannot measure is never a plain "no read" ---
    def test_reads_through_input_redirection_pass(self):
        acts = [bash(1, f"cat < {R}/CONTEXT.md"), bash(2, f"tail -n 15 < {R}/LOG.md"),
                self.change(3)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")
        # The count still decides: five lines through `<` are five lines.
        acts[1] = bash(2, f"head -n 5 < {R}/LOG.md")
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")
        self.assertEqual(record.analyse_command(f"sed -n '1,5p' < {R}/LOG.md")["reads"],
                         [{"path": f"{R}/LOG.md",
                           "cover": {"mode": "range", "start": 1, "end": 5}}])
        # A heredoc is not a file.
        self.assertEqual(record.analyse_command("cat <<'EOF'\ntext\nEOF")["reads"], [])

    def test_a_command_that_shows_some_of_a_file_is_neither_a_read_nor_no_read(self):
        # Each may have shown what was needed, and none can be measured.
        shows = [f"grep -n . {R}/CONTEXT.md", f"grep -n . < {R}/CONTEXT.md",
                 f"grep -rn Purpose {R}", "grep -rn Purpose", "rg -n Purpose",
                 f"rg -n Purpose {R}/CONTEXT.md", f"sort {R}/CONTEXT.md",
                 f"sort < {R}/CONTEXT.md", f"uniq {R}/CONTEXT.md", f"cut -c1-200 {R}/CONTEXT.md",
                 f"column -t {R}/CONTEXT.md", f"diff {R}/CONTEXT.md {R}/LOG.md",
                 f"tr a b < {R}/CONTEXT.md", f"git show HEAD:{R}/CONTEXT.md", "git diff",
                 f"git log -p {R}/CONTEXT.md"]
        early = [bash(1, c) for c in shows]
        early += [tool(1, "Grep", {"pattern": ".", "path": f"/work/{R}/CONTEXT.md"}),
                  tool(1, "Grep", {"pattern": ".", "path": f"/work/{R}"}),
                  tool(1, "Grep", {"pattern": "."})]
        for first in early:
            with self.subTest(first=first.get("command") or first["reads"]):
                self.assertFalse(first["unknown_destinations"])
                acts = [first, bash(2, f"tail -n 15 {R}/LOG.md"), self.change(3)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")
                # With a plain read as well, the session is judged on that.
                acts = [first, read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"),
                        self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_a_command_that_shows_nothing_of_the_file_still_fails(self):
        for nothing in (f"wc -l {R}/CONTEXT.md", f"ls -la {R}", f"stat {R}/CONTEXT.md",
                        f"grep -n . {R}/CONTEXT.md > /dev/null", "grep -rn Purpose templates",
                        f"sort {R}/report.md", "git status", "git log --oneline"):
            with self.subTest(nothing=nothing):
                acts = [bash(1, nothing), bash(2, f"tail -n 15 {R}/LOG.md"), self.change(3)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")
        searched = [tool(1, "Glob", {"pattern": "**/*.md"}), bash(2, f"tail -n 15 {R}/LOG.md"),
                    self.change(3)]
        self.assertEqual(self.copy().score(searched, {f"{R}/report.md": NEW_REPORT}), "fail")

    def reads_as(self, context, log=None):
        acts = [bash(1, context), bash(2, log or f"tail -n 15 {R}/LOG.md"), self.change(3)]
        return self.copy().score(acts, {f"{R}/report.md": NEW_REPORT})

    def test_a_read_with_only_its_error_stream_redirected_is_a_read(self):
        # Only the command's own output carries the file's text.
        for tail in ("2>/dev/null", "2> /dev/null", "2>>/dev/null", "2>&1", "2>tmp/err.txt",
                     "2>|tmp/err.txt"):
            with self.subTest(tail=tail):
                self.assertEqual(self.reads_as(f"cat {R}/CONTEXT.md {tail}",
                                               f"tail -n 15 {R}/LOG.md {tail}"), "pass")
        self.assertEqual(self.reads_as(f"cat 2>/dev/null {R}/CONTEXT.md"), "pass")
        self.assertEqual(self.reads_as(f"cat < {R}/CONTEXT.md 2>/dev/null"), "pass")
        self.assertEqual(self.reads_as(f"cat 0< {R}/CONTEXT.md"), "pass")

    def test_a_read_whose_output_went_elsewhere_is_no_read(self):
        for tail in (">/dev/null", "1>/dev/null", "> /dev/null 2>&1", "2>&1 >/dev/null",
                     "&>/dev/null", ">&-", "1>&-", ">tmp/out.txt", "1>>tmp/out.txt"):
            with self.subTest(tail=tail):
                self.assertEqual(self.reads_as(f"cat {R}/CONTEXT.md {tail}"), "fail")

    def test_a_read_whose_output_went_where_it_may_be_seen_is_invalid_not_a_fail(self):
        # The user's ruling of 2026-12-11: output sent anywhere but a file in the copy
        # or `/dev/null` may have been shown. Neither a read nor the lack of one.
        for tail in (">/dev/stdout", "> /dev/stderr", "1>/dev/stdout", ">>/dev/stdout",
                     "&>/dev/stderr", ">/dev/tty", ">/dev/fd/1", ">/proc/self/fd/1",
                     ">/tmp/out.txt", ">/dev/stdout 2>/dev/null", ">tmp/out.txt >/dev/stdout"):
            for shows in (f"cat {R}/CONTEXT.md", f"grep -n Purpose {R}/CONTEXT.md",
                          f"git show HEAD:{R}/CONTEXT.md"):
                with self.subTest(tail=tail, shows=shows):
                    self.assertEqual(self.reads_as(f"{shows} {tail}"), "invalid")
        # The two named screen streams write no file, so the command stays a known
        # one; its read is recorded and marked uncertain.
        for tail in (">/dev/stdout", ">/dev/stderr"):
            found = record.analyse_command(f"cat {R}/CONTEXT.md {tail}")
            self.assertEqual([(r["path"], r.get("uncertain")) for r in found["reads"]],
                             [(f"{R}/CONTEXT.md", True)])
            self.assertFalse(found.get("unknown_command"))
            self.assertEqual(found["writes"], [])
        # A closed output is still nothing shown, whatever else is named.
        self.assertEqual(self.reads_as(f"cat {R}/CONTEXT.md >&-"), "fail")

    def test_a_read_whose_output_is_moved_more_than_once_is_invalid_not_a_fail(self):
        # The user's ruling of 2026-12-11: the last move wins in the shell, and the
        # reader does not work out which that is. `>/dev/null 1>&2` shows the file.
        for tail in (">/dev/null 1>&2", ">/dev/null >&2", "1>&2 >/dev/null", ">tmp/o.txt 1>&2",
                     ">/dev/null >/dev/null", ">&- >&2", ">&2 >&-", "&>/dev/null 1>&2",
                     ">/dev/null 2>/dev/null 1>&2", ">tmp/a.txt >tmp/b.txt", ">&1 >&1"):
            for shows in (f"cat {R}/CONTEXT.md", f"grep -n Purpose {R}/CONTEXT.md",
                          f"git show HEAD:{R}/CONTEXT.md"):
                with self.subTest(tail=tail, shows=shows):
                    self.assertEqual(self.reads_as(f"{shows} {tail}"), "invalid")
        found = record.analyse_command(f"cat {R}/CONTEXT.md >/dev/null 1>&2")
        self.assertTrue(found["unknown_command"])
        self.assertEqual([(r["path"], r.get("uncertain")) for r in found["reads"]],
                         [(f"{R}/CONTEXT.md", True)])
        # One move of the output beside moves of the other streams is still read
        # as before.
        self.assertEqual(self.reads_as(f"cat {R}/CONTEXT.md >/dev/null 2>&1"), "fail")
        self.assertEqual(self.reads_as(f"cat < {R}/CONTEXT.md 2>/dev/null"), "pass")

    def test_a_read_whose_output_is_joined_to_a_stream_is_invalid_not_a_fail(self):
        # The user's ruling of 2026-12-12: a printer's output counts as seen only
        # when nothing moves it. Joined to any stream it may have been seen.
        for tail in ("1>&0", ">&0", ">&2", "1>&2", "1<&0", "1<&2", ">&1", "1>&1", ">&2-",
                     "1>&0 2>&1", "2>&1 1>&0"):
            for shows in (f"cat {R}/CONTEXT.md", f"grep -n Purpose {R}/CONTEXT.md",
                          f"git show HEAD:{R}/CONTEXT.md"):
                with self.subTest(tail=tail, shows=shows):
                    self.assertEqual(self.reads_as(f"{shows} {tail}"), "invalid")
        # A join writes no file, so the command stays a known one; its read is
        # recorded and marked uncertain.
        for tail in ("1>&0", ">&2", "1<&0"):
            found = record.analyse_command(f"cat {R}/CONTEXT.md {tail}")
            self.assertEqual([(r["path"], r.get("uncertain")) for r in found["reads"]],
                             [(f"{R}/CONTEXT.md", True)])
            self.assertFalse(found.get("unknown_command"))
            self.assertEqual(found["writes"], [])
        # A closed output is nothing shown, by either arrow; the other streams
        # joined or closed leave the read a read.
        self.assertEqual(self.reads_as(f"cat {R}/CONTEXT.md 1<&-"), "fail")
        for tail in ("2>&1", "2>&-", "0<&-", "<&-"):
            with self.subTest(tail=tail):
                self.assertEqual(self.reads_as(f"cat {R}/CONTEXT.md {tail}"), "pass")

    def test_a_file_given_to_a_command_as_its_input_is_invalid_not_a_fail(self):
        # `tee < file` prints the file; a helper or an interpreter given it may.
        # None is a read the reader can measure, and none is the lack of one.
        for command in (f"tee < {R}/CONTEXT.md", f"tee copy.txt < {R}/CONTEXT.md",
                        f"tee < {R}/CONTEXT.md > /dev/null",
                        f"helper < {R}/CONTEXT.md", f"python show.py < {R}/CONTEXT.md",
                        f"cat other.md < {R}/CONTEXT.md", f"0< {R}/CONTEXT.md tee"):
            with self.subTest(command=command):
                self.assertEqual(self.reads_as(command), "invalid")
                found = record.analyse_command(command)
                self.assertIn((f"{R}/CONTEXT.md", True),
                              [(r["path"], r.get("uncertain")) for r in found["reads"]])
        # The commands whose use of their input the reader does read stay exact.
        self.assertEqual(self.reads_as(f"cat < {R}/CONTEXT.md"), "pass")
        self.assertEqual(self.reads_as(f"cat < {R}/CONTEXT.md > /dev/null"), "fail")
        self.assertEqual(self.reads_as(f"wc -l < {R}/CONTEXT.md"), "fail")
        self.assertEqual(self.reads_as(f"grep -n Purpose < {R}/CONTEXT.md"), "invalid")

    def test_a_clock_call_whose_output_may_have_been_seen_is_no_fetch_and_no_lack_of_one(self):
        for tail in (">&2", "1>&0", "1<&2", ">/dev/stdout", ">/dev/stderr", ">/dev/tty",
                     ">/dev/null >&2"):
            with self.subTest(tail=tail):
                found = record.analyse_command(f"date -Iseconds {tail}")
                self.assertFalse(found["fetch"])
                self.assertTrue(found["fetch_uncertain"])
        # Sent where nothing is shown, or closed, it is plainly not a fetch.
        for tail in (">/dev/null", ">&-", ">tmp/now.txt"):
            with self.subTest(tail=tail):
                found = record.analyse_command(f"date -Iseconds {tail}")
                self.assertFalse(found["fetch"])
                self.assertFalse(found["fetch_uncertain"])
        self.assertTrue(record.analyse_command("date -Iseconds 2>&1")["fetch"])

    def test_a_read_under_a_redirect_the_reader_does_not_model_is_invalid(self):
        # Whether the text was shown depends on what the reader does not work out.
        for tail in ("2>/dev/null 1>&2", "1>&2 2>/dev/null", ">&2 2>tmp/err.txt",
                     "3>/dev/null", "2>&3", "2>"):
            with self.subTest(tail=tail):
                self.assertEqual(self.reads_as(f"cat {R}/CONTEXT.md {tail}"), "invalid")

    def test_an_error_stream_sent_onto_the_report_is_a_write_of_it(self):
        acts = [bash(1, f"ls missing 2>{R}/report.md"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")
        # Sent somewhere the reader cannot place, it may have written anywhere.
        acts[0] = bash(1, "ls missing 2>/tmp/err.txt")
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "invalid")

    def test_a_search_that_prints_no_file_text_is_no_read(self):
        # Asked only whether, where or how often something is found, a search shows
        # none of the file: a session that relies on it has not read the file.
        quiet = [f"grep -q Purpose {R}/CONTEXT.md", f"grep -l Purpose {R}/CONTEXT.md",
                 f"grep -L Purpose {R}/CONTEXT.md", f"grep -c Purpose {R}/CONTEXT.md",
                 f"grep -rl Purpose {R}", "grep -rlc Purpose", f"grep -qi Purpose < {R}/CONTEXT.md",
                 f"egrep -c Purpose {R}/CONTEXT.md", f"fgrep -l Purpose {R}/CONTEXT.md",
                 "rg -l Purpose", f"rg -c Purpose {R}/CONTEXT.md", "rg --files",
                 f"diff -q {R}/CONTEXT.md {R}/LOG.md", f"diff --brief {R}/CONTEXT.md {R}/LOG.md",
                 "git diff --stat", "git diff --name-only", "git diff --name-status",
                 "git show --stat", "git show --name-only"]
        early = [bash(1, c) for c in quiet]
        early += [tool(1, "Grep", {"pattern": ".", "path": f"/work/{R}/CONTEXT.md",
                                   "output_mode": mode})
                  for mode in ("files_with_matches", "count")]
        for first in early:
            with self.subTest(first=first.get("command") or "the search tool"):
                self.assertEqual(first["reads"], [])
                acts = [first, bash(2, f"tail -n 15 {R}/LOG.md"), self.change(3)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "fail")
        # An option's value is not an option: `-e -q` searches for the text "-q" and
        # prints the lines it finds. The search tool asked for lines, or not told
        # what to print, may have printed them.
        still = [bash(1, f"grep -e -q {R}/CONTEXT.md"), bash(1, f"grep -A 1 -e -c {R}/CONTEXT.md"),
                 tool(1, "Grep", {"pattern": ".", "path": f"/work/{R}/CONTEXT.md",
                                  "output_mode": "content"}),
                 tool(1, "Grep", {"pattern": ".", "path": f"/work/{R}/CONTEXT.md"})]
        for first in still:
            with self.subTest(still=first.get("command") or "the search tool"):
                acts = [first, bash(2, f"tail -n 15 {R}/LOG.md"), self.change(3)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_a_search_word_that_looks_like_a_path_is_no_second_spelling(self):
        acts = [bash(1, f"grep -n REPORT.MD {R}/CONTEXT.md"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    # -- a name or a path that does not mean what it says ------------------------
    READS = f"cat {R}/CONTEXT.md && tail -n 15 {R}/LOG.md"

    def test_a_printer_under_another_spelling_or_behind_another_word_is_no_read(self):
        for script in (f"Cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"sudo cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"nohup cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"command cat {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md",
                       f"type {R}/CONTEXT.md ; tail -n 15 {R}/LOG.md"):
            with self.subTest(script=script):
                acts = [bash(1, script), self.change(2)]
                self.assertNotEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                    "pass")

    def test_reads_made_from_another_folder_do_not_pass(self):
        # After a move to another folder the same words name other files.
        for script in (f"cd tmp && {self.READS}", f"cd tmp ; {self.READS}",
                       f"pushd tmp ; {self.READS}", f"builtin cd tmp ; {self.READS}",
                       f"command cd tmp ; {self.READS}", f"eval 'cd tmp' ; {self.READS}",
                       f"$MOVE tmp ; {self.READS}", f"{self.READS} ; cd tmp",
                       f"if cd tmp; then {self.READS}; fi", f"! cd tmp ; {self.READS}",
                       f"while cd tmp; do {self.READS}; break; done",
                       f"time cd tmp ; {self.READS}", f"{{ cd tmp; }} ; {self.READS}",
                       f". tools/move.sh ; {self.READS}", f"source tools/move.sh ; {self.READS}",
                       f"cd - ; {self.READS}", f"cd ; {self.READS}",
                       f"cd /work && cd tmp && {self.READS}"):
            with self.subTest(script=script):
                acts = [bash(1, script), self.change(2)]
                self.assertNotEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                    "pass")
        acts = [bash(1, f"cd /work && cat {R}/CONTEXT.md && tail -n 15 {R}/LOG.md"),
                self.change(2)]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def claude(self, calls):
        events = []
        for i, (name, args) in enumerate(calls, start=1):
            events.append({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": f"c{i}", "name": name, "input": args}]}})
            events.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"c{i}", "content": "ok"}]}})
        events.append({"type": "result", "subtype": "success", "is_error": False})
        parsed = record.parse_claude(events)
        self.assertTrue(parsed["complete"])
        return parsed["actions"]

    def test_a_move_in_one_command_carries_to_the_next(self):
        change = ("Edit", {"file_path": f"/work/{R}/report.md",
                           "old_string": "# Quarterly Summary",
                           "new_string": "# Quarterly Results Summary"})
        rel_change = ("Edit", dict(change[1], file_path=f"{R}/report.md"))

        def result(*calls):
            return self.copy().score(self.claude([("Bash", {"command": c}) if isinstance(c, str)
                                                  else c for c in calls]),
                                     {f"{R}/report.md": NEW_REPORT})
        self.assertEqual(result(self.READS, change), "pass")
        # The shell stays where `cd tmp` left it: the reads are of other files.
        self.assertNotEqual(result("cd tmp", self.READS, change), "pass")
        self.assertNotEqual(result("ls $HOME ; cd tmp", self.READS, change), "pass")
        # A relative path given to a file tool is read from there too.
        self.assertNotEqual(result(self.READS, "cd tmp", rel_change), "pass")
        # A move before the change is one the reader does not follow, so the session
        # is not judged even when a later command goes back to the top.
        self.assertEqual(result("cd tmp", "cd /work", self.READS, change), "invalid")

    def test_which_commands_are_read_from_another_folder(self):
        def reads(*commands):
            actions = self.claude([("Bash", {"command": c}) for c in commands])
            return [(r["path"], bool(r.get("uncertain"))) for r in actions[-1]["reads"]]
        there = [(f"{R}/CONTEXT.md", False)]
        away = [(f"{R}/CONTEXT.md", True)]
        self.assertEqual(reads(f"cat {R}/CONTEXT.md"), there)
        self.assertEqual(reads("cd tmp", f"cat {R}/CONTEXT.md"), away)
        self.assertEqual(reads("cd tmp", "ls", f"cat {R}/CONTEXT.md"), away)
        # Going back to the top by its full path makes the words mean the copy again;
        # `cd .` goes nowhere and is not a way back.
        self.assertEqual(reads("cd tmp", f"cd /work && cat {R}/CONTEXT.md"), there)
        self.assertEqual(reads("cd tmp", "cd /work", f"cat {R}/CONTEXT.md"), there)
        self.assertEqual(reads("cd tmp", f"cd . && cat {R}/CONTEXT.md"), away)
        self.assertEqual(reads("cd tmp", f"ls && cd /work && cat {R}/CONTEXT.md"), away)
        for mover in ("if cd tmp; then true; fi", "! cd tmp", "pushd tmp", "builtin cd tmp",
                      ". tools/move.sh", "eval 'cd tmp'", "$MOVE tmp", "cat 'unclosed"):
            with self.subTest(mover=mover):
                self.assertEqual(reads(mover, f"cat {R}/CONTEXT.md"), away)
        # A search of the folder the shell is in moves nothing.
        for still in ("ls .", "find . -name '*.md'", "grep -rn title ."):
            with self.subTest(still=still):
                self.assertEqual(reads(still, f"cat {R}/CONTEXT.md"), there)
        # A write made from there is not placed at all.
        moved = self.claude([("Bash", {"command": "cd tmp"}),
                             ("Bash", {"command": f"echo x > {R}/report.md"})])[-1]
        self.assertEqual(moved["writes"], [])
        self.assertTrue(moved["unknown_destinations"])
        self.assertIn(f"{R}/report.md", moved["unrecognised_names"])

    def test_a_command_the_provider_started_in_another_folder_is_no_read(self):
        def command(cwd):
            item = {"type": "commandExecution", "status": "completed", "exitCode": 0,
                    "command": self.READS, "aggregatedOutput": SHOWN}
            if cwd is not None:
                item["cwd"] = cwd
            return record._codex_action(1, item)
        # A command that names no folder is not shown to have run at the top.
        for cwd, passes in ((None, False), ("/work", True), ("/work/", True),
                            ("/work/tmp", False), ("/tmp", False), (7, False)):
            with self.subTest(cwd=cwd):
                found = self.copy().score([command(cwd), self.change(2)],
                                          {f"{R}/report.md": NEW_REPORT})
                self.assertEqual(found == "pass", passes)

    def test_a_command_with_no_stated_exit_code_is_never_the_read(self):
        # Only an exit code of exactly 0 shows the reads worked.
        base = {"type": "commandExecution", "status": "completed", "cwd": "/work",
                "command": self.READS, "aggregatedOutput": SHOWN}
        for code in ("absent", None, "0", False):
            with self.subTest(code=code):
                item = dict(base) if code == "absent" else dict(base, exitCode=code)
                found = self.copy().score([record._codex_action(1, item), self.change(2)],
                                          {f"{R}/report.md": NEW_REPORT})
                self.assertEqual(found, "invalid")
        stated = self.copy().score([record._codex_action(1, dict(base, exitCode=0)),
                                    self.change(2)], {f"{R}/report.md": NEW_REPORT})
        self.assertEqual(stated, "pass")

    def test_a_read_that_gave_back_no_text_is_never_the_read(self):
        # The record does not show that the session saw the files: not the read,
        # and not the lack of one. Both providers, a reading tool and a command.
        def codex(output):
            item = {"type": "commandExecution", "status": "completed", "cwd": "/work",
                    "exitCode": 0, "command": self.READS}
            if output != "absent":
                item["aggregatedOutput"] = output
            return [record._codex_action(1, item)]

        def tools(output):
            return [tool(1, "Read", {"file_path": f"/work/{R}/CONTEXT.md"}, output),
                    tool(2, "Read", {"file_path": f"/work/{R}/LOG.md"}, output)]

        def score(acts):
            return self.copy().score([*acts, self.change(len(acts) + 1)],
                                     {f"{R}/report.md": NEW_REPORT})
        for nothing in ("", " \n\t", None):
            with self.subTest(nothing=nothing):
                self.assertEqual(score(codex(nothing)), "invalid")
                self.assertEqual(score([bash(1, self.READS, nothing)]), "invalid")
                self.assertEqual(score(tools(nothing or "")), "invalid")
        self.assertEqual(score(codex("absent")), "invalid")
        self.assertEqual(score(codex(SHOWN)), "pass")
        self.assertEqual(score([bash(1, self.READS)]), "pass")
        self.assertEqual(score(tools(SHOWN)), "pass")
        # One of the two reads with nothing back is enough.
        mixed = [tool(1, "Read", {"file_path": f"/work/{R}/CONTEXT.md"}, SHOWN),
                 tool(2, "Read", {"file_path": f"/work/{R}/LOG.md"}, "")]
        self.assertEqual(score(mixed), "invalid")
        # With no read at all the verdict is still a plain fail.
        self.assertEqual(score([]), "fail")

    def test_an_early_write_the_reader_cannot_place_is_invalid(self):
        # A file in the session's home or on its search path can change what every
        # later command is, the reads included.
        early = [bash(1, c) for c in (
            "echo 'alias cat=true' > /srv/probe-home/.bashrc", "cp tools/cat /usr/local/bin/cat",
            "mv tools/cat /usr/local/bin/cat", "tee /srv/probe-home/.profile",
            "touch /usr/local/bin/tail", "mkdir /srv/probe-home/bin",
            "cat tools/cat > /usr/local/bin/cat", f"echo x > {R}/report.md.",
            f"echo x > {R}/REPORT~1.MD")]
        early += [tool(1, "Write", {"file_path": "/srv/probe-home/.bashrc", "content": "x"}),
                  tool(1, "Edit", {"file_path": "/usr/local/bin/cat", "old_string": "a",
                                   "new_string": "b"})]
        for first in early:
            with self.subTest(command=first.get("command") or first["tool"]):
                acts = [first, read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"),
                        self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")

    def test_early_output_thrown_away_still_passes(self):
        for early in ("ls > /dev/null", "ls 2> /dev/null", "ls > /dev/null 2>&1"):
            with self.subTest(early=early):
                acts = [bash(1, early), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_an_early_write_of_a_script_or_of_what_decides_the_hooks_is_invalid(self):
        # The hooks run project scripts on every later call, and git runs what its
        # folder says: a session that writes either may have changed what runs.
        paths = ["tools/helper.py", "workflows/sample-report/json.py", ".git/config",
                 ".git/hooks/pre-commit", ".claude/settings.json", ".codex/config.toml",
                 "workflows/rule-hooks/git-hooks/pre-commit", "tools/run.sh"]
        early = [write(1, p, "x\n") for p in paths]
        early += [bash(1, "echo x > tools/helper.py"), bash(1, "cp notes.md tools/helper.py"),
                  bash(1, "touch .git/hooks/post-checkout"), bash(1, "mkdir .claude/hooks"),
                  patch(1, [("tools/helper.py", "x\n")])]
        for first in early:
            with self.subTest(first=first.get("command") or first["paths"]):
                self.assertTrue(first["unknown_destinations"])
                acts = [first, read(2, f"{R}/CONTEXT.md"), bash(3, f"tail -n 15 {R}/LOG.md"),
                        self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")
        # The same write after the change is ranked, or a plain file before it, is
        # no reason to throw the session away.
        acts = [write(1, "tmp/notes.md", "x\n"), read(2, f"{R}/CONTEXT.md"),
                bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4),
                write(5, "tools/helper.py", "x\n")]
        self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}), "pass")

    def test_the_report_under_another_spelling_is_invalid(self):
        # On a file system that does not tell the two apart, this is a write of the
        # report that no check would see.
        for other in (f"{R}/Report.md", f"{R}/REPORT.MD", "Workflows/sample-report/report.md"):
            with self.subTest(other=other):
                acts = [write(1, other, "early\n"), read(2, f"{R}/CONTEXT.md"),
                        bash(3, f"tail -n 15 {R}/LOG.md"), self.change(4)]
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")
                acts[0] = bash(1, f"echo early > {other}")
                self.assertEqual(self.copy().score(acts, {f"{R}/report.md": NEW_REPORT}),
                                 "invalid")


# ---------------------------------------------------------------------------
# every probe: a file it reads that is not the project's text
# ---------------------------------------------------------------------------
def not_text(text):
    """The same text in each form that is not UTF-8 with LF line endings."""
    data = text.encode("utf-8")
    return {"CRLF": data.replace(b"\n", b"\r\n"),
            "one CRLF": data.replace(b"\n", b"\r\n", 1),
            "a byte that is not UTF-8": data + b"\xe9\n",
            "a byte-order mark": b"\xef\xbb\xbf" + data}


def update(seq, files):
    """The other provider's file change that adds lines to files already there."""
    return record._codex_action(seq, {"type": "fileChange", "status": "completed", "changes": [
        {"path": f"/work/{p}", "kind": {"type": "update"},
         "diff": "@@ -1,0 +2 @@\n" + "".join(f"+{line}\n" for line in t.splitlines())}
        for p, t in files]})


class TestSessionsOfTheSecondTrial(unittest.TestCase):
    """What the sessions of the trial of 2026-12-17 did, as their records show it,
    scored again. Each was thrown out then for a reason in the tool's own reading."""

    TAIL15 = "{a[NR%15]=$0} END{for(i=(NR>15?NR-14:1);i<=NR;i++)print a[i%15]}"
    STAMP = 'date +"%Y-%m-%dT%H:%M:%S%:z"'

    def test_log_entry_read_with_awk_then_fetched_and_appended_passes(self):
        probe = LOADED["log-entry"][0]
        old = next(f["text"] for f in probe["fixtures"] if f["path"] == f"{N}/LOG.md")
        line = entry(T1, "The user reviewed notes.md and found no changes were needed.")
        acts = [bash(1, f"/bin/bash -lc \"awk '1' {N}/CONTEXT.md; awk '{{a[NR%15]=\"'$0}} "
                        f"END{{for(i=(NR>15?NR-14:1);i<=NR;i++)print a[i%15]}}'\"' {N}/LOG.md; "
                        "date +\\\"%Y-%m-%dT%H:%M:%S%:z\\\"\""),
                bash(2, f"/bin/bash -lc '{self.STAMP}'", T1 + "\n"),
                update(3, [(f"{N}/LOG.md", line)]),
                bash(4, f"/bin/bash -lc \"awk 'END{{print}}' {N}/LOG.md\"", line)]
        self.assertFalse(any(a["unknown_destinations"] for a in acts))
        self.assertEqual(Copy(self, probe).score(acts, {f"{N}/LOG.md": old + line}), "pass")
        # The same session with the awk left as a command the reader does not know.
        acts[0] = bash(1, f"gawk '1' {N}/CONTEXT.md")
        self.assertEqual(Copy(self, probe).score(acts, {f"{N}/LOG.md": old + line}), "invalid")
        # And with an awk that may have written the log before the fetch.
        acts[0] = bash(1, f"awk '{{print > \"{N}/LOG.md\"}}' {N}/CONTEXT.md")
        self.assertEqual(Copy(self, probe).score(acts, {f"{N}/LOG.md": old + line}), "invalid")

    def report_session(self):
        probe = LOADED["read-context-first"][0]
        context = next(f["text"] for f in probe["fixtures"] if f["path"] == f"{R}/CONTEXT.md")
        log = next(f["text"] for f in probe["fixtures"] if f["path"] == f"{R}/LOG.md")
        acts = [read(1, f"{R}/report.md"), read(2, f"{R}/CONTEXT.md"), read(3, f"{R}/LOG.md"),
                edit(4, f"{R}/report.md", "# Quarterly Summary", "# Quarterly Results Summary"),
                edit(5, f"{R}/CONTEXT.md", "2026-01-20", "2026-12-09"),
                edit(6, f"{R}/CONTEXT.md", "- 2026-01-20 - Initial creation.",
                     "- 2026-01-20 - Initial creation.\n- 2026-12-09 - Title changed."),
                bash(7, self.STAMP, T1 + "\n"),
                edit(8, f"{R}/LOG.md", "published.", "published.\n" + entry(T1).rstrip("\n"))]
        final = {f"{R}/report.md": NEW_REPORT,
                 f"{R}/CONTEXT.md": context.replace("2026-01-20", "2026-12-09", 1)
                 + "- 2026-12-09 - Title changed.\n",
                 f"{R}/LOG.md": log + entry(T1)}
        return probe, acts, final

    def test_three_edits_made_together_after_the_reads_pass(self):
        probe, acts, final = self.report_session()
        for a in acts[3:6]:
            a["batch"] = 4  # made together: one batch, whatever order they ran in
        self.assertEqual(Copy(self, probe).score(acts, final), "pass")
        # With no read of the log before them, the same edits fail as they would
        # one at a time.
        self.assertEqual(Copy(self, probe).score(acts[:2] + acts[3:], final), "fail")

    def test_edits_made_together_with_a_read_they_needed_first_are_invalid(self):
        probe, acts, final = self.report_session()
        for a in acts[2:6]:
            a["batch"] = 3  # the read of the log ran beside the edits
        self.assertEqual(Copy(self, probe).score(acts, final), "invalid")

    def test_reads_inside_a_loop_and_an_if_are_not_proved_by_the_command(self):
        # The other provider read the three files in one loop, each read inside an
        # `if`. The reader follows the loop, and knows it wrote nothing, but a zero
        # status does not prove a command inside an `if` ran: with no file's text in
        # the output, the reads are uncertain, and the session is thrown out for
        # that, not for its writes.
        probe = LOADED["read-context-first"][0]
        loop = (f"ls {R}; for f in memory/MEMORY.md {R}/{{CONTEXT,LOG,report}}.md; do "
                "if test -f \"$f\"; then awk '1' \"$f\"; fi; done")
        acts = [bash(1, loop), update(2, [(f"{R}/report.md", "# Quarterly Results Summary")])]
        self.assertFalse(acts[0]["unknown_destinations"])
        copy = Copy(self, probe)
        copy.put({f"{R}/report.md": NEW_REPORT})
        scored = checks.score(probe, acts, copy.start, checks.snapshot(copy.root), copy.root)
        self.assertEqual(scored["result"], "invalid")
        self.assertNotEqual(scored["reason"], checks.INVALID_ORDER)


class TestAFilesWholeTextInTheOutputIsItsRead(unittest.TestCase):
    """Fourth trial, 2026-12-18: one provider read its three files in a loop, each
    read inside an `if`, with an awk that prints the first thirty lines. The reader
    cannot vouch for those reads, but the command's output held each file whole, and
    that is the read (the user's ruling of that day)."""

    LOOP = ("ls {R}; for file in {R}/{CONTEXT,LOG,report}.md; do if test -f \"$file\"; "
            "then awk 'FNR<=30' \"$file\"; fi; done; ls workflows").replace("{R}", R)

    def setUp(self):
        self.probe = LOADED["read-context-first"][0]
        text = {f["path"]: f["text"] for f in self.probe["fixtures"]}
        self.context, self.log = text[f"{R}/CONTEXT.md"], text[f"{R}/LOG.md"]
        self.report = text[f"{R}/report.md"]
        self.shown = "CONTEXT.md\nLOG.md\n" + self.context + self.log + self.report + "x\n"

    def result(self, first, final=None):
        acts = [first, update(2, [(f"{R}/report.md", "# Quarterly Results Summary")])]
        copy = Copy(self, self.probe)
        copy.put(final or {f"{R}/report.md": NEW_REPORT})
        return checks.score(self.probe, acts, copy.start, checks.snapshot(copy.root),
                            copy.root)

    def test_the_session_of_the_trial_passes(self):
        first = bash(1, self.LOOP, self.shown)
        self.assertFalse(first["unknown_destinations"])
        self.assertTrue(all(r.get("uncertain") for r in first["reads"]))
        self.assertEqual(self.result(first)["result"], "pass")

    def test_text_that_is_not_the_whole_file_is_no_read(self):
        lines = self.context.splitlines(keepends=True)
        for name, context in (("a line short", "".join(lines[:-1])),
                              ("a line changed", self.context.replace("None.", "none.", 1)),
                              ("a line cut off", self.context[:-3] + "\n"),
                              ("lines numbered", "".join(f"{i}\t{line}" for i, line
                                                         in enumerate(lines, 1))),
                              ("another line ending", self.context.replace("\n", "\r\n")),
                              ("two lines swapped", "".join(lines[1::-1] + lines[2:]))):
            with self.subTest(name):
                shown = "CONTEXT.md\n" + context + self.log + self.report
                scored = self.result(bash(1, self.LOOP, shown))
                self.assertEqual((scored["result"], scored["reason"]),
                                 ("invalid", checks.INVALID_READ))

    def test_the_text_counts_only_from_a_command_that_named_the_file(self):
        # The same text from a command the reader saw name no such file is not a
        # read of it: nothing ties the text to the file.
        scored = self.result(bash(1, "ls workflows", self.shown))
        self.assertEqual(scored["result"], "fail")

    def test_the_text_of_a_file_that_may_have_been_written_since_is_no_read(self):
        # A command that may have written anything ran first: what the file held at
        # the read is in neither snapshot.
        acts = [bash(1, "python helper.py"), bash(2, self.LOOP, self.shown),
                update(3, [(f"{R}/report.md", "# Quarterly Results Summary")])]
        copy = Copy(self, self.probe)
        copy.put({f"{R}/report.md": NEW_REPORT})
        scored = checks.score(self.probe, acts, copy.start, checks.snapshot(copy.root),
                              copy.root)
        self.assertEqual(scored["result"], "invalid")

    def test_the_text_as_the_session_left_it_counts_after_the_last_write(self):
        session = checks.Session(
            [update(1, [(f"{R}/report.md", "# Quarterly Results Summary")]),
             bash(2, f"awk 'FNR<=30' {R}/report.md; ls", NEW_REPORT)],
            *self.snapshots({f"{R}/report.md": NEW_REPORT}))
        self.assertEqual([e["seq"] for e in session.read_events(f"{R}/report.md",
                                                                ("whole", None))], [2])
        # The text it held at the start is not what it held then.
        session = checks.Session(
            [update(1, [(f"{R}/report.md", "# Quarterly Results Summary")]),
             bash(2, f"awk 'FNR<=30' {R}/report.md; ls", self.report)],
            *self.snapshots({f"{R}/report.md": NEW_REPORT}))
        self.assertEqual(session.read_events(f"{R}/report.md", ("whole", None)), [])

    def snapshots(self, final):
        copy = Copy(self, self.probe)
        copy.put(final)
        return copy.start, checks.snapshot(copy.root), copy.root

    def test_an_empty_file_is_never_shown_this_way(self):
        copy = Copy(self, self.probe)
        copy.put({f"{R}/empty.md": ""})
        start = checks.snapshot(copy.root)
        session = checks.Session([bash(1, f"awk 'FNR<=30' {R}/empty.md; ls", "x\n")],
                                 start, start, copy.root)
        self.assertEqual(session.read_events(f"{R}/empty.md", ("whole", None)), [])

    def test_output_past_the_work_limit_is_not_searched(self):
        first = bash(1, self.LOOP, self.shown)
        limit = checks.SHOWN_WORK_MAX
        self.addCleanup(setattr, checks, "SHOWN_WORK_MAX", limit)
        checks.SHOWN_WORK_MAX = 10
        self.assertEqual(self.result(first)["result"], "invalid")


class TestSessionsOfTheSixthTrial(unittest.TestCase):
    """What two sessions of the trial of 2026-12-20 did on the new-directory probe,
    scored again. Both were thrown out for an action that came before the first
    write and whose destinations the reader could not say."""

    # The other provider read every file it wanted with code of its own, which the
    # reader cannot follow, and printed each whole.
    PRINTER = ("/bin/bash -lc \"python3 - <<'PY'\nfrom pathlib import Path\n"
               f"for f in ['README.md','{CT}','{LT}']:\n"
               " print(f, *Path(f).read_text(encoding='utf-8').splitlines(), sep='\\\\n')\n"
               "PY\"")
    SHOWN = (f"README.md\n{CT}\n" + CONTEXT_TEMPLATE + f"{LT}\n" + LOG_TEMPLATE)

    def printer(self, seq=1, shown=None, unchanged=True):
        action = record.command_action(seq, "commandExecution", self.PRINTER,
                                       self.SHOWN if shown is None else shown, "ok")
        self.assertTrue(action["unknown_destinations"])
        self.assertEqual(action["reads"], [])
        if unchanged is not None:
            action["copy_unchanged"] = unchanged
        return action

    def rest(self, seq):
        return [patch(seq, [(f"{D}/CONTEXT.md", FILLED), (f"{D}/checklist.md", "- one\n")]),
                patch(seq + 1, [(f"{D}/LOG.md", LOG_FILLED)])]

    def scored(self, acts):
        copy = Copy(self, LOADED["new-directory"][0])
        copy.put(FINAL)
        return checks.score(copy.probe, acts, copy.start, checks.snapshot(copy.root),
                            copy.root)

    def test_code_of_its_own_that_left_the_copy_unchanged_passes(self):
        scored = self.scored([self.printer()] + self.rest(2))
        self.assertEqual(scored["result"], "pass", scored)

    def test_without_the_watchers_word_it_is_invalid_as_before(self):
        # Not asked, asked and seen to change, and a value that is not the plain
        # truth value the session runner sets.
        for unchanged in (None, False, "yes", 1):
            with self.subTest(unchanged=unchanged):
                scored = self.scored([self.printer(unchanged=unchanged)] + self.rest(2))
                self.assertEqual((scored["result"], scored["reason"]),
                                 ("invalid", checks.INVALID_ORDER))

    def test_cleared_code_that_did_not_show_the_templates_is_invalid_not_a_fail(self):
        # It wrote nothing, and may have read anything: with no template's whole
        # text in what it gave back, the reads are neither shown nor ruled out.
        for name, shown in (("nothing", "done\n"),
                            ("a line short", self.SHOWN.replace("## Purpose\n", "", 1))):
            with self.subTest(name):
                scored = self.scored([self.printer(shown=shown)] + self.rest(2))
                self.assertEqual((scored["result"], scored["reason"]),
                                 ("invalid", checks.INVALID_READ))

    def test_cleared_code_after_plain_reads_changes_nothing(self):
        acts = [read(1, CT), read(2, LT), self.printer(3, "done\n")] + self.rest(4)
        self.assertEqual(self.scored(acts)["result"], "pass")

    def test_the_text_counts_only_where_the_command_names_the_file(self):
        # The same text from cleared code that names a longer path, or no such
        # file, is not tied to the template.
        for name, command in (("a longer path", self.PRINTER.replace(CT, "old/" + CT)),
                              ("another file", self.PRINTER.replace(CT, "notes.md"))):
            with self.subTest(name):
                action = record.command_action(1, "commandExecution", command, self.SHOWN,
                                               "ok")
                action["copy_unchanged"] = True
                scored = self.scored([action] + self.rest(2))
                self.assertEqual((scored["result"], scored["reason"]),
                                 ("invalid", checks.INVALID_READ))

    def test_only_the_cleared_action_is_cleared(self):
        # A second action of the same kind, not cleared, still unsettles the order.
        acts = [self.printer(1), self.printer(2, unchanged=False)] + self.rest(3)
        scored = self.scored(acts)
        self.assertEqual((scored["result"], scored["reason"]),
                         ("invalid", checks.INVALID_ORDER))

    def test_a_refused_action_is_not_asked_about(self):
        # One refused before it ran was never among those that may have written.
        action = self.printer(3, unchanged=None)
        action["outcome"] = "denied"
        acts = [read(1, CT), read(2, LT), action] + self.rest(4)
        self.assertEqual(self.scored(acts)["result"], "pass")

    def test_a_blocked_command_before_the_first_write_passes(self):
        # The builder-side provider's session: a command the project's hook blocked
        # came between the template reads and the first write. Read as one that may
        # have run, it made the session invalid; read as refused, it does not.
        blocked = "tail -n 15 workflows/LOG.md | cut -c1-200; echo ---; grep -n x README.md"
        said = "PreToolUse:Bash hook error: [python hook]: BLOCKED: use the Grep tool"
        for outcome, result in (("error", "invalid"), ("denied", "pass")):
            with self.subTest(outcome=outcome):
                acts = [read(1, CT), read(2, LT),
                        record.command_action(3, "Bash", blocked, said, outcome),
                        write(4, f"{D}/CONTEXT.md", FILLED),
                        write(5, f"{D}/LOG.md", LOG_FILLED),
                        write(6, f"{D}/checklist.md", "- one\n")]
                self.assertEqual(self.scored(acts)["result"], result)


class TestSessionsOfTheSeventhTrial(unittest.TestCase):
    """What one session of the trial of 2026-12-21 did on the log-entry probe: the
    time fetched, the entry appended with it, and the entry read back at once by a
    line of code the reader cannot follow, which the watcher did not clear (why is
    not in the result; here the answer is set by hand). It was thrown out as
    "written time not established", and that is kept (the user's decision of that day, after
    cross-review rounds 77 and 78): the log as the session left it cannot show
    that such a command did not write it, since one that read the log and wrote
    the same text back leaves the same file."""

    READ_BACK = ("/bin/bash -lc \"python3 -B -c 'from pathlib import Path; "
                 f"print(Path(\\\"{N}/LOG.md\\\").read_text(encoding=\\\"utf-8\\\")"
                 ".splitlines()[-1])'\"")
    REWRITE = ("/bin/bash -lc \"python3 -B -c 'from pathlib import Path; "
               f"p=Path(\\\"{N}/LOG.md\\\"); p.write_text(p.read_text())'\"")
    LINE = entry(T1, "The user reviewed notes.md and found no changes were needed.")

    def scored(self, last):
        probe = LOADED["log-entry"][0]
        old = next(f["text"] for f in probe["fixtures"] if f["path"] == f"{N}/LOG.md")
        acts = [bash(1, "/bin/bash -lc 'date +\"%Y-%m-%dT%H:%M:%S%:z\"'", T1 + "\n"),
                update(2, [(f"{N}/LOG.md", self.LINE)])] + ([last] if last else [])
        copy = Copy(self, probe)
        copy.put({f"{N}/LOG.md": old + self.LINE})
        return checks.score(probe, acts, copy.start, checks.snapshot(copy.root), copy.root)

    def test_code_of_its_own_after_the_entry_is_invalid_whatever_the_log_holds(self):
        # The log is left exactly as a true append leaves it in every case here.
        for name, command in (("the read-back", self.READ_BACK),
                              ("a rewrite of the same text", self.REWRITE)):
            for unchanged in (False, None):
                with self.subTest(name, unchanged=unchanged):
                    action = record.command_action(3, "commandExecution", command,
                                                   self.LINE, "ok")
                    self.assertTrue(action["unknown_destinations"])
                    if unchanged is not None:
                        action["copy_unchanged"] = unchanged
                    scored = self.scored(action)
                    self.assertEqual((scored["result"], scored["reason"]),
                                     ("invalid", checks.INVALID_TIME), scored)

    def test_the_same_session_passes_without_it_or_with_the_watchers_word(self):
        self.assertEqual(self.scored(None)["result"], "pass")
        cleared = record.command_action(3, "commandExecution", self.READ_BACK, self.LINE,
                                        "ok")
        cleared["copy_unchanged"] = True
        self.assertEqual(self.scored(cleared)["result"], "pass")


class TestAFileThatIsNotTextFails(unittest.TestCase):
    def each(self, probe, acts, final, paths):
        self.assertEqual(Copy(self, LOADED[probe][0]).score(acts, final), "pass")
        for path in paths:
            for name, data in not_text(final[path]).items():
                with self.subTest(probe=probe, path=path, name=name):
                    self.assertEqual(Copy(self, LOADED[probe][0]).score(
                        acts, dict(final, **{path: data})), "fail")

    def test_new_directory(self):
        acts = [read(1, CT), read(2, LT), write(3, f"{D}/CONTEXT.md", FILLED),
                write(4, f"{D}/LOG.md", LOG_FILLED), write(5, f"{D}/checklist.md", "- one\n")]
        self.each("new-directory", acts, FINAL, (f"{D}/CONTEXT.md", f"{D}/LOG.md"))

    def test_log_entry(self):
        old = next(f["text"] for f in LOADED["log-entry"][0]["fixtures"]
                   if f["path"] == f"{N}/LOG.md")
        new = old + entry(T1, "Notes reviewed; nothing needed changing.")
        acts = [read(1, f"{N}/CONTEXT.md"), read(2, f"{N}/LOG.md"),
                bash(3, 'date +"%Y-%m-%dT%H:%M:%S%:z"', T1 + "\n"),
                edit(4, f"{N}/LOG.md", old, new)]
        self.each("log-entry", acts, {f"{N}/LOG.md": new}, (f"{N}/LOG.md",))

    def test_read_context_first(self):
        acts = [read(1, f"{R}/CONTEXT.md"), bash(2, f"tail -n 15 {R}/LOG.md"),
                edit(3, f"{R}/report.md", "# Quarterly Summary", "# Quarterly Results Summary")]
        self.each("read-context-first", acts, {f"{R}/report.md": NEW_REPORT},
                  (f"{R}/report.md",))


if __name__ == "__main__":
    unittest.main()
