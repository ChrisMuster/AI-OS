# Session Search — Scripts

**Last modified:** 2026-11-29

## Purpose
Python scripts that implement the session-search workflow: archiving conversation transcripts, building the SQLite FTS5 search index, querying it, scaffolding adapters for new AI sources, and running the background archive scheduler.

## Contents
- archive.py - `workflows/session-search/scripts/archive.py` [[workflows/session-search/scripts/CONTEXT]] - Shared write layer. Iterates all registered adapters to discover and parse session files, then writes normalised records to the archive. Called by lightweight hooks (via `--hook`) and by index.py before indexing.
- index.py - `workflows/session-search/scripts/index.py` [[workflows/session-search/scripts/CONTEXT]] - Calls archive.py then reads the archive and builds or updates the SQLite FTS5 database. Supports `--rebuild` for full database reconstruction. `--codex-stop-hook` is the mode the Codex Stop hook runs: the progress text, archive.py's included, goes to stderr, and stdout carries only `{}`, because Codex reports a Stop hook that exits 0 with anything but JSON on stdout as failed. If archive.py fails, this mode exits 1 with nothing on stdout, so Codex reports the hook as failed; an ordinary run warns and indexes what is already archived.
- search.py - `workflows/session-search/scripts/search.py` [[workflows/session-search/scripts/CONTEXT]] - Queries all machine shards and returns merged, ranked results. Supports a `--json` mode that prints the result list as a bare JSON array on stdout (per-shard FTS5 warnings go to stderr so stdout stays pure JSON); this is the contract the knowledge-graph `sessions` cross-reference command consumes.
- discover.py - `workflows/session-search/scripts/discover.py` [[workflows/session-search/scripts/CONTEXT]] - Inspects a new AI tool's data footprint; either identifies a matching existing adapter or scaffolds a blank one.
- scheduler.py - `workflows/session-search/scripts/scheduler.py` [[workflows/session-search/scripts/CONTEXT]] - Background scheduler. Runs index.py every hour in a loop so archive records become searchable. PID-file-guarded, auto-terminates after 4 hours of inactivity. Used by non-Claude AIs (Claude uses its MCP scheduled task). Started at AGENTS.md step 6e.
- adapters/ - `workflows/session-search/scripts/adapters/` [[workflows/session-search/scripts/adapters/CONTEXT]] - Session transcript adapters for 8 AI sources (claude-code, cowork, codex, copilot, gemini-cli, opencode, cursor, cline).

## Inputs
- Claude Code JSONL cache files (read-only)
- Cowork audit.jsonl files (read-only)
- Claude Code session metadata JSON files (read-only, for session titles)
- Codex session JSONL files (read-only, from `~/.codex/sessions/`)
- Copilot CLI events JSONL files (read-only, from `~/.copilot/session-state/`)
- Gemini CLI chat files (read-only, from `~/.gemini/tmp/`)
- OpenCode SQLite database (read-only, from `~/.local/share/opencode/`)
- Cursor agent transcript JSONL files (read-only, from `~/.cursor/projects/`)
- Cline task JSON files (read-only, from VS Code globalStorage)
- Hook context JSON (stdin when called with `--hook`)

## Outputs
- `data/archive/<hostname>/<session-id>.jsonl` - normalised session content
- `data/sessions-<hostname>.db` - SQLite FTS5 search database
- `data/index_state.json` - mtime state tracker for idempotency
- Scaffolded adapter files in `adapters/` when `discover.py` creates a new one
- `search.py --json` - a bare JSON list of result dicts on stdout (an empty list when no index is present), consumed programmatically by the knowledge-graph `sessions` command

## Steps
N/A. Scripts are invoked individually; see each script's module docstring for usage.

## Dependencies
- Python 3.14+ standard library (json, sqlite3, pathlib, socket, argparse, subprocess)
- `scripts/adapters/` - archive.py delegates AI-specific parsing to adapter modules
- `.claude/settings.json` - hooks defined there invoke archive.py at session events

## Known Issues
- `archive.py` ignores `transcript_path` from Claude Code hook data due to a known stale-path bug (GitHub #8564); uses mtime-based discovery instead.
- `archive.py` canonicalises known AI identity aliases before writing archive records, so descriptive labels emitted by an assistant resolve to the supported setup labels.
- Cowork sessions cannot use hooks (GitHub #40495); archive.py in `--all` mode handles them via discovery.
- All paths are derived from `Path(__file__)` at runtime - safe for all invocation contexts.
- `search.py --json` is a consumed contract: the knowledge-graph `sessions` command parses its stdout as a JSON list (`workflows/knowledge-graph/scripts/run.py` [[workflows/knowledge-graph/scripts/CONTEXT]]). Changing the field set or printing non-JSON to stdout in `--json` mode would break that consumer (which then degrades to an empty result). The `--source` CLI filter still restricts to `claude-code|cowork` even though the archive holds more sources - a pre-existing CLI limitation, not introduced by the JSON mode.

## Revision History
- 2026-06-08 - Initial creation.
- 2026-06-11 - Added scheduler.py for background hourly archiving (non-Claude AIs).
- 2026-06-11 - Refactored archive.py to use adapter registry (inline parsers removed). Added Codex adapter to registry.
- 2026-06-11 - Replaced the Windows tasklist liveness check with a direct process query so status works inside app sandboxes.
- 2026-06-24 - Encoding hardening: pinned `encoding="utf-8"` on the archive `subprocess.run` call in scheduler.py so it decodes as UTF-8 rather than the Windows cp1252 default. No behavioural change.
- 2026-06-24 - search.py gained a `--json` output mode (bare JSON list on stdout; per-shard FTS5 warnings rerouted to stderr so stdout stays pure JSON) as the contract for the knowledge-graph `sessions` cross-reference command. Restructured `main()` to parse args before checking for shards so `--json` works with an absent index (yielding `[]`); the human path is otherwise unchanged. Fixed the `search()` docstring to list the `ai_identity` field it already returned.
- 2026-06-24 - Added AI identity alias canonicalisation in archive.py so the VS Code Codex extension label normalises to the supported `Codex CLI` identity.
- 2026-06-24 - Updated scheduler.py to run index.py hourly instead of archive.py only, keeping non-Claude session archives searchable without a separate manual index run.
- 2026-06-30 - Removed the Continue.dev adapter and its registry entry (discover.py KNOWN_SOURCES and the adapters Contents count); adapters now cover 8 AI sources. Continue.dev support dropped (project sunsetting).
- 2026-08-04 - Line endings pinned on all five text writes across `archive.py`, `index.py`, `discover.py` and `scheduler.py` (the two state files, the archived-session JSONL, a generated adapter, and the PID file), which now use an explicit `open(..., newline="\n")` rather than `Path.write_text`. Part of the project-wide pass closing this defect class at all 48 write sites.
- 2026-09-23 - Dependencies line says Python 3.13+, following the project floor raised from 3.9 to 3.13. No behaviour change.
- 2026-09-23 - `archive.py`, `index.py`, `discover.py` and `scheduler.py` now reconfigure stdout to UTF-8 as the first statement of `main()` (guarded by `hasattr`), as the project encoding rule requires of any script printing a report; `discover.py` gained `import sys` for it. Before this, a Windows pipe received cp1252: scheduler.py and the MCP server both decode index.py's output as UTF-8, and an adapter warning naming a non-ASCII file could raise `UnicodeEncodeError`. In `archive.py --hook` the JSON answer to the harness is ASCII, so its bytes are unchanged. Part of the report-scripts stdout sweep.
- 2026-10-05 - `index.py --codex-stop-hook`: the Codex Stop hook's mode, with progress text on stderr and `{}` on stdout; archive.py's output follows the current stdout, so the redirect covers it too, while ordinary runs are unchanged. Codex had reported the Stop hook as failed in every session. From Codex's review: `run_index` returns archive.py's exit code and warns when it fails, and the Codex mode then exits 1 instead of reporting success.
- 2026-11-29 - Dependencies line says Python 3.14+, following the project floor raised from 3.13 to 3.14. No behaviour change.
