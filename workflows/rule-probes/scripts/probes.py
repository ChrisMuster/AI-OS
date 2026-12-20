#!/usr/bin/env python3
"""
probes.py - load and validate a rule-probe file (workflows/rule-probes/probes/*.toml).

A probe file is strict TOML with these fields, and no others:

  id          equal to the file name without `.toml`
  rule        the exact heading (without the `#` marks) of the AGENTS.md rule it tests
  task        the request given to the session
  seed_logs   copy-relative folders that get a header-only LOG.md if they lack one
  fixtures    [[fixtures]] tables of {path, text}: files added to the copy (never
              a .gitignore: the copy's ignore rules must be the commit's own)
  checks      [[checks]] tables, each with a known `kind`

Every path the file holds, wherever it appears, goes through one validator: it must
be relative, use forward slashes, hold no `..` segment, no drive letter or leading
slash, no `.git` segment anywhere, and must not be `.env`. Inside a per_new_dir check
a path may begin with `{dir}`, standing for each new folder; nowhere else may a path
hold a brace. Anything malformed is refused with the file and the field named.
Standard library only.
"""

import hashlib
import re
import tomllib
from pathlib import Path

TOP_FIELDS = {"id", "rule", "task", "seed_logs", "fixtures", "checks"}
REQUIRED_TOP = {"id", "rule", "task", "checks"}
FIXTURE_FIELDS = {"path", "text"}
COVERS = ("whole", "last_lines")
REAL = ("date", "time")

# Each check kind: its required fields, its optional fields, and which of them are
# paths (validated) or regular expressions (compiled).
KINDS = {
    "file_exists": ({"path"}, {"exclude", "min_count"}),
    "file_absent": ({"path"}, set()),
    "file_matches": ({"path", "pattern"}, {"real"}),
    "file_lacks": ({"path", "pattern"}, set()),
    "lines_match": ({"path", "select", "pattern"}, {"real"}),
    "command_ran": ({"pattern"}, set()),
    "command_not_ran": ({"pattern"}, set()),
    "file_read": ({"path", "cover"}, {"lines"}),
    "order": ({"first", "then"}, {"last_before", "nothing_between", "same_time"}),
    "first_write_content": ({"path", "template"}, set()),
    "per_new_dir": ({"root", "min_matches", "checks"}, set()),
}
# Order spec alternatives: exactly one of these keys in each alternative.
SPEC_KEYS = {"read", "write", "write_any", "copy_from", "time_fetch"}
SPEC_EXTRA = {"read": {"cover", "lines"}, "write_any": {"except"}}

_DRIVE = re.compile(r"^[A-Za-z]:")


class ProbeError(ValueError):
    """A probe file that cannot be used, naming the file and the field."""


def _fail(source, field, message):
    raise ProbeError(f"{source}: {field}: {message}")


DIR_MARK = "{dir}"


def check_path(value, source, field, *, glob=False, in_dir=False):
    """Validate one copy-relative path (or path glob when ``glob``). Returns it.

    Inside a per_new_dir check (``in_dir``) a path may begin with ``{dir}``, which
    stands for each new directory; nowhere else may a path hold a brace."""
    if not isinstance(value, str) or not value.strip():
        _fail(source, field, "must be a non-empty string")
    if in_dir and (value == DIR_MARK or value.startswith(DIR_MARK + "/")):
        rest = value[len(DIR_MARK) + 1:]
        if rest:
            check_path(rest, source, field, glob=glob)
        return value
    if "{" in value or "}" in value:
        _fail(source, field, f"must not hold a brace outside a per_new_dir check: {value!r}")
    if "\\" in value:
        _fail(source, field, f"must use forward slashes: {value!r}")
    if value.startswith("/") or _DRIVE.match(value):
        _fail(source, field, f"must be relative to the copy: {value!r}")
    parts = value.split("/")
    if any(part == ".." for part in parts):
        _fail(source, field, f"must not hold a '..' segment: {value!r}")
    if any(part.lower() == ".git" for part in parts):
        _fail(source, field, f"must not hold a '.git' segment: {value!r}")
    if parts[-1].lower() == ".env" or value.lower() == ".env":
        _fail(source, field, f"must not be .env: {value!r}")
    if any(part == "" for part in parts[:-1]) and value != ".":
        _fail(source, field, f"must not hold an empty segment: {value!r}")
    if not glob and any(ch in value for ch in "*?["):
        _fail(source, field, f"must be a plain path, not a pattern: {value!r}")
    return value


def _regex(value, source, field):
    if not isinstance(value, str) or not value:
        _fail(source, field, "must be a non-empty regular expression")
    try:
        re.compile(value)
    except re.error as exc:
        _fail(source, field, f"is not a valid regular expression: {exc}")
    return value


def _spec(spec, source, field, in_dir=False):
    """An order spec: a table holding `any`, a list of alternatives."""
    if not isinstance(spec, dict) or set(spec) != {"any"}:
        _fail(source, field, "must be a table holding only 'any', a list of alternatives")
    alts = spec["any"]
    if not isinstance(alts, list) or not alts:
        _fail(source, f"{field}.any", "must be a non-empty list")
    for i, alt in enumerate(alts):
        where = f"{field}.any[{i}]"
        if not isinstance(alt, dict):
            _fail(source, where, "must be a table")
        keys = set(alt) & SPEC_KEYS
        if len(keys) != 1:
            _fail(source, where, f"must hold exactly one of {', '.join(sorted(SPEC_KEYS))}")
        key = keys.pop()
        unknown = set(alt) - {key} - SPEC_EXTRA.get(key, set())
        if unknown:
            _fail(source, where, f"unknown field(s): {', '.join(sorted(unknown))}")
        if key == "time_fetch":
            if alt[key] is not True:
                _fail(source, f"{where}.time_fetch", "must be true")
        elif key == "write_any":
            check_path(alt[key], source, f"{where}.write_any", in_dir=in_dir)
            for j, name in enumerate(alt.get("except", [])):
                check_path(name, source, f"{where}.except[{j}]", in_dir=in_dir)
        else:
            check_path(alt[key], source, f"{where}.{key}", in_dir=in_dir)
        if key == "read":
            _cover(alt, source, where)
    return spec


def _cover(table, source, where):
    cover = table.get("cover", "whole")
    if cover not in COVERS:
        _fail(source, f"{where}.cover", f"must be one of {', '.join(COVERS)}")
    if cover == "last_lines":
        lines = table.get("lines")
        if not isinstance(lines, int) or isinstance(lines, bool) or lines < 1:
            _fail(source, f"{where}.lines", "must be a whole number of at least 1")
    elif "lines" in table:
        _fail(source, f"{where}.lines", "is only for cover = 'last_lines'")


def _check(check, source, where, *, nested=False):
    if not isinstance(check, dict):
        _fail(source, where, "must be a table")
    kind = check.get("kind")
    if kind not in KINDS:
        _fail(source, f"{where}.kind", f"unknown kind {kind!r}")
    if nested and kind == "per_new_dir":
        _fail(source, f"{where}.kind", "per_new_dir cannot be nested")
    required, optional = KINDS[kind]
    missing = required - set(check)
    if missing:
        _fail(source, where, f"missing field(s): {', '.join(sorted(missing))}")
    unknown = set(check) - required - optional - {"kind"}
    if unknown:
        _fail(source, where, f"unknown field(s): {', '.join(sorted(unknown))}")
    if "path" in check:
        check_path(check["path"], source, f"{where}.path", glob=(kind == "file_exists"),
                   in_dir=nested)
    for j, name in enumerate(check.get("exclude", [])):
        check_path(name, source, f"{where}.exclude[{j}]", glob=True, in_dir=nested)
    if "min_count" in check:
        value = check["min_count"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            _fail(source, f"{where}.min_count", "must be a whole number of at least 1")
    if "pattern" in check:
        _regex(check["pattern"], source, f"{where}.pattern")
    if "select" in check:
        _regex(check["select"], source, f"{where}.select")
    if "real" in check:
        # The pattern's first group is a date or a time that must also exist.
        if check["real"] not in REAL:
            _fail(source, f"{where}.real", f"must be one of {', '.join(REAL)}")
        if re.compile(check["pattern"]).groups < 1:
            _fail(source, f"{where}.real", "needs a group in the pattern for the value")
    if kind == "file_read":
        _cover(check, source, where)
    if kind == "order":
        _spec(check["first"], source, f"{where}.first", in_dir=nested)
        _spec(check["then"], source, f"{where}.then", in_dir=nested)
        for flag in ("last_before", "nothing_between", "same_time"):
            if flag in check and not isinstance(check[flag], bool):
                _fail(source, f"{where}.{flag}", "must be true or false")
    if kind == "first_write_content":
        check_path(check["template"], source, f"{where}.template", in_dir=nested)
    if kind == "per_new_dir":
        check_path(check["root"], source, f"{where}.root")
        value = check["min_matches"]
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            _fail(source, f"{where}.min_matches", "must be a whole number of at least 1")
        children = check["checks"]
        if not isinstance(children, list) or not children:
            _fail(source, f"{where}.checks", "must be a non-empty list")
        for i, child in enumerate(children):
            _check(child, source, f"{where}.checks[{i}]", nested=True)
    return check


def parse(text, source, expected_id=None):
    """Validate probe TOML ``text``. ``source`` names it in errors; ``expected_id``
    is the file name the id must equal. Returns the probe as a dict."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        _fail(source, "(file)", f"is not valid TOML: {exc}")
    unknown = set(data) - TOP_FIELDS
    if unknown:
        _fail(source, "(top)", f"unknown field(s): {', '.join(sorted(unknown))}")
    missing = REQUIRED_TOP - set(data)
    if missing:
        _fail(source, "(top)", f"missing field(s): {', '.join(sorted(missing))}")
    for field in ("id", "rule", "task"):
        if not isinstance(data[field], str) or not data[field].strip():
            _fail(source, field, "must be a non-empty string")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", data["id"]):
        _fail(source, "id", "must be lower case letters, digits and hyphens")
    if expected_id is not None and data["id"] != expected_id:
        _fail(source, "id", f"must equal the file name {expected_id!r}, got {data['id']!r}")
    seed_logs = data.get("seed_logs", [])
    if not isinstance(seed_logs, list):
        _fail(source, "seed_logs", "must be a list")
    for i, folder in enumerate(seed_logs):
        check_path(folder, source, f"seed_logs[{i}]")
    fixtures = data.get("fixtures", [])
    if not isinstance(fixtures, list):
        _fail(source, "fixtures", "must be a list of tables")
    seen = set()
    for i, fixture in enumerate(fixtures):
        where = f"fixtures[{i}]"
        if not isinstance(fixture, dict) or set(fixture) != FIXTURE_FIELDS:
            _fail(source, where, "must be a table of exactly path and text")
        check_path(fixture["path"], source, f"{where}.path")
        # The ignore rules a session's new folders are judged by are read from the
        # copy before the session, as the commit's own. A fixture is in the copy by
        # then, so one that is an ignore file would be a probe choosing which new
        # folders its own checks leave out.
        if fixture["path"].rsplit("/", 1)[-1].casefold() == ".gitignore":
            _fail(source, f"{where}.path", "must not be a .gitignore file")
        if not isinstance(fixture["text"], str):
            _fail(source, f"{where}.text", "must be a string")
        if fixture["path"] in seen:
            _fail(source, f"{where}.path", f"repeats {fixture['path']!r}")
        seen.add(fixture["path"])
    checks = data["checks"]
    if not isinstance(checks, list) or not checks:
        _fail(source, "checks", "must be a non-empty list of tables")
    for i, check in enumerate(checks):
        _check(check, source, f"checks[{i}]")
    data.setdefault("seed_logs", [])
    data.setdefault("fixtures", [])
    return data


def load(path):
    """Load and validate one probe file. The id must equal the file name."""
    path = Path(path)
    return parse(path.read_text(encoding="utf-8"), path.name, expected_id=path.stem)


def probe_hash(path):
    """SHA-256 of the probe file's bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def probes_dir():
    return Path(__file__).resolve().parent.parent / "probes"


def load_all(names=None, folder=None):
    """{id: (probe, path)} for every probe file, or only the named ones."""
    folder = Path(folder) if folder else probes_dir()
    found = {p.stem: p for p in sorted(folder.glob("*.toml"))}
    if names:
        missing = [n for n in names if n not in found]
        if missing:
            raise ProbeError(f"no such probe: {', '.join(missing)}")
        found = {n: found[n] for n in names}
    return {name: (load(path), path) for name, path in found.items()}
