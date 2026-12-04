# Archived - Aider

**Last modified:** 2026-12-03

## Purpose
Holds Book Dragon's former Aider configuration. Aider support was retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex (with Antigravity CLI kept as a stub). Kept for reference rather than deleted; Aider no longer reads this file, because it is no longer at the project root where Aider looks for it.

## Contents
- .aider.conf.yml - `archived/aider/.aider.conf.yml` - Aider's project config, which loaded `AGENTS.md` [[AGENTS]] through its `read:` list and registered the biblio-tools MCP server; formerly at the project root.

## Inputs
None. This is an archive, not a workflow.

## Outputs
None.

## Steps
N/A. To restore Aider support, move the file back to the project root and re-add Aider (and its `aider-yaml` MCP config reader) to `workflows/biblio-tools/scripts/verify.py` [[workflows/biblio-tools/scripts/CONTEXT]] and `AGENT-SETUP.md` [[AGENT-SETUP]].

## Dependencies
- `archived/` [[archived/CONTEXT]] - The project-level archive this sits in.

## Known Issues
- Not maintained. Its MCP server command and `AGENTS.md` [[AGENTS]] reference are as they were on retirement.

## Revision History
- 2026-12-03 - Initial creation: Aider's project config moved here when Aider support was retired.
