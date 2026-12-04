# Check For Updates - Config

**Last modified:** 2026-12-04

## Purpose
Holds the single source of truth for what the workflow inspects. Adding a CLI tool or a landscape-watch product is a config entry here, not new code.

## Contents
- sources.yaml - `workflows/check-for-updates/config/sources.yaml` [[workflows/check-for-updates/config/CONTEXT]] - The staleness threshold, the Python-deps toggle, the list of CLI tools (command, `required`, version flag, version regex, optional `upgrade` command and `absent_note`, and the "latest" source: npm, or GitHub with an optional `tag_regex`), the `docker` block (base image and checks-image repository names), and the `landscape` block (enabled toggle, signal keywords, and the watch list of products with query and optional aliases).

## Inputs
None. This is a static configuration file, edited by hand.

## Outputs
None. It is read by the workflow scripts; it produces nothing itself.

## Steps
N/A. Configuration directory, not a workflow.

## Dependencies
- `workflows/check-for-updates/scripts/` [[workflows/check-for-updates/scripts/CONTEXT]] - reads this file at runtime via PyYAML, after `config_check.py` has checked its shape against the keys and types it lists.
- The Docker image names must match what `workflows/review-orchestration/` [[workflows/review-orchestration/CONTEXT]] builds and pulls (`python:3.14-slim`, `bookdragon-checks`).

## Known Issues
- npm package ids, GitHub repositories and command names can drift as vendors rename or restructure their tools; this file must be updated by hand when that happens.
- Git's `version_regex` and `tag_regex` both keep Git for Windows' `.windows.N` build, which `checkers.classify_tool` compares; a regex that drops it again would hide a newer build of the same Git release.
- The Docker image names are copied here rather than read from review-orchestration's code, so a change of base image there needs the same change here. Since 2026-11-29 `tests/test_docker.py` [[workflows/check-for-updates/tests/CONTEXT]] fails when the base image here differs from review-orchestration's `container.BASE_IMAGE`, so a missed change is caught rather than drifting.
- Every key here must be one `scripts/config_check.py` knows, with the type it expects; a misspelt or new key is reported as unknown and fails the run. An empty file fails the run too, as does a YAML syntax mistake, bytes that are not UTF-8, or a key given twice in the same table (YAML would otherwise keep only the last, so a second `cli_tools:` block would silently replace the first). So does a key written with no value: to use a default, remove the line, and to check no CLI tools, write `cli_tools: []`. The `landscape` block is the exception: the version run ignores it, and a mistake there shows only as the landscape status under `--landscape`. Adding a new setting therefore means adding it to that file's schema in the same change. A tool needs `name`, `command` and `latest` (with `source` npm or github, and `id`).

## Revision History
- 2026-06-26 - Initial creation. Staleness threshold, Python-deps toggle, and three AI CLI tools (Claude Code, Codex CLI, Gemini CLI / Antigravity).
- 2026-06-27 - Added the `landscape` block for Phase 2: enabled toggle, signal keywords, and a 9-product watch list (the supported AIs).
- 2026-11-26 - CLI tools are now Claude Code (optional, with a note on the VS Code extension's copy), Codex CLI (required, upgraded through Volta), Git (required; `git-for-windows/git` with a tag regex) and gh (optional); the Gemini entry is removed, while the landscape watch keeps watching Gemini/Antigravity. New `required`, `upgrade`, `absent_note` and `tag_regex` keys, and a `docker` block naming the base and checks images.
- 2026-11-27 - From Codex code review round R11 (R11-2): Git's version and tag regexes now keep the `.windows.N` build, so a newer Git for Windows build of the same release is reported.
- 2026-11-27 - The file is now shape-checked by `scripts/config_check.py` before any check runs; Dependencies and Known Issues note that a new key must be added to its schema. The file itself is unchanged and passes clean.
- 2026-11-27 - From Codex code review round R17: Known Issues notes that an empty file fails the run and that a mistake in the `landscape` block affects only the landscape status. The file itself is unchanged.
- 2026-11-28 - From Codex code review round R18: Known Issues notes that a YAML syntax mistake, non-UTF-8 bytes or a repeated key fail the run. The file itself is unchanged and loads clean through the stricter loader. Then from round R21: Known Issues notes that a key written with no value fails the run; the file has none.
- 2026-11-29 - The Python 3.14 move: `docker.base_image` is `python:3.14-slim`, matching review-orchestration's new base image. Known Issues notes the test that now ties the two together.
- 2026-12-03 - The landscape watch list follows the project's supported AIs (Claude and Codex, plus the Antigravity stub): Cursor, Windsurf/Devin, GitHub Copilot, Cline and Aider were removed, and the Gemini CLI / Antigravity entry became Antigravity with Gemini CLI as its alias.
- 2026-12-04 - After Codex review R4-1, Antigravity's Gemini CLI alias is removed: the landscape scan counts every alias mention as a signal, so an article that merely named Antigravity's predecessor raised a false Antigravity alert. A comment in `sources.yaml` says why.
