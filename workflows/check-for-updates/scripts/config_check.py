"""Shape check for config/sources.yaml, run before any check reads it.

Every key the workflow reads has an expected type. An unknown key (usually a typo,
which would otherwise be ignored without a word, so a misspelt ``cli_tools`` would
check no tools), a missing required key, or a value of the wrong type is a
``lookup failed`` row under Config naming the key, and the part it belongs to is
left out. The run is then incomplete rather than crashed or quietly short. A key
present with no value (YAML's null) is a problem too, never read as absent: an
empty ``cli_tools:`` would otherwise check no tools. ``cli_tools: []`` still means
no tools, and a removed line still takes its default.

The whole file must be a table: an empty file, or one that holds ``false``, ``[]``
or ``0``, is a failed row and every part is skipped, never read as an empty table.
So is a file run.py could not read or parse (passed in as *error*).

The landscape section is read only with ``--landscape`` and is advisory, so
validate() does not look at it at all (a mistake there must not make the version
checks incomplete); landscape_problems() checks it on the landscape path, and its
problems become the landscape status rather than rows.
"""
CATEGORY = "Config"
SOURCES = ("npm", "github")

# key: (type, required). Types are checked exactly, so a bool is never an int.
_TOP = {"staleness_months": (int, False), "python_deps": (dict, False),
        "cli_tools": (list, False), "docker": (dict, False)}
# Advisory sections validate() leaves alone; see the module docstring.
_ADVISORY = ("landscape",)
_PYDEPS = {"enabled": (bool, False)}
_TOOL = {"name": (str, True), "command": (str, True), "required": (bool, False),
         "version_flag": (str, False), "version_regex": (str, False),
         "absent_note": (str, False), "upgrade": (str, False), "latest": (dict, True)}
_LATEST = {"source": (str, True), "id": (str, True), "tag_regex": (str, False)}
_DOCKER = {"base_image": (str, False), "checks_repository": (str, False)}
_LANDSCAPE = {"enabled": (bool, False), "signal_keywords": (list, False),
              "watch": (list, False)}
_WATCH = {"name": (str, True), "query": (str, False), "aliases": (list, False)}
# Strings that must not be blank when given: a blank command or id cannot work.
_NON_BLANK = {"name", "command", "source", "id", "version_flag", "base_image",
              "checks_repository"}


def _a(word):
    return f"an {word}" if word[:1] in "aeiou" else f"a {word}"


def _kind(value):
    """The value's type with its article: "a list", "an int"."""
    return _a(type(value).__name__)


def _matches(value, expected):
    if expected is int:
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, expected)


def _table(value, schema, where):
    """Return (cleaned table, problems) for one table against *schema*."""
    if not isinstance(value, dict):
        return None, [f"{where} is {_kind(value)}, not a table"]
    clean, problems = {}, []
    for key, item in value.items():
        if key not in schema:
            problems.append(f"{where} has an unknown key {key!r}")
            continue
        if item is None:
            # A key written with no value is never read as absent: a half-written
            # ``cli_tools:`` would check no tools and ``required:`` would make a
            # required tool optional, both without a word.
            problems.append(f"{where}: {key} is empty (no value): give it one or "
                            "remove the line")
            continue
        expected, _required = schema[key]
        if not _matches(item, expected):
            wanted = "table" if expected is dict else expected.__name__
            problems.append(f"{where}: {key} is {_kind(item)}, not {_a(wanted)}")
        elif expected is str and key in _NON_BLANK and not item.strip():
            problems.append(f"{where}: {key} is blank")
        else:
            clean[key] = item
    for key, (_expected, required) in schema.items():
        if required and key not in clean and not any(f": {key} " in p for p in problems):
            problems.append(f"{where}: {key} is required")
    return clean, problems


def _strings(values, where):
    bad = [i for i, v in enumerate(values, start=1) if not isinstance(v, str) or not v.strip()]
    return [f"{where} item {i} is not a non-blank string" for i in bad]


def _tool(entry, index):
    label = f"cli_tools entry {index}"
    if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"].strip():
        label = f"{label} ({entry['name'].strip()})"
    if not isinstance(entry, dict):
        return None, [f"{label}: entry is {_kind(entry)}, not a table"]
    clean, problems = _table(entry, _TOOL, label)
    latest = clean.get("latest")
    if latest is not None:
        latest_clean, latest_problems = _table(latest, _LATEST, f"{label} latest")
        problems += latest_problems
        source = latest_clean.get("source")
        if source is not None and source not in SOURCES:
            problems.append(f"{label} latest: source {source!r} is not one of {', '.join(SOURCES)}")
        clean["latest"] = latest_clean
    return (None if problems else clean), problems


def landscape_problems(landscape):
    """Problems with the landscape section, as text (empty when it is usable)."""
    if landscape is None:
        return []
    clean, problems = _table(landscape, _LANDSCAPE, "landscape")
    if clean is None:
        return problems
    problems += _strings(clean.get("signal_keywords", []), "landscape signal_keywords")
    for index, entry in enumerate(clean.get("watch", []), start=1):
        where = f"landscape watch entry {index}"
        watch_clean, watch_problems = _table(entry, _WATCH, where)
        problems += watch_problems
        if watch_clean:
            problems += _strings(watch_clean.get("aliases", []), f"{where} aliases")
    return problems


def validate(config, error=None):
    """Return (clean config, failed rows, broken sections).

    *broken* names the sections ("python_deps", "docker") whose settings could
    not be read, so the caller skips them rather than guess. A ``cli_tools`` entry
    with a problem is dropped from the clean list; the others are kept. *error*
    says why the file could not be read or parsed at all; it is a failed row and
    every part is skipped.
    """
    rows = []

    def fail(name, notes):
        for note in notes:
            rows.append({"category": CATEGORY, "name": name, "installed": None,
                         "latest": None, "change": "lookup failed", "note": note})

    if error:
        fail("sources.yaml", [error])
        return {}, rows, {"python_deps", "docker"}
    if config is None:
        fail("sources.yaml", ["sources.yaml is empty"])
        return {}, rows, {"python_deps", "docker"}
    if not isinstance(config, dict):
        fail("sources.yaml", [f"sources.yaml is {_kind(config)}, not a table"])
        return {}, rows, {"python_deps", "docker"}
    advisory = {key: config[key] for key in _ADVISORY if key in config}
    clean, problems = _table({k: v for k, v in config.items() if k not in _ADVISORY},
                             _TOP, "sources.yaml")
    clean.update(advisory)
    fail("sources.yaml", problems)
    broken = set()
    for key in ("python_deps", "docker"):
        if any(p.startswith(f"sources.yaml: {key} is ") for p in problems):
            broken.add(key)
    for key, schema in (("python_deps", _PYDEPS), ("docker", _DOCKER)):
        if key in clean:
            section, section_problems = _table(clean[key], schema, key)
            fail(key, section_problems)
            if section_problems:
                broken.add(key)
            clean[key] = section
    tools = []
    for index, entry in enumerate(clean.get("cli_tools", []), start=1):
        tool, tool_problems = _tool(entry, index)
        fail(f"cli_tools entry {index}", tool_problems)
        if tool is not None:
            tools.append(tool)
    if "cli_tools" in clean:
        clean["cli_tools"] = tools
    return clean, rows, broken
