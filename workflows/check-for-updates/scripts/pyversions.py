"""Version rules for Python packages and Python itself, using pip's own ordering.

``versions.classify`` reads only ``X.Y.Z`` and drops any suffix, so it calls
``2.9.0.post0`` to ``2.9.0.post1`` up to date and ``2.1`` to ``2.2`` unknown.
Everything Python-side compares with ``packaging.version.Version`` instead; npm,
GitHub and Node versions keep ``versions.classify``.
"""
import re
import sys

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

# A python.org release name or ``python --version`` output, matched in full.
PYTHON_NAME_RE = re.compile(r"Python (\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?)")


def parse(text):
    """Return a Version for *text*, or None when it does not parse."""
    if not text:
        return None
    try:
        return Version(str(text).strip())
    except InvalidVersion:
        return None


def _three(version):
    parts = list(version.release[:3])
    while len(parts) < 3:
        parts.append(0)
    return parts


def classify(installed, target):
    """Classify the change from *installed* to *target* by pip's ordering.

    Returns "up to date", "patch", "minor", "major" or "unknown". A version
    string that does not parse falls back to a string compare: equal strings are
    up to date, anything else unknown. A pre-release target never marks a stable
    install as behind.
    """
    current, newer = parse(installed), parse(target)
    if current is None or newer is None:
        if installed and target and str(installed).strip() == str(target).strip():
            return "up to date"
        return "unknown"
    if newer <= current:
        return "up to date"
    if newer.is_prerelease and not current.is_prerelease:
        return "up to date"
    old, new = _three(current), _three(newer)
    if new[0] != old[0]:
        return "major"
    if new[1] != old[1]:
        return "minor"
    return "patch"


def _all_yanked(files):
    return bool(files) and all(f.get("yanked") for f in files)


def running_python():
    """The running interpreter's version, ``X.Y.Z`` (run.py hands off to the .venv)."""
    return ".".join(str(part) for part in sys.version_info[:3])


def python_allows(requires_python, python_version):
    """True unless *requires_python* parses and excludes *python_version*.

    As in pip, a missing or unparseable ``Requires-Python`` excludes nothing.
    """
    if not requires_python or not python_version:
        return True
    try:
        spec = SpecifierSet(str(requires_python))
    except InvalidSpecifier:
        return True
    return spec.contains(python_version, prereleases=True)


def _python_ok(files, python_version):
    """True when some file of the release that is not yanked installs on *python_version*."""
    live = [f for f in files if not f.get("yanked")]
    return any(python_allows(f.get("requires_python"), python_version) for f in live)


def has_live_files(files):
    """True when *files* is a list holding at least one file that is not yanked."""
    return isinstance(files, list) and any(
        isinstance(f, dict) and not f.get("yanked") for f in files)


def files_exclusion(files, python_version):
    """The ``requires_python`` that keeps a release's files off *python_version*, or None.

    None when some file that is not yanked installs, or when there is no such file
    to judge (*files* not a list, empty, or all yanked).
    """
    if not isinstance(files, list):
        return None
    live = [f for f in files if isinstance(f, dict) and not f.get("yanked")]
    if not live or _python_ok(live, python_version):
        return None
    return live[0].get("requires_python")


def newest_allowed(releases, specifiers, installed, python_version=None):
    """The newest release every specifier in *specifiers* allows, or None.

    *releases* is PyPI's ``releases`` mapping (version string to file list). A
    pre-release is skipped unless *installed* is one; a release with no files
    (or no file list, or entries that are not objects), whose files are all yanked, or whose files that are not yanked all have a
    ``requires_python`` excluding *python_version* (default: the running
    interpreter), is skipped, as pip would skip it.
    """
    python_version = python_version or running_python()
    current = parse(installed)
    allow_pre = bool(current and current.is_prerelease)
    best, best_text = None, None
    for text, files in (releases or {}).items():
        version = parse(text)
        if version is None:
            continue
        if version.is_prerelease and not allow_pre:
            continue
        # A file list that is not a list, or entries that are not objects, are
        # nothing pip could install, so they count as no files.
        files = [f for f in files if isinstance(f, dict)] if isinstance(files, list) else []
        if not files or _all_yanked(files):
            continue
        if not _python_ok(files, python_version):
            continue
        if any(not spec.contains(version, prereleases=True) for spec in specifiers):
            continue
        if best is None or version > best:
            best, best_text = version, text
    return best_text


def python_release(text):
    """The version captured from ``Python X.Y.Z`` (full match), or None."""
    match = PYTHON_NAME_RE.fullmatch((text or "").strip())
    return match.group(1) if match else None
