# Rule Hooks - Adapters

**Last modified:** 2026-12-05

## Purpose
The only AI-specific code in the evaluator. Each adapter turns one AI's raw hook payload into a normalised `Context`, exposes that AI's project-root channel, and renders a block in that AI's block contract. One source of truth per rule; the per-AI glue (input shapes and output contracts differ) lives here.

## Contents
- __init__.py - `workflows/rule-hooks/scripts/adapters/__init__.py` [[workflows/rule-hooks/scripts/adapters/CONTEXT]] - Adapter registry: `get(ai_id)` returns the module for an AI id.
- claude.py - Claude Code adapter (reference). PreToolUse stdin JSON; root from `$CLAUDE_PROJECT_DIR`; block via exit 2 + stderr. Its shell tools are `Bash` and `PowerShell`, the second so that a PowerShell call reaches the rules, where A5 refuses it; its edit tools are Write, Edit, MultiEdit and NotebookEdit. The two set literals holding those names (`_SHELL_TOOLS`, `_WRITE_TOOLS`) are read from this file's source by `verify.py`'s Claude hook check and compared with `.claude/settings.json` by the parity tests, so they stay plain sets of strings.
- codex.py - Codex CLI adapter. PreToolUse stdin JSON with `cwd` as root; apply_patch patch parsing from `tool_input.command`; block via `hookSpecificOutput.permissionDecision="deny"`.

## Inputs
- A firing AI's raw hook event (a parsed JSON dict) plus the resolved project root.

## Outputs
- A `Context` (or `None` for an unguarded tool); on a block, the AI's block-contract output and the process exit code.

## Steps
N/A. Adapter modules consumed by `run.py`.

## Dependencies
- `workflows/rule-hooks/scripts/core.py` [[workflows/rule-hooks/scripts/CONTEXT]] - The `Context` type.

## Known Issues
- The Codex adapter has been corrected against the live Codex hook docs and local smoke test evidence: `continue:false` is not supported for PreToolUse and causes Codex to continue, so blocks must use `hookSpecificOutput.permissionDecision="deny"`. Codex live blocking is confirmed for A7 on shell redirect, apply_patch, and cp writes to `.env.hooktest`.
- Claude and Codex are the AIs Book Dragon supports, and both have an adapter. Antigravity CLI is an untested stub with no adapter; one would be added here if its support is built out.

## Revision History
- 2026-06-30 - Initial creation: Claude and Codex adapters plus the registry.
- 2026-07-01 - Corrected the Codex adapter after live verification failed: parse apply_patch bodies from `tool_input.command` and emit the supported `hookSpecificOutput.permissionDecision="deny"` block contract instead of the unsupported `continue:false` field. Confirmed live A7 blocks for shell redirect, apply_patch, and cp writes to `.env.hooktest`.
- 2026-12-03 - The project now supports Claude and Codex only, with Antigravity CLI as a stub; the planned Phase 2+ adapters for the retired AIs (Cursor, Gemini CLI, Windsurf/Devin, Copilot, Cline, OpenCode) are dropped. `__init__.py`'s docstring and Known Issues updated; no code changed.
- 2026-12-05 - `claude.py` reads Claude's PowerShell tool as a shell tool. Before, the adapter returned no Context for it, so a command sent through that tool reached no rule; now it reaches rule A5, which refuses the tool. Contents records that the two tool-name sets are read by a setup check and by the parity tests.
