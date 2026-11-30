# Config

**Last modified:** 2026-11-29

## Purpose
Holds the classified output inventory: the single tracked record of every path in `.gitignore`, plus the guard output paths named before they exist, each classified by what must be true of it. One row states whether a path must be ignored, must be tracked, or is out of scope for this project's judgement at all; whether it seeds the unregistered-output check; which documentation exception (if any) applies to it; and which derivation named it. The inventory is tracked rather than local because it stores paths only at `.gitignore` granularity and uses synthetic examples below personal containers, so it carries no personal content. It is read through one loader so that every consumer answers the same question the same way instead of each inventing its own reading of the same path list.

## Contents
- output-inventory.yaml - `workflows/doc-sync-guard/config/output-inventory.yaml` [[workflows/doc-sync-guard/config/CONTEXT]] - The classified inventory: a required top-level `version` plus a `rows:` list. Each row carries `path`, `assertion`, `seed`, `provenance`, and then either `doc_sync` (for an assertion row) or `reason` (for an out-of-scope row), with `example` present only on patterned assertion rows.

## Inputs
None. The file is hand-maintained; a row is added when a path is added to `.gitignore` or a new guard output destination is named.

## Outputs
None directly. The inventory is data: `workflows/doc-sync-guard/scripts/inventory.py` [[workflows/doc-sync-guard/scripts/CONTEXT]] parses it and answers on its behalf.

## Steps
N/A - this is a configuration directory, not a workflow.

## Dependencies
- `workflows/doc-sync-guard/scripts/inventory.py` [[workflows/doc-sync-guard/scripts/CONTEXT]] - The only reader. Nothing else parses this file.
- `.gitignore` (root) - The inventory's assertion rows are derived from it, one row per non-comment line, and the tests assert each row against `git check-ignore`.
- PyYAML, from the project `.venv` - the loader parses the file with it.

## Known Issues
- The inventory is hand-maintained. A test asserts both directions of the `.gitignore` mapping: every row's asserted path holds against `git check-ignore`, and every non-comment `.gitignore` line is answered by a row, so a line added without one fails the suite. What nothing yet catches is a script writing to a path nobody registered at all, which is a separate job from asserting a registered one.
- A row's example is synthetic wherever the real name would be personal. An example is a path shape, not a file that exists, so a passing assertion proves the pattern is ignored rather than that anything was written there.
- Signature exclusion is deliberately not stored here. It is derived by the loader from the row's assertion, its doc-sync answer, and its basename, because two hand-maintained columns that must agree is another way to encode drift.

## Revision History
- 2026-08-02 - Initial creation. Tracked `output-inventory.yaml` with 74 classified rows: 63 derived from `.gitignore` and 11 guard output paths named before they exist.
- 2026-08-03 - Code-review fix. The certification Markdown report row is now patterned (`certification/*.md` with the synthetic name moved into `example`) instead of concrete. `seed_paths()` returns row paths rather than examples, so as a concrete row it handed the future unregistered-output check a destination no writer will ever write; as a pattern the synthetic name stays in a field no seed view reads, and the row still asserts that a `.md` report shape is ignored, matching the `.json` row beside it. Row count and every other row unchanged. Known Issues corrected: a test does assert that every non-comment `.gitignore` line is answered by a row, which the previous wording denied.
- 2026-09-01 - Added the `**/*-BRIEF.md` row, closing a failure the suite had been carrying rather than a gap somebody predicted. `.gitignore` gained that line when review briefs were filed with the four other design-time patterns, and no row was added with it, so `test_every_gitignore_line_has_a_row` had been failing and naming the line ever since. The suite is the thing that found it: the row was written after `boundary.py`'s first live run reported the same two brief documents relying on the Category C default in the sync architecture's classification, and running this suite to check whether the same drift had reached here returned a red result rather than a clean one. That is the case for a mechanical check over a documentation rule, since the same omission had passed unnoticed in three separate files. `provenance` is `sweep-1` rather than `decision-13a`, and the distinction matters: sweep-1 is defined as the derivation "every non-comment `.gitignore` line", which is exactly what this row is, whereas `decision-13a` means a path no sweep could have found because it does not exist yet, which is false here and would also break the test pinning that set at eleven. The example is synthetic, per the rule in this file's header that a real name here is the leak the personal-data guard exists to stop.
- 2026-09-21 - Widened the rule-hooks fire-log row from a concrete path to a pattern, `workflows/rule-hooks/fire-log*.jsonl`, with a synthetic `example`, alongside the matching `.gitignore` change. The rule-hooks store was retired to a dated archive, and the existing `.gitignore` line named the live file exactly, so an archive under any other name would have been committable - which matters because the rows record commands carrying real filesystem paths. **Widening the existing row was chosen over adding a second one**, and the reason is this file's own schema: a new row needs a `provenance`, and neither available value fits. `sweep-1` is defined as "every non-comment `.gitignore` line", which a second row for the same line is not, and `decision-13a` means a path no sweep could have found because it does not exist yet, which is both false here and pinned at eleven rows by a test. Widening keeps one row for one `.gitignore` line, so provenance stays true as written, and the row simply changes kind: it gains the `example` that refusal 1 requires of a patterned row and that refusal 2 forbids on a concrete one. Row count unchanged.
- 2026-09-25 - Added the `workflows/review-orchestration/runs/` row, in the same change as the `.gitignore` line it answers: `assert-ignored`, `seed: true` (a script writes there), `doc_sync: E10` (a data store of run records, like `session-search/data/`), `provenance: sweep-1`, and a synthetic run ID in the example.
- 2026-11-29 - Added `.venv-313/` and `.venv-314/` rows, in the same change as the `.gitignore` lines they answer, for the Python 3.14 move: the old environment moved aside for rollback and the test environment built beside the project one. Both `out-of-scope` in the form of the `.venv/` row, `seed: false` because only the move's one-off commands create them, `provenance: sweep-1`.
