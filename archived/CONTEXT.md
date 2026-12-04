# Archived

**Last modified:** 2026-12-04

## Purpose
Holds project-level material that has been retired and has no owning workflow. Book Dragon's convention is that a retired item is archived into the `archived/` directory of the workflow it belongs to, but some items govern the project as a whole rather than any one workflow. This is their destination, and only theirs: anything belonging to a workflow still goes to that workflow's own `archived/` directory. It holds two kinds of thing:

1. **Finished project-level design-time documents** (described in the next two paragraphs).
2. **Configuration for AIs the project no longer supports**, one subdirectory per AI. On 2026-12-03 the project narrowed its supported AIs to Claude and Codex, with Antigravity CLI kept as a stub, and the wrapper and config files the other AIs read were moved here from the project root and its dot-folders. These are tracked in git, unlike the design-time documents.

These are personal, design-time working artifacts. They capture session-, machine- and user-specific context, so they are gitignored and local-only (see the design-time-document rule in `AGENTS.md` [[AGENTS]]). The durable, generic design decisions live in the tracked `CONTEXT.md` files and `README.md` [[README]], not here.

**A document arrives here only when the work it specifies is finished or abandoned, never when it merely stops being read.** A live plan, a history archive of a plan still being built from, and a review baseline whose subject is still under review all stay at the project root until their item is done. A superseded plan is finished for this purpose: the work it specified will never be carried out.

## Contents
- Design-time documents, named `*-PLAN.md`. Individual files are not listed here - they are personal, gitignored, local-only content. The filesystem is the authoritative source of what exists in this directory.
- aider/ - `archived/aider/` [[archived/aider/CONTEXT]] - Retired Aider config (`.aider.conf.yml`).
- cline/ - `archived/cline/` [[archived/cline/CONTEXT]] - Retired Cline rules wrapper and TaskComplete hook.
- copilot/ - `archived/copilot/` [[archived/copilot/CONTEXT]] - Retired GitHub Copilot instructions wrapper.
- cursor/ - `archived/cursor/` [[archived/cursor/CONTEXT]] - Retired Cursor rules wrapper and hooks file.
- devin/ - `archived/devin/` [[archived/devin/CONTEXT]] - Retired Devin Desktop rules wrapper.
- gemini-cli/ - `archived/gemini-cli/` [[archived/gemini-cli/CONTEXT]] - Retired Gemini CLI project settings (formerly `.gemini/settings.json`) and its former `GEMINI.md` wrapper. The root `GEMINI.md` [[GEMINI]] now holds the Antigravity CLI stub, so restoring Gemini CLI means putting the archived wrapper back there.
- opencode/ - `archived/opencode/` [[archived/opencode/CONTEXT]] - Retired OpenCode config (`opencode.json`).
- windsurf/ - `archived/windsurf/` [[archived/windsurf/CONTEXT]] - Retired Windsurf rules wrapper and hooks file.

## Inputs
None. This is a local reference archive, not a runnable workflow.

## Outputs
None.

## Steps
N/A. This is an archive container, not a workflow.

## Dependencies
- `AGENTS.md` [[AGENTS]] - defines the Archiving procedure this directory implements, and the design-time-document rule that makes its design-time documents gitignored and unlisted.
- `AGENT-SETUP.md` [[AGENT-SETUP]] - lists the supported AIs and the retired ones archived here.

## Known Issues
- The archived documents describe the project as it was being designed; they contain planning-phase language by nature and are not maintained. Treat the tracked `CONTEXT.md` files and `README.md` [[README]] as the current truth.
- Archived documents are deliberately never edited to read as current. An archived plan is a record of what was intended, so rewriting it to match today destroys the only thing it is good for. Stale references and superseded instructions inside them are expected, not findings. Where a document could be mistaken for live guidance, it carries a banner at the top saying so; the banner is added on arrival and not revisited afterwards.
- The boundary between this directory and a workflow's own `archived/` is a judgement call at the margin: a plan that mostly builds one workflow belongs to that workflow even if it touches others. When it is genuinely unclear, ask rather than guess.

## Revision History
- 2026-08-13 - Created to give project-level plans an archive destination. The gap it closes was found when a superseded whole-project plan had no owning workflow to be archived into and was renamed in place at the project root instead, which is not an archive. The first document archived here is that plan, superseded by a replacement architecture and never started.
- 2026-09-05 - An Obsidian link inserted by the link pass, run as the close-out step of unrelated rule-hooks work. Recorded because the file changed rather than because the change is interesting: the link pass edits any CONTEXT.md holding an unlinked backtick path reference, so a directory nobody touched still ends the day with a modified document and its documentation has to move with it.
- 2026-12-03 - Widened to hold configuration for retired AIs. The project now supports Claude and Codex, with Antigravity CLI as a stub; the wrapper and config files for Cursor, Windsurf, Devin, Cline, GitHub Copilot, Aider, Gemini CLI and OpenCode moved into one subdirectory each. Purpose, Contents and Dependencies updated.
- 2026-12-04 - After Codex review R4-2, the gemini-cli/ entry names both archived files, including Gemini CLI's former `GEMINI.md` wrapper (added after review R3-1), and says restoring Gemini CLI means putting it back at the root in place of the Antigravity stub.
