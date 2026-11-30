# Web Research (Workflow)

**Last modified:** 2026-11-29

## Purpose
User-facing CLI workflow for researching a topic and saving a research package ready for Biblio to turn into a report. Thin wrapper around the shared `skills/web-research/` [[skills/web-research/CONTEXT]] engine — all source logic lives in the skill; this workflow provides the command-line interface, output management, and report brief.

## Contents
- SETUP.md — `workflows/web-research/SETUP.md` [[workflows/web-research/SETUP]] — Step-by-step guide to prerequisites, free-tier sources, API key acquisition, configuration via .env, and verification.
- scripts/run.py — `workflows/web-research/scripts/run.py` [[workflows/web-research/scripts/CONTEXT]] — CLI entry point. Parses flags, calls the skill, saves the research package to outputs/, and prints the report brief for Biblio.
- config/sources.yaml — `workflows/web-research/config/sources.yaml` [[workflows/web-research/config/CONTEXT]] — Default source priority order and per-source settings for this workflow.
- outputs/ — `workflows/web-research/outputs/` [[workflows/web-research/outputs/CONTEXT]] — Where research packages (JSON) and reports (Markdown) are saved. Research packages include a `paywalled_urls` field listing any subscribed-domain URLs that could not be read.

## Inputs
All inputs are passed as CLI flags. Only `--topic` is required; everything else has sensible defaults.

**Research flags:**
- `--topic` (required) — Research question or subject.
- `--sources` (default 8) — Max number of sources.
- `--include` — Comma-separated source names to query.
- `--exclude` — Comma-separated source names to skip.
- `--rss-category` — RSS category from skills/web-research/config/rss_feeds.yaml.
- `--urls` — Comma-separated URLs for the direct scraper.

**Output flags:**
- `--type` (default: article) — Content type: social-post, blog-post, article, briefing, newsletter, summary.
- `--words` (default: 1000) — Target word count.
- `--tone` (default: informational) — formal, conversational, journalistic, academic, casual.
- `--audience` (default: general) — general, technical, executive, academic.
- `--style` (default: informational) — informational, analytical, comparative, summary.

**Quality flags:**
- `--citations` (default: inline) — inline, endnotes, none.
- `--confidence-markers` — Include confidence markers on claims.
- `--virality` — Optimise for engagement and shareability.

**Image prompt flags:**
- `--image-prompt` — After the report brief, include an image prompt brief for Biblio to apply the image-prompt skill.
- `--platform` (default: linkedin) — Target platform for the image: linkedin, twitter, instagram-square, instagram-portrait, blog.

**Other:**
- `--output` — Custom output filename.
- `--dry-run` — Preview without making changes.
- `SUBSCRIBED_DOMAINS` (.env) — Comma-separated domains the user subscribes to; paywalled content from these sites is flagged rather than discarded.

## Outputs
- `outputs/research-[slug]-[date].json` — Research package with sources, tiers, and corroboration data.
- `outputs/report-[slug]-[date].md` — Final report written by Biblio from the research package (produced in the Biblio step, not the script step).

## Steps
1. Run the script: `python workflows/web-research/scripts/run.py --topic "..." [flags]`
2. Script queries all active sources and saves the research package to `outputs/`.
3. Script prints a report brief summarising what was found and what Biblio needs to write.
4. Ask Biblio to read the research package and write the report to `outputs/`.
5. Append LOG.md with a completion or failure entry.

## Dependencies
- `skills/web-research/` [[skills/web-research/CONTEXT]] — Core research engine; all source adapters and compile logic.
- Root `requirements.txt` — Installs the skill's workflow-specific manifest through the canonical setup command.
- `workflows/biblio-tools/scripts/runtime.py` [[workflows/biblio-tools/scripts/CONTEXT]] — Automatically runs the workflow inside the canonical project `.venv`.
- `skills/web-research/config/rss_feeds.yaml` [[skills/web-research/config/CONTEXT]] — RSS feed list used by the rss source.
- `skills/image-prompt/` [[skills/image-prompt/CONTEXT]] — Image prompt skill; invoked when `--image-prompt` flag is passed.
- Python 3.14+ on the host machine (project minimum; see `REQUIREMENTS.md`).

## Known Issues
- Some sources (Semantic Scholar, Stack Exchange) have rate limits on unauthenticated requests. Exclude them if you hit 429 errors.
- The report step requires Biblio — there is no automated report generation in Step 1. This will be optional in a later step via the Claude API.
- outputs/ is not version-controlled; reports are local-only unless manually committed.

## Revision History
- 2026-05-29 — Initial creation. Step 1: free sources, CLI wrapper, research package output. Report step is Biblio-driven.
- 2026-05-29 — Added --image-prompt and --platform flags to run.py. Image prompt brief appended to Biblio brief when flag is present. Dependency on skills/image-prompt/ added.
- 2026-06-05 — Added SETUP.md: full setup guide covering free-tier sources, API key acquisition for Tavily, Brave Search, and The Guardian, .env configuration, and verification.
- 2026-06-05 — Added --check flag to scripts/run.py: static pre-flight check covering Python version, required packages, .env presence, and API key status. No network calls or credits used.
- 2026-06-06 — Added subscription sites / paywalled content support. SUBSCRIBED_DOMAINS added to .env; scraper detects paywalled responses from subscribed domains and flags them; run.py surfaces flagged URLs in the summary and Biblio brief; --check shows configured domains. SETUP.md updated with configuration guide.
- 2026-06-11 — Standardised execution on Book Dragon's canonical `.venv`; direct workflow commands now work consistently across AI clients.
- 2026-06-11 — Updated run logging to record started and completed or failed entries for every research execution.
- 2026-06-12 — Corrected the static pre-flight check to inspect the canonical project runtime when it exists.
- 2026-09-23 - Python floor raised from 3.9 to 3.13: the Dependencies line and `SETUP.md` now say 3.13+, and `scripts/run.py`'s `--check` gate requires 3.13.
- 2026-09-23 - Removed the `--readability-check` flag from the Quality flags list, following its removal from `scripts/run.py`. It was a stub: nothing ever scored readability, so the flag only recorded itself in the package metadata. The unused `textstat` dependency went with it.
- 2026-11-29 - Python floor raised from 3.13 to 3.14 (the Python 3.14 move): the Dependencies line and `SETUP.md` now say 3.14, and `scripts/run.py`'s `--check` gate requires 3.14.
