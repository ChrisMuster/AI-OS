#!/usr/bin/env python3
"""
CLI entry point for the check-for-updates workflow.

Reports what the project depends on that has a newer version, or a problem:
Python packages (PyPI's JSON API), the project's requirements declarations
(pins, caps, missing, mismatch), Python itself, Node and the packages Volta
manages, the CLI tools in config/sources.yaml, the Docker images, and the MCP
server configs. It is read-only: it never updates anything.

Before running it, Biblio asks the user to open Docker Desktop by hand, check its
update menu and install any update, then passes the user's answer with
--docker-desktop (or "skipped" to leave Docker out this time). The flag is
required on every invocation.

A run where any check did not run is incomplete: it exits 2, does not write
.last-run, and logs "failed" naming the checks that did not run. A complete run
exits 0, writes .last-run and logs "completed".

Usage:
    python workflows/check-for-updates/scripts/run.py --docker-desktop "already current"
    python workflows/check-for-updates/scripts/run.py --docker-desktop skipped --dry-run
    python workflows/check-for-updates/scripts/run.py --docker-desktop skipped --json
    python workflows/check-for-updates/scripts/run.py --docker-desktop skipped --suggest-commands
    python workflows/check-for-updates/scripts/run.py --docker-desktop skipped --verbose
"""
import argparse
import contextlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).parent
_WORKFLOW_DIR = _SCRIPTS_DIR.parent                       # workflows/check-for-updates/
_PROJECT_ROOT = _WORKFLOW_DIR.parent.parent               # AI-OS/
_RUNTIME_SCRIPTS = _PROJECT_ROOT / "workflows" / "biblio-tools" / "scripts"

sys.path.insert(0, str(_RUNTIME_SCRIPTS))
sys.path.insert(0, str(_SCRIPTS_DIR))

_CONFIG_PATH = _WORKFLOW_DIR / "config" / "sources.yaml"
_LAST_RUN_PATH = _WORKFLOW_DIR / ".last-run"
_LOG_PATH = _WORKFLOW_DIR / "LOG.md"

_DOCKER_FLAG_MESSAGE = (
    "--docker-desktop is required: open Docker Desktop by hand, check its update menu "
    "and install any update, then pass your answer (for example --docker-desktop "
    "\"already current\"), or pass --docker-desktop skipped to leave Docker out.")


def _timestamp():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _append_log(action, note):
    line = f"[{_timestamp()}] | Actor: Biblio | Action: {action} | Note: {note}\n"
    with open(_LOG_PATH, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)


def _prepare_runtime():
    """Hand off to the canonical .venv so PyYAML and packaging are available."""
    from runtime import ensure_project_runtime  # noqa: E402
    ensure_project_runtime()


class ConfigUnreadable(Exception):
    """sources.yaml exists but cannot be read or parsed; the message says why."""


def _unique_key_loader():
    """A safe YAML loader that refuses a key given twice in one table.

    PyYAML keeps the last of two equal keys without a word, so a second
    ``cli_tools:`` block would silently replace the first. A ``<<`` merge key is
    left to YAML's own rules, where an explicit key may override a merged one.
    """
    import yaml  # noqa: E402

    class UniqueKeyLoader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            if isinstance(node, yaml.MappingNode):
                seen = set()
                for key_node, _value in node.value:
                    if key_node.tag == "tag:yaml.org,2002:merge":
                        continue
                    key = self.construct_object(key_node, deep=deep)
                    try:
                        duplicate = key in seen
                        seen.add(key)
                    except TypeError:  # an unhashable key is refused by YAML itself
                        continue
                    if duplicate:
                        raise yaml.constructor.ConstructorError(
                            None, None, f"found duplicate key {key!r}", key_node.start_mark)
            return super().construct_mapping(node, deep=deep)

    return UniqueKeyLoader


def _yaml_problem(exc):
    """A YAML error as one line with its position, never the file's full path."""
    problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    where = f" (line {mark.line + 1}, column {mark.column + 1})" if mark is not None else ""
    return f"{problem}{where}"


def _load_config():
    """Return sources.yaml's value as YAML gives it.

    A missing file raises FileNotFoundError (the run refuses, exit 1). A file that
    cannot be read or parsed raises ConfigUnreadable, which the run reports as a
    failed Config row. ``false``, ``[]`` or an empty file are returned as they
    are, for config_check to refuse, never as an empty table.
    """
    import yaml  # noqa: E402
    if not _CONFIG_PATH.is_file():
        raise FileNotFoundError(f"Config not found: {_CONFIG_PATH}")
    try:
        with open(_CONFIG_PATH, encoding="utf-8") as handle:
            text = handle.read()
    except UnicodeDecodeError as exc:
        raise ConfigUnreadable(
            f"sources.yaml could not be read as UTF-8 ({exc.reason} at byte {exc.start})") from exc
    except OSError as exc:
        raise ConfigUnreadable(
            f"sources.yaml could not be read ({type(exc).__name__}: "
            f"{exc.strerror or exc})") from exc
    try:
        return yaml.load(text, Loader=_unique_key_loader())  # noqa: S506 - a SafeLoader
    except yaml.YAMLError as exc:
        raise ConfigUnreadable(f"sources.yaml could not be parsed: {_yaml_problem(exc)}") from exc


def _git(argv):
    import checkers  # noqa: E402
    return checkers.run_command(["git", "-C", str(_PROJECT_ROOT)] + argv[1:], timeout=30)


def _read_project_file(path):
    with open(_PROJECT_ROOT / path, encoding="utf-8") as handle:
        text = handle.read()
    # pip accepts a byte-order mark at the start of a file, so it is dropped here.
    return text[1:] if text.startswith(chr(0xFEFF)) else text


def _merge(status_a, status_b):
    if status_a == "ok":
        return status_b
    if status_b == "ok":
        return status_a
    return f"{status_a}; {status_b}"


def _limits_unknown(git_error, decl_rows, dist_rows, requirement_rows=()):
    """Why some version limit could not be read, or None when all were.

    Any of these can hide a cap, so no Python package command is shown as safe.
    """
    parts = []
    if git_error:
        parts.append("the requirements files could not be listed")
    if any(r["change"] in ("lookup failed", "invalid") for r in decl_rows):
        parts.append("a requirements file or line could not be read (see Declarations)")
    if dist_rows:
        parts.append("an installed package could not be read")
    if requirement_rows:
        parts.append("an installed package's requirement could not be parsed "
                     "(see Python packages)")
    return "; ".join(parts) or None


def run_checks(config, docker_answer, config_error=None):
    """Run every version check. Returns (results, source_status keyed by section).

    The config is shape-checked first (config_check): a part that cannot be read
    is a failed Config row and is skipped, so the run is incomplete, never crashed.
    *config_error* says why sources.yaml could not be read at all, in which case
    nothing it configures runs.
    """
    import checkers  # noqa: E402
    import config_check  # noqa: E402
    import docker_check  # noqa: E402
    import mcp_configs  # noqa: E402
    import pypackages  # noqa: E402
    import requirements_scan  # noqa: E402
    import toolchain  # noqa: E402

    results, status = [], {}
    config, config_rows, broken = config_check.validate(config, error=config_error)
    if config_rows:
        results.extend(config_rows)
        status["Config"] = f"{len(config_rows)} problem(s) in sources.yaml"

    if "python_deps" not in broken and config.get("python_deps", {}).get("enabled", True):
        dist_errors = []
        installed = pypackages.installed_distributions(dist_errors)
        dist_rows = [pypackages.unreadable_row(name, note) for name, note in dist_errors]
        files, error = requirements_scan.find_requirement_files(_git)
        # git lists a tracked file deleted from the working tree, and a -r or -c line
        # can name a file that is missing, so a file can be unreadable; it becomes a
        # failed row and the other checks still run.
        decls, constraint_decls, unread_rows, other_index = requirements_scan.collect(
            files, _read_project_file)
        decl_rows, active = requirements_scan.check_declarations(decls, installed)
        constraint_rows, constrained = requirements_scan.check_constraints(
            constraint_decls, installed)
        declared = set(active)  # before constraints join: a constraint installs nothing
        for canon, entries in constrained.items():
            active.setdefault(canon, []).extend(entries)
        decl_rows = unread_rows + decl_rows + constraint_rows
        requirement_rows = []  # installed requirements that do not parse
        limits = requirements_scan.parent_limits(
            installed, requirements_scan.requested_extras(active), problems=requirement_rows)
        unknown = _limits_unknown(error, decl_rows, dist_rows, requirement_rows)
        if unread_rows:
            error = _merge(error or "ok", f"{len(unread_rows)} requirements file(s) or reference(s) unreadable")
        # pip's environment variables and config files point every install at an
        # index too; if they cannot be read, no package is shown as a PyPI update.
        pip_index, pip_error = pypackages.index_settings(os.environ, checkers.run_command)
        if pip_error:
            decl_rows.insert(0, requirements_scan.failed_row("pip settings", pip_error))
            error = _merge(error or "ok", "pip settings unreadable")
            pip_index = pip_index + ["pip config, which could not be read"]
        pypi = pypackages.fetch_pypi([d["name"] for d in installed.values()])
        pkg_rows, held_rows, pkg_status = pypackages.check_packages(
            installed, active, pypi, limits, other_index=other_index, pip_index=pip_index,
            extras=requirements_scan.command_extras(installed, active), declared=declared)
        if unknown:
            # A limit that could not be read may cap a package below its update.
            pypackages.withhold_commands(pkg_rows, unknown)
        if dist_rows:
            pkg_status = _merge(pkg_status, f"{len(dist_rows)} installed package(s) unreadable")
        results.extend(dist_rows + requirement_rows + pkg_rows + decl_rows + held_rows)
        status["Python packages"] = pkg_status
        status["Declarations"] = error or "ok"

    rows, py_status = toolchain.check_python()
    results.extend(rows)
    status["Python"] = py_status

    cli_specs = config.get("cli_tools", [])
    npm_ids = [((s.get("latest") or {}).get("id")) for s in cli_specs
               if (s.get("latest") or {}).get("source") == "npm"]
    volta_rows, volta_status, runtime_note = toolchain.check_volta(skip_ids=npm_ids)
    node_rows, node_status = toolchain.check_node(extra_note=runtime_note)
    results.extend(node_rows + volta_rows)
    status["Node and Volta"] = _merge(node_status, volta_status)

    cli_status = "ok"
    for spec in cli_specs:
        row, source, error = checkers.check_cli_tool(spec)
        results.append(row)
        if error:
            cli_status = _merge(cli_status, f"{source}: {error}")
        elif row["change"] == "lookup failed":
            cli_status = _merge(cli_status, f"{row['name']}: {row['note']}")
    status["CLI tools"] = cli_status

    if "docker" in broken:
        status["Docker"] = "not run: its settings in sources.yaml could not be read"
    else:
        rows, docker_status = docker_check.check_docker(docker_answer, config.get("docker"))
        results.extend(rows)
        status["Docker"] = docker_status

    rows, mcp_status = mcp_configs.check_mcp_configs(_PROJECT_ROOT)
    results.extend(rows)
    status["MCP configs"] = mcp_status
    return results, status


def _run_landscape(config, json_mode):
    """Run the advisory landscape watch. In JSON mode its prints go to stderr."""
    import landscape as landscape_mod  # noqa: E402
    if json_mode:
        with contextlib.redirect_stdout(sys.stderr):
            return landscape_mod.check_landscape(config)
    return landscape_mod.check_landscape(config)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Check what the project depends on for newer versions and problems.",
    )
    parser.add_argument(
        "--docker-desktop", metavar="ANSWER",
        help="Required. Your answer after checking Docker Desktop's update menu by hand "
             "(free text), or 'skipped' to leave Docker out of this run.")
    parser.add_argument("--json", action="store_true", help="Emit the report as JSON.")
    parser.add_argument(
        "--suggest-commands", action="store_true",
        help="Print the upgrade command for each update (does not run them).")
    parser.add_argument(
        "--verbose", action="store_true",
        help="Also list the Python packages that are up to date.")
    parser.add_argument(
        "--landscape", action="store_true",
        help="Also run the advisory AI-tool landscape watch via web research (slower).")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Produce the report without recording the run (no last-run timestamp, no log).")
    args = parser.parse_args(argv)

    answer = (args.docker_desktop or "").strip()
    if not answer:
        print(_DOCKER_FLAG_MESSAGE, file=sys.stderr)
        return 1

    _prepare_runtime()
    import report as report_mod  # noqa: E402

    config_error = None
    try:
        config = _load_config()
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ConfigUnreadable as exc:
        config, config_error = None, str(exc)

    if not args.dry_run:
        _append_log("started", f"Began update check. Docker Desktop: {answer}.")

    results, source_status = run_checks(config, answer, config_error=config_error)

    landscape_findings, landscape_status = None, None
    if args.landscape and config_error:
        landscape_findings, landscape_status = [], f"config unreadable: {config_error}"
    elif args.landscape:
        landscape_findings, landscape_status = _run_landscape(config, args.json)

    failed = report_mod.failed_sources(results, source_status)
    complete = not failed
    timestamp = _timestamp()
    notice_stream = sys.stderr if args.json else sys.stdout
    if args.json:
        payload = {"generated": timestamp, "results": results, "source_status": source_status,
                   "failed_sources": failed, "complete": complete, "dry_run": args.dry_run,
                   "updates": report_mod.count_updates(results),
                   "problems": report_mod.count_problems(results)}
        if args.landscape:
            payload["landscape"] = {"status": landscape_status, "findings": landscape_findings}
        print(json.dumps(payload, indent=2))
    else:
        report_text = report_mod.build_report(
            results, source_status, timestamp,
            suggest_commands=args.suggest_commands, verbose=args.verbose)
        if args.landscape:
            report_text += "\n\n" + report_mod.build_landscape_report(
                landscape_findings, landscape_status)
        print(report_text)

    if args.dry_run:
        print(f"\n[DRY RUN] Run not recorded (no last-run timestamp written, no log entry). "
              f"Docker Desktop: {answer}.", file=notice_stream)
    elif complete:
        with open(_LAST_RUN_PATH, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(timestamp + "\n")
        _append_log("completed",
                    f"Update check complete. {report_mod.count_updates(results)} update(s) "
                    f"available, {report_mod.count_problems(results)} problem(s) found.")
    else:
        _append_log("failed",
                    f"Update check incomplete; .last-run not written. Checks that did not "
                    f"run: {'; '.join(failed)}. {report_mod.count_updates(results)} update(s) "
                    f"available, {report_mod.count_problems(results)} problem(s) found.")
    return 0 if complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
