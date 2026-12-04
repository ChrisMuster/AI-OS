# Session Search

**Last modified:** 2026-12-04

## Purpose
Indexes all Book Dragon conversation transcripts into a local SQLite FTS5 full-text search database and provides a skill for Biblio to search session history on demand. Fills the recall gap that memory files and LOG.md cannot cover: the raw conversational archive of every session, searchable by keyword, date, or source.

## Contents
- scripts/ — `workflows/session-search/scripts/` [[workflows/session-search/scripts/CONTEXT]] — Python scripts implementing the archive, indexing, search, discovery, and background scheduling functionality.
- data/ — `workflows/session-search/data/` [[workflows/session-search/data/CONTEXT]] — Archive JSONL files (source of truth) and SQLite database shards. Gitignored; Google Drive-synced automatically.
- skills/session-search/ — `workflows/session-search/skills/session-search/` [[workflows/session-search/skills/session-search/CONTEXT]] — Biblio-invocable skill for searching session history.
- archived/ - `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]] - The session adapters for AIs the project no longer supports (Copilot, OpenCode, Cursor, Cline), kept for reference and no longer registered.
- tests/ - `workflows/session-search/tests/` [[workflows/session-search/tests/CONTEXT]] - Standalone unit tests; currently covers `search.py`'s `--json` output mode (the contract consumed by the knowledge-graph `sessions` cross-reference) and `index.py`'s `--codex-stop-hook` mode (the output Codex accepts from a Stop hook).

## Inputs
- Claude Code session transcripts: `%USERPROFILE%\.claude\projects\<sanitized-cwd>\<session-uuid>.jsonl`
- Cowork session transcripts: `%APPDATA%\Claude\local-agent-mode-sessions\<orgId>\<sessionId>\local_<conv-uuid>\audit.jsonl`
- Codex CLI/Desktop session transcripts: `%USERPROFILE%\.codex\sessions\YYYY\MM\DD\rollout-<timestamp>-<uuid>.jsonl`
- Gemini CLI chat files: `~/.gemini/tmp/<project_hash>/chats/*.jsonl` (read by the adapter kept for the Antigravity CLI stub)
- Antigravity CLI transcript files: `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl`
- Session metadata (titles): `%APPDATA%\Claude\claude-code-sessions\<orgId>\<sessionId>\local_<uuid>.json`

## Outputs
- `data/archive/<hostname>/<session-id>.jsonl` — Extracted session content in Book Dragon standard format. Source of truth; never deleted.
- `data/sessions-<hostname>.db` — SQLite FTS5 search index, one shard per machine. Rebuilt from archive on demand via `index.py --rebuild`.
- `data/index_state.json` — Per-file mtime tracking for idempotent re-indexing; not personal data.
- `data/scheduler.pid` - Single-instance lock for the background scheduler (`scripts/scheduler.py`), holding the running process id. Written on start, removed on exit, and removed on a status check that finds the recorded process gone, so its absence is the normal state between runs rather than a fault.

## Steps
1. **Initial import (one time):** Run `python workflows/session-search/scripts/index.py` to discover existing Claude Code and Cowork sessions, archive them, and build the initial database.
2. **Ongoing (automated):** Session hooks capture completed or idle sessions. Claude Code uses `archive.py --hook` for lightweight real-time capture; Codex runs `index.py` on Stop.
3. **Hourly safety net:** Two mechanisms, and exactly one runs on any surface. Claude Desktop, where the `scheduled-tasks` MCP tools are exposed, uses its MCP scheduled task. Every other surface (Claude Code CLI, the Claude Code IDE extension, Codex, and the Antigravity CLI stub) uses the Python background scheduler (`scripts/scheduler.py`), started at session startup (AGENTS.md step 6f), which is PID-guarded and auto-terminates after 4 hours of inactivity. Both run `index.py` hourly so new archive records also become searchable.
4. **Session startup (automated):** `index.py` runs automatically during universal AGENTS.md startup step 6, updating the archive and search index at the start of every AI session.
5. **Search:** Trigger Biblio's session-search skill with phrases such as "when did we talk about X" or "search our history for...".
6. **Adding a new AI source:** Run `discover.py <ai-name>` to inspect the new tool's data footprint and scaffold an adapter.
7. Append LOG.md with a completion or failure entry.

## Dependencies
- `.claude/settings.json` — Stop, PreCompact, and Notification (idle_prompt) hooks call `archive.py --hook` for Claude Code sessions.
- `.codex/config.toml` - Stop hook calls `index.py --codex-stop-hook` for Codex CLI/Desktop sessions (the mode that answers Codex with the JSON it expects).
- `AGENTS.md` [[AGENTS]] - Universal session startup step 6c runs `index.py` for every AI that reads the project instructions.
- `scheduled-tasks` MCP - Claude Desktop only: the hourly scheduled task runs `index.py` while the Claude desktop app is open. The Claude Code CLI and IDE extension do not expose these tools.
- `scripts/scheduler.py` - Python background scheduler for every surface without the scheduled-task tools: Claude Code CLI, the Claude Code IDE extension, Codex, and the Antigravity CLI stub. Started at session startup (AGENTS.md step 6f), PID-guarded, auto-terminates after 4 hours of inactivity.
- `CLAUDE.md` [[CLAUDE]] - Claude-specific session maintenance: on Claude Desktop it checks for and creates the hourly `index.py` scheduled task on any machine where it is missing (first-run step 6 also creates it on a fresh clone); on the Claude Code CLI and IDE extension it runs the background scheduler (step 6f) instead.
- Python 3.14+ with standard library only (sqlite3 with FTS5 is included in CPython builds on Windows).
- `templates/` [[templates/CONTEXT]] — Standard CONTEXT.md and LOG.md templates used during scaffolding.

## Known Issues
- **Cowork hooks not supported** - Platform limitation (GitHub Issue #40495). Cowork sessions are captured and indexed by the scheduled task (hourly) and `index.py` at startup. Claude Code is recommended over Cowork for reliable real-time archiving.
- **`transcript_path` stale bug in Claude Code Stop hook** — GitHub Issue #8564. Workaround: `archive.py` ignores the hook-provided path and finds the latest `.jsonl` by modification time instead.
- **FTS5 is keyword-based** — Not semantic. Conceptual or fuzzy queries will not match unless the exact words appear in the transcript.
- **`search.py --json` is a consumed contract** — The knowledge-graph `sessions` command (`workflows/knowledge-graph/` [[workflows/knowledge-graph/CONTEXT]]) parses `search.py --json` stdout as a JSON list to cross-reference a graph node against the transcripts that mention it. Changing the result field set, or emitting non-JSON to stdout in `--json` mode, would break that consumer (which degrades to an empty result). The lookup is one-directional (node → sessions) and returns personal session data at query time only.
- **Scheduled task creation** - On Claude Desktop only, the `session-search-archive` scheduled task is created automatically in two places: by first-run initialisation (CLAUDE.md first-run step 6) on a fresh clone, and by regular Claude Desktop session startup on any machine where it is not yet present (e.g. a Google Drive transfer where first-run init does not trigger). The Claude Code CLI and IDE extension cannot create scheduled tasks; on those surfaces, as on Codex, hourly indexing comes from the background scheduler started at AGENTS.md step 6f, so a missing scheduled task there is expected and the thing to check is `scheduler.py --status`. The task command must use **forward slashes** in the absolute path so it matches the `settings.json` allowlist pattern `Bash(python *workflows/session-search/scripts/index.py*)` and runs without a permission prompt.
- **`data/` contents are personal data** — Archive files and database shards are not listed in this CONTEXT.md. The filesystem is the authoritative source; read `data/archive/<hostname>/` directly when needed.
- **The background scheduler can be stopped while a session is still open, and that is correct behaviour.** `scripts/scheduler.py` is started once at session startup and auto-terminates after four hours of inactivity, removing `data/scheduler.pid` as it goes. A long break mid-session is enough to cross that threshold, so a session that is still open, and being actively used again, can have no scheduler behind it: it was started for the session and shut itself down while the session was idle. Nothing is broken and nothing needs fixing when this happens, and the design is deliberate, since a scheduler that outlived every session would stack up processes. It is recorded because the failure it would produce is silent, hourly indexing quietly not happening, and the natural assumption is the opposite one, that a running session implies a running scheduler. If session-search ever looks stale mid-session, check `python workflows/session-search/scripts/scheduler.py --status` first; the fix is to start it again.

## Revision History
Earlier history archived to LOG.md on 2026-06-30.
- 2026-06-24 — Added a `--json` output mode to search.py (the contract for the knowledge-graph `sessions` cross-reference) and a new `tests/` directory (test_json_output.py) covering it. search.py is now consumed by the knowledge-graph workflow as a node → sessions lookup; noted in Contents, Outputs, and Known Issues.
- 2026-06-24 - Removed PROPOSAL.md from Contents: planning/handover/proposal docs are now treated as personal (gitignored, local-only), so PROPOSAL.md was untracked (git rm --cached) and the discover.py pointer to it softened.
- 2026-06-24 — archive.py now canonicalises known AI identity aliases before writing archive records, including the VS Code Codex extension label to `Codex CLI`.
- 2026-06-24 - Moved startup indexing from Claude-specific maintenance into universal AGENTS.md startup, changed the non-Claude scheduler to run index.py, and changed the Codex Stop hook to index completed Codex sessions immediately.
- 2026-06-30 - Removed Continue.dev support: deleted its adapter and registry entry and dropped it from Inputs and the scheduler dependency note. Continue.dev is sunsetting (repo read-only). Session-search now covers 8 adapter sources.
- 2026-08-12 - Guard-coverage stage 3c: `data/scheduler.pid` added to Outputs. This was the one path of the stage's five that appeared nowhere in its workflow's CONTEXT.md, not in Contents, Steps or Known Issues: the scheduler itself was documented but the file it writes to hold its single-instance lock was not. The path was confirmed against `scripts/scheduler.py` rather than taken from the plan, and it is covered by the tracked inventory's `workflows/session-search/data/*` row.
- 2026-08-12 - Known Issues gained the scheduler's idle-timeout behaviour, at the user's request and prompted by observing it live during the entry above: the four-hour auto-terminate can fire mid-session during a long break, so an open, actively used session can have no scheduler running behind it. Recorded rather than changed, because the behaviour is deliberate and correct; what makes it worth writing down is that the resulting failure is silent and the natural assumption runs the other way.
- 2026-09-23 - Dependencies line says Python 3.13+, following the project floor raised from 3.9 to 3.13; the scripts, adapters and tests CONTEXT files follow. No behaviour change.
- 2026-10-05 - `index.py --codex-stop-hook`, which the Codex Stop hook now runs, answers Codex with the JSON it expects (Codex had reported the hook as failed in every session); `tests/test_codex_stop_hook.py` covers it. Dependencies and the tests entry updated.
- 2026-11-29 - Dependencies line says Python 3.14+, following the project floor raised from 3.13 to 3.14; the scripts, adapters and tests CONTEXT files follow. No behaviour change.
- 2026-12-03 - The project now supports Claude and Codex, with Antigravity CLI as a stub. The Copilot, OpenCode, Cursor and Cline adapters moved to the new `archived/` directory and out of the registry, and the retired AIs' session hooks (`.gemini/settings.json`, `.cursor/hooks.json`, `.windsurf/hooks.json`, `.clinerules/hooks/TaskComplete`) were archived with their other configuration under the root `archived/`. Contents, Inputs, Steps and Dependencies updated. Already-archived sessions from those AIs stay searchable.
- 2026-12-04 - After Codex review R2-1, Steps 3 and Dependencies separate Claude Desktop (MCP scheduled task) from the Claude Code CLI and IDE extension, which use the background scheduler like Codex, and name the scheduler's startup step as AGENTS.md step 6f rather than 6e. Documentation only; it now matches CLAUDE.md and AGENT-SETUP.md.
- 2026-12-04 - After Codex review R4-3, the Known Issues "Scheduled task creation" note is limited to Claude Desktop and says the Claude Code CLI and IDE extension rely on the background scheduler (step 6f) instead, so a missing scheduled task there is expected.
