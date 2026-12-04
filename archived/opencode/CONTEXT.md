# Archived - OpenCode

**Last modified:** 2026-12-03

## Purpose
Holds Book Dragon's former OpenCode configuration. OpenCode support was retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex (with Antigravity CLI kept as a stub). Kept for reference rather than deleted; OpenCode no longer reads this file, because it is no longer at the project root where OpenCode looks for it. Its session-search adapter is archived separately in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]].

## Contents
- opencode.json - `archived/opencode/opencode.json` - OpenCode's project config, registering the biblio-tools MCP server; formerly at the project root.

## Inputs
None. This is an archive, not a workflow.

## Outputs
None.

## Steps
N/A. To restore OpenCode support, move the file back to the project root; move its session adapter, `workflows/session-search/archived/opencode.py`, back into `workflows/session-search/scripts/adapters/` [[workflows/session-search/scripts/adapters/CONTEXT]], register it in `_registry.py` and discover.py's `KNOWN_SOURCES`, and run `index.py --rebuild` (the steps in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]]); then re-add OpenCode (and its `opencode-json` MCP config reader) to `workflows/biblio-tools/scripts/verify.py` [[workflows/biblio-tools/scripts/CONTEXT]] and `AGENT-SETUP.md` [[AGENT-SETUP]].

## Dependencies
- `archived/` [[archived/CONTEXT]] - The project-level archive this sits in.

## Known Issues
- Not maintained. Its MCP server command is as it was on retirement.

## Revision History
- 2026-12-03 - Initial creation: OpenCode's project config moved here when OpenCode support was retired.
- 2026-12-03 - After Codex review R1-3, the restore steps say how to re-register OpenCode's session adapter and rebuild the index, not only move it back.
