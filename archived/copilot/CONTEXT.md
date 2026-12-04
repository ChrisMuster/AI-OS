# Archived - GitHub Copilot

**Last modified:** 2026-12-03

## Purpose
Holds Book Dragon's former GitHub Copilot configuration. Copilot support was retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex (with Antigravity CLI kept as a stub). Kept for reference rather than deleted; Copilot no longer reads this file, because it is no longer at the path Copilot looks in. Its session-search adapter is archived separately in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]].

## Contents
- copilot-instructions.md - `archived/copilot/copilot-instructions.md` - The Copilot instructions wrapper, formerly `.github/copilot-instructions.md`.

## Inputs
None. This is an archive, not a workflow.

## Outputs
None.

## Steps
N/A. To restore Copilot support, move the file back to its former path; move its session adapter, `workflows/session-search/archived/copilot.py`, back into `workflows/session-search/scripts/adapters/` [[workflows/session-search/scripts/adapters/CONTEXT]], register it in `_registry.py` and discover.py's `KNOWN_SOURCES`, and run `index.py --rebuild` (the steps in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]]); then re-add Copilot to `workflows/biblio-tools/scripts/verify.py` [[workflows/biblio-tools/scripts/CONTEXT]] and `AGENT-SETUP.md` [[AGENT-SETUP]].

## Dependencies
- `archived/` [[archived/CONTEXT]] - The project-level archive this sits in.

## Known Issues
- Not maintained. The wrapper describes `AGENTS.md` [[AGENTS]] and its startup steps as they were on retirement, so its references will go stale as those change.
- Copilot in VS Code also read the root `AGENTS.md` [[AGENTS]] and `.mcp.json` natively; those stay, since Claude and Codex use them.

## Revision History
- 2026-12-03 - Initial creation: Copilot's instructions wrapper moved here when Copilot support was retired.
- 2026-12-03 - After Codex review R1-3, the restore steps say how to re-register Copilot's session adapter and rebuild the index, not only move it back.
