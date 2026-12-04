# Archived - Windsurf

**Last modified:** 2026-12-03

## Purpose
Holds Book Dragon's former Windsurf configuration. Windsurf support was retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex (with Antigravity CLI kept as a stub). Kept for reference rather than deleted; Windsurf no longer reads these files, because they are no longer at the paths it looks in. Its successor product, Devin Desktop, is archived separately in `archived/devin/` [[archived/devin/CONTEXT]].

## Contents
- project.md - `archived/windsurf/project.md` - The Windsurf rules wrapper, formerly `.windsurf/rules/project.md`.
- hooks.json - `archived/windsurf/hooks.json` - The Windsurf post_cascade_response hook that ran session-search's `archive.py --all`, formerly `.windsurf/hooks.json`.

## Inputs
None. This is an archive, not a workflow.

## Outputs
None.

## Steps
N/A. To restore Windsurf support, move each file back to its former path and re-add it to `workflows/biblio-tools/scripts/verify.py` [[workflows/biblio-tools/scripts/CONTEXT]] and `AGENT-SETUP.md` [[AGENT-SETUP]].

## Dependencies
- `archived/` [[archived/CONTEXT]] - The project-level archive this sits in.

## Known Issues
- Not maintained. The wrapper describes `AGENTS.md` [[AGENTS]] and its startup steps as they were on retirement, so its references will go stale as those change.

## Revision History
- 2026-12-03 - Initial creation: Windsurf's rules wrapper and hooks file moved here when Windsurf support was retired.
