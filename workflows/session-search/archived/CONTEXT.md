# Session Search - Archived

**Last modified:** 2026-12-03

## Purpose
Holds session-search adapters for AIs Book Dragon no longer supports. They were retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex (with Antigravity CLI kept as a stub). They are kept for reference, and in case one of those AIs is supported again, rather than deleted.

## Contents
- copilot.py - `workflows/session-search/archived/copilot.py` - Retired adapter for GitHub Copilot CLI sessions (`~/.copilot/session-state/<uuid>/events.jsonl`).
- opencode.py - `workflows/session-search/archived/opencode.py` - Retired adapter for OpenCode sessions (SQLite at `~/.local/share/opencode/opencode.db`).
- cursor.py - `workflows/session-search/archived/cursor.py` - Retired adapter for Cursor agent transcripts (`~/.cursor/projects/*/agent-transcripts/*.jsonl`).
- cline.py - `workflows/session-search/archived/cline.py` - Retired adapter for Cline task transcripts (VS Code `globalStorage/saoudrizwan.claude-dev/tasks/<id>/`).

## Inputs
None. Nothing imports these files; they are not in the adapter registry.

## Outputs
None.

## Steps
N/A. This is an archive container, not a workflow. To bring an adapter back: move it into `workflows/session-search/scripts/adapters/` [[workflows/session-search/scripts/adapters/CONTEXT]], add it to `_registry.py` and discover.py's `KNOWN_SOURCES`, then run `index.py --rebuild`.

## Dependencies
- `workflows/session-search/` [[workflows/session-search/CONTEXT]] - The workflow these adapters belonged to.
- Each adapter imports `TranscriptAdapter` from `._base` (`scripts/adapters/_base.py`), so it only runs once moved back into `scripts/adapters/`.

## Known Issues
- These files are not maintained. They describe each AI's transcript format as it was when retired, and may not match a current version of that AI.
- Sessions these adapters archived before retirement stay in `data/archive/` and stay searchable: the index is rebuilt from the archive, not from the adapters.

## Revision History
- 2026-12-03 - Initial creation: copilot.py, opencode.py, cursor.py and cline.py moved here from `scripts/adapters/` when the project retired those AIs.
