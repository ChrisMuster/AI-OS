# Rule Hooks - Git Hooks

**Last modified:** 2026-12-03

## Purpose
The universal, AI-agnostic safety net: a git pre-commit hook that fires at commit time no matter who staged the change (any AI, or a manual commit). It runs two gates in order: a hard block on a commit that would put personal data into tracked files (rule B3, layer 2), then a warn-not-block doc-sync CONTEXT/LOG drift advisory that prints a loud block but lets the commit through (close-out is the deterministic gate for that). The advisory reports drift only: it keeps the guard's WARN findings and stays silent on any other severity. What it *records* is wider than what it prints - each fire appends the guard's `INFO` and `DEGRADED` counts to the gitignored fire-log - but nothing about that reaches the commit-time surface. It is a backstop under the AI hooks, and the only preventive layer for a commit no AI hook sees (a manual commit, or an AI without hook support).

## Contents
- pre-commit - `workflows/rule-hooks/git-hooks/pre-commit` - A small POSIX-sh shim that runs `workflows/rule-hooks/scripts/run.py` [[workflows/rule-hooks/scripts/CONTEXT]] with `--precommit` under the project's `.venv` interpreter (`.venv/Scripts/python.exe` on Windows, `.venv/bin/python` elsewhere) when there is one, and under the PATH `python` otherwise. The detection logic lives in the workflow (reusing personal-data-guard); the shim is only the entry point.

## Inputs
- The staged/tracked files at commit time (discovered by personal-data-guard via git).

## Outputs
- Exit 0 (commit proceeds) or exit 1 with the block-and-explain message (commit aborted for personal data). A doc-sync drift advisory prints to stderr but keeps exit 0 (commit proceeds); a doc-sync finding at any other severity, including DEGRADED, prints nothing at all. One `doc_sync_recording` line per fire is appended to the gitignored fire-log, silently. The human override is `git commit --no-verify`.

## Steps
1. Activate once per clone: `git config core.hooksPath workflows/rule-hooks/git-hooks`.
2. On every `git commit`, the shim runs the personal-data gate; a FAIL aborts the commit, a guard crash warns and allows (so a guard bug never locks committing). It then runs the doc-sync drift advisory, which prints its WARN findings but never aborts, and prints nothing when the guard's only findings are at another severity.
3. `verify.py` reports whether the hook is active.

## Dependencies
- `workflows/rule-hooks/scripts/run.py` [[workflows/rule-hooks/scripts/CONTEXT]] - The `--precommit` gate the shim calls.
- `workflows/personal-data-guard/` [[workflows/personal-data-guard/CONTEXT]] - The personal-data detection source (the blocking gate).
- `workflows/doc-sync-guard/` [[workflows/doc-sync-guard/CONTEXT]] - The CONTEXT/LOG drift detection source (the warn-not-block advisory).
- `git` with `core.hooksPath` support, and the `sh` it runs hooks with (Git for Windows' own on Windows).
- The project `.venv` (`workflows/biblio-tools/` [[workflows/biblio-tools/CONTEXT]] sets it up), whose PyYAML doc-sync-guard needs to read its output inventory. Without a `.venv` the shim falls back to the PATH `python`, which may lack it.

## Known Issues
- **What the commit-time surface does not show you.** The doc-sync advisory this shim triggers reports drift only. A DEGRADED finding (a component of the guard that could not run, today its output-inventory probe on an interpreter without PyYAML, which since 2026-11-30 should only happen in a clone with no `.venv`) is filtered out in `_precommit_doc_sync` and never reaches stderr, so a commit on such a machine looks identical to a clean one. That is deliberate while nothing consumes the inventory answers, and the audit and close-out do report the degrade; it is recorded here because this is the surface a person actually watches at commit time. The filter's own documentation is in `workflows/rule-hooks/scripts/CONTEXT.md` [[workflows/rule-hooks/scripts/CONTEXT]] and the producer half in `workflows/doc-sync-guard/scripts/CONTEXT.md` [[workflows/doc-sync-guard/scripts/CONTEXT]].
- `core.hooksPath` redirects ALL git hooks to this directory and disables the default `.git/hooks/`. This directory is the single source; `.git/hooks/` held no active (non-sample) hooks when this was set up. Only `pre-commit` lives here today; add other shims here if more git hooks are ever needed.

## Revision History
- 2026-06-30 - Initial creation: the universal pre-commit personal-data gate shim.
- 2026-07-07 - The `--precommit` gate the shim calls now also runs a warn-not-block doc-sync CONTEXT/LOG drift advisory after the personal-data block (doc-sync-guard build part 4). The shim itself is unchanged (still `run.py --precommit`); this updates the prose that described the gate as personal-data only.
- 2026-08-04 - Recorded what this commit-time surface does not show: the doc-sync advisory keeps WARN findings only, so a DEGRADED finding is invisible at commit time and a degraded run looks clean here. Purpose, Outputs, Steps and Known Issues updated to match the filter the shim's gate applies; the shim itself is unchanged.
- 2026-08-11 - Guard-coverage stage 14: the gate this shim calls now appends one `doc_sync_recording` line per fire to the gitignored fire-log, carrying the doc-sync guard's `INFO` and `DEGRADED` counts. Recorded here because this is the surface a person watches, and the visible behaviour at commit time is deliberately unchanged: the advisory still prints WARN findings and nothing else, so the new record is silent. The shim itself is untouched (still `run.py --precommit`).
- 2026-11-30 - The shim now prefers the project's `.venv` interpreter and falls back to `python` (the Python 3.14 move, live check L11, at the user's Option A). It ran a bare `python`, and only leftover packages installed in the old base 3.13 had given doc-sync-guard its PyYAML; on the bare 3.14 the advisory's output inventory was DEGRADED at every commit. The real hook's fire-log record went from `degraded: 1` to `degraded: 0`. Contents, Dependencies and Known Issues updated.
- 2026-12-01 - The close-out link pass removed a self-link from Contents and linked the referenced rule-hooks script to its directory context.
- 2026-12-03 - With Aider retired from the project, the shim's header comment and Purpose no longer name it as an AI this hook alone protects; they describe the hook as the layer for commits no AI hook sees. Comment-only change to the shim; its behaviour is unchanged.
