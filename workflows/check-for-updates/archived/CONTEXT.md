# Check For Updates - Archived

**Last modified:** 2026-11-28

## Purpose
Holds design-time plan documents from the check-for-updates workflow's development. These are personal, design-time working artifacts: they capture session- and setup-specific context, so they are gitignored and local-only (see the design-time-document rule in `AGENTS.md` [[AGENTS]]). The durable, generic conclusions live in the tracked `CONTEXT.md` files, not here.

## Contents
Plan documents, named `*-PLAN.md`. Individual files are not listed here - they are personal, gitignored, local-only content. The filesystem is the authoritative source of what exists in this directory.

## Inputs
None. This is a local reference archive, not a runnable workflow.

## Outputs
None.

## Steps
N/A. This is an archive container, not a workflow.

## Dependencies
- `workflows/check-for-updates/` [[workflows/check-for-updates/CONTEXT]] - The workflow these documents relate to.

## Known Issues
- The archived documents describe the work as it was planned; they contain planning-phase language by nature and are not maintained. Treat the tracked `workflows/check-for-updates/CONTEXT.md` [[workflows/check-for-updates/CONTEXT]] as the current truth; the documents here are historical and local-only.

## Revision History
- 2026-11-28 - Created to hold the check-for-updates plan, archived from the project root after the backlog item was completed (see [[backlog-completed-2026]]), per the "archive plans on completion" rule.
