"""The config-driven CLI-tool checker, and the subprocess helper the checkers share.

Adding a tool is a config entry in config/sources.yaml, not new code. The tool is
run by the path shutil.which returns, never the bare name: Volta installs Codex
as ``codex.cmd``, which Windows cannot start by bare name, so the old bare-name
call read it as not installed.
"""
import re
import shutil
import subprocess

import registries
import versions

CATEGORY = "CLI tools"
# Git for Windows numbers its rebuilds of one Git release: 2.56.1.windows.2.
_WINDOWS_BUILD_RE = re.compile(r"(\d+\.\d+\.\d+)\.windows\.(\d+)$")


def classify_tool(installed, latest):
    """versions.classify, plus Git for Windows' build number as a fourth part.

    When both versions carry a ``.windows.N`` build and X.Y.Z is equal, a higher
    build is a patch update. When only one carries it, X.Y.Z alone decides.
    """
    change = versions.classify(installed, latest)
    if change != "up to date":
        return change
    old = _WINDOWS_BUILD_RE.fullmatch(str(installed or "").strip())
    new = _WINDOWS_BUILD_RE.fullmatch(str(latest or "").strip())
    if old and new and old.group(1) == new.group(1) and int(new.group(2)) > int(old.group(2)):
        return "patch"
    return change


def run_command(argv, timeout=20):
    """Run *argv* and return (returncode, combined output); (None, reason) on failure."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except (subprocess.SubprocessError, OSError) as exc:
        return None, str(exc)
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or "")).strip()


def installed_version(path, flag, regex, run=run_command):
    """Return the version *path* reports for *flag*, or None if unreadable.

    A command that exits non-zero is unreadable even when it printed something
    version-shaped first, so a broken tool cannot read as current.
    """
    code, output = run([path, flag])
    if code != 0 or not output:
        return None
    if regex:
        match = re.search(regex, output)
        if match:
            return match.group(1)
        return None
    return output.splitlines()[0].strip()


def version_regex_error(regex):
    """Why a configured ``version_regex`` cannot be used, or None when it can.

    Absent or empty is fine (the first output line is used). Otherwise it must be
    a string that compiles with at least one group, since the version is group 1.
    """
    if regex is None or regex == "":
        return None
    if not isinstance(regex, str):
        return f"version_regex is a {type(regex).__name__}, not a string"
    try:
        compiled = re.compile(regex)
    except re.error as exc:
        return f"version_regex {regex!r} is not a valid pattern: {exc}"
    if compiled.groups < 1:
        return f"version_regex {regex!r} has no capture group for the version"
    return None


def _row(name, installed, latest, change, note=""):
    return {"category": CATEGORY, "name": name, "installed": installed,
            "latest": latest, "change": change, "note": note}


def check_cli_tool(spec, which=shutil.which, run=run_command, get=None):
    """Check one CLI tool spec from config.

    Returns (row, source, error). source names the registry looked up ("npm",
    "GitHub") and error its failure, both None when nothing was looked up. A
    required tool that is not on PATH is a ``missing`` problem; an optional one
    reads ``not found on PATH``.
    """
    name = spec.get("name", "?")
    command = spec.get("command")
    path = which(command) if command else None
    if path is None:
        if spec.get("required"):
            return _row(name, None, None, "missing", "required, not found on PATH"), None, None
        return _row(name, None, None, "not found on PATH", spec.get("absent_note", "")), None, None

    regex_error = version_regex_error(spec.get("version_regex"))
    if regex_error:
        return _row(name, None, None, "lookup failed", regex_error), None, None
    installed = installed_version(
        path, spec.get("version_flag", "--version"), spec.get("version_regex"), run=run)
    if installed is None:
        return (_row(name, None, None, "lookup failed",
                     "installed version could not be read"), None, None)

    latest_cfg = spec.get("latest", {}) or {}
    source = latest_cfg.get("source")
    identifier = latest_cfg.get("id")
    latest, error = registries.resolve_latest(
        source, identifier, tag_regex=latest_cfg.get("tag_regex"), get=get)
    label = {"npm": "npm", "github": "GitHub"}.get(source, source)
    if latest is None:
        return _row(name, installed, None, "lookup failed", error or ""), label, error
    row = _row(name, installed, latest, classify_tool(installed, latest))
    if spec.get("upgrade"):
        row["upgrade"] = spec["upgrade"]
    elif source == "npm" and identifier:
        row["upgrade"] = f"npm install -g {identifier}@latest"
    return row, label, None
