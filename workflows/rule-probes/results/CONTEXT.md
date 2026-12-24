# Rule Probes Results

**Last modified:** 2026-12-24

## Purpose
Where the rule-probes tool keeps its results. Results quote project files and session output, so everything here except this `CONTEXT.md` is ignored by git and stays on the local machine.

## Contents
Result files in a flat layout, written atomically by `workflows/rule-probes/scripts/run.py` [[workflows/rule-probes/scripts/CONTEXT]]:
- `<run-id>.run.json` - one run's manifest: its arguments, the commit, the scorer version, the image tag and image ID, the provider versions fixed by the run's first session on each provider, and a hash of each probe file.
- `<run-id>--<probe>--<provider>--<n>.json` - one session's result: pass, fail or invalid with its reason, each check's result, tokens, time, both hook confirmations, the host folders Docker reports the container was given, the image ID, the provider version, the names of hook approvals carried over, the scorer version, the probe file's hash, the redacted record of actions and, for the builder's provider, the counts of each sign of a refused permission (`permission_signs`: counts and a flag, no text of the provider's). A session that reached the scorer also carries `ignored_dirs` (the new folders the commit's ignore rules leave out, which no check of each new folder judged; empty too when git did not answer) and `invalid_at` (null unless the scorer found the session invalid, then the check's place and kind, and for a check of each new folder the folder and which of its checks). Every result of a session whose watcher was started carries `copy_watch` (how many times the host looked at the copy, how many of those looks counted a change, the longest look in milliseconds, and the kind of fault if the watcher broke; no path and no time of day), whether the session was scored or ended early as invalid; where the summary itself could not be made, the field holds the kind of that fault and nothing else. A result with no `copy_watch` is of a session that ended before the watcher was started, or of a run with no watcher, and in its record an action whose destinations the reader could not say carries `copy_unchanged` where the watcher was asked about it (true only when the looks show the copy unchanged while it ran) and, since 2026-12-23, `copy_watch_reason` (one of the watcher's eight fixed words saying why the copy was or was not cleared, or null where the watcher's answer was none of them; the scorer does not read it). Since 2026-12-23 a result also carries `stream`, which is one of three things. Null: no save was attempted (the provider's runner did not return, or the sign-in file changed or could not be read again). `kept` true, with the number of events and of sign-in values cleaned out: the stream file is beside this result. `kept` false, with the kind of fault: a save was attempted and failed, and there is no stream file; where it also carries `part_file_left`, the temporary file of that attempt could not be removed and a file ending `.tmp` is in this folder until removed by hand. The result's existence is what marks the session done for a resume.
- `<run-id>--<probe>--<provider>--<n>.stream.json` - the events the provider gave for one session's task, as the tool read them, with the run and session they belong to, cleaned of sign-in values in the same way as the result, and of sign-in numbers given as numbers besides. The tool tries to write it before the result, only for a session whose provider's runner returned and whose sign-in file was read again and found unchanged. The write can fail, so beside a result the file is here only where that result's `stream` says `kept` is true. One exception has no result to go by: a stream file with no result beside it, left by an attempt that saved its stream and then wrote no result (see Known Issues). Nothing reads it back: resume and the report go by the result file alone.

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
- Results are never pruned; old runs stay until removed by hand. That holds for stream files too, which are larger than results; their size on a real session has not been measured, since no real session has produced one yet.
- A stream file can be here with no result beside it, when the session was stopped between the two writes or its result could not be written. A resume removes that stream before it runs the session again, and stops the run if it cannot remove it. A result with no stream beside it is the ordinary case for every result made before 2026-12-23, and afterwards for a session whose `stream` field is null (no save attempted) or says `kept` is false (attempted and failed).
- A result can hold a number from the sign-in file where the provider gave it as a number: the cleaning looks inside text, and a result's numbers are not replaced because they are read again. A stream is cleaned of such numbers. No real result is known to hold one.
- A result made before 2026-12-23 has no `stream` and no `copy_watch_reason`. The scorer version was not raised for them, since neither is read by the scorer.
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
- 2026-12-23 - Evidence kept for a result: Contents gain the stream file and the result's `stream` and `copy_watch_reason`; Known Issues say what a stream with no result means, that streams are never pruned, and that older results have neither field.
- 2026-12-24 - Cross-review round 86 (R86-1): the stream file's entry says the write is tried and that the result's `stream` field confirms whether the file is there. Cross-review round 87, the same day: Contents tell the three values of `stream` apart, name `part_file_left` and the stream left with no result (R87-2, R87-3), and Known Issues say a result is not cleaned of sign-in numbers given as numbers (R87-1).
