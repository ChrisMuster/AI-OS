"""MCP server configs: does each server's command and entry file still exist?

An upgrade moved chrome-devtools-mcp's entry file on 2026-11-24 and its config
kept pointing at the old path. This reads the project's ``.mcp.json``, the
user's ``~/.claude.json`` (top-level servers and each project's) and
``~/.codex/config.toml``, and checks each server's command and file arguments.
A relative path is resolved only where the starting folder is fixed; where it
depends on where a session opens, it is reported as not checked, never broken.
Paths appear in the terminal report only.
"""
import json
import os
import shutil
import tomllib
from pathlib import Path

CATEGORY = "MCP configs"
_FILE_EXTS = (".js", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".py")
_RELATIVE_STARTS = ("./", "../", ".\\", "..\\")
_NO_BASE = "starting folder depends on where the session opens"


def _path_like(arg):
    """True for an argument that names a file: a script extension, an absolute
    path, or an explicit relative path. Package specs such as
    ``@playwright/mcp@latest`` and options are not files."""
    if not isinstance(arg, str) or not arg or arg.startswith("-"):
        return False
    if "://" in arg or "${" in arg or arg.startswith("@"):
        return False
    return (arg.lower().endswith(_FILE_EXTS) or os.path.isabs(arg)
            or arg.startswith(_RELATIVE_STARTS))


def _check_path(text, base):
    """Return "ok", "missing" or "no base" for one path."""
    if os.path.isabs(text):
        return "ok" if Path(text).exists() else "missing"
    if base is None:
        return "no base"
    return "ok" if (Path(base) / text).exists() else "missing"


def _failed_row(name, note):
    return {"category": CATEGORY, "name": name, "installed": None, "latest": None,
            "change": "lookup failed", "note": note}


def _kind(value):
    return type(value).__name__


def check_server(name, cfg, label, default_base, which=shutil.which):
    """Return one row for one server definition.

    A definition that is not a table, or whose command, args or cwd has the
    wrong type, is a ``lookup failed`` row rather than an exception or a guess.
    """
    row = {"category": CATEGORY, "name": f"{name} ({label})", "installed": None,
           "latest": None, "change": "up to date", "note": "command and files found"}
    if not isinstance(cfg, dict):
        return _failed_row(row["name"], f"server entry is a {_kind(cfg)}, not a table")
    for key, types in (("command", (str,)), ("args", (list,)), ("cwd", (str,))):
        if cfg.get(key) is not None and not isinstance(cfg[key], types):
            return _failed_row(row["name"], f"{key} is a {_kind(cfg[key])}")
    for index, arg in enumerate(cfg.get("args") or [], start=1):
        if not isinstance(arg, str):
            return _failed_row(row["name"], f"args item {index} is a {_kind(arg)}")
    command = (cfg.get("command") or "").strip()
    if not command:
        url = cfg.get("url")
        if isinstance(url, str) and url.strip():
            row.update(change="not checked", note="remote")
        else:
            # Nothing to start and nowhere to connect: the server cannot run.
            row.update(change="broken", note="no command or url")
        return row
    base = default_base
    missing, unresolved = [], []
    if cfg.get("cwd"):
        cwd = Path(cfg["cwd"])
        if cwd.is_absolute():
            base = cwd
        elif default_base is not None:
            base = Path(default_base) / cwd
        else:
            # A relative cwd with no fixed starting folder resolves wherever the
            # session opens: it and the relative paths under it cannot be judged,
            # though a missing command on PATH still can.
            base = None
            unresolved.append(cfg["cwd"])
        if base is not None and not base.is_dir():
            row.update(change="broken", note=f"working directory not found: {cfg['cwd']}")
            return row
    if os.path.isabs(command) or "/" in command or "\\" in command:
        state = _check_path(command, base)
    else:
        state = "ok" if which(command) else "missing"
    if state == "missing":
        missing.append(command)
    elif state == "no base":
        unresolved.append(command)
    for arg in cfg.get("args") or []:
        if not _path_like(arg):
            continue
        state = _check_path(arg, base)
        if state == "missing":
            missing.append(arg)
        elif state == "no base":
            unresolved.append(arg)
    if missing:
        row.update(change="broken", note=f"not found: {', '.join(missing)}")
    elif unresolved:
        row.update(change="not checked", note=_NO_BASE)
    return row


def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _read_toml(path):
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def _servers(container, key, where, failed_rows):
    """The (name, cfg) pairs under *container*[*key*], checking the shapes.

    A missing or null collection has no servers. Any other value that is not a
    table (a list, a string, a number) adds a ``lookup failed`` row naming
    *where*, so a mistyped config is never read as having no servers.
    """
    if not isinstance(container, dict):
        failed_rows.append(_failed_row(where, f"expected a table, found a {_kind(container)}"))
        return []
    servers = container.get(key)
    if servers is None:
        return []
    if not isinstance(servers, dict):
        failed_rows.append(_failed_row(
            where, f"{key} is a {_kind(servers)}, not a table of servers"))
        return []
    return [(name, {} if cfg is None else cfg) for name, cfg in servers.items()]


def check_mcp_configs(project_root, home=None, which=shutil.which):
    """Return (rows, status) for every MCP server config found."""
    home = Path(home) if home else Path.home()
    project_root = Path(project_root)
    rows = []
    sources = [(project_root / ".mcp.json", ".mcp.json", _read_json),
               (home / ".claude.json", "~/.claude.json", _read_json),
               (home / ".codex" / "config.toml", "~/.codex/config.toml", _read_toml)]
    for path, label, reader in sources:
        if not path.is_file():
            continue
        try:
            data = reader(path)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
            rows.append(_failed_row(label, f"could not be read ({type(exc).__name__})"))
            continue
        shape_rows = []
        if label == ".mcp.json":
            for name, cfg in _servers(data, "mcpServers", label, shape_rows):
                rows.append(check_server(name, cfg, label, project_root, which))
        elif label == "~/.claude.json":
            for name, cfg in _servers(data, "mcpServers", label, shape_rows):
                rows.append(check_server(name, cfg, label, None, which))
            projects = data.get("projects") if isinstance(data, dict) else None
            if projects is not None and not isinstance(projects, dict):
                shape_rows.append(_failed_row(
                    label, f"projects is a {_kind(projects)}, not a table"))
                projects = None
            for project, entry in (projects or {}).items():
                where = f"{label} project {project}"
                if entry is None:
                    continue
                for name, cfg in _servers(entry, "mcpServers", where, shape_rows):
                    rows.append(check_server(name, cfg, where, Path(project), which))
        else:
            for name, cfg in _servers(data, "mcp_servers", label, shape_rows):
                rows.append(check_server(name, cfg, label, None, which))
        rows.extend(shape_rows)
    # Every failed row (a file that would not parse, a collection or server
    # entry of the wrong shape) makes the source status non-ok.
    unreadable = [r["name"] for r in rows if r["change"] == "lookup failed"]
    status = "ok" if not unreadable else f"unreadable: {', '.join(unreadable)}"
    return rows, status
