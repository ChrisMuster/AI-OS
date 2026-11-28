"""Python packages: installed distributions against PyPI's JSON API.

Replaces ``pip list --outdated``, whose failure (pip exits 2 when an HTTPS
scanner breaks PyPI's /simple/ pages) used to leave the report reading clean.
The JSON endpoint passes the scanner, each lookup that fails is its own
``lookup failed`` row, and the package check is reconciled with the project's
declarations before any row is made, so a package gets one update row at most.
"""
import json
import sys
from concurrent.futures import ThreadPoolExecutor

from packaging.utils import canonicalize_name

import changes
import pyversions
import registries

CATEGORY = "Python packages"
_WORKERS = 8


_UNREADABLE_RECORD = "installed from outside a package index (unreadable install record)"


def installed_distributions(errors=None):
    """Map canonical name to {name, version, requires, source} for this interpreter.

    run.py hands off to the canonical .venv first, so this reads the .venv. A
    package whose metadata cannot be read is left out and described in *errors*
    (a list, when given), since the limits it places on others are then unknown.
    An install record that cannot be read marks its package as not from PyPI.
    """
    from importlib import metadata

    found = {}
    for dist in metadata.distributions():
        name = None
        try:
            name = dist.metadata.get("Name")
            if not name or not str(name).strip():
                # Without a name it cannot be compared, and the limits it places
                # on other packages would be lost without a word.
                if errors is not None:
                    folder = getattr(getattr(dist, "_path", None), "name", None)
                    errors.append((folder or "an installed package",
                                   "its metadata has no package name"))
                continue
            canon = canonicalize_name(name)
            if canon in found:
                continue
            entry = {"name": name, "version": dist.version,
                     "requires": list(dist.requires or [])}
        except (OSError, UnicodeDecodeError) as exc:
            if errors is not None:
                folder = getattr(getattr(dist, "_path", None), "name", None)
                errors.append((name or folder or "an installed package",
                               f"its metadata could not be read: {type(exc).__name__}"))
            continue
        try:
            entry["source"] = install_source(dist.read_text("direct_url.json"))
        except (OSError, UnicodeDecodeError):
            entry["source"] = _UNREADABLE_RECORD
        found[canon] = entry
    return found


def unreadable_row(name, note):
    """A ``lookup failed`` row for an installed package that could not be read."""
    return {"category": CATEGORY, "name": name, "installed": None, "latest": None,
            "change": "lookup failed", "note": note}


def withhold_commands(rows, reason):
    """Take the upgrade command off every row that has one, saying why.

    Used when a version limit could not be read, so no command can be shown as
    safe; the update itself is still listed.
    """
    for row in rows:
        if row.pop("upgrade", None):
            row["note"] = "; ".join(filter(None, [row.get("note"),
                                                  f"command withheld: {reason}"]))
    return rows


def install_source(direct_url_text):
    """Describe where a package was installed from, or None for a package index.

    pip records a package installed from a URL, a version-control repository, a
    local folder or a file (editable or not) in ``direct_url.json`` (PEP 610) and
    writes nothing for an index install. Any record, even one that cannot be read,
    means the package did not come from PyPI: only an absent file (None) is an
    index install, and an empty or blank one, as an interrupted install can
    leave, is an unreadable record.
    """
    if direct_url_text is None:
        return None
    if not direct_url_text.strip():
        return _UNREADABLE_RECORD
    try:
        record = json.loads(direct_url_text)
    except ValueError:
        return _UNREADABLE_RECORD
    if not isinstance(record, dict):
        return _UNREADABLE_RECORD
    url = record.get("url") if isinstance(record.get("url"), str) else "an unknown place"
    dir_info = record.get("dir_info")
    if isinstance(dir_info, dict) and dir_info.get("editable"):
        return f"editable install from {url}"
    if isinstance(record.get("vcs_info"), dict):
        return f"installed from version control at {url}"
    return f"installed from {url}"


_INDEX_ENV = ("PIP_INDEX_URL", "PIP_EXTRA_INDEX_URL", "PIP_FIND_LINKS", "PIP_NO_INDEX")
_INDEX_KEYS = ("index-url", "extra-index-url", "find-links", "no-index")


def index_settings(environ, run):
    """Return (settings, error): the pip settings that point pip away from PyPI.

    pip reads an index from its environment variables and its config files as
    well as from requirements files, and either applies to every install. Only the
    setting's name is given, never its value, which can hold a password. *run*
    takes an argv and returns (returncode, output), like checkers.run_command;
    *error* says why pip's config could not be read, in which case no package can
    be shown as safe to update from PyPI.
    """
    settings = [name for name in _INDEX_ENV if (environ.get(name) or "").strip()]
    code, output = run([sys.executable, "-m", "pip", "config", "list"])
    if code != 0:
        return settings, f"pip config list failed: {(output or 'no output').splitlines()[-1]}"
    for line in (output or "").splitlines():
        key = line.split("=", 1)[0].strip()
        if "=" in line and key.rsplit(".", 1)[-1] in _INDEX_KEYS:
            if key not in settings:
                settings.append(key)
    return settings, None


def fetch_pypi(names, get=None, workers=_WORKERS):
    """Look each name up on PyPI. Returns canonical name to (data, error)."""
    get = get or registries.get_json

    def one(name):
        try:
            return name, (get(f"https://pypi.org/pypi/{name}/json"), None)
        except Exception as exc:  # network boundary: every failure becomes a row
            return name, (None, registries.describe_error(exc))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return {canonicalize_name(name): result for name, result in pool.map(one, names)}


def _limit_notes(canon, target, limits):
    """Notes for the installed packages whose own requirement excludes *target*.

    A *target* that does not parse as a version cannot be judged against a limit,
    so each limit is then a note too and the command is withheld.
    """
    version = pyversions.parse(target)
    notes = []
    for parent, parent_version, spec in limits.get(canon, []):
        if canonicalize_name(parent) == canon:
            continue
        if version is None:
            note = (f"{target} cannot be checked against {spec} required by "
                    f"installed {parent} {parent_version}")
        elif not spec.contains(version, prereleases=True):
            note = (f"{spec} required by installed {parent} {parent_version}: "
                    "upgrade together and let pip check the set")
        else:
            continue
        if note not in notes:
            notes.append(note)
    return notes


def _finish_update(row, canon, limits, extras=None):
    """Give an update row its exact-version command, or withhold it with a note.

    The command names every extra wanted of the package (*extras*), so the
    upgrade also installs whatever the new release's extras add.
    """
    notes = _limit_notes(canon, row["latest"], limits)
    if notes:
        row["note"] = "; ".join(filter(None, [row["note"]] + notes))
    else:
        named = f'{row["name"]}[{",".join(sorted(extras))}]' if extras else row["name"]
        row["upgrade"] = (f'{venv_python_command()} -m pip install '
                          f'"{named}=={row["latest"]}"')
    return row


def venv_python_command(platform=None):
    """The project .venv's Python, as a path to paste from the project root.

    The report is read in the user's own shell, where a bare ``python`` is
    usually the system interpreter rather than the .venv this check ran in, so
    the command names the .venv's interpreter explicitly. The ``./`` prefix lets
    PowerShell and POSIX shells run it as a relative path.
    """
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return "./.venv/Scripts/python.exe"
    return "./.venv/bin/python"


def check_packages(installed, active, pypi, limits, python_version=None, other_index=None,
                   pip_index=None, extras=None, declared=None):
    """Return (package rows, held rows, status).

    *installed* is from installed_distributions, *active* and *limits* from
    requirements_scan, *pypi* from fetch_pypi. Held rows belong to the
    Declarations section; the rest to Python packages. A release whose
    ``requires_python`` excludes *python_version* (default: the running
    interpreter, which is the .venv's) is never offered, as pip would not
    install it; the newest release that does install is offered instead.

    A package that is not PyPI's to compare reads ``checked by hand`` with no
    lookup and no command, since a command would replace its source: one
    installed from outside an index (its ``source``), one declared by direct URL,
    or one declared in a file that points pip at another index (*other_index*
    maps such files to the option). While any file uses another index, a package
    no file declares reads so too, since that index may have supplied it as
    another package's dependency (*declared* names the packages a requirements
    file declares, default every key of *active*; a constraint installs nothing,
    so it does not count). When *pip_index* names a pip setting that
    points every install elsewhere (index_settings), every package reads so.
    *extras* (requirements_scan.command_extras) names the extras each command
    must carry.
    """
    python_version = python_version or pyversions.running_python()
    other_index = other_index or {}
    extras = extras or {}
    pip_index = pip_index or []
    declared = set(active) if declared is None else set(declared)
    rows, held_rows, failed = [], [], 0
    # A package no file declares was pulled in by something else; when any file
    # points pip at another index, that index may have supplied it.
    index_files = ", ".join(f"{path} ({option})" for path, option in sorted(other_index.items()))
    for canon in sorted(installed):
        dist = installed[canon]
        name, current = dist["name"], dist["version"]
        entries = active.get(canon, [])
        url_paths = [path for req, path in entries if getattr(req, "url", None)]
        index_paths = [f"{path} ({other_index[path]})" for _req, path in entries
                       if path in other_index]
        reason = None
        if dist.get("source"):
            reason = dist["source"]
        elif url_paths:
            reason = f"installed from a URL in {', '.join(url_paths)}"
        elif index_paths:
            reason = f"declared in a file that uses another package index: {', '.join(index_paths)}"
        elif pip_index:
            reason = f"pip is set to use another package index ({', '.join(pip_index)})"
        elif canon not in declared and index_files:
            reason = ("not declared in any requirements file, and another package index "
                      f"may have supplied it: {index_files}")
        if reason:
            rows.append({"category": CATEGORY, "name": name, "installed": current,
                         "latest": None, "change": "checked by hand",
                         "note": f"{reason}; not compared with PyPI"})
            continue
        data, error = pypi.get(canon, (None, "not looked up"))
        if error or not isinstance(data, dict):
            failed += 1
            rows.append({"category": CATEGORY, "name": name, "installed": current,
                         "latest": None, "change": "lookup failed",
                         "note": error or "bad response"})
            continue
        info = data.get("info")
        latest = info.get("version") if isinstance(info, dict) else None
        releases = data.get("releases")
        # A reply with no usable version, or no release list where a declaration
        # needs one to pick the allowed release, is a failed lookup, not an update.
        bad = None
        latest_python = None
        pre_skipped = False
        if not isinstance(latest, str) or not latest.strip():
            bad = "PyPI response has no version"
        else:
            latest = latest.strip()
            # A newer pre-release is never offered to a stable install, but a stable
            # release between the two may be, so the release list is still searched.
            latest_v, current_v = pyversions.parse(latest), pyversions.parse(current)
            pre_skipped = (latest_v is not None and current_v is not None
                           and latest_v.is_prerelease and not current_v.is_prerelease
                           and latest_v > current_v)
            latest_python = info.get("requires_python")
            python_blocked = not pyversions.python_allows(latest_python, python_version)
            if not python_blocked and isinstance(releases, dict):
                # The package-level field can be absent or looser than the files
                # themselves, so the latest release's own files are checked too.
                excluded_by = pyversions.files_exclusion(releases.get(latest), python_version)
                if excluded_by:
                    python_blocked, latest_python = True, excluded_by
            # A latest release with no files, or only yanked ones, has nothing for
            # pip to install, so it is skipped the way newest_allowed skips one.
            no_files = (isinstance(releases, dict)
                        and not pyversions.has_live_files(releases.get(latest)))
            needs_releases = pre_skipped or python_blocked or any(req.specifier for req, _path in entries)
            if needs_releases and not isinstance(releases, dict):
                bad = "PyPI response has no release list"
        if bad:
            failed += 1
            rows.append({"category": CATEGORY, "name": name, "installed": current,
                         "latest": None, "change": "lookup failed", "note": bad})
            continue
        change = pyversions.classify(current, latest)
        latest_version = pyversions.parse(latest)
        excluding, blocked_note = [], ""
        if changes.kind(change) == changes.UPDATE:
            if latest_version is not None:
                excluding = [(req, path) for req, path in entries
                             if req.specifier
                             and not req.specifier.contains(latest_version, prereleases=True)]
            if no_files:
                blocked_note = f"{latest} has no installable files (yanked or removed)"
            elif python_blocked:
                blocked_note = (f"{latest} needs Python {latest_python} "
                               f"(this .venv runs {python_version})")
        elif pre_skipped:
            blocked_note = f"{latest} is a pre-release, not offered"
        if not excluding and not blocked_note:
            row = {"category": CATEGORY, "name": name, "installed": current,
                   "latest": latest, "change": change, "note": ""}
            # A latest version that does not parse cannot be judged against the
            # project's caps, so with any cap it is listed with no command.
            unjudged = [f"{latest} cannot be compared with {req.specifier} in {path}"
                        for req, path in entries if req.specifier] if latest_version is None else []
            if unjudged and changes.kind(change) == changes.UPDATE:
                row["note"] = "; ".join(unjudged)
            elif changes.kind(change) == changes.UPDATE:
                _finish_update(row, canon, limits, extras.get(canon))
            rows.append(row)
            continue
        candidates = releases
        if blocked_note:
            # Blocked by its package-level field or its own files, with no file to
            # install, or a pre-release: the latest release is never the one offered.
            candidates = {text: files for text, files in releases.items() if text != latest}
        target = pyversions.newest_allowed(
            candidates, [req.specifier for req, _path in entries], current, python_version)
        target_change = pyversions.classify(current, target) if target else "up to date"
        notes = ([blocked_note] if blocked_note else []) + [
            f"{latest} is newer but excluded by {req.specifier} in {path}"
            for req, path in excluding]
        if target and changes.kind(target_change) == changes.UPDATE:
            rows.append(_finish_update(
                {"category": CATEGORY, "name": name, "installed": current,
                 "latest": target, "change": target_change, "note": "; ".join(notes)},
                canon, limits, extras.get(canon)))
            continue
        if not excluding:
            # Only the Python requirement, missing files or a pre-release stand in
            # the way: nothing newer installs.
            rows.append({"category": CATEGORY, "name": name, "installed": current,
                         "latest": current, "change": "up to date", "note": blocked_note})
            continue
        for req, path in excluding:
            note = f"held by {path} ({req.specifier})"
            held_rows.append({"category": "Declarations", "name": name,
                              "installed": current, "latest": latest, "change": "held",
                              "note": "; ".join(filter(None, [note, blocked_note]))})
    status = "ok" if not failed else f"{failed} lookup(s) failed"
    return rows, held_rows, status
