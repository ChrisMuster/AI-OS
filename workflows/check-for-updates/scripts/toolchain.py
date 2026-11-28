"""Python itself, Node, and the packages Volta manages.

Latest Python is the newest release in the installed line that can actually be
installed here: on Windows that means one with a Windows installer, since
3.13's security-only releases are source-only. Newer source-only releases and a
newer minor line are reported as notes, never as updates.
"""
import shutil
import sys

import checkers
import pyversions
import registries
import versions

PY_CATEGORY = "Python"
NODE_CATEGORY = "Node and Volta"
_RELEASES = "https://www.python.org/api/v2/downloads/release/?is_published=true"
_RELEASE_FILES = "https://www.python.org/api/v2/downloads/release_file/?release={id}"
_NODE_INDEX = "https://nodejs.org/dist/index.json"


def venv_version(info=None):
    """The running interpreter's version from sys.version_info (no text parsed)."""
    info = info or sys.version_info
    text = f"{info.major}.{info.minor}.{info.micro}"
    level = {"alpha": "a", "beta": "b", "candidate": "rc"}.get(info.releaselevel)
    return text + (f"{level}{info.serial}" if level else "")


def _release_id(entry):
    return str(entry.get("resource_uri", "")).rstrip("/").rsplit("/", 1)[-1]


def _has_windows_installer(files):
    return any(str(f.get("name", "")).startswith("Windows installer") for f in files or [])


def _latest_python(installed, get, platform):
    """Return (latest, notes) for the installed line; raises on a failed lookup."""
    line = pyversions.parse(installed)
    if line is None:
        raise ValueError(f"installed version {installed!r} does not parse")
    major, minor = line.release[0], line.release[1]
    candidates, newer_line, unread = [], None, 0
    for entry in get(_RELEASES):
        name = str(entry.get("name", ""))
        number = pyversions.python_release(name)
        if number is None:
            if f"{major}.{minor}" in name:
                unread += 1
            continue
        version = pyversions.parse(number)
        if entry.get("pre_release") or version is None or version.is_prerelease:
            continue
        if version.release[:2] == (major, minor):
            candidates.append((version, number, entry))
        elif version.release[0] == major and version.release[1] > minor:
            if newer_line is None or version > newer_line[0]:
                newer_line = (version, number)
    candidates.sort(key=lambda item: item[0], reverse=True)
    notes, latest = [], None
    for version, number, entry in candidates:
        if platform != "win32":
            latest = number
            break
        files = get(_RELEASE_FILES.format(id=_release_id(entry)))
        if _has_windows_installer(files):
            latest = number
            break
        if version > line:
            notes.append(f"{number} has no Windows installer")
    if newer_line:
        notes.append(f"newer line available: {newer_line[1]}")
    if unread:
        notes.append(f"{unread} release name(s) not read")
    if latest is None:
        raise ValueError(f"no installable {major}.{minor} release found")
    return latest, notes


def check_python(get=None, run=checkers.run_command, base_executable=None,
                 installed=None, platform=None):
    """Return (rows, status) for the .venv interpreter and its base interpreter."""
    get = get or registries.get_json
    platform = platform or sys.platform
    installed = installed or venv_version()
    base_executable = base_executable or getattr(sys, "_base_executable", sys.executable)
    code, output = run([str(base_executable), "--version"])
    base = pyversions.python_release(output) if code == 0 else None

    try:
        latest, notes = _latest_python(installed, get, platform)
        error = None
    except Exception as exc:  # network boundary or an unreadable list
        latest, notes, error = None, [], registries.describe_error(exc)

    rows = []
    for label, version, unreadable in (
            ("Python (.venv)", installed, None),
            ("Python (base interpreter)", base, f"could not read {output!r}")):
        if version is None:
            rows.append({"category": PY_CATEGORY, "name": label, "installed": None,
                         "latest": latest, "change": "lookup failed", "note": unreadable})
        elif latest is None:
            rows.append({"category": PY_CATEGORY, "name": label, "installed": version,
                         "latest": None, "change": "lookup failed", "note": error})
        else:
            rows.append({"category": PY_CATEGORY, "name": label, "installed": version,
                         "latest": latest, "change": pyversions.classify(version, latest),
                         "note": "; ".join(notes)})
    failed = [r for r in rows if r["change"] == "lookup failed"]
    return rows, ("ok" if not failed else f"{len(failed)} lookup(s) failed")


def check_node(get=None, run=checkers.run_command, which=shutil.which, extra_note=""):
    """Return (rows, status) for Node: newest in the installed major, LTS as a note."""
    get = get or registries.get_json
    path = which("node")
    if path is None:
        return [{"category": NODE_CATEGORY, "name": "Node", "installed": None,
                 "latest": None, "change": "not found on PATH", "note": extra_note}], "ok"
    code, output = run([path, "--version"])
    installed = output.strip().lstrip("v") if code == 0 and output else None
    current = versions.parse(installed)
    if current is None:
        return [{"category": NODE_CATEGORY, "name": "Node", "installed": None,
                 "latest": None, "change": "lookup failed",
                 "note": f"could not read {output!r}"}], "1 lookup(s) failed"
    try:
        index = get(_NODE_INDEX)
        same_major, lts_major = None, None
        for entry in index:
            text = str(entry.get("version", "")).lstrip("v")
            parsed = versions.parse(text)
            if parsed is None or versions.is_prerelease(text):
                continue
            if parsed[0] == current[0] and (same_major is None or parsed > same_major[0]):
                same_major = (parsed, text)
            if entry.get("lts") and (lts_major is None or parsed[0] > lts_major[0]):
                lts_major = (parsed[0], entry.get("lts"))
        if same_major is None:
            raise ValueError(f"no release found in major {current[0]}")
    except Exception as exc:
        return [{"category": NODE_CATEGORY, "name": "Node", "installed": installed,
                 "latest": None, "change": "lookup failed",
                 "note": registries.describe_error(exc)}], "1 lookup(s) failed"
    notes = [f"newest LTS line: {lts_major[0]} ({lts_major[1]})"] if lts_major else []
    if extra_note:
        notes.append(extra_note)
    return [{"category": NODE_CATEGORY, "name": "Node", "installed": installed,
             "latest": same_major[1], "change": versions.classify(installed, same_major[1]),
             "note": "; ".join(notes)}], "ok"


def parse_volta(output):
    """Return (packages, other runtimes) from ``volta list all --format plain``."""
    packages, runtimes = [], []
    for line in (output or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[0] == "package" and "@" in parts[1][1:]:
            name, version = parts[1].rsplit("@", 1)
            packages.append((name, version))
        elif parts[0] == "runtime" and "(default)" not in line:
            runtimes.append(parts[1].replace("@", " "))
    return packages, runtimes


def check_volta(skip_ids=(), get=None, run=checkers.run_command, which=shutil.which):
    """Return (rows, status, runtime note) for Volta-managed npm packages.

    Packages also listed as CLI tools (by npm id) are left to that section.
    """
    path = which("volta")
    if path is None:
        return [{"category": NODE_CATEGORY, "name": "Volta", "installed": None,
                 "latest": None, "change": "not checked",
                 "note": "Volta not installed"}], "ok", ""
    code, output = run([path, "list", "all", "--format", "plain"])
    if code != 0:
        return [{"category": NODE_CATEGORY, "name": "Volta packages", "installed": None,
                 "latest": None, "change": "lookup failed",
                 "note": f"volta list failed: {output}"}], "volta list failed", ""
    packages, runtimes = parse_volta(output)
    skip = {s.lower() for s in skip_ids if s}
    rows, failed = [], 0
    for name, installed in packages:
        if name.lower() in skip:
            continue
        latest, error = registries.resolve_latest("npm", name, get=get)
        if latest is None:
            failed += 1
            rows.append({"category": NODE_CATEGORY, "name": name, "installed": installed,
                         "latest": None, "change": "lookup failed", "note": error})
            continue
        row = {"category": NODE_CATEGORY, "name": name, "installed": installed,
               "latest": latest, "change": versions.classify(installed, latest), "note": ""}
        row["upgrade"] = f"volta install {name}@latest"
        rows.append(row)
    note = f"Volta also holds node {', '.join(r.split()[-1] for r in runtimes)}" if runtimes else ""
    return rows, ("ok" if not failed else f"{failed} lookup(s) failed"), note
