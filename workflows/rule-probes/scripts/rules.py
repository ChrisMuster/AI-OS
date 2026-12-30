#!/usr/bin/env python3
"""
rules.py - which rules of AGENTS.md have a probe.

The list is workflows/rule-probes/coverage.toml: one ``[[rules]]`` table for every
heading of AGENTS.md, each with a ``status``:

  probed    ``probes`` names the probe files that test the rule
  control   ``probes`` names the probe files that test it as a control: a rule
            that stays where it is, measured to show how much a pass rate moves
            when nothing about the rule has changed
  none      no probe. ``could_be_probed`` says whether a probe session could show
            the rule being followed or broken, and ``reason`` says why there is
            none, or why there cannot be one
  heading   a heading that states no rule of its own (``reason`` optional)

A rule with status ``none`` and ``could_be_probed = true`` is one whose wording is
not measured, so it is not to be moved or reworded on the strength of a probe run.

A probe is named under one heading only: the one its own file gives as its
``rule``. A rule that another rule's probe happens to touch has status ``none``
and says so in its ``reason``.

``problems`` compares the list with the headings AGENTS.md has (those outside its
fenced examples) and with the probe files there are, and names every difference.
Read-only. Standard library only.
"""

import re
import tomllib
from pathlib import Path

STATUSES = ("probed", "control", "none", "heading")
FIELDS = {"heading", "status", "probes", "could_be_probed", "reason"}
_HEADING = re.compile(r"#{1,6} (.+)$")


class CoverageError(ValueError):
    """A coverage list that cannot be used, naming the entry and the field."""


def coverage_path():
    return Path(__file__).resolve().parent.parent / "coverage.toml"


def agents_headings(text):
    """The headings of AGENTS.md in order, without their `#` marks. A line inside
    a fenced block is part of an example, not a heading of the file."""
    found, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        match = _HEADING.match(line)
        if match:
            found.append(match.group(1).strip())
    return found


def _fail(where, message):
    raise CoverageError(f"coverage list: {where}: {message}")


def parse(text):
    """Validate the list's TOML ``text``. Returns its entries in file order."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        _fail("(file)", f"is not valid TOML: {exc}")
    if set(data) != {"rules"} or not isinstance(data["rules"], list) or not data["rules"]:
        _fail("(top)", "must hold only 'rules', a non-empty list of tables")
    for i, entry in enumerate(data["rules"]):
        where = f"rules[{i}]"
        if not isinstance(entry, dict):
            _fail(where, "must be a table")
        unknown = set(entry) - FIELDS
        if unknown:
            _fail(where, f"unknown field(s): {', '.join(sorted(unknown))}")
        heading = entry.get("heading")
        if not isinstance(heading, str) or not heading.strip():
            _fail(f"{where}.heading", "must be a non-empty string")
        where = f"rules[{i}] ({heading})"
        status = entry.get("status")
        if status not in STATUSES:
            _fail(f"{where}.status", f"must be one of {', '.join(STATUSES)}")
        reason = entry.get("reason")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            _fail(f"{where}.reason", "must be a non-empty string when given")
        if status in ("probed", "control"):
            names = entry.get("probes")
            if (not isinstance(names, list) or not names
                    or not all(isinstance(n, str) and n for n in names)):
                _fail(f"{where}.probes", "must be a non-empty list of probe ids")
            if len(set(names)) != len(names):
                _fail(f"{where}.probes", "names a probe twice")
            if "could_be_probed" in entry:
                _fail(f"{where}.could_be_probed", "is only for status 'none'")
        else:
            if "probes" in entry:
                _fail(f"{where}.probes", "is only for status 'probed' or 'control'")
            if status == "none":
                if not isinstance(entry.get("could_be_probed"), bool):
                    _fail(f"{where}.could_be_probed", "must be true or false")
                if reason is None:
                    _fail(f"{where}.reason", "is required for status 'none'")
            elif "could_be_probed" in entry:
                _fail(f"{where}.could_be_probed", "is only for status 'none'")
    return data["rules"]


def load(path=None):
    path = Path(path) if path else coverage_path()
    return parse(path.read_text(encoding="utf-8"))


def problems(entries, headings, probe_rules):
    """Every difference between the list, the headings of AGENTS.md and the probe
    files. ``probe_rules`` is {probe id: the heading its file names as its rule}.
    An empty list means the three agree."""
    found = []
    listed = [e["heading"] for e in entries]
    for heading in sorted({h for h in listed if listed.count(h) > 1}):
        found.append(f"listed more than once: {heading}")
    for heading in sorted({h for h in headings if headings.count(h) > 1}):
        found.append(f"AGENTS.md has this heading more than once, so one entry cannot "
                     f"stand for it: {heading}")
    for heading in headings:
        if heading not in listed:
            found.append(f"a heading of AGENTS.md with no entry: {heading}")
    for heading in listed:
        if heading not in headings:
            found.append(f"an entry for a heading AGENTS.md does not have: {heading}")
    named = {}
    for entry in entries:
        for probe in entry.get("probes", []):
            named.setdefault(probe, []).append(entry["heading"])
            if probe not in probe_rules:
                found.append(f"{entry['heading']}: names a probe there is no file for: {probe}")
            elif probe_rules[probe] != entry["heading"]:
                # A probe stands under the one heading its file names. Under any
                # other, the list would call a rule measured that no probe tests.
                found.append(f"{entry['heading']}: names probe {probe}, whose file tests "
                             f"'{probe_rules[probe]}'")
    for probe, rule in sorted(probe_rules.items()):
        if rule not in named.get(probe, []):
            found.append(f"probe {probe} tests '{rule}', and the entry for that heading "
                         "does not name it")
    return found


def _kind(entry):
    if entry["status"] == "none":
        return "no probe, could have one" if entry["could_be_probed"] else "no probe possible"
    return {"probed": "probed", "control": "control", "heading": "states no rule"}[entry["status"]]


def table(entries):
    """The list as text: each heading, what it is, and its probes or its reason."""
    width = max(len(e["heading"]) for e in entries) + 2
    lines = ["Heading of AGENTS.md".ljust(width) + "Status".ljust(26) + "Probes, or the reason"]
    for entry in entries:
        detail = ", ".join(entry.get("probes", [])) or entry.get("reason", "")
        if entry.get("probes") and entry.get("reason"):
            detail += f" ({entry['reason']})"
        lines.append((entry["heading"].ljust(width) + _kind(entry).ljust(26) + detail).rstrip())
    count = {}
    for entry in entries:
        count[_kind(entry)] = count.get(_kind(entry), 0) + 1
    lines.append("")
    lines.append(f"{len(entries)} heading(s): " + ", ".join(
        f"{count[k]} {k}" for k in ("probed", "control", "no probe, could have one",
                                    "no probe possible", "states no rule") if k in count) + ".")
    open_rules = [e["heading"] for e in entries
                  if e["status"] == "none" and e["could_be_probed"]]
    if open_rules:
        lines.append("Not measured, so not to be moved or reworded on the strength of a "
                     "probe run: " + "; ".join(open_rules) + ".")
    return "\n".join(lines)
