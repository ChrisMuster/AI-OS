# Check For Updates - Tests

**Last modified:** 2026-11-28

## Purpose
The unittest suite for the check-for-updates workflow. Covers the change table, every checker, the registry resolvers, version rules, the entry point's exit codes and logging, the landscape watch, and report formatting, all without touching the network, the `.venv`'s real packages, or any real tool (subprocess, HTTP, PATH lookups and the web-research call are injected, and config files are written to a temporary folder).

## Contents
- run_tests.py - `workflows/check-for-updates/tests/run_tests.py` [[workflows/check-for-updates/tests/CONTEXT]] - Single entry point that discovers and runs every `test_*.py`; exits non-zero on failure.
- rowlog.py - shared record of every result row the tests build, read by the change-table test. Not a test module itself.
- test_versions.py - semver parse and change classification.
- test_config_check.py - the `sources.yaml` shape check: the real config passes clean, an empty or non-table file and each wrong shape, unknown key, key with no value and missing or blank required key is reported, and a bad landscape section is reported by its own check but never by `validate`.
- test_registries.py - the npm/GitHub resolvers, their failure handling (including a blank or missing version), and the Git for Windows tag regex.
- test_checkers.py - the CLI-tool checker: a `.cmd` shim run by its full path, required and optional tools, lookup failures, an unusable `version_regex`, Git for Windows builds (using the real Git entry in `sources.yaml`), upgrade commands.
- test_pypackages.py - Python packages and declarations: lookup failure, missing, mismatch, invalid, include lines, two files, canonical names, markers, extras, holds and caps, installed packages' limits, the PyMuPDF trio, releases whose `requires_python` excludes the running Python, a pre-release latest hiding a stable update, direct URL declarations, files named by `-r` and `-c` (read through `collect`, with constraints capping the update, and a reference that names no file failing), lines pip accepts (continuations, hashes, comments, path and file lines), packages PyPI did not supply (including one no file declares under another index), an index option covering its whole pip run, pip's own index settings, limits that cannot be read (a marker that cannot be evaluated, an installed package's metadata, name, install record or requirement), odd release file lists, and the Python version rules.
- test_toolchain.py - Python itself (newest with a Windows installer, unreadable output) and Node and Volta.
- test_docker.py - engine down, digest match and mismatch, an unusable Docker Hub digest, stale checks images, the Docker Desktop row, and the `skipped` keyword running nothing.
- test_mcp_configs.py - broken entry files and commands, remote servers, relative paths resolved against `cwd`, a project path, or not at all, a `cwd` that exists, is missing or cannot be resolved, and configs of the wrong shape.
- test_run.py - the entry point: JSON-only stdout, the landscape's prints on stderr, incomplete runs (exit 2, no `.last-run`, a `failed` entry, including a null Docker Hub digest through the real Docker check, a list of MCP servers or a numeric argument through the real MCP check, and a blank GitHub tag through the real CLI check), a direct URL declaration getting no PyPI command and a constraints file holding an update or, missing or not named, making the run incomplete, a dependency under another index getting no command, both through the real package check, a malformed `version_regex` through the real CLI check, a file with a byte-order mark, an index option in a parent file covering an included one, pip settings withholding every command (and, unreadable, making the run incomplete), the command naming the extras wanted of a package, every way a version limit can go unread withholding every command (with a readable file giving it back), mis-shaped configs, an empty or falsy file, and a file that cannot be parsed or read or that repeats a key, through the real loader (exit 2, a report and a log entry), a bad landscape section staying advisory with or without `--landscape`, the required `--docker-desktop` answer, and landscape staying advisory.
- test_report.py - section order, hidden up-to-date packages, commands, closing lines and failed sources.
- test_landscape.py - the landscape scan and config handling (with an injected research function), plus the advisory landscape report section.
- test_zz_change_table.py - runs last: every recorded row's `change` is in the change table, every value is produced somewhere, and the report's counts follow the kinds. Run alone, it first runs the other modules quietly so its record is never empty, and fails with their failures if any of them failed.

## Inputs
- The workflow's scripts, imported by adding `workflows/check-for-updates/scripts` [[workflows/check-for-updates/scripts/CONTEXT]] to `sys.path`.
- `packaging`, from the `.venv` (the close-out verifier runs suites under the `.venv`).

## Outputs
- Test results on stdout; a non-zero exit code on any failure. `test_run.py` and `test_mcp_configs.py` write only inside temporary folders they remove.

## Steps
1. Run the suite: `python workflows/check-for-updates/tests/run_tests.py`.
2. Fix any failure and re-run until green.

## Dependencies
- `workflows/check-for-updates/scripts/` [[workflows/check-for-updates/scripts/CONTEXT]] - the code under test.
- The Python standard library `unittest` and `unittest.mock`; no third-party test runner.

## Known Issues
- Tests inject the network, subprocess and PATH layers, so they validate logic and wiring, not live responses. The live path is exercised by running the workflow itself.
- The change-table test depends on discovery order (`test_zz` sorts last) to see the other modules' rows in a full run; it covers itself when run alone.

## Revision History
Earlier history archived to LOG.md on 2026-11-28.
- 2026-06-27 - Renamed test_sources.py to test_registries.py (tracks the sources.py to registries.py rename) and added test_landscape.py for Phase 2. Suite grown to 36 tests.
- 2026-11-26 - Added test_pypackages.py, test_toolchain.py, test_docker.py, test_mcp_configs.py, test_run.py, test_zz_change_table.py and the rowlog.py helper for the widened workflow; test_checkers.py, test_registries.py and test_report.py rewritten or extended for the new rules; test_pypackages.py's cap test asserts the reworded held-back note ("is newer but excluded by"). Suite grown to 94 tests.
- 2026-11-26 - From Codex code review round R9: tests for the `.venv` upgrade command (test_pypackages.py), Docker inspect and platform-query failures (test_docker.py), an unreadable tracked requirements file and an unlisted change value through `run.main` (test_run.py). Suite grown to 101 tests.
- 2026-11-26 - Tests for a CLI version command exiting non-zero (test_checkers.py), an incomplete PyPI reply (test_pypackages.py) and a failed or timed-out engine query (test_docker.py, whose engine-down fake now uses the real Docker 29 message). Suite grown to 104 tests.
- 2026-11-27 - From Codex code review round R10: TestRequiresPython in test_pypackages.py (the `pypi` helper now carries `requires_python` and `run_check` fixes the Python version), an unusable Docker Hub digest in test_docker.py, and TestNullHubDigest through `run.main` in test_run.py. Suite grown to 112 tests.
- 2026-11-27 - From Codex code review round R11: the latest release's files disagreeing with the package-level field (test_pypackages.py), Git for Windows builds read through the real config (test_checkers.py), wrong-shaped MCP configs (test_mcp_configs.py), and TestMalformedMcpConfig through `run.main` (test_run.py). Suite grown to 116 tests.
- 2026-11-27 - From Codex code review round R12: a latest release with no installable files (test_pypackages.py) and MCP working directories that exist, are missing, or cannot be resolved (test_mcp_configs.py). Suite grown to 118 tests.
- 2026-11-27 - From Codex code review round R13: non-string MCP arguments (test_mcp_configs.py, and through `run.main` in test_run.py), blank or missing registry versions (TestEmptyVersion in test_registries.py), and TestEmptyRegistryVersion through `run.main` (test_run.py). Suite grown to 120 tests.
- 2026-11-27 - From Codex code review round R14: TestHalfWrittenCliConfig through `run.main` (test_run.py); servers with nothing to launch and TypeScript entry files (test_mcp_configs.py); test_zz_change_table.py, run alone, now fails when the modules it runs fail. Suite grown to 123 tests.
- 2026-11-27 - From Codex code review round R15: TestPrereleaseLatest and TestDirectUrlDeclaration (test_pypackages.py), and TestDirectUrlRun through `run.main` (test_run.py). Suite grown to 131 tests.
- 2026-11-27 - From Codex code review round R16: TestReferencedFiles in test_pypackages.py; an unusable `version_regex` in test_checkers.py and through `run.main` in TestHalfWrittenCliConfig; TestDirectUrlRun renamed TestRequirementsThroughRun and given a constraints file case (test_run.py). Suite grown to 140 tests.
- 2026-11-27 - From a sweep of every input and pip rule after R16: new test_config_check.py; TestPipLineForms, TestNotFromPyPI and TestOddReleaseFiles in test_pypackages.py; TestConfigThroughRun and a byte-order-mark case in TestRequirementsThroughRun (test_run.py). Suite grown to 153 tests.
- 2026-11-27 - From Codex code review round R17: empty, falsy and landscape cases in test_config_check.py; whole-run index options and TestPipIndexSettings in test_pypackages.py (the per-file index test now asserts the option's value is never shown); in test_run.py the harness replaces pip's settings, TestConfigThroughRun loads real files through the real loader and covers the landscape section without `--landscape`, and TestRequirementsThroughRun gains the index and pip-settings cases. Suite grown to 164 tests.
- 2026-11-28 - From Codex code review round R18: TestUnreadableLimits and TestInstalledDistributions (with a FakeDist stand-in) in test_pypackages.py; in test_run.py, TestRequirementsThroughRun gains the unread-limit cases (its `run_with` can fail git's listing or an installed package), TestConfigThroughRun gains parse, read, duplicate-key and merge-key cases through the real loader, and the patched `installed_distributions` and `run_checks` take the new arguments. Then from round R19: an empty or blank install record, a package with no name and an installed requirement that does not parse (test_pypackages.py), and TestRequirementsThroughRun's limit-that-cannot-be-judged cases (its `run_with` takes its own installed packages). Then from round R20: TestRequirementsThroughRun checks that the command names declared extras and extras an installed package requires. Then from round R21: a key with no value in every section (test_config_check.py, replacing the test that read it as absent) and through the real loader and `run.main` (test_run.py). Then from round R22: a `-r` or `-c` that names no file in every spelling, and a package no file declares under another index (test_pypackages.py, whose `run_files` passes `declared` as run.py does), both also through `run.main` (test_run.py). Suite grown to 180 tests.
