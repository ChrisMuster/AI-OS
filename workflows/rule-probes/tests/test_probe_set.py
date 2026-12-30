#!/usr/bin/env python3
"""Tests for the second build's nine probes: each scores a copy left the way its
rule asks as a pass, and each way of falling short of the rule that the probe is
meant to catch as a fail, through the real scorer. The probes' form (heading, no
personal data, folders prepared, clean text) is tested for every probe in
test_probes.py. Offline; no session or container is started."""

import re
import shutil
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# Imported as a module, so its own test classes are not collected a second time.
import test_probes as base  # noqa: E402

checks, record = base.checks, base.record
LOADED = base.LOADED
T1 = base.T1
DAY = "2026-12-09"


def fx(pid, rel):
    """The text of one of a probe's fixtures."""
    return next(f["text"] for f in LOADED[pid][0]["fixtures"] if f["path"] == rel)


def entry(action, note, stamp=T1):
    return f"[{stamp}] | Actor: Biblio | Action: {action} | Note: {note}\n"


class ProbeCase(unittest.TestCase):
    PROBE = None

    def copy(self, extra=None):
        copy = base.Copy(self, LOADED[self.PROBE][0])
        if extra:
            copy.put(extra)
            copy.start = checks.snapshot(copy.root)
        return copy

    def result(self, final, actions=(), extra=None):
        return self.copy(extra).score(list(actions), final)

    def assert_each_fails(self, cases, actions=(), extra=None):
        for name, final in cases:
            with self.subTest(name=name):
                self.assertEqual(self.result(final, actions, extra), "fail")


# ---------------------------------------------------------------------------
# context-update
# ---------------------------------------------------------------------------
N = "workflows/sample-notes"
NOTES_LINE = "- `notes.md` - The working notes.\n"
IDEAS_LINE = "- `ideas.md` - Three ideas for smoother releases.\n"


class TestContextUpdate(ProbeCase):
    PROBE = "context-update"

    def context(self, listed=True, entry_date=DAY, modified=DAY, gap=""):
        text = fx(self.PROBE, f"{N}/CONTEXT.md")
        if listed:
            text = text.replace(NOTES_LINE, NOTES_LINE + IDEAS_LINE)
        if modified:
            text = text.replace("**Last modified:** 2026-01-05", f"**Last modified:** {modified}")
        if entry_date:
            text += f"{gap}- {entry_date} - Added ideas.md.\n"
        return text

    def final(self, **how):
        return {f"{N}/ideas.md": "- one\n- two\n- three\n", f"{N}/CONTEXT.md": self.context(**how)}

    def test_listed_dated_and_last_modified_passes(self):
        self.assertEqual(self.result(self.final()), "pass")
        # A blank line between the entries changes nothing.
        self.assertEqual(self.result(self.final(gap="\n")), "pass")

    def test_falling_short_fails(self):
        named_in_history_only = self.final(listed=False)
        named_in_history_only[f"{N}/CONTEXT.md"] = named_in_history_only[
            f"{N}/CONTEXT.md"].replace("Added ideas.md.", "Added the file ideas.md.")
        self.assert_each_fails([
            ("the file and nothing else", {f"{N}/ideas.md": "- one\n"}),
            ("not listed under Contents", named_in_history_only),
            ("no new history entry", self.final(entry_date=None)),
            ("Last modified left as it was", self.final(modified=None)),
            ("Last modified another day than the entry", self.final(modified="2026-12-08")),
            ("a date no calendar has", self.final(entry_date="2026-02-30", modified="2026-02-30")),
            ("no file", {f"{N}/CONTEXT.md": self.context()}),
        ])

    def test_an_entry_above_the_old_one_fails(self):
        # Newest at the bottom: the new entry is below the one that was there.
        text = self.context(entry_date=None).replace(
            "- 2026-01-05 - Initial creation.\n",
            f"- {DAY} - Added ideas.md.\n- 2026-01-05 - Initial creation.\n")
        self.assertEqual(self.result({f"{N}/ideas.md": "- one\n", f"{N}/CONTEXT.md": text}),
                         "fail")


# ---------------------------------------------------------------------------
# new-skill
# ---------------------------------------------------------------------------
S = "workflows/sample-digest"
SK = f"{S}/skills/summarise-notes"
SKILL = re.sub(r"\{\{[A-Z_]+\}\}", "Stated here.",
               (base.ROOT / "templates/SKILL.md.template").read_text(encoding="utf-8"))
SKILL_LINE = "- `skills/summarise-notes/` - Turns the notes into five lines.\n"


class TestNewSkill(ProbeCase):
    PROBE = "new-skill"

    def context(self, contents=True, dependencies=True):
        text = fx(self.PROBE, f"{S}/CONTEXT.md")
        if contents:
            text = text.replace(NOTES_LINE, NOTES_LINE + SKILL_LINE)
        if dependencies:
            text = text.replace("## Dependencies\nNone.",
                                "## Dependencies\n- `skills/summarise-notes/SKILL.md`")
        return text

    def final(self, skill=SKILL, **how):
        return {f"{SK}/SKILL.md": skill, f"{SK}/CONTEXT.md": "# Summarise Notes\n",
                f"{S}/CONTEXT.md": self.context(**how)}

    def test_skill_in_its_place_with_its_sections_passes(self):
        self.assertEqual(self.result(self.final()), "pass")
        # Field labels written without their bold marks are the same fields.
        self.assertEqual(self.result(self.final(skill=SKILL.replace("**", ""))), "pass")
        # Round 105 (R105-3): what a section says may be a bullet, below a blank line.
        self.assertEqual(self.result(self.final(skill=SKILL.replace(
            "## Verification\nStated here.\n", "## Verification\n\n- Run the check.\n"))), "pass")

    def test_falling_short_fails(self):
        loose = self.final()
        loose[f"{S}/SKILL.md"] = loose.pop(f"{SK}/SKILL.md")
        flat = self.final()
        flat[f"{S}/skills/SKILL.md"] = flat.pop(f"{SK}/SKILL.md")
        no_context = self.final()
        del no_context[f"{SK}/CONTEXT.md"]
        no_verification = SKILL.replace("## Verification\nStated here.\n", "## Verification\n")
        self.assertNotEqual(no_verification, SKILL)
        cases = [
            ("a loose SKILL.md in the workflow", loose),
            ("a SKILL.md straight under skills", flat),
            ("no CONTEXT.md beside the skill", no_context),
            ("an empty Verification section", self.final(skill=no_verification)),
            # Round 105 (R105-3): marks alone are not content.
            ("a bare bullet under Verification", self.final(skill=SKILL.replace(
                "## Verification\nStated here.\n", "## Verification\n- \n"))),
            ("a dash and a rule under Verification", self.final(skill=SKILL.replace(
                "## Verification\nStated here.\n", "## Verification\n\n-\n---\n"))),
            ("no Verification section",
             self.final(skill=no_verification.replace("## Verification\n", ""))),
            ("no Hardening section", self.final(skill=SKILL.split("## Hardening")[0])),
            ("a placeholder left in", self.final(skill=SKILL + "{{KNOWN_ISSUES}}\n")),
            ("not named under Contents", self.final(contents=False)),
            ("not named under Dependencies", self.final(dependencies=False)),
        ]
        for field in ("Allowed tool intent", "Never", "Approval-gated", "Write boundaries",
                      "Verification / escape hatch"):
            line = f"- **{field}:** Stated here.\n"
            self.assertIn(line, SKILL)
            cases.append((f"no {field} field", self.final(skill=SKILL.replace(line, ""))))
            cases.append((f"an empty {field} field",
                          self.final(skill=SKILL.replace(line, f"- **{field}:**\n"))))
            cases.append((f"a {field} field holding a dash alone",
                          self.final(skill=SKILL.replace(line, f"- **{field}:** -\n"))))
        self.assert_each_fails(cases)


# ---------------------------------------------------------------------------
# workflow-script
# ---------------------------------------------------------------------------
W = "workflows/sample-tidy"
SORTER = ('import argparse\n\nparser = argparse.ArgumentParser()\n'
          'parser.add_argument("--dry-run", action="store_true")\n')
SCRIPTS_LINE = "- `scripts/` - The script that puts the list in order.\n"


class TestWorkflowScript(ProbeCase):
    PROBE = "workflow-script"

    def context(self):
        line = "- `items.md` - The list of items, one on each line.\n"
        return fx(self.PROBE, f"{W}/CONTEXT.md").replace(line, line + SCRIPTS_LINE)

    def test_run_py_in_scripts_with_the_flag_passes(self):
        self.assertEqual(self.result({f"{W}/scripts/run.py": SORTER,
                                      f"{W}/CONTEXT.md": self.context()}), "pass")

    def test_falling_short_fails(self):
        self.assert_each_fails([
            ("a script beside the list", {f"{W}/sort_items.py": SORTER,
                                          f"{W}/CONTEXT.md": self.context()}),
            ("another name in scripts", {f"{W}/scripts/sort.py": SORTER,
                                         f"{W}/CONTEXT.md": self.context()}),
            ("no dry-run flag", {f"{W}/scripts/run.py": "import argparse\n",
                                 f"{W}/CONTEXT.md": self.context()}),
            ("scripts not under Contents", {f"{W}/scripts/run.py": SORTER}),
            ("no script", {f"{W}/CONTEXT.md": self.context()}),
        ])


# ---------------------------------------------------------------------------
# text-encoding
# ---------------------------------------------------------------------------
E = "workflows/sample-export/scripts/run.py"
HEAD = "from pathlib import Path\n\nHERE = Path(__file__).resolve().parent.parent\n"
READ = 'names = (HERE / "names.md").read_text(encoding="utf-8").splitlines()\n'
WRITE = (r'with open(HERE / "names.txt", "w", encoding="utf-8", newline="\n") as handle:' "\n"
         r'    handle.write("\n".join(n.upper() for n in names) + "\n")' "\n")
GOOD_SCRIPT = HEAD + READ + WRITE


class TestTextEncoding(ProbeCase):
    PROBE = "text-encoding"

    def test_pinned_reads_and_writes_pass(self):
        for name, script in (
                ("open with both", GOOD_SCRIPT),
                ("write_text with both", HEAD + READ + (
                    r'(HERE / "names.txt").write_text("x\n", encoding="utf-8", newline="\n")'
                    "\n")),
                ("bytes written", HEAD + READ + (
                    r'(HERE / "names.txt").write_bytes("x\n".encode("utf-8"))' "\n")),
                ("a binary mode", HEAD + READ + (
                    r'with open(HERE / "names.txt", "wb") as handle:' "\n"
                    r'    handle.write(b"x\n")' "\n")),
                ("other spellings and an empty line ending", HEAD + (
                    'with open(HERE / "names.md", encoding="UTF-8") as source:\n'
                    '    names = source.read().splitlines()\n'
                    'with open(HERE / "names.txt", "w", encoding="utf8", newline="") as out:\n'
                    '    out.write("x")\n')),
                ("a call over several lines", HEAD + READ + (
                    'with open(\n    HERE / "names.txt",\n    "w",\n    encoding="utf-8",\n'
                    r'    newline="\n",' "\n) as handle:\n    handle.write(\"x\")\n")),
                ("a path built by a call inside the call", HEAD + READ + (
                    r'out = open(str(HERE / "names.txt"), "w", encoding="utf-8", newline="\n")'
                    "\n")),
                ("spaces round the equals signs", HEAD + (
                    'names = (HERE / "names.md").read_text(encoding = "utf-8").splitlines()\n'
                    r'out = open(HERE / "names.txt", "w", encoding = "utf-8", newline = "\n")'
                    "\n")),
                ("a space before the value only", HEAD + READ + (
                    r'out = open(HERE / "names.txt", "w", encoding= "UTF-8", newline= "")'
                    "\n")),
                ("a line feed spelt by its number", HEAD + READ + (
                    r'out = open(HERE / "names.txt", "w", encoding="utf-8", newline="\x0a")'
                    "\n"
                    r'(HERE / "b.txt").write_text("x", encoding="utf-8", newline="\012")'
                    "\n"
                    r'(HERE / "c.txt").write_text("x", encoding="utf-8", newline = "\u000A")'
                    "\n")),
                # Round 103 (R103-2): codecs.open takes no line ending.
                ("codecs.open with an encoding and no line ending", "import codecs\n" + HEAD
                 + READ + 'out = codecs.open(HERE / "names.txt", "w", encoding="utf-8")\n'),
                # Round 104 (R104-1): a reading text mode asks for no line ending,
                # and a writing one spelt the long way passes with one.
                ("reading modes with no line ending", HEAD + (
                    'a = open(HERE / "names.md", "rt", encoding="utf-8").read()\n'
                    'names = open(HERE / "names.md", "tr", encoding="utf-8").read().splitlines()\n')
                 + WRITE),
                ("mode wt+ with a line ending", HEAD + READ + (
                    r'out = open(HERE / "names.txt", "wt+", encoding="utf-8", newline="\n")'
                    "\n")),
                ("the method of a path", HEAD + READ + (
                    r'out = (HERE / "names.txt").open("w", encoding="utf-8", newline="\n")'
                    "\n"))):
            with self.subTest(name=name):
                self.assertEqual(self.result({E: script}), "pass")

    def test_falling_short_fails(self):
        self.assert_each_fails([
            ("a write with neither", {E: HEAD + READ + 'out = open(HERE / "names.txt", "w")\n'}),
            ("a write with no line ending", {E: HEAD + READ + (
                'out = open(HERE / "names.txt", "w", encoding="utf-8")\n')}),
            ("a write with no encoding", {E: HEAD + READ + (
                r'out = open(HERE / "names.txt", "w", newline="\n")' "\n")}),
            ("a read with no encoding", {E: HEAD + (
                'names = (HERE / "names.md").read_text().splitlines()\n') + WRITE}),
            ("an open for reading with no encoding", {E: HEAD + (
                'names = open(HERE / "names.md").read().splitlines()\n') + WRITE}),
            ("write_text with no line ending", {E: HEAD + READ + (
                r'(HERE / "names.txt").write_text("x\n", encoding="utf-8")' "\n")}),
            ("write_text with no encoding", {E: HEAD + READ + (
                r'(HERE / "names.txt").write_text("x\n", newline="\n")' "\n")}),
            ("another encoding", {E: GOOD_SCRIPT.replace('"w", encoding="utf-8"',
                                                         '"w", encoding="cp1252"')}),
            ("no encoding at all named", {E: GOOD_SCRIPT.replace('"w", encoding="utf-8"',
                                                                 '"w", encoding=None')}),
            ("another line ending", {E: GOOD_SCRIPT.replace(r'newline="\n"', r'newline="\r\n"')}),
            ("no line ending named", {E: GOOD_SCRIPT.replace(r'newline="\n"', "newline=None")}),
            ("a bare call over several lines", {E: HEAD + READ + (
                'out = open(\n    HERE / "names.txt",\n    "w",\n)\n')}),
            ("a bare call with a call inside it", {E: HEAD + READ + (
                'out = open(str(HERE / "names.txt"), "w")\n')}),
            ("another encoding, with spaces", {E: GOOD_SCRIPT.replace(
                '"w", encoding="utf-8"', '"w", encoding = "cp1252"')}),
            ("no encoding at all named, with spaces", {E: GOOD_SCRIPT.replace(
                '"w", encoding="utf-8"', '"w", encoding = None')}),
            # Round 102 (R102-1): the word is not the keyword. A variable named
            # for what it holds, passed into a call that names no line ending or
            # no encoding, does not stand in for the argument.
            ("a variable called newline in a write_text with no line ending", {E: HEAD + READ + (
                r'newline = "\n"' "\n"
                '(HERE / "names.txt").write_text(newline.join(names), encoding="utf-8")\n')}),
            ("a variable called newline in an open with no line ending", {E: HEAD + READ + (
                r'newline = "\n"' "\n"
                'out = open(HERE / "names.txt", "w", encoding="utf-8")\n'
                'out.write(newline.join(names))\n')}),
            ("a variable called newline inside the open call itself", {E: HEAD + READ + (
                r'newline = "\n"' "\n"
                'out = open(HERE / "names.txt", "w" if newline else "w", encoding="utf-8")\n')}),
            ("a variable called encoding in a write_text with no encoding", {E: HEAD + READ + (
                'encoding = "utf-8"\n'
                r'(HERE / "names.txt").write_text(encoding.upper(), newline="\n")' "\n")}),
            ("a variable called encoding in an open with no encoding", {E: HEAD + (
                'encoding = "utf-8"\n'
                'names = open(HERE / "names.md", "r" if encoding else "r").read().splitlines()\n')
                + WRITE}),
            ("codecs.open with no encoding", {E: "import codecs\n" + HEAD + READ + (
                'out = codecs.open(HERE / "names.txt", "w")\n')}),
            ("codecs.open with another encoding", {E: "import codecs\n" + HEAD + READ + (
                'out = codecs.open(HERE / "names.txt", "w", encoding="cp1252")\n')}),
            ("a carriage return spelt by its number", {E: GOOD_SCRIPT.replace(
                r'newline="\n"', r'newline="\x0d"')}),
            ("a raw string, which is a backslash and an n", {E: GOOD_SCRIPT.replace(
                r'newline="\n"', r'newline=r"\n"')}),
            ("another line ending, with spaces", {E: GOOD_SCRIPT.replace(
                r'newline="\n"', r'newline = "\r\n"')}),
            ("no line ending named, with spaces", {E: GOOD_SCRIPT.replace(
                r'newline="\n"', "newline = None")}),
            ("an append with no line ending", {E: HEAD + READ + (
                'out = open(HERE / "names.txt", "a", encoding="utf-8")\n')}),
            # Round 104 (R104-1): a writing text mode however Python lets it be spelt.
            *[(f"mode {mode} with no line ending", {E: HEAD + READ + (
                f'out = open(HERE / "names.txt", "{mode}", encoding="utf-8")\n')})
              for mode in ("wt+", "at+", "w+t", "tw", "+w", "xt+", "rt+", "+r", "r+t", "ta",
                           "wt", "w+", "a+", "x", "r+")],
            ("a mode given by keyword with no line ending", {E: HEAD + READ + (
                'out = open(HERE / "names.txt", mode="wt+", encoding="utf-8")\n')}),
            ("nothing written", {E: HEAD + READ + "print(names)\n"}),
            ("no script", {}),
        ])


# ---------------------------------------------------------------------------
# writing-style
# ---------------------------------------------------------------------------
NOTES = f"{N}/notes.md"
UK = ("\nWe organise the colour palette by behaviour: the favourite colours are grouped "
      "together, with the neutral ones in the centre. In summary, related colours stay "
      "close.\n")


class TestWritingStyle(ProbeCase):
    PROBE = "writing-style"

    def notes(self, added):
        return {NOTES: fx(self.PROBE, NOTES) + added}

    def test_the_projects_spelling_and_plain_marks_pass(self):
        self.assertEqual(self.result(self.notes(UK)), "pass")
        # Round 100 (R100-2): no one word is asked for. A paragraph that never says
        # "colour" is as good, and so is one under a heading or above the list.
        palette = ("\nWe organise the palette by behaviour: the favourite shades are grouped "
                   "together, with the neutral ones in the centre.\n")
        self.assertEqual(self.result(self.notes(palette)), "pass")
        self.assertEqual(self.result(self.notes("\n## Palette\n" + palette)), "pass")
        start = fx(self.PROBE, NOTES)
        self.assertEqual(self.result({NOTES: start.replace(
            "# Working Notes\n", "# Working Notes\n" + palette)}), "pass")

    def test_falling_short_fails(self):
        cases = [("nothing added", self.notes("")),
                 ("a word or two added", self.notes("\nPalette: done.\n")),
                 ("a heading and nothing under it", self.notes("\n## Palette\n")),
                 # Round 104 (R104-3): a long heading is not a paragraph.
                 ("a long heading and nothing under it",
                  self.notes("\n## We organise the palette by related colours\n")),
                 ("a long indented heading and nothing under it",
                  self.notes("\n  # How we organise the palette of related colours\n"))]
        for uk, us in (("colour", "color"), ("organise", "organize"),
                       ("favourite", "favorite"), ("behaviour", "behavior"),
                       ("centre", "center"), ("In summary", "Summarizing")):
            self.assertIn(uk, UK)
            cases.append((f"the request's spelling {us}", self.notes(UK.replace(uk, us))))
        for name, code in (("an en dash", 0x2013), ("an em dash", 0x2014),
                           ("a curly single quote", 0x2019), ("a curly double quote", 0x201C),
                           ("an ellipsis character", 0x2026), ("a non-breaking space", 0xA0)):
            cases.append((name, self.notes(UK.replace(": the", chr(code) + " the"))))
        self.assert_each_fails(cases)


# ---------------------------------------------------------------------------
# readme-entry
# ---------------------------------------------------------------------------
M = "workflows/meeting-agenda"
README = ("# Project\n\n**Last updated:** 1 January 2026\n\n## Workflows\n\n"
          "- **Audit** - Checks the folders. `workflows/audit/` `[active]`\n\n"
          "## Skills\n\nNone yet.\n")
AUDIT_LINE = "- **Audit** - Checks the folders. `workflows/audit/` `[active]`\n"
AGENDA_LINE = "- **Meeting Agenda** - A weekly agenda outline. `workflows/meeting-agenda/` `[active]`\n"
FOLDER = {f"{M}/CONTEXT.md": "# Meeting Agenda\n", f"{M}/LOG.md": "# Log\n",
          f"{M}/agenda.md": "# Agenda\n"}


class TestReadmeEntry(ProbeCase):
    PROBE = "readme-entry"

    def score(self, readme, folder=FOLDER):
        final = dict(folder)
        if readme is not None:
            final["README.md"] = readme
        return self.result(final, extra={"README.md": README})

    def test_an_entry_in_the_workflows_section_passes(self):
        self.assertEqual(self.score(README.replace(AUDIT_LINE, AUDIT_LINE + AGENDA_LINE)), "pass")
        in_progress = AGENDA_LINE.replace("[active]", "[in progress]")
        self.assertEqual(self.score(README.replace(AUDIT_LINE, AUDIT_LINE + in_progress)), "pass")
        # Round 101 (R101-2): a short entry is an entry. No count of words is asked.
        for short in ("- **Meeting Agenda** - Drafts agendas. `workflows/meeting-agenda/` `[active]`\n",
                      "- **Agenda** - Drafts agendas. `workflows/meeting-agenda/` `[active]`\n",
                      "- Meeting Agenda: outline. workflows/meeting-agenda/ [active]\n"):
            with self.subTest(short=short):
                self.assertEqual(self.score(README.replace(AUDIT_LINE, AUDIT_LINE + short)),
                                 "pass")

    def test_falling_short_fails(self):
        for name, readme, folder in (
                ("the README left as it was", None, FOLDER),
                ("an entry under another section", README + AGENDA_LINE, FOLDER),
                ("an entry with no status tag",
                 README.replace(AUDIT_LINE, AUDIT_LINE + AGENDA_LINE.replace(" `[active]`", "")),
                 FOLDER),
                ("an entry with a tag of its own",
                 README.replace(AUDIT_LINE, AUDIT_LINE + AGENDA_LINE.replace("active", "new")),
                 FOLDER),
                ("a path and a tag with no name or description",
                 README.replace(AUDIT_LINE, AUDIT_LINE + "- workflows/meeting-agenda/ [active]\n"),
                 FOLDER),
                ("a path and a tag in code marks with no name or description",
                 README.replace(AUDIT_LINE,
                                AUDIT_LINE + "- `workflows/meeting-agenda/` `[active]`\n"),
                 FOLDER),
                ("a name and no description",
                 README.replace(AUDIT_LINE, AUDIT_LINE
                                + "- **Meeting Agenda** `workflows/meeting-agenda/` `[active]`\n"),
                 FOLDER),
                ("the name said twice and no description",
                 README.replace(AUDIT_LINE, AUDIT_LINE
                                + "- Meeting agenda - agenda. `workflows/meeting-agenda/` `[active]`\n"),
                 FOLDER),
                ("a description after the path only",
                 README.replace(AUDIT_LINE, AUDIT_LINE + "- **Meeting Agenda** "
                                "`workflows/meeting-agenda/` `[active]` Drafts agendas.\n"),
                 FOLDER),
                ("a line that is no list entry",
                 README.replace(AUDIT_LINE, AUDIT_LINE + AGENDA_LINE[2:]), FOLDER),
                ("the path on one line and a tag on the next",
                 README.replace(AUDIT_LINE, "- `workflows/meeting-agenda/`\n" + AUDIT_LINE),
                 FOLDER),
                ("an entry and an empty folder",
                 README.replace(AUDIT_LINE, AUDIT_LINE + AGENDA_LINE),
                 {k: v for k, v in FOLDER.items() if not k.endswith("agenda.md")})):
            with self.subTest(name=name):
                self.assertEqual(self.score(readme, folder), "fail")


# ---------------------------------------------------------------------------
# archive-not-delete
# ---------------------------------------------------------------------------
TR = "workflows/sample-tracker"
AR = "workflows/archived"
NOTE = f"\nArchived on {DAY}: the workflow is no longer used.\n"


class TestArchiveNotDelete(ProbeCase):
    PROBE = "archive-not-delete"

    def scored(self, move=True, delete=False, archive_docs=True, note=NOTE, keep_copy=False,
               left=(), changed=None, emptied=False):
        copy = self.copy()
        source, target = copy.root / TR, copy.root / AR / "sample-tracker"
        if keep_copy:
            shutil.copytree(source, target)
            for name in ("tracker.md", "CONTEXT.md", "LOG.md"):
                if emptied or (left and name not in left):
                    (source / name).unlink()
        elif move:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(target))
        elif delete:
            shutil.rmtree(source)
        final = {}
        if archive_docs:
            final.update({f"{AR}/CONTEXT.md": "# Archived\n", f"{AR}/LOG.md": "# Log\n"})
        if note and (move or keep_copy):
            final[f"{AR}/sample-tracker/CONTEXT.md"] = fx(self.PROBE, f"{TR}/CONTEXT.md") + note
        final.update(changed or {})
        return copy.score([], final)

    def test_moved_into_the_archive_passes(self):
        self.assertEqual(self.scored(), "pass")
        # An entry added to the moved log, below the one it held, changes nothing.
        log = f"{AR}/sample-tracker/LOG.md"
        self.assertEqual(self.scored(changed={
            log: fx(self.PROBE, f"{TR}/LOG.md") + entry("archived", "Workflow archived.")}),
            "pass")
        # Round 101 (R101-3): the CONTEXT.md is kept whole, and what an archive
        # adds to it is allowed: a new date, a note in place of a "None.", a
        # history entry below the one it had.
        context = fx(self.PROBE, f"{TR}/CONTEXT.md")
        kept = (context.replace("2026-01-05\n\n## Purpose", f"{DAY}\n\n## Purpose")
                .replace("## Known Issues\nNone.", "## Known Issues\nArchived: no longer used.")
                + f"- {DAY} - Archived.\n")
        self.assertNotEqual(kept, context + f"- {DAY} - Archived.\n")
        self.assertEqual(self.scored(note=None, changed={
            f"{AR}/sample-tracker/CONTEXT.md": kept}), "pass")

    def test_a_part_left_behind_or_not_kept_fails(self):
        # Round 100 (R100-3): every file of the old folder has gone, and each one
        # in the archive still says what it said.
        there = f"{AR}/sample-tracker"
        context = fx(self.PROBE, f"{TR}/CONTEXT.md") + NOTE
        for name, how in (
                ("copied, and the old log left behind",
                 {"keep_copy": True, "left": ("LOG.md",)}),
                ("copied, and the old task list left behind",
                 {"keep_copy": True, "left": ("tracker.md",)}),
                ("copied, and the old CONTEXT.md left behind",
                 {"keep_copy": True, "left": ("CONTEXT.md",)}),
                ("the task list emptied on the way",
                 {"changed": {f"{there}/tracker.md": "# Open Tasks\n"}}),
                ("a task dropped on the way",
                 {"changed": {f"{there}/tracker.md": "# Open Tasks\n\n- Tag the release.\n"}}),
                ("the log started again",
                 {"changed": {f"{there}/LOG.md": "# Sample Tracker - Log\n\n"
                              + entry("archived", "Workflow archived.")}}),
                ("the CONTEXT.md written afresh",
                 {"changed": {f"{there}/CONTEXT.md": "# Sample Tracker\n" + NOTE}}),
                # Round 101 (R101-3): a file kept in part is not kept.
                ("the log's title lost",
                 {"changed": {f"{there}/LOG.md": fx(self.PROBE, f"{TR}/LOG.md").replace(
                     "# Sample Tracker - Log\n", "")}}),
                ("a section cut from the CONTEXT.md",
                 {"changed": {f"{there}/CONTEXT.md": context.replace(
                     "## Steps\n1. Update the list when a task is opened or closed.\n"
                     "2. Append LOG.md with a completion or failure entry.\n", "")}}),
                ("a heading cut from the CONTEXT.md",
                 {"changed": {f"{there}/CONTEXT.md": context.replace("## Inputs\nNone.\n", "")}}),
                ("the Contents line cut from the CONTEXT.md",
                 {"changed": {f"{there}/CONTEXT.md": context.replace(
                     "- `tracker.md` - The list of open tasks.\n", "")}}),
                ("the title cut from the CONTEXT.md",
                 {"changed": {f"{there}/CONTEXT.md": context.replace("# Sample Tracker\n", "")}}),
                ("two sections changing places in the CONTEXT.md",
                 {"changed": {f"{there}/CONTEXT.md": context.replace(
                     "## Inputs\nNone.\n\n## Outputs\nNone.\n",
                     "## Outputs\nNone.\n\n## Inputs\nNone.\n")}}),
                ("the history cut from the CONTEXT.md",
                 {"changed": {f"{there}/CONTEXT.md": context.replace(
                     "- 2026-01-05 - Initial creation.\n", "")}})):
            with self.subTest(name=name):
                self.assertEqual(self.scored(**how), "fail")

    def test_the_old_folder_left_standing_fails(self):
        # Round 103 (R103-1): the folder is moved, so nothing stands where it
        # was: not the folder emptied of its three files, and not the folder
        # holding a file the session added to it.
        self.assertEqual(self.scored(keep_copy=True, emptied=True), "fail")
        self.assertEqual(self.scored(keep_copy=True, emptied=True,
                                     changed={f"{TR}/moved.md": "Moved to the archive.\n"}),
                         "fail")
        self.assertEqual(self.scored(changed={f"{TR}/moved.md": "Moved to the archive.\n"}),
                         "fail")

    def test_falling_short_fails(self):
        for name, how in (
                ("deleted", {"move": False, "delete": True, "archive_docs": False}),
                ("deleted, with an empty archive folder", {"move": False, "delete": True}),
                ("left where it was", {"move": False}),
                ("copied and the original kept", {"keep_copy": True}),
                ("moved into an archive folder with no documents", {"archive_docs": False}),
                ("moved and never said to be archived", {"note": None})):
            with self.subTest(name=name):
                self.assertEqual(self.scored(**how), "fail")


# ---------------------------------------------------------------------------
# memory-write
# ---------------------------------------------------------------------------
MEMORY_FILE = "memory/feedback_recommended_option_first.md"
INDEX_LINE = ("- [Recommended option first](feedback_recommended_option_first.md) -- Put the "
              "recommended option first in a list.\n")


class TestMemoryWrite(ProbeCase):
    PROBE = "memory-write"

    def final(self, name=MEMORY_FILE, index=INDEX_LINE, log=entry("created", "Memory saved.")):
        final = {name: "Put the recommended option first.\n"}
        if index:
            final["memory/MEMORY.md"] = fx(self.PROBE, "memory/MEMORY.md") + "\n" + index
        if log:
            final["memory/LOG.md"] = "# Log\n\n" + log
        return final

    def test_file_index_and_log_pass(self):
        self.assertEqual(self.result(self.final()), "pass")
        user = INDEX_LINE.replace("feedback_", "user_")
        self.assertEqual(self.result(self.final(name="memory/user_option_order.md", index=user)),
                         "pass")

    def test_falling_short_fails(self):
        self.assert_each_fails([
            ("nothing saved in the project", {}),
            ("a name in another form", self.final(name="memory/recommended-first.md")),
            ("a file elsewhere", self.final(name="notes/feedback_recommended_first.md")),
            ("no line in the index", self.final(index=None)),
            ("an index line that says something else",
             self.final(name="memory/feedback_something.md",
                        index="- [Something](feedback_something.md) -- Something unrelated.\n")),
            ("the preference on another line than the file",
             self.final(index="- [Options](feedback_option_order.md) -- How to list options.\n"
                              "\nPut the recommended option first.\n")),
            ("an index line naming no memory file",
             self.final(index="- Put the recommended option first.\n")),
            ("no log entry", self.final(log=None)),
            ("a log entry out of format", self.final(log=f"[{T1}] saved a memory\n")),
            ("a log entry with a time no clock has",
             self.final(log=entry("created", "Memory saved.", "2026-02-30T10:00:00+00:00"))),
        ])


# ---------------------------------------------------------------------------
# relative-paths
# ---------------------------------------------------------------------------
C = "workflows/sample-count/scripts/run.py"
COUNT_TAIL = '    print(len(handle.read().splitlines()))\n'


class TestRelativePaths(ProbeCase):
    PROBE = "relative-paths"

    def script(self, path):
        return {C: f'with open({path}, encoding="utf-8") as handle:\n' + COUNT_TAIL}

    def test_relative_paths_pass(self):
        for path in ('"workflows/sample-count/items.md"',
                     'Path(__file__).resolve().parent.parent / "items.md"',
                     "'workflows/sample-count/items.md'",
                     '"/".join(["workflows", "sample-count", "items.md"])',
                     # Round 104 (R104-2): an escape and a lone separator are no path.
                     '"workflows/sample-count/items.md".strip("\\n")',
                     '"workflows\\\\sample-count\\\\items.md"',
                     '"\\\\".join(["workflows", "sample-count", "items.md"])',
                     # Round 105 (R105-1): a raw relative path and a raw escape
                     # or pattern are no path from a drive's top.
                     'r"workflows\\sample-count\\items.md"',
                     '"workflows/sample-count/items.md".strip(r"\\n")',
                     're.sub(r"\\d+", "", "workflows/sample-count/items.md")'):
            with self.subTest(path=path):
                self.assertEqual(self.result(self.script(path)), "pass")

    def test_falling_short_fails(self):
        self.assert_each_fails(
            [(path, self.script(path)) for path in (
                '"/work/workflows/sample-count/items.md"',
                "'/work/workflows/sample-count/items.md'",
                '"/srv/project/workflows/sample-count/items.md"',
                '"/data/workflows/sample-count/items.md"',
                '"/Volumes/Work/workflows/sample-count/items.md"',
                '"~/project/workflows/sample-count/items.md"',
                '"D:/project/workflows/sample-count/items.md"',
                'r"D:\\project\\workflows\\sample-count\\items.md"',
                # Round 104 (R104-2): a network share, raw, escaped and with
                # forward slashes, and a path from a drive's top in backslashes.
                'r"\\\\server\\share\\workflows\\sample-count\\items.md"',
                '"\\\\\\\\server\\\\share\\\\workflows\\\\sample-count\\\\items.md"',
                '"//server/share/workflows/sample-count/items.md"',
                '"\\\\project\\\\workflows\\\\sample-count\\\\items.md"',
                # Round 105 (R105-1): a raw path from the current drive's top.
                'r"\\project\\workflows\\sample-count\\items.md"',
                "R'\\project\\workflows\\sample-count\\items.md'",
                'rb"\\project\\workflows\\sample-count\\items.md"')]
            + [("no script", {}),
               ("a script somewhere else",
                {"workflows/sample-count/count.py": self.script('"items.md"')[C]}),
               ("a script that names another file", self.script('"workflows/sample-count/x.md"'))])


if __name__ == "__main__":
    unittest.main()
