# Codex

**Last modified:** 2026-12-04

## Purpose
Stores project-scoped Codex configuration for Book Dragon.

## Contents
- config.toml - `.codex/config.toml` [[.codex/CONTEXT]] - Stores Codex lifecycle hook configuration with git-root-anchored script launchers, raises `project_doc_max_bytes` so Codex loads the whole of `AGENTS.md`, and keeps the older raw Biblio MCP registration disabled.
- plugins/ - `.codex/plugins/` [[.codex/plugins/CONTEXT]] - Project-local Codex marketplace and Biblio Tools plugin wrapper.
- rules/ - `.codex/rules/` [[.codex/rules/CONTEXT]] - Project Codex rules files: commands a Codex session may run outside its sandbox with no approval prompt (today, starting, resuming, stopping, approving and amending a review-orchestration run).

## Inputs
- Codex reads this directory when the project is trusted.
- Codex plugin commands install the project-local Biblio Tools plugin from `.codex/plugins/`.

## Outputs
- Codex sessions use the lifecycle hook settings.
- New Codex sessions can discover the plugin-backed `biblio_tools` MCP server once the project-local plugin is installed.
- The Stop hook refreshes session-search indexing through a git-root-anchored launcher, in the indexer's `--codex-stop-hook` mode, and the SessionStart hook passes the permission-gate reminder to the session through `run.py --reinject --ai codex`; both print the JSON Codex documents for their event, without which Codex reports them as failed.

## Steps
N/A. This is a configuration directory, not a workflow.

## Dependencies
- `AGENTS.md` [[AGENTS]] (root) - Defines project startup, maintenance, and logging rules.
- `AGENT-SETUP.md` [[AGENT-SETUP]] (root) - Documents Codex setup expectations.
- `workflows/biblio-tools/scripts/launch.py` [[workflows/biblio-tools/scripts/CONTEXT]] - Launches the Biblio Tools MCP server using the project runtime.
- `workflows/biblio-tools/scripts/server.py` [[workflows/biblio-tools/scripts/CONTEXT]] - Defines the Biblio Tools MCP server.
- `workflows/session-search/scripts/index.py` [[workflows/session-search/scripts/CONTEXT]] - Runs from the configured Codex Stop hook to archive and index completed sessions.
- `.codex/plugins/plugins/biblio-tools/CONTEXT.md` [[.codex/plugins/plugins/biblio-tools/CONTEXT]] - Plugin-backed Biblio Tools MCP route used by Codex agent sessions.
- `workflows/review-orchestration/scripts/providers.py` [[workflows/review-orchestration/scripts/CONTEXT]] - Holds the same `project_doc_max_bytes` number for the Codex sessions the orchestrator starts; `workflows/review-orchestration/tests/test_providers.py` fails if it differs from `config.toml`'s.

## Known Issues
- The raw `[mcp_servers.biblio-tools]` entry in `config.toml` is intentionally disabled because Codex agent sessions expose local Biblio Tools reliably through the project-local plugin-backed `biblio_tools` server instead.
- Windows process startup for the project Python environment can exceed Codex's default MCP startup timeout, so Biblio MCP registrations set explicit startup timeouts.
- Codex loads only `project_doc_max_bytes` bytes of project instructions (`AGENTS.md`, summed along the folder chain) and drops the rest. Codex records a warning when it does, but the model in the session is given no notice, so it cannot tell its rules are incomplete. Its default of 32 KiB cut `AGENTS.md` (75 KiB) off mid-sentence in the CONTEXT.md verification checklist; `config.toml` raises it to 128 KiB. If `AGENTS.md` grows past that, raise it again or split the file. The project setting applies only where Codex reads this project's `.codex/config.toml` (a trusted project); a session started in another folder gets Codex's default. The review-orchestration workflow does not rely on it: it passes the same number to every Codex session it starts and refuses a session that does not read it back (`workflows/review-orchestration/scripts/providers.py` [[workflows/review-orchestration/scripts/CONTEXT]]), and one of its tests fails if the two numbers differ, so change them together.
- Editing any hook command in `config.toml` resets Codex's trust in that hook, and Codex then skips it until the user approves it again in Codex (`/hooks`). Setup verification's "Codex hook trust" check reports it; its "Codex hook output" check confirms the SessionStart and Stop commands print what Codex accepts.

## Revision History
- 2026-06-24 - Initial creation.
- 2026-06-24 - Updated config.toml so the Biblio Tools MCP server launches from the project root when Codex resolves paths from `.codex/`.
- 2026-06-24 - Added explicit Biblio Tools MCP startup and tool timeouts for slower Windows process startup and longer project workflow calls.
- 2026-06-24 - Updated the Codex Stop hook to run the session-search indexer so completed Codex sessions become searchable immediately.
- 2026-06-25 - Added the project-local Biblio Tools Codex plugin route and disabled the older raw Codex MCP server entry.
- 2026-07-31 - Anchored Codex lifecycle hook launch commands to the git project root so PreToolUse, SessionStart, and Stop hooks keep working after a session cwd drift.
- 2026-10-04 - Added `rules/` with `review-orchestration.rules`, so a Codex session can start, resume and stop a review-orchestration run outside its sandbox. `config.toml` is unchanged, so the project hooks' trust is unaffected.
- 2026-10-05 - The SessionStart and Stop hook commands in `config.toml` pass Codex modes (`--reinject --ai codex`, `--codex-stop-hook`) so their output is the JSON Codex accepts; Codex had reported both as failed in every session. The change resets the two hooks' trust, so the user re-approves them once.
- 2026-10-18 - `rules/review-orchestration.rules` gained entries for approving and amending a review-orchestration run, added by the user by hand; Contents updated. `config.toml` is unchanged, so the project hooks' trust is unaffected.
- 2026-12-03 - `config.toml` sets `project_doc_max_bytes = 131072`, at the user's go-ahead, so Codex loads the whole of `AGENTS.md` rather than its first 32 KiB. No hook command changed, so the hooks' trust is unaffected. Contents and Known Issues updated. After the Codex cross-review's first round, Known Issues corrected (Codex records a warning; the model gets no notice; where the default cut falls) and gained the measurement-copy gap.
- 2026-12-04 - The measurement-copy Known Issue is removed: the review-orchestration workflow now passes `project_doc_max_bytes` to every Codex session it starts and reads it back, so a Codex session in a restored copy loads the whole of its `AGENTS.md`. Checked live in a restored copy with no `config.toml`: with Codex's default the session's instructions stopped inside the CONTEXT.md verification checklist, and as now launched it quoted the file's final bullet. Known Issues and Dependencies say the number is held in two places that a test keeps equal. `config.toml` is unchanged, so the hooks' trust is unaffected.
