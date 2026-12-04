# Archived - Gemini CLI

**Last modified:** 2026-12-04

## Purpose
Holds Book Dragon's former Gemini CLI project configuration. Gemini CLI support was retired on 2026-12-03, when the project narrowed its supported AIs to Claude and Codex. Antigravity CLI, which replaced Gemini CLI for many users, is kept as an untested stub: its wrapper, `GEMINI.md` [[GEMINI]], stays at the project root, and its session adapter stays registered. Antigravity keeps its configuration outside the project, so this Gemini CLI settings file was not part of the stub.

## Contents
- settings.json - `archived/gemini-cli/settings.json` - Gemini CLI's project settings: context file names, the biblio-tools MCP registration, and a SessionEnd hook running session-search's `archive.py --all`; formerly `.gemini/settings.json`.
- GEMINI.md - `archived/gemini-cli/GEMINI.md` - Gemini CLI's former instruction wrapper, as last committed before retirement, except that its three em dashes are plain hyphens (so the style guard accepts the archived copy; nothing else differs from `git show b1fec6d:GEMINI.md`). The root `GEMINI.md` [[GEMINI]] now holds the Antigravity CLI stub instead, so this copy keeps the Gemini CLI version. Not read by any AI from here.

## Inputs
None. This is an archive, not a workflow.

## Outputs
None.

## Steps
N/A. To restore Gemini CLI support, move `settings.json` back to `.gemini/settings.json`; restore `archived/gemini-cli/GEMINI.md` to the project root, replacing the Antigravity stub there (or merging the two if the stub is still wanted, since both AIs read the same root file); and re-add Gemini CLI (and its `gemini-json` MCP config reader) to `workflows/biblio-tools/scripts/verify.py` [[workflows/biblio-tools/scripts/CONTEXT]] and `AGENT-SETUP.md` [[AGENT-SETUP]].

## Dependencies
- `archived/` [[archived/CONTEXT]] - The project-level archive this sits in.

## Known Issues
- Not maintained. Its MCP server command and hook command are as they were on retirement.

## Revision History
- 2026-12-03 - Initial creation: Gemini CLI's project settings moved here when Gemini CLI support was retired.
- 2026-12-04 - After Codex review R3-1, Gemini CLI's former `GEMINI.md` wrapper, overwritten at the root by the Antigravity stub, is kept here, identical to the last commit apart from three em dashes turned into hyphens for the style guard, and the restore steps say to put it back.
