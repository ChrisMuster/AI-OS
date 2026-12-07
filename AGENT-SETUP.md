# Book Dragon — AI Setup Guide

**Last updated:** 2026-12-07 (Git Bash stated as a Windows requirement for Claude)

This file is the single reference for setting up Book Dragon with a supported AI. It covers what each AI needs, how to verify setup, and how to fix common issues.

**Supported AIs:** Claude (Claude Code CLI, IDE extension and desktop app, and Claude Cowork) and Codex (Codex CLI, the Codex IDE extension and Codex Desktop). Antigravity CLI is kept as an untested stub. Every other AI the project once supported has been retired; see "Retired AIs" below.

## Quick start

1. **Clone the repository** and open it in your AI tool.
2. **Run the verification script** to check what's configured and what's missing:
   ```
   python workflows/biblio-tools/scripts/verify.py --ai "Your AI Name"
   ```
3. **Fix any failures** using the remediation steps in this file.
4. **Start a session.** The AI reads `AGENTS.md`, identifies itself, runs setup verification automatically, and walks you through first-run initialisation if needed.

To see all supported AIs: `python workflows/biblio-tools/scripts/verify.py --list`

## Setup verification

Every AI runs `verify.py` automatically during session startup (step 6 of the startup sequence in `AGENTS.md`). If any check fails, the AI reports it before proceeding.

The script checks:
- `AGENTS.md` exists at the project root
- Python 3.14+ is available, warning if the running version is newer than the floor
- The AI's wrapper file exists (if one is needed)
- `SOUL.md` and `USER.md` exist (USER.md is created during first-run init)
- `.env` exists (optional — extends web research functionality)
- The canonical project `.venv` contains every package declared by root `requirements.txt`
- Shared PDF extraction is installed in the project `.venv`
- The review-orchestration workflow's two SDKs are installed in the project `.venv` (optional: a missing one is a warning naming `workflows/review-orchestration/requirements.txt`, never a failure)
- AI-specific configuration files exist
- The selected AI's native MCP configuration is present and contains biblio-tools
- The `mcp` Python package is installed (MCP-capable AIs)
- Codex, if installed, will actually run the project's Codex hooks (checked for every AI; see "Codex hook approval" under Codex CLI / Codex Desktop)
- The exact configured command starts successfully, completes an MCP handshake, exposes all ten expected tools, calls `get_timestamp`, rejects an invalid month, blocks path traversal, and verifies the knowledge-graph query tool without forcing a full graph rebuild during setup

This proves the checked-in configuration and assembled MCP server work together without requiring the AI application to be installed. It does not prove that an unavailable client application discovers its project-scoped config; confirm that once when the client is first installed using its native MCP status command or interface.

## Universal requirements

These apply to every AI:

| Requirement | Status | Notes |
|---|---|---|
| Python 3.14+ | Required | Install from [python.org](https://python.org). All project scripts depend on it. |
| `AGENTS.md` | Required | Must exist at project root. Contains all universal rules. Ships with the repository. |
| `SOUL.md` | Required | Defines the assistant persona. Ships with the repository. |
| `USER.md` | Created on first run | The AI creates this during first-run initialisation. |
| `.env` | Optional | Extends web research source coverage. See `workflows/web-research/SETUP.md`. |
| `pypdf` package | Required for PDF wiki ingestion | Run `python workflows/biblio-tools/scripts/setup.py`. |
| Project `.venv` | Required for packaged workflows | Created and maintained by one AI-agnostic setup command. |

## MCP support (biblio-tools)

The biblio-tools MCP server exposes project scripts as typed tools. For any AI session where biblio-tools is exposed, Biblio must use MCP tools for covered project operations before shell/script equivalents. Direct shell/script commands remain the fallback for products or sessions where biblio-tools is genuinely unavailable, or for local work that has no Biblio Tools equivalent.

| Requirement | Notes |
|---|---|
| `mcp` package | Install in the project `.venv`; commands are shown below. |
| `.mcp.json` | Must exist at project root with biblio-tools registered. Ships with the repository. |

**Both supported AIs have MCP support.** Claude reads `.mcp.json`; Codex CLI and the Codex IDE extension use the project-local Codex plugin. Both ship with the repository, so no manual MCP setup is needed. The Antigravity CLI stub has no MCP configuration.

At startup, an AI with biblio-tools exposed should verify live tool availability in the current session before using shell/script fallbacks. If expected Biblio Tools are missing, it should report `BIBLIO_TOOLS_NOT_AVAILABLE` first, then diagnose using the product's normal local tools. This live check is deliberately per-AI: tool namespaces differ by product, so Codex's namespace must not be required of Claude.

**Tools exposed (ten):**

| Tool | What it does |
|---|---|
| `run_audit` | Run the structural audit across all project directories. |
| `run_link_check` | Manage Obsidian wiki links in CONTEXT.md files (link / audit / fix). |
| `run_new_month` | Create the journal entry file for a specified month. |
| `run_session_search_index` | Archive completed sessions and refresh the session search index. |
| `run_settings_check` | Validate that automated commands are covered by allowlist entries. |
| `verify_setup` | Run deterministic setup verification for a given AI. |
| `build_knowledge_graph` | Build (or rebuild) the structural knowledge-graph index; logs both ends. |
| `query_knowledge_graph` | Query/traverse the knowledge graph — a dispatcher over the ten read-only commands (validate, node, neighbors, impact, path, subtree, stats, orphans, broken, sessions), returning parsed JSON. |
| `get_timestamp` | Get the current ISO 8601 timestamp with timezone offset. |
| `append_log` | Append a formatted entry to a directory's LOG.md. |

The two knowledge-graph tools wrap the knowledge-graph CLI, which can also be run directly: `python workflows/knowledge-graph/scripts/run.py <command>`.

Canonical project setup on every operating system:

```
python workflows/biblio-tools/scripts/setup.py
```

Check it without making changes:

```
python workflows/biblio-tools/scripts/setup.py --check
```

The root `requirements.txt` includes every workflow-specific package manifest. Dependency-bearing workflow entry points automatically switch into `.venv`, so their normal commands work unchanged for Claude and Codex. Global Python packages may still exist, but Book Dragon does not rely on them.

## PDF wiki ingestion

Book Dragon includes an AI-agnostic PDF extractor at `workflows/create-wiki/scripts/extract_pdf.py`. It uses `pypdf` from the shared project `.venv`, preserves page boundaries, and writes extracted JSON only to the operating system's temporary directory. Source files in wiki `raw/` directories are never modified.

Run it directly:

```powershell
python workflows/create-wiki/scripts/extract_pdf.py wikis/<wiki-name>/raw/<document>.pdf
```

The command prints a compact JSON result containing the temporary output path, page count, character count, and OCR status. Re-running the same PDF uses the cached extraction. Pass `--force` to rebuild it or `--dry-run` to preview the action.

Text-based PDFs work across all supported AIs, regardless of whether the AI product has native PDF support. Image-only or scanned PDFs are detected and reported as requiring OCR; OCR is not yet included.

## Background scheduler

A Python background scheduler (`workflows/session-search/scripts/scheduler.py`) runs `index.py` every hour to catch sessions that hooks may have missed and refresh the SQLite search index. It is started automatically at session startup (AGENTS.md step 6f) for all AIs except Claude on the desktop app, which uses its own MCP scheduled task instead.

The scheduler is PID-file-guarded - only one instance runs at a time. It auto-terminates after 4 hours of inactivity (no new sessions archived or indexed).

| Command | Description |
|---|---|
| `python workflows/session-search/scripts/scheduler.py` | Start the scheduler (foreground) |
| `python workflows/session-search/scripts/scheduler.py --status` | Check if running |
| `python workflows/session-search/scripts/scheduler.py --stop` | Stop a running instance |

## Per-AI setup

### Claude Code / Claude Cowork

| Item | Detail |
|---|---|
| Wrapper file | `CLAUDE.md` (shared by both products) |
| AGENTS.md loading | Native — Claude reads both `CLAUDE.md` and `AGENTS.md` automatically |
| MCP support | Yes — registered in `.mcp.json`, permissions in `.claude/settings.json` |
| Config files | `.claude/settings.json` (permissions allowlist, hooks, MCP tool permissions) |
| Session hooks | Pre-configured — Stop, PreCompact, Notification events in `.claude/settings.json` |
| Session transcripts | Claude Code: `~/.claude/projects/<project>/<session>.jsonl` — adapter: `claude-code`. Cowork: `%APPDATA%/Claude/local-agent-mode-sessions/` — adapter: `cowork`. |
| AI identity | `Claude Code` or `Claude Cowork` (auto-detected by product) |

**Setup steps:**
1. Ensure Python 3.14+ is installed. On Windows, also ensure Git Bash (Git for Windows) is installed: Claude Code has a Bash tool only when it is, and the project's hooks block Claude's PowerShell tool, so without Git Bash Claude can run no command. Setup verification does not detect a missing Git Bash. This requirement lasts only while the PowerShell block does.
2. Run the canonical project setup command.
3. Open the project in Claude Code or Claude Cowork. Both read `CLAUDE.md` and `AGENTS.md` automatically.
4. The first session triggers first-run initialisation (creates `USER.md`, `LOG.md` files, etc.).

**Troubleshooting:**
- If MCP tools prompt for permission, check that the tool names in `.claude/settings.json` match the `mcp__biblio-tools__*` pattern.
- If hooks prompt for permission, run `python workflows/settings-check/scripts/run.py` to identify uncovered commands.

### Codex CLI / Codex Desktop

| Item | Detail |
|---|---|
| Wrapper file | None needed |
| AGENTS.md loading | Native - Codex reads `AGENTS.md` by default, up to `project_doc_max_bytes`, which `.codex/config.toml` raises so the whole file loads |
| MCP support | Codex CLI and the Codex IDE extension: yes - pre-configured in `.codex/config.toml`. Codex Desktop: local Biblio MCP tools are not currently exposed in-session. |
| Config files | `.codex/config.toml` (MCP server registration and hooks) |
| Session hooks | Pre-configured - Stop event in `.codex/config.toml` runs `index.py` so completed sessions are archived and made searchable. |
| Session transcripts | `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` - adapter: `codex` |
| AI identity | `Codex CLI` or `Codex Desktop` |

**Setup steps:**
1. Ensure Python 3.14+ is installed.
2. Run the canonical project setup command.
3. Install the tool per OpenAI's documentation.
4. Open the project. Codex reads `AGENTS.md` automatically - no wrapper file needed.
5. For Codex CLI or the Codex IDE extension, the biblio-tools MCP server is pre-configured through the project-local Codex plugin - no additional MCP setup needed.
6. At the start of each Codex CLI or Codex IDE extension session, Biblio must confirm that the live `mcp__biblio_tools` namespace is exposed by calling `verify_setup` with `ai_name="Codex CLI"` and then `get_timestamp`. If that namespace or either tool is missing, Biblio must report `BIBLIO_TOOLS_NOT_AVAILABLE` before using shell/script fallbacks to diagnose the issue.

**Note:** Codex exposes local Biblio MCP tools through the project-local `biblio-tools` Codex plugin in `.codex/plugins/`, which registers the plugin-backed MCP server as `biblio_tools` and appears to agents as `mcp__biblio_tools`. The older raw `[mcp_servers.biblio-tools]` entry in `.codex/config.toml` is intentionally disabled because Codex could list that server while not exposing it reliably to agents. Setup verification checks both the standalone protocol smoke test and Codex's enabled `biblio_tools` registry entry. The live session check confirms the final tool palette that the agent can actually call. If a running Codex session still does not show Biblio Tools after install or update, start a fresh session so Codex rebuilds its tool palette.

**Codex hook approval.** Codex runs a project's hooks only after the user approves them, and it stores a fingerprint of each approval. If a hook in `.codex/config.toml` is edited, its fingerprint no longer matches and Codex silently stops running it until it is approved again. Setup verification's "Codex hook trust" check asks Codex about this at every session start and fails if any project hook would not run. To fix it:

1. Open a terminal in the project folder and start Codex's terminal interface. If `codex` is not on your command path, run the `codex.exe` from the Codex desktop app's install folder.
2. Type `/hooks` and press Enter. Make the terminal tall enough to show every event, including Stop at the bottom.
3. For each event with hooks needing review, press Enter, highlight each **project** hook and press `t` to approve that one hook. Avoid "trust all": it also approves plugin hooks, which are a separate decision.
4. Close Codex with `/quit` without sending a message, then rerun setup verification.

Codex records approval against the project path as spelled, and on Windows the same folder can arrive as `C:\...` or `c:\...`. The check tests both spellings and names the one still unapproved; approve again from a Codex started with that spelling.

The check also compares Codex's list with the hooks `.codex/config.toml` defines. If it says Codex "does not list" a hook, approving will not help, because Codex has not loaded that hook at all: confirm that Codex trusts the project folder itself and that `/hooks` shows the hook, and if it does not, check `.codex/config.toml` for an error.

**Codex hook output.** A trusted hook can still fail on every run: Codex reports a SessionStart or Stop hook as failed unless it prints the JSON Codex documents for that event. The project's SessionStart hook runs `run.py --reinject --ai codex` and its Stop hook runs `index.py --codex-stop-hook`, the modes that print it. Setup verification's "Codex hook output" check confirms both commands name those modes and that each mode's output is what Codex accepts; it runs the scripts in those modes, not the launcher lines themselves.

### Antigravity CLI (stub, not supported)

Antigravity CLI is kept only as a placeholder, in case Book Dragon support for it is built later. It has not been built out or tested.

| Item | Detail |
|---|---|
| Wrapper file | `GEMINI.md` (a stub that imports `AGENTS.md` and says it is unsupported) |
| AGENTS.md loading | Import - `@AGENTS.md` in `GEMINI.md`; Antigravity CLI is reported to read `GEMINI.md` and `AGENTS.md`, not verified here |
| MCP support | None configured. Antigravity keeps MCP config in `.agents/mcp_config.json` (workspace) or `~/.gemini/antigravity-cli/mcp_config.json` (global); neither exists for this project. |
| Session hooks | None configured |
| Session transcripts | `~/.gemini/antigravity/brain/<id>/.system_generated/logs/transcript.jsonl` - adapter: `gemini-cli`, kept registered for this stub |
| AI identity | `Antigravity CLI` |

Running `verify.py --ai "Antigravity CLI"` skips the MCP checks and reports an "MCP integration" warning saying the stub is not built, so Antigravity is never reported as fully configured before its configuration and transcript format have been built and verified. Everything in the table above comes from notes written in June 2026 and has not been checked against a current Antigravity install; in particular, whether the `gemini-cli` session adapter still matches Antigravity's transcripts is unverified, which is why session-search discovery does not list Antigravity as already covered. Building it out would mean: researching how Antigravity currently works, looking for transcripts by hand in `~/.gemini/antigravity/brain/` (the location the notes give) and checking the adapter against what is there, since `python workflows/session-search/scripts/discover.py antigravity` only searches folders named after the AI (such as `~/.antigravity`) and never looks inside `~/.gemini/`, so on its own it can report no transcripts when they exist, creating its MCP config, confirming what it actually loads, adding a rule-hooks adapter if it supports hooks, and replacing the `readiness_blocker` entry in `verify.py` with real MCP checks.

## Retired AIs

On 2026-12-03 Book Dragon narrowed its supported AIs to Claude and Codex. The following were retired. Their wrapper and configuration files were archived rather than deleted. To restore one: move its files back to their former paths; if it has an archived session adapter (column three), move that back into `workflows/session-search/scripts/adapters/`, register it in `_registry.py` and `discover.py`'s `KNOWN_SOURCES`, and run `index.py --rebuild`; then re-add the AI to `verify.py` and this file. Each archive folder's CONTEXT.md lists the steps for that AI.

| AI | Archived configuration | Session adapter |
|---|---|---|
| Gemini CLI | `archived/gemini-cli/` (`.gemini/settings.json`, and the former root `GEMINI.md`, which now holds the Antigravity stub) | `gemini-cli`, still registered for the Antigravity stub |
| GitHub Copilot | `archived/copilot/` (`.github/copilot-instructions.md`) | `workflows/session-search/archived/copilot.py` |
| Cursor | `archived/cursor/` (`.cursor/rules/project.mdc`, `.cursor/hooks.json`) | `workflows/session-search/archived/cursor.py` |
| Windsurf | `archived/windsurf/` (`.windsurf/rules/project.md`, `.windsurf/hooks.json`) | None (no local transcripts) |
| Devin Desktop | `archived/devin/` (`.devin/rules/project.md`) | None (no local transcripts) |
| Cline | `archived/cline/` (`.clinerules/00-project.md`, `.clinerules/hooks/TaskComplete`) | `workflows/session-search/archived/cline.py` |
| Aider | `archived/aider/` (`.aider.conf.yml`) | None (Aider keeps no transcripts) |
| OpenCode | `archived/opencode/` (`opencode.json`) | `workflows/session-search/archived/opencode.py` |

Sessions from these AIs that were archived before retirement remain searchable: the session-search index is rebuilt from its own archive, not from the adapters.

## Adding a new AI

When a new AI tool becomes available and you want to add it to this project, follow these steps in order:

1. **Research:** read the AI's official documentation. Determine: where it looks for instruction files (path and format), whether it reads `AGENTS.md` natively and how much of it, whether it supports MCP and hooks, and where it stores session files locally.
2. **Create the wrapper file:** if the AI needs one, create it in the location the AI expects. Use `CLAUDE.md` as the reference, and the archived wrappers in `archived/` as examples of other formats. The wrapper must import or point to `AGENTS.md` for the full rules and add only AI-specific details. Include the `AI_IDENTITY` line for session startup.
3. **Update `verify.py`** — add an entry to the `AI_REQUIREMENTS` mapping in `workflows/biblio-tools/scripts/verify.py` with the wrapper path, MCP support flag, config file paths, and AGENTS.md loading method.
4. **Add a per-AI section to this file** — follow the format of the existing sections: a requirements table, setup steps, and any troubleshooting notes.
5. **Verify** — run `python workflows/biblio-tools/scripts/verify.py --ai "New AI Name"` to confirm all checks pass.
6. **Update CONTEXT.md files** — update `workflows/biblio-tools/CONTEXT.md` (Known Issues mentions adding new AIs) and any other affected CONTEXT.md files per the change propagation rule in `AGENTS.md`.
