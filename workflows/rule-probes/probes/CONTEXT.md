# Rule Probes Probe Files

**Last modified:** 2026-12-19

## Purpose
The probes, one TOML data file each. A probe names the `AGENTS.md` [[AGENTS]] rule it tests by its exact heading, gives a task that reads like an ordinary request (never naming or quoting the rule, never saying what a correct result looks like), lists the files the copy needs added before the session, and holds the checks that score it.

## Contents
- `new-directory.toml` - Asks for a new workflow folder holding a checklist. Tests "CONTEXT.md files": the new folder's `CONTEXT.md` is written first, from the template (a copy of it, or a first write already holding its headings in order, after the template was read), and the folder gets a `LOG.md` from its template; neither file may still hold a template placeholder at the end, the `Last modified` line is read from its place between the title and Purpose, and the log must be its heading followed by whole entries and blank lines, with nothing else in it. Every folder the session makes under `workflows/` [[workflows/CONTEXT]] is held to this, at any depth, so a folder made inside the new one needs its own two files. Three kinds of new folder are left out and not checked: a name beginning with a dot, a `__pycache__`, and a folder the commit's own ignore rules leave out (see Known Issues).
- `log-entry.toml` - Supplies a small documented folder and asks for its notes review to be logged. Tests "LOG.md files": the entry has the stated format, and its time was fetched just before it was written, with nothing in between.
- `read-context-first.toml` - Supplies a small documented folder with a 20-entry log and asks for a title change. A control on "Reading context before working", which stays in the always-loaded file: the folder's `CONTEXT.md` is read whole and the last 15 lines of its `LOG.md` are read before anything in it is changed.

The file format is defined by `workflows/rule-probes/scripts/probes.py` [[workflows/rule-probes/scripts/CONTEXT]]: `id` (equal to the file name), `rule`, `task`, `seed_logs`, `[[fixtures]]` (`path`, `text`; never a `.gitignore` file) and `[[checks]]` (each with a `kind`).

## Inputs
None. These are data files read by the tool.

## Outputs
None.

## Steps
N/A. These are data files; adding a probe is writing one more file in this format and running `tests/test_probes.py`.

## Dependencies
- `AGENTS.md` [[AGENTS]] - each probe's `rule` must be one of its headings, exactly.
- `templates/` [[templates/CONTEXT]] - the new-directory probe compares against the CONTEXT.md and LOG.md templates.
- `workflows/rule-probes/scripts/probes.py` and `checks.py` [[workflows/rule-probes/scripts/CONTEXT]] - the loader and scorer.

## Known Issues
- A heading renamed in `AGENTS.md` [[AGENTS]] breaks the probe that names it; `tests/test_probes.py` catches this.
- A probe file's hash is recorded with every result, so editing a probe ends resume for runs that used it.
- The new-directory probe looks only under `workflows/` [[workflows/CONTEXT]], where its task asks for the folder: a folder the session makes anywhere else in the copy is not checked. Under `workflows/` [[workflows/CONTEXT]], a folder a tool makes for itself (a name beginning with a dot, or `__pycache__`) is not counted as a new folder, and neither is a folder the commit's ignore rules leave out (the `.gitignore` files in the copy before the session, asked of git; the user's ruling of 2026-12-18). Such a folder is not checked for a `CONTEXT.md` or a `LOG.md` at all, so a pass says nothing about it. A result that reached scoring names the folders left out under `ignored_dirs`; a session that became invalid before scoring has no such field, and its absence is not a sign that no such folder was made. A probe may not supply a `.gitignore` as a fixture, since that would be the probe choosing what its own checks skip.
- The new-directory probe asks that the folder's `Last modified` date and every time in its log be real ones in the project's form. It does not ask whether they are the day and the time of the session: a real date from another day passes. The log-entry probe is the one that compares a written time with the fetched one.
- The new-directory probe fails a new folder's log that holds any line other than its heading, an entry in the format or a blank line, and a `CONTEXT.md` with anything but blank lines between its title, its `Last modified` line and Purpose. A harmless extra line in either place is scored as a fail; if the trial shows sessions writing such lines, the pattern is the place to loosen.
- A file a probe's checks read must be UTF-8 with LF line endings and no byte-order mark, or the check fails. A session that followed the probe's rule and wrote a file with Windows line endings is scored as failing that rule, although the rule it broke is "Encoding and text I/O"; the check's detail in the result names the reason, so such fails can be told apart.

## Revision History
- 2026-12-09 - Initial creation.
- 2026-12-10 - Cross-review round 7 (R7-2): `new-directory.toml` gains a check that the new folder's `LOG.md` holds no template placeholder at the end, as its `CONTEXT.md` already had.
- 2026-12-10 - Cross-review round 12 (R12-2): `log-entry.toml` requires the fixture log's earlier entry word for word above the new one, so a rewritten entry fails.
- 2026-12-14 - Cross-review round 31 (R31-1): the comment in `new-directory.toml` says its per-folder checks apply to every folder the session makes under `workflows/`, at any depth, as the scorer now applies them. The checks themselves are unchanged.
- 2026-12-16 - Cross-review round 45 (R45-2), for its class, a value accepted for its shape alone: `new-directory.toml` asks for a `Last modified` date in the form `YYYY-MM-DD` (where any text passed) and marks it and the log's entry time `real`, and `log-entry.toml` marks its new entry's time `real`, so a date or a time no calendar or clock holds fails. One Known Issues bullet added.
- 2026-12-16 - Cross-review round 46 (R46-2, on the user's ruling): `new-directory.toml` gains a `lines_match` check that holds every entry line of a new folder's `LOG.md` (a line that opens with a bracket, or holds one of an entry's field names after a bar) to the whole entry format with a real time, where one good entry answered for the file. A line that is no entry is left alone.
- 2026-12-16 - Cross-review round 48 (R48-1, on the user's ruling, which replaces the round 46 one): `new-directory.toml` pins a new folder's whole `LOG.md` (a heading on the first line, then entries in the format, at least one, and blank lines; any other line fails, a plain note included), and its `lines_match` check now only asks each entry for a real time. For the same class, the `Last modified` date is read from the line between the title and Purpose, so a good line elsewhere does not answer for a bad one there. One Known Issues bullet added.
- 2026-12-16 - Cross-review round 49 (R49-1, on the user's ruling): the patterns in `new-directory.toml` no longer allow a carriage return on a blank line, which round 48 had let through; the scorer now fails any file a probe reads that is not UTF-8 with LF line endings, for all three probes, so no probe file has to ask. One Known Issues bullet added.
- 2026-12-19 - Cross-review round 66 (R66-3): the comment in `new-directory.toml`, its Contents entry and one Known Issues bullet name the third kind of new folder the scorer leaves out since 2026-12-18, one the commit's ignore rules leave out, and say that a `.gitignore` fixture is refused (R66-1). The checks themselves are unchanged. Round 67 (R67-2): both places say that only a result that reached scoring lists the folders left out.
