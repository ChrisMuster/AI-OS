"""Read the project's requirements files and judge them against what is installed.

Produces the Declarations rows (missing, mismatch, invalid, not for this
platform, and lookup failed for a file or marker that cannot be read), the index of active declarations the package check reconciles
against, and the limits installed packages place on each other. Every package
name is compared through ``canonicalize_name``, the rule pip uses, so ``pyyaml``
matches an installed ``PyYAML``.
"""
import fnmatch
import posixpath
import re
import shlex

from packaging.markers import InvalidMarker, UndefinedComparison, UndefinedEnvironmentName
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

CATEGORY = "Declarations"
_SKIP_PREFIXES = (".venv/", "workflows/review-orchestration/runs/")
_MARKER_ERRORS = (InvalidMarker, UndefinedComparison, UndefinedEnvironmentName)


def find_requirement_files(run):
    """Return (paths, error): every ``requirements*.txt`` git does not ignore.

    *run* takes an argv list and returns (returncode, stdout). git lists tracked
    and untracked-but-not-ignored files in one pass, which both skips gitignored
    paths and avoids walking the large ignored trees.
    """
    code, out = run(["git", "ls-files", "--cached", "--others", "--exclude-standard",
                     "-z", "--", "*requirements*.txt"])
    if code != 0:
        return [], f"git could not list requirements files (exit {code})"
    paths = []
    for path in (out or "").split("\0"):
        path = path.strip().replace("\\", "/")
        if not path or path in paths:
            continue
        if not fnmatch.fnmatch(path.rsplit("/", 1)[-1], "requirements*.txt"):
            continue
        if path.startswith(_SKIP_PREFIXES):
            continue
        paths.append(path)
    return sorted(paths), None


# pip's comment rule (req_file.COMMENT_RE): a # at the start of a line or after
# whitespace starts a comment.
_COMMENT_RE = re.compile(r"(^|\s+)#.*$")
_URL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_ARCHIVE_ENDS = (".whl", ".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tar.xz",
                 ".txz", ".tar")
REQUIREMENT, CONSTRAINT = "requirement", "constraint"
_REFERENCE_FLAGS = (("--requirement", REQUIREMENT), ("-r", REQUIREMENT),
                    ("--constraint", CONSTRAINT), ("-c", CONSTRAINT))
# Options that make packages come from somewhere other than PyPI alone, so a
# PyPI comparison may not describe them.
_INDEX_FLAGS = ("--index-url", "-i", "--extra-index-url", "--find-links", "-f",
                "--no-index")


def logical_lines(text):
    """Return (line number, text) for each logical line, as pip reads a file.

    Follows pip's req_file: a line ending in a backslash is joined to the next
    (a comment line ends the run), then comments are removed and blank lines
    dropped. The number is the logical line's first physical line.
    """
    joined, run, first = [], [], None
    for number, line in enumerate((text or "").splitlines(), start=1):
        if not line.endswith("\\") or _COMMENT_RE.match(line):
            if _COMMENT_RE.match(line):
                line = " " + line
            if run:
                run.append(line)
                joined.append((first, "".join(run)))
                run = []
            else:
                joined.append((number, line))
        else:
            if not run:
                first = number
            run.append(line.strip("\\"))
    if run:
        joined.append((first, "".join(run)))
    result = []
    for number, line in joined:
        line = _COMMENT_RE.sub("", line).strip()
        if line:
            result.append((number, line))
    return result


def _split_options(line):
    """pip's break_args_options: (requirement text, its per-line options)."""
    tokens = line.split(" ")
    args = []
    for index, token in enumerate(tokens):
        if token.startswith("-"):
            return " ".join(args), " ".join(tokens[index:])
        args.append(token)
    return " ".join(args), ""


def _option_tokens(line):
    """An option line's tokens, split with shlex as pip splits them."""
    try:
        return shlex.split(line)
    except ValueError:  # an unbalanced quote
        return line.split()


def _flag_values(tokens, flags):
    """(flag, value) for each of *flags* among *tokens*, in any spelling pip takes."""
    found = []
    for index, token in enumerate(tokens):
        for flag in flags:
            long = flag.startswith("--")
            if token == flag:
                value = tokens[index + 1] if index + 1 < len(tokens) else ""
            elif long and token.startswith(flag + "="):
                value = token[len(flag) + 1:]
            elif not long and token.startswith(flag) and len(token) > len(flag):
                value = token[len(flag):]
            else:
                continue
            found.append((flag, value))
            break
    return found


def _is_path_or_url(arg):
    """True when a requirement line names a URL, a folder or a file, not a project."""
    if _URL_RE.match(arg):
        return True
    if "@" in arg:
        return False  # "name @ url" is a named requirement
    name = arg.split(";", 1)[0].strip()
    return ("/" in name or "\\" in name or name.startswith(".")
            or name.lower().endswith(_ARCHIVE_ENDS))


def parse_requirements(path, text):
    """Parse one file's text into declaration dicts.

    Lines are read as pip reads them (logical_lines): continuations joined,
    comments removed, and a requirement's own options (``--hash`` and the like)
    set aside. Each dict has file, line, raw, and either req (a Requirement), or
    error, or ``local`` for a URL, folder or file named without a project name.
    Option lines (``-r``, ``-c``, ``-e``, ``--index-url``) are skipped here: a
    file named by ``-r`` or ``-c`` is read in its own right by collect.
    """
    decls = []
    for number, line in logical_lines(text):
        if line.startswith("-"):
            continue
        raw, _options = _split_options(line)
        raw = raw.strip()
        if not raw:
            continue
        if _is_path_or_url(raw):
            decls.append({"file": path, "line": number, "raw": raw, "req": None,
                          "local": True})
            continue
        try:
            decls.append({"file": path, "line": number, "raw": raw, "req": Requirement(raw)})
        except InvalidRequirement as exc:
            decls.append({"file": path, "line": number, "raw": raw, "req": None,
                          "error": str(exc).splitlines()[0]})
    return decls


def references(path, text):
    """Return (kind, target, line) for each ``-r``/``-c`` option in *path*'s *text*.

    *kind* is "requirement" or "constraint". As in pip, a relative target is
    resolved against the folder of the file that names it; a target given as a
    URL is returned as written, for the caller to refuse. An option that names
    no file (a bare ``-c``, ``--constraint=``, ``-r ""``) is returned with an
    empty target, for the caller to report: skipping it would let a half-written
    line drop the limits it was meant to bring in.
    """
    found = []
    for number, line in logical_lines(text):
        if not line.startswith("-"):
            continue
        for flag, target in _flag_values(_option_tokens(line), [f for f, _ in _REFERENCE_FLAGS]):
            target = target.strip()
            kind = dict(_REFERENCE_FLAGS)[flag]
            if target and "://" not in target:
                target = posixpath.normpath(
                    posixpath.join(posixpath.dirname(path), target.replace("\\", "/")))
            found.append((kind, target, number))
    return found


def index_option(text):
    """The first option in *text* that points pip somewhere besides PyPI, or None."""
    for _number, line in logical_lines(text):
        if line.startswith("-"):
            found = _flag_values(_option_tokens(line), _INDEX_FLAGS)
            if found:
                return found[0][0]
    return None


def collect(files, read):
    """Read *files* and every file they reference with ``-r`` or ``-c``.

    *read* takes a project-relative path and returns its text, or raises OSError
    or UnicodeDecodeError. Returns (decls, constraint_decls, failed_rows,
    other_index), where other_index maps a file to the index options (``--index-url``
    and the like) that apply to it. pip applies those options to its whole run, so
    one found anywhere in the files a top-level file pulls in with ``-r`` or ``-c``
    applies to every file of that run; a file two runs share collects both. A file
    referenced from a constraints file is read as constraints too, as pip does. Each
    file is read once and its declarations counted once per kind, though it is
    walked once per run that reaches it, so every run's membership is complete; a
    reference loop ends. A reference that cannot be read, or that is a URL, is one
    ``lookup failed`` row naming it, and so is a ``-r`` or ``-c`` that names no
    file.
    """
    queue = [(path, REQUIREMENT, None, path) for path in files]
    seen, decls, constraint_decls, failed = set(), [], [], []
    parsed_files, texts = set(), {}  # texts: path -> text, or None once reported
    runs, options = {}, {}  # top-level file -> files in its run / (file, option) found
    while queue:
        path, kind, origin, root = queue.pop(0)
        runs.setdefault(root, set()).add(path)
        if (path, kind, root) in seen:
            continue
        seen.add((path, kind, root))
        if path not in texts:
            where = f" (referenced from {origin})" if origin else ""
            texts[path] = None
            if "://" in path:
                failed.append(failed_row(path, f"a URL reference{where} is not read; "
                                            "check its limits by hand"))
            else:
                try:
                    texts[path] = read(path)
                except (OSError, UnicodeDecodeError) as exc:
                    failed.append(failed_row(
                        path, f"could not read{where}: {type(exc).__name__}: {exc}"))
        text = texts[path]
        if text is None:
            continue
        if (path, kind) not in parsed_files:
            parsed_files.add((path, kind))
            parsed = parse_requirements(path, text)
            (decls if kind == REQUIREMENT else constraint_decls).extend(parsed)
        option = index_option(text)
        if option:
            options.setdefault(root, []).append((path, option))
        for ref_kind, target, number in references(path, text):
            if not target:
                flag = "-c" if ref_kind == CONSTRAINT else "-r"
                failed.append(failed_row(
                    f"{path} line {number}",
                    f"a {flag} option names no file: give it one or remove the line"))
                continue
            nested = CONSTRAINT if kind == CONSTRAINT else ref_kind
            queue.append((target, nested, f"{path} line {number}", root))
    other_index = {}
    for root, found in options.items():
        for member in sorted(runs[root]):
            for path, option in found:
                text = option if path == member else f"{option} in {path}"
                if text not in other_index.setdefault(member, []):
                    other_index[member].append(text)
    return decls, constraint_decls, failed, {k: "; ".join(v) for k, v in other_index.items()}


def failed_row(name, note):
    """A ``lookup failed`` Declarations row."""
    return {"category": CATEGORY, "name": name, "installed": None, "latest": None,
            "change": "lookup failed", "note": note}


def check_constraints(decls, installed):
    """Return (rows, active) for constraint declarations.

    A constraint only limits versions, as in pip: it never installs anything, so
    one for a package that is not installed is not ``missing``. An installed
    version outside it is a ``mismatch``, since pip would refuse the set. *active*
    has the same shape as check_declarations', so the package check holds against
    constraints the way it holds against declarations.
    """
    rows, active = [], {}
    for decl in decls:
        if decl.get("local"):
            rows.append(_local_row(decl))
            continue
        req = decl.get("req")
        if req is None:
            rows.append(_row(decl["raw"], None, "invalid",
                             f"{decl['file']} line {decl['line']}: {decl.get('error', '')}"))
            continue
        applies, error = _marker_state(req.marker)
        if error:
            rows.append(_marker_failed_row(decl, error))
            continue
        if not applies:
            continue
        canon = canonicalize_name(req.name)
        active.setdefault(canon, []).append((req, decl["file"]))
        found = installed.get(canon)
        if found and req.specifier and not req.specifier.contains(
                found["version"], prereleases=True):
            rows.append(_row(found["name"], found["version"], "mismatch",
                             f"constrained in {decl['file']} ({_spec_text(req)})"))
    return rows, active


def _marker_state(marker, extra=""):
    """(applies, error): error says why the marker could not be evaluated."""
    if marker is None:
        return True, None
    try:
        return marker.evaluate({"extra": extra}), None
    except _MARKER_ERRORS as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _marker_true(marker, extra="", on_error=False):
    """Whether *marker* holds here; *on_error* is the answer when it cannot be told."""
    applies, error = _marker_state(marker, extra)
    return on_error if error else applies


def _marker_failed_row(decl, error):
    """A project declaration whose marker cannot be evaluated: whether its limit
    applies here is unknown, so it is a failed lookup, never a silent skip."""
    return failed_row(decl["req"].name,
                      f"{decl['file']} line {decl['line']}: marker {decl['req'].marker} "
                      f"could not be evaluated ({error})")


def _local_row(decl):
    """A URL, folder or file named without a project name: pip takes it, but there
    is no name to compare with PyPI, so it is left to the user."""
    return _row(decl["raw"], None, "checked by hand",
                f"{decl['file']} line {decl['line']}: a URL, folder or file, "
                "not compared with PyPI")


def _spec_text(req):
    return str(req.specifier) or "any version"


def _row(name, installed, change, note):
    return {"category": CATEGORY, "name": name, "installed": installed,
            "latest": None, "change": change, "note": note}


def _extra_rows(decl, base, installed):
    """Missing and mismatch rows for the packages a declared extra brings in."""
    rows = []
    req = decl["req"]
    for extra in sorted(req.extras):
        for text in base.get("requires") or []:
            try:
                child = Requirement(text)
            except InvalidRequirement:
                continue  # reported once, by parent_limits, which reads every installed package
            if child.marker is None:
                continue  # a base requirement, not one the extra adds
            if not _marker_true(child.marker, extra) or _marker_true(child.marker, ""):
                continue
            where = f"required by {req.name}[{extra}] in {decl['file']}"
            found = installed.get(canonicalize_name(child.name))
            if found is None:
                rows.append(_row(child.name, None, "missing",
                                 f"{where} ({_spec_text(child)})"))
            elif child.specifier and not child.specifier.contains(
                    found["version"], prereleases=True):
                rows.append(_row(found["name"], found["version"], "mismatch",
                                 f"{where} ({_spec_text(child)})"))
    return rows


def check_declarations(decls, installed):
    """Return (rows, active).

    rows are the Declarations rows. active maps each canonical name to a list of
    (Requirement, file) for the declarations whose marker is true on this machine;
    the package check uses it to find holds.
    """
    rows, active = [], {}
    for decl in decls:
        if decl.get("local"):
            rows.append(_local_row(decl))
            continue
        req = decl.get("req")
        if req is None:
            rows.append(_row(decl["raw"], None, "invalid",
                             f"{decl['file']} line {decl['line']}: {decl.get('error', '')}"))
            continue
        applies, error = _marker_state(req.marker)
        if error:
            rows.append(_marker_failed_row(decl, error))
            continue
        if not applies:
            rows.append(_row(req.name, None, "not for this platform",
                             f"{decl['file']}: marker {req.marker}"))
            continue
        canon = canonicalize_name(req.name)
        active.setdefault(canon, []).append((req, decl["file"]))
        found = installed.get(canon)
        if found is None:
            rows.append(_row(req.name, None, "missing",
                             f"declared in {decl['file']} ({_spec_text(req)})"))
            continue
        if req.specifier and not req.specifier.contains(found["version"], prereleases=True):
            rows.append(_row(found["name"], found["version"], "mismatch",
                             f"declared in {decl['file']} ({_spec_text(req)})"))
        rows.extend(_extra_rows(decl, found, installed))
    return rows, active


def requested_extras(active):
    """Map each canonical name to the extras its active declarations request."""
    extras = {}
    for canon, entries in active.items():
        for req, _file in entries:
            extras.setdefault(canon, set()).update(req.extras)
    return extras


def command_extras(installed, active):
    """Map each canonical name to every extra wanted of it here.

    That is the extras the project's active declarations request, plus those an
    installed package's own requirement requests when its marker holds here (or
    cannot be told: an extra too many only installs more). An upgrade command
    that left them out would upgrade the package without what the extra adds.
    """
    wanted_of = requested_extras(active)
    found = {canon: set(names) for canon, names in wanted_of.items() if names}
    for canon, dist in installed.items():
        parent_extras = [""] + sorted(wanted_of.get(canon, ()))
        for text in dist.get("requires") or []:
            try:
                child = Requirement(text)
            except InvalidRequirement:
                continue  # reported by parent_limits
            if not child.extras:
                continue
            if any(_marker_true(child.marker, extra, on_error=True) for extra in parent_extras):
                found.setdefault(canonicalize_name(child.name), set()).update(child.extras)
    return found


def parent_limits(installed, extras=None, problems=None):
    """Map each canonical name to the limits installed packages place on it.

    Each limit is (parent name, parent version, SpecifierSet). A requirement
    counts when its marker is true here with no extra set, or with an extra a
    project declaration requests of that parent. These limits only annotate a
    row; working out which releases fit together is pip's job. A requirement
    that does not parse is an ``invalid`` row in *problems* (a list, when
    given), since the limit it meant is unknown.
    """
    extras = extras or {}
    limits = {}
    for canon, dist in installed.items():
        wanted = [""] + sorted(extras.get(canon, ()))
        for text in dist.get("requires") or []:
            try:
                child = Requirement(text)
            except InvalidRequirement as exc:
                if problems is not None:
                    problems.append({
                        "category": "Python packages", "name": dist["name"],
                        "installed": dist["version"], "latest": None, "change": "invalid",
                        "note": f"its requirement {text!r} cannot be parsed "
                                f"({str(exc).splitlines()[0]}); the limit it sets is unknown"})
                continue
            if not child.specifier:
                continue
            # A marker that cannot be evaluated keeps the limit: a limit too many
            # only withholds a command, a limit too few can offer a breaking one.
            if not any(_marker_true(child.marker, extra, on_error=True) for extra in wanted):
                continue
            limits.setdefault(canonicalize_name(child.name), []).append(
                (dist["name"], dist["version"], child.specifier))
    return limits
