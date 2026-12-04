# Session Search — Adapters

**Last modified:** 2026-12-04

## Purpose
Session transcript adapters for each AI source supported by session-search. Each adapter reads transcripts from an AI tool's specific cache format and yields normalised records in the Book Dragon archive format. Adapters are used by archive.py for both ongoing archiving (--all mode iterates all registered adapters) and historical imports.

## Contents
- __init__.py — `workflows/session-search/scripts/adapters/__init__.py` [[workflows/session-search/scripts/adapters/CONTEXT]] — Package initialiser.
- _base.py — `workflows/session-search/scripts/adapters/_base.py` [[workflows/session-search/scripts/adapters/CONTEXT]] — Abstract base class (TranscriptAdapter interface); all adapters must implement discover(), validate(), and parse().
- _registry.py — `workflows/session-search/scripts/adapters/_registry.py` [[workflows/session-search/scripts/adapters/CONTEXT]] — Maps source labels to adapter instances; updated when a new AI source is added.
- claude_code.py — `workflows/session-search/scripts/adapters/claude_code.py` [[workflows/session-search/scripts/adapters/CONTEXT]] — Historical import adapter for Claude Code session JSONL files.
- cowork.py — `workflows/session-search/scripts/adapters/cowork.py` [[workflows/session-search/scripts/adapters/CONTEXT]] — Adapter for Cowork audit.jsonl files.
- codex.py — `workflows/session-search/scripts/adapters/codex.py` [[workflows/session-search/scripts/adapters/CONTEXT]] — Adapter for Codex CLI/Desktop session JSONL files stored in `~/.codex/sessions/`.
- gemini_cli.py - `workflows/session-search/scripts/adapters/gemini_cli.py` [[workflows/session-search/scripts/adapters/CONTEXT]] - Adapter for Gemini CLI and Antigravity CLI sessions. Checks both `~/.gemini/tmp/<hash>/chats/` (Gemini CLI) and `~/.gemini/antigravity/brain/` (Antigravity CLI). Kept for the Antigravity CLI stub.
- The retired copilot, opencode, cursor and cline adapters are in `workflows/session-search/archived/` [[workflows/session-search/archived/CONTEXT]].

## Inputs
- Claude Code JSONL cache files (read-only)
- Cowork audit.jsonl files (read-only)
- Codex session JSONL files (read-only, from `~/.codex/sessions/`)
- Gemini CLI chat files (read-only, from `~/.gemini/tmp/`)
- Antigravity CLI transcript files (read-only, from `~/.gemini/antigravity/brain/`)

## Outputs
None directly. Adapters yield normalised record dicts; the caller (archive.py) writes them to data/archive/.

## Steps
N/A. Adapters are called programmatically by archive.py (both --all and --hook modes iterate the adapter registry), not invoked directly.

## Dependencies
- `_base.py` — all adapters inherit from TranscriptAdapter defined here
- Python 3.14+ standard library only (json, socket, pathlib, hashlib, os)

## Known Issues
- Cowork does not support real-time hooks (GitHub Issue #40495). The cowork adapter is used for one-time import and periodic scheduled-task runs only. Claude Code is recommended for reliable real-time archiving.
- `_extract_text` is defined in claude_code.py and re-imported by cowork.py to avoid duplication. If claude_code.py is removed, cowork.py must define its own copy.
- Adding a new adapter requires manually updating _registry.py and re-running index.py --rebuild to import historical data.
- **The Antigravity CLI part of `gemini_cli.py` is unverified.** Its transcript path (`~/.gemini/antigravity/brain/`) and format come from June 2026 notes, written when Antigravity was replacing Gemini CLI, and have never been checked against a real Antigravity session (the index holds none). discover.py deliberately does not list Antigravity as a known source, so building out the Antigravity stub starts with a fresh look at Antigravity's transcripts and a check of this adapter against what is there, rather than assuming the adapter still fits. That look has to include `~/.gemini/antigravity/brain/` by hand: `discover.py antigravity` only searches folders named after the AI (such as `~/.antigravity` or `AppData/antigravity`) and never looks inside `~/.gemini/`, so on its own it can report no transcripts when they exist.

## Revision History
- 2026-06-08 — Initial creation.
- 2026-06-11 — Added Codex CLI/Desktop adapter (codex.py). archive.py refactored to use adapter registry for all discovery and parsing (inline parsers removed). Adapters are now the primary parse layer, not just historical import tools.
- 2026-06-11 — Added 6 new adapters: Copilot CLI (copilot.py), Gemini CLI (gemini_cli.py), Continue.dev (continue_dev.py), OpenCode (opencode.py), Cursor (cursor.py), Cline (cline.py). Total adapters: 9. Two AIs have no adapter: Aider (git-based, no transcript files) and Windsurf/Devin Desktop (no documented local transcript storage).
- 2026-06-11 — Updated gemini_cli.py to also discover Antigravity CLI sessions at `~/.gemini/antigravity/brain/`. Gemini CLI is sunsetting June 18 2026; Antigravity CLI is the replacement.
- 2026-06-12 — Normalised the Last modified field to the required date-only format.
- 2026-06-30 - Removed the Continue.dev adapter (continue_dev.py) and its registry entry. Continue.dev support dropped from Book Dragon (project sunsetting, repo read-only). Adapters now cover 8 AI sources.
- 2026-09-23 - Dependencies line says Python 3.13+, following the project floor raised from 3.9 to 3.13. No behaviour change.
- 2026-11-29 - Dependencies line says Python 3.14+, following the project floor raised from 3.13 to 3.14. No behaviour change.
- 2026-12-03 - The project now supports Claude and Codex, with Antigravity CLI as a stub. copilot.py, opencode.py, cursor.py and cline.py moved to `workflows/session-search/archived/` and out of `_registry.py`; adapters now cover 4 sources. sqlite3 dropped from Dependencies, since only the OpenCode adapter used it. After Codex review R1-1, Known Issues records that the Antigravity half of `gemini_cli.py` is unverified and why discovery deliberately does not treat Antigravity as covered.
- 2026-12-04 - After Codex review R3-2, the Antigravity Known Issues note says a build-out must check `~/.gemini/antigravity/brain/` by hand, because `discover.py antigravity` never searches inside `~/.gemini/`. Documentation only.
