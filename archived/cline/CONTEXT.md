# Archived - Cline

**Last modified:** 2026-12-03

## Purpose
Holds Book Dragon's former Cline configuration. Cline support was retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex (with Antigravity CLI kept as a stub). Kept for reference rather than deleted; Cline no longer reads these files, because they are no longer at the paths it looks in. Its session-search adapter is archived separately in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]].

## Contents
- 00-project.md - `archived/cline/00-project.md` - The Cline rules wrapper, which told Cline to read `AGENTS.md` [[AGENTS]] (Cline did not load it natively), formerly `.clinerules/00-project.md`.
- TaskComplete - `archived/cline/TaskComplete` - The executable Cline TaskComplete hook that ran session-search's `archive.py --all`, formerly `.clinerules/hooks/TaskComplete`.

## Inputs
None. This is an archive, not a workflow.

## Outputs
None.

## Steps
N/A. To restore Cline support, move each file back to its former path; move its session adapter, `workflows/session-search/archived/cline.py`, back into `workflows/session-search/scripts/adapters/` [[workflows/session-search/scripts/adapters/CONTEXT]], register it in `_registry.py` and discover.py's `KNOWN_SOURCES`, and run `index.py --rebuild` (the steps in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]]); then re-add Cline to `workflows/biblio-tools/scripts/verify.py` [[workflows/biblio-tools/scripts/CONTEXT]] and `AGENT-SETUP.md` [[AGENT-SETUP]].

## Dependencies
- `archived/` [[archived/CONTEXT]] - The project-level archive this sits in.

## Known Issues
- Not maintained. The wrapper describes `AGENTS.md` [[AGENTS]] and its startup steps as they were on retirement, so its references will go stale as those change.

## Revision History
- 2026-12-03 - Initial creation: Cline's rules wrapper and hook script moved here when Cline support was retired.
- 2026-12-03 - After Codex review R1-3, the restore steps say how to re-register Cline's session adapter and rebuild the index, not only move it back.
