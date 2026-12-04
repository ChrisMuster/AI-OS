# Archived - Cursor

**Last modified:** 2026-12-03

## Purpose
Holds Book Dragon's former Cursor configuration. Cursor support was retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex (with Antigravity CLI kept as a stub). Kept for reference rather than deleted; Cursor no longer reads these files, because they are no longer at the paths it looks in.

## Contents
- project.mdc - `archived/cursor/project.mdc` - The Cursor rules wrapper, formerly `.cursor/rules/project.mdc`.
- hooks.json - `archived/cursor/hooks.json` - The Cursor sessionEnd hook that ran session-search's `archive.py --all`, formerly `.cursor/hooks.json`.

## Inputs
None. This is an archive, not a workflow.

## Outputs
None.

## Steps
N/A. To restore Cursor support, move each file back to its former path; move its session adapter, `workflows/session-search/archived/cursor.py`, back into `workflows/session-search/scripts/adapters/` [[workflows/session-search/scripts/adapters/CONTEXT]], register it in `_registry.py` and discover.py's `KNOWN_SOURCES`, and run `index.py --rebuild` (the steps in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]]); then re-add Cursor to `workflows/biblio-tools/scripts/verify.py` [[workflows/biblio-tools/scripts/CONTEXT]] and `AGENT-SETUP.md` [[AGENT-SETUP]].

## Dependencies
- `archived/` [[archived/CONTEXT]] - The project-level archive this sits in.

## Known Issues
- Not maintained. The wrapper describes `AGENTS.md` [[AGENTS]] and its startup steps as they were on retirement, so its references will go stale as those change.

## Revision History
- 2026-12-03 - Initial creation: Cursor's rules wrapper and hooks file moved here when Cursor support was retired.
- 2026-12-03 - After Codex review R1-3, the restore steps include moving Cursor's session adapter back, registering it, and rebuilding the index.
