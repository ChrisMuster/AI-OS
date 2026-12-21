# Rule Probes Results

**Last modified:** 2026-12-20

## Purpose
Where the rule-probes tool keeps its results. Results quote project files and session output, so everything here except this `CONTEXT.md` is ignored by git and stays on the local machine.

## Contents
Result files in a flat layout, written atomically by `workflows/rule-probes/scripts/run.py` [[workflows/rule-probes/scripts/CONTEXT]]:
- `<run-id>.run.json` - one run's manifest: its arguments, the commit, the scorer version, the image tag and image ID, the provider versions fixed by the run's first session on each provider, and a hash of each probe file.
- `<run-id>--<probe>--<provider>--<n>.json` - one session's result: pass, fail or invalid with its reason, each check's result, tokens, time, both hook confirmations, the host folders Docker reports the container was given, the image ID, the provider version, the names of hook approvals carried over, the scorer version, the probe file's hash, the redacted record of actions and, for the builder's provider, the counts of each sign of a refused permission (`permission_signs`: counts and a flag, no text of the provider's). A session that reached the scorer also carries `ignored_dirs` (the new folders the commit's ignore rules leave out, which no check of each new folder judged; empty too when git did not answer) and `invalid_at` (null unless the scorer found the session invalid, then the check's place and kind, and for a check of each new folder the folder and which of its checks). Every result of a session whose watcher was started carries `copy_watch` (how many times the host looked at the copy, how many of those looks counted a change, the longest look in milliseconds, and the kind of fault if the watcher broke; no path and no time of day), whether the session was scored or ended early as invalid; where the summary itself could not be made, the field holds the kind of that fault and nothing else. A result with no `copy_watch` is of a session that ended before the watcher was started, or of a run with no watcher, and in its record an action whose destinations the reader could not say carries `copy_unchanged` where the watcher was asked about it (true only when the looks show the copy unchanged while it ran). Its existence is what marks the session done for a resume.

Individual runs are not listed here; they are local content.

## Inputs
None. Files arrive from the tool.

## Outputs
None. This is a store, not a workflow.

## Steps
N/A. This is a store; the tool writes into it.

## Dependencies
- `workflows/rule-probes/scripts/run.py` [[workflows/rule-probes/scripts/CONTEXT]] - the only writer.
- `.gitignore` - the two lines that ignore this folder's contents and keep this file tracked.

## Known Issues
- A session whose result cannot be written leaves no file here. The run stops, that session's copy is kept in the copy store (the system's temporary folder, under `book-dragon-probes/<run-id>/<session-id>`) with a file named `result-not-written` in it, and resume refuses until the user has looked at that folder and deleted it. After that, resume runs the session again.
- A session that never reached the point of writing a result (the host process was killed) also leaves no file here; resume runs it again.
- Results are never pruned; old runs stay until removed by hand.
- A run left unfinished under an earlier scorer version cannot be resumed: resume refuses it, so one run never mixes verdicts reached in two ways. Its results stay here and stay readable. The version was raised to "2" on 2026-12-17, to "3" and then "4" on 2026-12-18, and to "5" on 2026-12-20, so every unfinished run made before the sixth trial repairs of that day is in this state; a result file made before 2026-12-17 has no `permission_signs`, one made under a version before "4" has no `ignored_dirs` or `invalid_at`, and one made under a version before "5" has no `copy_watch` and no `copy_unchanged`.
- If this folder, or a folder above it inside the project, is a link or a junction, the tool refuses the run and writes nothing here.

## Revision History
- 2026-12-09 - Initial creation.
- 2026-12-10 - Cross-review round 17 (R17-3): Known Issues corrected to say what happens when a session's result cannot be written (the copy is kept and marked, and resume refuses until the user deletes it), apart from a session that never reached that point.
- 2026-12-11 - Cross-review round 18 (R18-1): Known Issues gains the refusal of a run when this folder is, or lies under, a link.
- 2026-12-17 - Third trial repairs: a session's result gains `permission_signs`, and Known Issues say that a run left unfinished under an earlier scorer version is not resumed (cross-review round 57, R57-1).
- 2026-12-18 - Fourth trial repairs: Known Issues name the scorer version "3", under which runs left unfinished before that day are not resumed.
- 2026-12-18 - Fifth trial repairs: a session's result gains `ignored_dirs` and `invalid_at`, and the scorer version is "4".
- 2026-12-20 - Sixth trial repairs: a session's result gains `copy_watch`, an action in its record may carry `copy_unchanged`, and the scorer version is "5".
- 2026-12-20 - Cross-review round 69 (R69-3): Contents say which results carry `copy_watch`, an early invalid one included.
