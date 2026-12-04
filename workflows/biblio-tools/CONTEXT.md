# Biblio Tools

**Last modified:** 2026-12-03

## Purpose
Provides Book Dragon's canonical Python runtime, setup verification, cross-platform workflow launcher, and MCP (Model Context Protocol) server. The same project commands work for every AI; MCP-capable clients additionally receive typed tools, while other clients run the underlying scripts directly.

## Contents
- scripts/ - `workflows/biblio-tools/scripts/` [[workflows/biblio-tools/scripts/CONTEXT]] - Shared runtime setup and hand-off helpers, MCP server, per-AI verification, launcher, protocol smoke tests, and lifecycle checks.
- tests/ - `workflows/biblio-tools/tests/` [[workflows/biblio-tools/tests/CONTEXT]] - Unit tests for the server's helpers, watchdog lifetime and client-disconnect cleanup, Python floor checks, and Codex hook, MCP registry and review SDK checks.
- requirements.txt - `workflows/biblio-tools/requirements.txt` - Dependencies of the shared runtime, included by the root project manifest: MCP, held to version 2 (`mcp>=2,<3`), and `packaging>=24`, which check-for-updates uses directly for pip's version and requirements rules.
- archived/ - `workflows/biblio-tools/archived/` [[workflows/biblio-tools/archived/CONTEXT]] - Holds the gitignored CODEX-MCP-AVAILABILITY-PLAN.md investigation notes; local-only.

## Inputs
None. The server reads the project structure and calls existing scripts.

## Outputs
Each tool returns structured output: success status, stdout, stderr, and return code. The `get_timestamp` tool returns a plain timestamp string. The `append_log` tool returns the formatted log entry.

## Steps
1. Run `python workflows/biblio-tools/scripts/setup.py` to create or repair the canonical `.venv` and install the root dependency manifest.
2. Register the server in the AI's MCP configuration (see `AGENT-SETUP.md` [[AGENT-SETUP]] for per-AI instructions; for Claude, the registration is in `.mcp.json` at the project root).
3. The server starts automatically when the AI connects to it.
4. Session startup verification reads the selected AI's native config and runs its exact launch command through an MCP handshake and fast tool smoke test.
5. Tools are available as typed MCP tools with parameter validation.

## Dependencies
- `AGENTS.md` [[AGENTS]] (root) - Defines the project structure and conventions the tools operate on.
- `requirements.txt` (root) - Canonical dependency manifest covering every dependency-bearing workflow.
- `workflows/audit/scripts/run.py` [[workflows/audit/scripts/CONTEXT]] - Called by the `run_audit` tool.
- `workflows/link-check/scripts/run.py` [[workflows/link-check/scripts/CONTEXT]] - Called by the `run_link_check` tool.
- `journal/scripts/new-month.py` [[journal/scripts/CONTEXT]] - Called by the `run_new_month` tool.
- `workflows/session-search/scripts/index.py` [[workflows/session-search/scripts/CONTEXT]] - Called by the `run_session_search_index` tool.
- `workflows/settings-check/scripts/run.py` [[workflows/settings-check/scripts/CONTEXT]] - Called by the `run_settings_check` tool.
- `workflows/knowledge-graph/scripts/run.py` [[workflows/knowledge-graph/scripts/CONTEXT]] - Called by the `build_knowledge_graph` and `query_knowledge_graph` tools.
- `AGENT-SETUP.md` [[AGENT-SETUP]] (root) - Human-readable setup documentation; verify.py points users to it for remediation.
- `.codex/plugins/plugins/biblio-tools/CONTEXT.md` [[.codex/plugins/plugins/biblio-tools/CONTEXT]] - Codex plugin wrapper used to expose Biblio Tools through Codex's plugin-backed MCP path.
- Python `mcp` package (>= 2, < 3) - The MCP SDK providing `MCPServer` (`mcp.server.mcpserver`); a required project dependency. Held below 3 so a future major version is a deliberate migration, as the move from 1.x was. verify.py itself is standard-library only, so it runs before the project environment exists.
- `workflows/create-wiki/scripts/extract_pdf.py` [[workflows/create-wiki/scripts/CONTEXT]] - verify.py confirms that shared PDF ingestion is installed for every AI.
- `workflows/review-orchestration/requirements.txt` [[workflows/review-orchestration/CONTEXT]] - verify.py warns, for every AI, when either SDK it pins is missing from the `.venv`.
- Codex (optional, external) - verify.py starts the installed Codex's app-server to ask whether it will run the project's Codex hooks defined for `workflows/rule-hooks/` [[workflows/rule-hooks/CONTEXT]]. Absent Codex, that one check is skipped with a quiet WARN.

## Known Issues
- The project's Python floor (3.14) is held in three places that must move together: `PYTHON_FLOOR` in `scripts/verify.py`, `PYTHON_FLOOR` in `scripts/setup.py`, and the gate in `workflows/web-research/scripts/run.py` [[workflows/web-research/scripts/CONTEXT]]. A test asserts the first two agree; the third is not checked. The floor is judged against two interpreters, the one running verify.py and the project `.venv` that workflows are handed to, because they differ on the script route (the MCP route runs verify.py inside `.venv`). Below the floor is a FAIL; above it is a WARN tagged `"surface": true`, which AGENTS.md startup step 6c reports even though it is otherwise silent on WARNs, because the floor is only tested while it is the version the project runs. When both interpreters are the same newer version, the one cause produces two surfaced warnings; accepted as the cost of checking both.
- A `.venv` built below the floor is refused rather than repaired: `setup.py --check` fails and `setup.py` stops before installing, telling the user to delete `.venv` and rerun. The script never deletes it. Only a mocked probe proves the below-floor path, since this machine has no older Python installed.
- Adding a new project script requires adding one tool to server.py and one entry to AGENT-SETUP.md.
- Adding a new AI requires updating the `AI_REQUIREMENTS` mapping in verify.py with its native MCP config format and updating the per-AI section in `AGENT-SETUP.md` [[AGENT-SETUP]].
- A successful standalone handshake proves that the checked-in config launches the server correctly. The smoke test checks knowledge-graph tool wiring without forcing a full graph rebuild during setup; run the knowledge-graph workflow's own tests and CLI checks when changing graph behaviour. Each client still needs one live confirmation that it discovers its project-scoped config.
- Codex raw `mcp_servers` registration can appear in `codex mcp list` while failing to expose tools to agents. Codex now uses the project-local `biblio_tools` plugin-backed MCP server; existing sessions must be restarted before that tool palette is available.

## Revision History
Earlier history archived to LOG.md on 2026-12-03.
- 2026-06-25 - Added the Codex plugin-backed Biblio Tools route and updated setup verification to check the enabled `biblio_tools` registry entry.
- 2026-07-10 - Task 3 hygiene sweep: moved the concluded CODEX-MCP-AVAILABILITY-PLAN.md investigation notes into a new `archived/` subdirectory (was loose in the workflow root), per the archive-plans-on-completion rule. No behaviour change.
- 2026-09-23 - Project Python floor raised from 3.9 to 3.13. The 3.9 floor was already unreachable: `truststore` (web-research) needs 3.10+ with no version marker, so setup on 3.9 could not install. `requirements.txt` drops the `python_version` marker on `mcp`, which becomes an ordinary required dependency; the Dependencies line and the Known Issues entry describing a 3.9 degraded mode were replaced by one recording where the floor is held and why verify.py now warns above it.
- 2026-09-23 - Repaired the two findings from Codex's review of the floor change. The above-floor WARN now carries `"surface": true` and AGENTS.md step 6c reports such results, where before startup's silence on WARN-only results hid it. The project `.venv` interpreter is now checked against the floor: verify.py gained a "Project runtime Python version" check, and setup.py refuses a below-floor `.venv` in both `--check` and repair. Added `tests/test_verify_floor.py`. Known Issues rewritten for both.
- 2026-09-23 - Setup verification now asks the installed Codex, for every AI's session, whether it will run the project's Codex hooks, and fails visibly if it will not. Added after Codex was found to have run without them for eight weeks, because editing a hook voids its stored approval and Codex then skips it silently. Added `tests/test_verify_codex_hooks.py`; Codex is listed as an optional external dependency.
- 2026-10-05 - verify.py gained the "Codex hook output" check: the Codex SessionStart and Stop hooks must print the JSON Codex accepts, which they did not until this date, while the trust check passed. Tests entry updated.
- 2026-10-07 - `requirements.txt` pins `mcp` below 2 (orchestrator isolation build, stage S1). A fresh install was getting `mcp` 2.x, which failed this workflow's tests in a clean Linux container; the project `.venv` already holds 1.27.2, so nothing changes on an existing machine. Contents and Dependencies updated.
- 2026-11-20 - Setup verification gained a check, for every AI, that the review-orchestration workflow's two SDKs are installed in the `.venv`, a WARN and never a FAIL when one is missing (review-orchestration A6). Added `tests/test_verify_review_sdks.py`. Tests entry and Dependencies updated; the oldest Revision History entry was archived to LOG.md.
- 2026-11-24 - Migrated to `mcp` 2 (2.3.0): `requirements.txt` now reads `mcp>=2,<3` and the server uses `MCPServer`. Under v2 a stdio server's stdin is the null device, so server.py's stdin watchdog could no longer see a closed client; it now exits when launch.py dies, which launch.py names to it by process ID (the user's decision D1). Contents and Dependencies updated; the oldest Revision History entry was archived to LOG.md. In the same task, verify.py's Codex MCP registry check was fixed to run Codex by its resolved path, so a `codex.cmd` shim is found; the tests entry names the new test file.
- 2026-11-26 - `requirements.txt` declares `packaging>=24`, which the widened check-for-updates workflow imports directly (it was installed already, as a dependency of other packages, so nothing changes on an existing machine). Contents updated; the oldest Revision History entry was archived to LOG.md.
- 2026-11-29 - Project Python floor raised from 3.13 to 3.14 (the Python 3.14 move, decision D2): `PYTHON_FLOOR` in verify.py and setup.py and web-research's `--check` gate now say 3.14. Known Issues updated; the oldest Revision History entry was archived to LOG.md.
- 2026-12-01 - Removed the MCP server's four-hour idle shutdown because it closed live Codex sessions. The server still exits on launcher death. Added a watchdog regression test; tests/ Contents updated and the oldest Revision History entry archived to LOG.md.
- 2026-12-01 - Added a real client-disconnect lifecycle check and two unit controls after Claude R1, covering the transport end-of-file path alongside launcher death. Updated the tests/ Contents line; the oldest Revision History entry was archived to LOG.md.
- 2026-12-03 - Setup verification now knows only the supported AIs (Claude Code, Claude Cowork, Codex CLI, Codex Desktop) and the Antigravity CLI stub, which reports a not-built warning; the eight retired AIs and their MCP config readers were removed from verify.py. Detail in `scripts/`.
