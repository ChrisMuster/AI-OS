# Memory

**Last modified:** 2026-12-05

## Purpose

Project-scoped persistent memory for Book Dragon. All memory lives here rather than in the per-user Claude cache so it syncs with the project and is available on any machine that opens this folder.

## Contents

- `CONTEXT.md` - this file. Structural documentation; tracked in git.
- `MEMORY.md` - the index. Loaded at every session start. One line per memory, under 150 chars each. Not tracked in git; created on first-run.
- `LOG.md` - append-only journal of all memory changes. Not tracked in git; created on first-run.
- `backlog-backups/` - `memory/backlog-backups/` [[memory/backlog-backups/CONTEXT]] - Local exact-copy snapshots of `memory/backlog.md`, maintained by backlog-guard. Not tracked in git.
- Individual memory files, named `<type>_<short-name>.md`. Types: `feedback`, `reference`, `user`, `project`. Not tracked in git.

## Inputs

None. Memory files are written by Biblio during sessions as relevant facts emerge from conversation.

## Outputs

None. This directory is a store, not a workflow.

## Steps

N/A. This is a store directory, not a workflow. See the "Project memory" rule in `AGENTS.md` [[AGENTS]] for the full read procedure, write rules, and four-step write procedure.

## Dependencies

- `AGENTS.md` [[AGENTS]] (root) - defines the session startup sequence and all rules governing when and how to read and write memory.

## Known Issues

- The old per-user Claude cache at `~/.claude/projects/<sanitized-cwd>/memory/` may still exist on machines where it was previously written to. New writes must land in this directory. If a conflict arises, this project-scoped memory takes precedence.

## Revision History

Earlier history archived to LOG.md on 2026-12-05.
- 2026-12-01 - Added the confirmed four-hour idle shutdown recurrence and its recovery implication to the Codex Biblio Tools memory.
- 2026-12-01 - Updated Codex Biblio Tools recovery memory after removal of the idle shutdown; it now distinguishes older server versions from new launches and records that this chat's closed transport still needs a fresh live check.
- 2026-12-01 - Added the eight-section review brief for the Biblio Tools idle-lifecycle repair, with the code paths, checks and known verification limit for Claude's cross-review round; the oldest Revision History entry was archived to LOG.md. Corrected an earlier entry to keep tracked metadata free of personal names.
- 2026-12-01 - Claude's first cross-review of the Biblio Tools idle-lifecycle repair created a review packet and restorable diff and patch in memory. The round returned three findings; the oldest Revision History entry was archived to LOG.md.
- 2026-12-01 - Claude R1 repairs updated the orphan-process cleanup guidance, the mcp 2 D1 decision log, Codex Biblio recovery memory and its MEMORY.md index line to reflect client-pipe cleanup and the removed idle timeout. The review packet records all three repairs, and the review brief includes the new checks and current results. The oldest Revision History entry was archived to LOG.md.
- 2026-12-01 - Claude R2 reviewed the Biblio Tools idle-lifecycle repair clean; the round wrote its capture and report in memory. The oldest Revision History entry was archived to LOG.md.
- 2026-12-01 - Recorded the restricted Codex shell cause of the live hook-query errors in the recovery memory and extended the Biblio Tools review brief to cover the isolated-home and pipe-cleanup repairs. Claude R3 raised a disabled-hook gap; the review packet records its repair, and the brief and recovery memory now describe enabled flags as well as approval hashes. One R4 reply omitted five changed files, so the brief now explicitly requires every path in files_reviewed; the repeated R4 was clean. The brief also records the Unicode and missing-trust warning fixes made after review. Claude R5 found a Windows temporary-home cleanup error path; the packet records its repair and the brief names the remaining locked-file limit. R6 reviewed that repair clean and wrote its capture in memory. The oldest Revision History entry was archived to LOG.md.
- 2026-12-01 - Added `crossreview_coverage_review_brief.md`, the eight-section brief for the Codex code review of the cross-review prompt fix (the six review-orchestration paths, `test_crossreview.py` as its check). The oldest Revision History entry was archived to LOG.md. On 2026-12-02, after Codex R1 came back clean, the cross-review prompt item moved from `backlog.md` to `backlog-completed-2026.md` at the user's instruction (Active 24 to 23, guard checked with a count-drop allowance of 1).
- 2026-12-02 - Added a dated personal reminder memory and indexed it at the top of `MEMORY.md`, at the user's request; it fires at session startup from a set date and is deleted once it's no longer needed.
- 2026-12-03 - Added `codex_doc_budget_review_brief.md`, the eight-section brief for the Codex code review of the raised Codex project-instruction budget (`.codex/config.toml`, `.codex/CONTEXT.md`). At the user's request `backlog.md` gained two items, real sub-agents for reviews and research into long-running autonomous agentic builds (Active 23 to 25, guard checked). The oldest Revision History entry was archived to LOG.md. Then `backlog.md` gained the web-research method revamp item (Active 25 to 26, guard checked), and work started on the AGENTS.md restructure: `agents_md_restructure_decision_log.md` and `agents_md_restructure_research_method.md` added and indexed in `MEMORY.md`, then the research's `agents_md_restructure_evidence_ledger.md` and `agents_md_restructure_research_report.md`, also indexed. The Codex cross-review round wrote `codex_doc_budget_review_packet.md`. Its two round-1 findings were repaired and moved to Addressed, the review brief gained the live controls' exact commands, replies and loaded-byte readback, and the restructure decision log gained D5 (supported AIs narrowed to Claude and Codex, Antigravity as a stub) and D6 (where the R1-1 fix lands), with its `MEMORY.md` line updated. The restructure's read-only impact sweep was saved as `agents_md_restructure_impact_sweep.md` and indexed.
- 2026-12-03 - For retiring the unsupported AIs (restructure decisions D5 to D9), `retire_ais_review_brief.md` was added: the eight-section brief for that change's Codex code review.
- 2026-12-04 - The `retire_ais` Codex review ran to a clean round 5. Its packet, `retire_ais_review_packet.md`, holds rounds 1 to 4's findings in Addressed, and the brief labels its session count as writer-measured. `backlog.md` gained a reviewer-checkable session count item (guard checked, Active 26 to 27), and the usage-limits memory records the move to Claude Max.
- 2026-12-04 - For the review-orchestration change before the restructure run (decisions D3 and D6), `review_angles_review_brief.md` was added: the eight-section brief for its Codex code review. The restructure decision log records D3 amended and built, D6 built and its open question closed, and the review-orchestration decision log gained a section on the same change. The oldest Revision History entry was archived to LOG.md.
- 2026-12-05 - The `review_angles` Codex review ran to a clean round 2. Its packet, `review_angles_review_packet.md`, holds round 1's one finding in Addressed, and the brief records the full-suite run that repaired it. The oldest Revision History entry was archived to LOG.md.
