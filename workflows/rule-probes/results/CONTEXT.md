# Rule Probes Results

**Last modified:** 2026-12-11

## Purpose
Where the rule-probes tool keeps its results. Results quote project files and session output, so everything here except this `CONTEXT.md` is ignored by git and stays on the local machine.

## Contents
Result files in a flat layout, written atomically by `workflows/rule-probes/scripts/run.py` [[workflows/rule-probes/scripts/CONTEXT]]:
- `<run-id>.run.json` - one run's manifest: its arguments, the commit, the scorer version, the image tag and image ID, the provider versions fixed by the run's first session on each provider, and a hash of each probe file.
- `<run-id>--<probe>--<provider>--<n>.json` - one session's result: pass, fail or invalid with its reason, each check's result, tokens, time, both hook confirmations, the host folders Docker reports the container was given, the image ID, the provider version, the names of hook approvals carried over, the scorer version, the probe file's hash and the redacted record of actions. Its existence is what marks the session done for a resume.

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
- If this folder, or a folder above it inside the project, is a link or a junction, the tool refuses the run and writes nothing here.

## Revision History
- 2026-12-09 - Initial creation.
- 2026-12-10 - Cross-review round 17 (R17-3): Known Issues corrected to say what happens when a session's result cannot be written (the copy is kept and marked, and resume refuses until the user deletes it), apart from a session that never reached that point.
- 2026-12-11 - Cross-review round 18 (R18-1): Known Issues gains the refusal of a run when this folder is, or lies under, a link.
