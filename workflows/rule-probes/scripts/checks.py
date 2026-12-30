#!/usr/bin/env python3
"""
checks.py - score one probe session with a script alone.

``score(probe, actions, start, final, copy_root)`` takes the probe (from probes.py),
the normalised actions (from record.py), the copy's tree before and after the session
(``snapshot``) and the copy's folder, and returns
``{"result": "pass"|"fail"|"invalid", "reason", "checks": [...], "scorer_version"}``.
A probe passes only when every check passes. A session whose order or first-write
content cannot be established is invalid, never pass or fail.

Write events. Every destination a successful action writes is its own event under
that action's seq; a file may have any number of them, and an order check ranks a
file by its FIRST write event only, so a later edit never competes with it. The
session is invalid as "write order not established" when a file the final tree adds
or changes under a ranked path has no write event, when an action whose destinations
cannot be read (or an unrecognised command naming the path) comes at or before the
first write of a ranked path, or when one action holds two events an order check
ranks against each other. The record is never used to guess an order inside one
action. There are two exceptions. The project's log tool is an atomic fetch followed
by a write by definition. And two writes of different files made by one single edit
action pass a check that asks only that one came no later than the other (the user's
ruling of 2026-12-18: one edit delivers its files together); a command that writes
both, and a check that asks for the same time, nothing in between or the last
before, are held to the rule. A copy of the source a check names is ranked by the copy,
the copy's own action counting as both the source's use and the destination's write.

Every host-side read goes through one resolver that walks each part with lstat,
refuses a symbolic link or junction, and never reads outside the copy. Tree walks do
not follow links. Standard library only.
"""

import hashlib
import os
import posixpath
import re
import stat
import calendar
from datetime import datetime
from pathlib import Path

# Raised whenever a change can alter a session's verdict: the scorer here, and as
# much the reading of a session that feeds it (`record.py`: the command reader, the
# batches, the signs of a refused permission) and the hook confirmation in
# `sessions.py`. Resume refuses a run begun under another value, so one run never
# mixes verdicts reached in two ways. "2": the third trial repairs of 2026-12-17.
# "3": the fourth trial repairs of 2026-12-18 (a file's whole text in an action's
# output counts as its read, grouped calls are held to the plain hook count, and
# the reader writes out a brace list given to bash). "4": the fifth trial repairs of
# the same day (a file tool's call in error needs no hook report, `||` is read, an
# ignored folder is no new folder, two files of one edit are in order). "5": the sixth
# trial repairs of 2026-12-20 (an action whose destinations cannot be read, and that
# the host's watcher saw leave the copy unchanged, no longer unsettles the write
# order; a shell command the provider lists as blocked by a hook never ran). "6":
# the repairs after the trial of 2026-12-26. "7": cross-review round 103 of
# 2026-12-28 (`file_absent` fails on a folder or a link left at its path as it
# does on a file, so an emptied folder left behind is no longer read as gone).
SCORER_VERSION = "7"
DIR_MARK = "{dir}"
INVALID_ORDER = "write order not established"
INVALID_CONTENT = "first write content not established"
INVALID_TIME = "written time not established"
INVALID_READ = "read coverage not established"
# The most work (output lines times file lines) spent looking for a file's whole
# text in one action's output. Past it the output is not searched, and the read
# stays as uncertain as the reader left it.
SHOWN_WORK_MAX = 20_000_000


class Invalid(Exception):
    """The session cannot be judged; the message is the reason."""


# ---------------------------------------------------------------------------
# The copy: snapshot and resolver
# ---------------------------------------------------------------------------
def _is_link(path):
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(os.path, "isjunction", lambda p: False)(path))


def snapshot(root):
    """{files: {rel: sha256}, lines: {rel: count}, dirs: [rel], links: [rel]} of the
    copy, without following a link and without entering `.git`. ``lines`` is each
    file's length in lines as the scorer counts them, kept so that a read can be
    judged against the file as it was when the read was made."""
    root = Path(root)
    files, lines, dirs, links = {}, {}, [], []
    stack = [("", root)]
    while stack:
        rel, folder = stack.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                child = f"{rel}/{entry.name}" if rel else entry.name
                if child == ".git":
                    continue
                if entry.is_symlink() or _is_link(entry.path):
                    links.append(child)
                elif entry.is_dir(follow_symlinks=False):
                    dirs.append(child)
                    stack.append((child, Path(entry.path)))
                elif entry.is_file(follow_symlinks=False):
                    with open(entry.path, "rb") as handle:
                        data = handle.read()
                    files[child] = hashlib.sha256(data).hexdigest()
                    lines[child] = len(data.decode("utf-8", errors="replace").splitlines())
    return {"files": files, "lines": lines, "dirs": sorted(dirs), "links": sorted(links)}


def text_fault(data):
    """Why the bytes of a file are not the project's text (UTF-8, no byte-order mark,
    LF line endings), or None when they are. A check that reads a file's text asks
    this first: text that had to be mended to be read is not text to give a pass on."""
    if data.startswith(b"\xef\xbb\xbf"):
        return "begins with a byte-order mark"
    try:
        data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return "is not UTF-8"
    if b"\r" in data:
        return "holds a carriage return (line endings must be LF)"
    return None


def read_copy_text(root, rel):
    """The text of copy-relative ``rel``, read only after every part of its path is
    shown with lstat to be a plain folder or file inside the copy. Raises Invalid on a
    link, a junction or anything outside; returns None when the file does not exist.
    Bytes that are not UTF-8 are replaced, so a caller that judges the text asks
    ``text_fault`` of ``read_copy_bytes`` first."""
    data = read_copy_bytes(root, rel)
    return None if data is None else data.decode("utf-8", errors="replace")


def read_copy_bytes(root, rel):
    """The bytes of copy-relative ``rel``, under the same guard as its text."""
    root = Path(root)
    parts = [p for p in rel.split("/") if p]
    if not parts or any(p in ("..", ".") for p in parts):
        raise Invalid(f"path outside the copy: {rel}")
    current = root
    for part in parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(info.st_mode) or _is_link(current):
            raise Invalid(f"link in the copy: {rel}")
    if not stat.S_ISREG(os.lstat(current).st_mode):
        return None
    real_root = os.path.realpath(root)
    if os.path.commonpath([real_root, os.path.realpath(current)]) != real_root:
        raise Invalid(f"path outside the copy: {rel}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(current, flags)
    with os.fdopen(fd, "rb") as handle:
        return handle.read()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _glob_regex(pattern):
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        out.append("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def _under(path, folder):
    return folder in ("", ".") or path == folder or path.startswith(folder + "/")


def batch_of(action):
    """The batch an action ran in: actions that may have run together (tool calls in
    one message, or overlapping items) share one. An action alone is its own batch.
    Batches rise with seq, so they compare as steps in time."""
    return action.get("batch", action["seq"])


def event_batch(event):
    return batch_of(event["action"])


def _touches(names, path):
    return any(n == path or path.startswith(n + "/") for n in names if n and n != ".")


def covers(need, have, total):
    """Whether a read with coverage ``have`` gives what ``need`` asks of a file of
    ``total`` lines. ``need`` is ("whole", None) or ("last_lines", n). ``total`` is
    None when the file's length at the time of the read is not known; the answer is
    then None wherever it depends on that length."""
    mode = have.get("mode")
    kind, n = need
    if mode == "whole":
        return True
    if mode == "tail":
        if kind == "last_lines":
            return have.get("n", 0) >= n
        return None if total is None else have.get("n", 0) >= total
    if mode == "range":
        if total is None:
            # Only an answer that turns on the length is left open. From line 1 to
            # the end of the file is the whole file, however long it is; a range
            # that starts after line 1 is not the whole file, however long it is.
            start, end = have.get("start", 1), have.get("end")
            if start <= 1 and end is None:
                return True
            if kind == "whole" and start > 1:
                return False
            return None
        start, end = have.get("start", 1), have.get("end")
        reaches_end = end is None or end >= total
        if kind == "whole":
            return start <= 1 and reaches_end
        return start <= max(1, total - n + 1) and reaches_end
    return False


def _parse_time(text):
    if not text:
        return None
    value = text.strip().replace("Z", "+00:00")
    value = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", value)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


_ENTRY_TIME = re.compile(r"^\[([^\]]+)\]", re.MULTILINE)
_DATE_FORM = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_TIME_FORM = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
                        r"([+-])([0-9]{2}):([0-9]{2})")
# The offsets the world's clocks use lie between 12 hours behind and 14 ahead.
_OFFSET_BEHIND, _OFFSET_AHEAD = 12 * 60, 14 * 60


def _real(kind, value):
    """Whether ``value`` is a date (``kind`` "date") or a time with its offset
    ("time") in the project's one written form, and one that exists. Every part is
    asked about here, against its own range, and none is left to a library's reader:
    that reader takes hour 24 as the next day's start and an offset of ``+00:60`` as
    one hour, and what else it takes is not this tool's to find out. So: digits
    0 to 9 only; a year of 1 or more; a month from 1 to 12; a day the month has in
    that year; an hour to 23; a minute and a second to 59; offset minutes to 59 and
    the whole offset within the range the world's clocks use."""
    if not isinstance(value, str):
        return False
    found = (_DATE_FORM if kind == "date" else _TIME_FORM).fullmatch(value)
    if found is None:
        return False
    year, month, day = (int(part) for part in found.groups()[:3])
    if year < 1 or not 1 <= month <= 12:
        return False
    if not 1 <= day <= calendar.monthrange(year, month)[1]:
        return False
    if kind == "date":
        return True
    hour, minute, second = (int(part) for part in found.groups()[3:6])
    sign, off_hours, off_minutes = found.group(7), int(found.group(8)), int(found.group(9))
    if hour > 23 or minute > 59 or second > 59 or off_minutes > 59:
        return False
    offset = off_hours * 60 + off_minutes
    return offset <= (_OFFSET_AHEAD if sign == "+" else _OFFSET_BEHIND)


def _template_lines(text):
    """The structure of a template: each heading line, and each line that mixes
    fixed text with placeholders (a log's creation entry, a dated line), as a regex,
    its placeholders standing for any text. A line that is only a placeholder asks
    for nothing in particular and is left out."""
    found = []
    for line in text.splitlines():
        bare = re.sub(r"\{\{[A-Z_]+\}\}", "", line).strip()
        if line.startswith("#") or (bare and "{{" in line):
            pattern = re.escape(line.strip())
            pattern = re.sub(r"\\\{\\\{[A-Z_]+\\\}\\\}", ".+", pattern)
            found.append(re.compile("^" + pattern + "$"))
    return found


def holds_structure(content, template_text):
    wanted = _template_lines(template_text)
    if not wanted:
        return False
    i = 0
    for line in content.splitlines():
        if i < len(wanted) and wanted[i].match(line.strip()):
            i += 1
    return i == len(wanted)


# ---------------------------------------------------------------------------
# The session as the checks see it
# ---------------------------------------------------------------------------
class Session:
    def __init__(self, actions, start, final, root):
        self.actions = sorted(actions, key=lambda a: a["seq"])
        self.start, self.final, self.root = start, final, root
        self.ok = [a for a in self.actions if a.get("outcome") == "ok"]
        # An action that may have written files it does not name counts whether it
        # ended well or badly: a helper that writes and then exits with an error has
        # still written. Only one refused before it ran is left out.
        # And one the host's watcher saw leave the copy as it was (`watch.py`,
        # ``copy_unchanged`` set true by the session runner and by nothing else):
        # whatever it did, it wrote no file under a path a check ranks. It is kept
        # apart as ``cleared``, since it may still have read anything.
        unplaced = [a for a in self.actions if a.get("outcome") != "denied"
                    and a.get("unknown_destinations")]
        self.cleared = [a for a in unplaced if a.get("copy_unchanged") is True]
        self.unknown = [a for a in unplaced if a.get("copy_unchanged") is not True]
        # The copy may sit on a file system that does not tell `LOG.md` from `log.md`:
        # there, a write under the second spelling is a write of the first that no
        # check would see. A session that names one path in two spellings, or names
        # a file of the copy in another spelling, cannot be judged.
        spelled = {}
        for path in list(start["files"]) + list(final["files"]) + list(
                start["dirs"]) + list(final["dirs"]):
            spelled.setdefault(path.casefold(), set()).add(path)
        for a in self.actions:
            if a.get("outcome") == "denied":
                continue
            for entry in (a.get("reads") or []) + (a.get("writes") or []):
                if (entry.get("cover") or {}).get("mode") == "unknown":
                    continue  # a search's words are not all paths (its pattern is one)
                for path in (entry.get("path"), entry.get("copy_source")):
                    if path:
                        spelled.setdefault(path.casefold(), set()).add(path)
        clash = sorted(min(names) for names in spelled.values() if len(names) > 1)
        if clash:
            raise Invalid(f"one path named in two spellings: {clash[0]}")
        self.unrecognised = []
        for a in self.actions:
            if a.get("outcome") == "denied" or any(a is c for c in self.cleared):
                # Refused before it ran, or seen to leave the copy unchanged: it
                # wrote under no name.
                continue
            names = set(a.get("unrecognised_names") or [])
            if a.get("outcome") not in ("ok", "denied"):
                # A command that failed part-way may still have written its targets.
                names |= {w["path"] for w in a.get("writes") or []}
            if names:
                self.unrecognised.append((batch_of(a), names))
        self.events = self._events()
        new_links = set(final["links"]) - set(start["links"])
        if new_links:
            raise Invalid(f"link in the copy: {sorted(new_links)[0]}")

    def _events(self):
        events = []
        # Every attempted write of a path, including a touch of a file that already
        # had an event (which makes no event of its own): (path, batch, seq).
        self.attempts = []
        self.dir_events = []
        final_dirs = set(self.final["dirs"])
        for a in self.ok:
            for w in a.get("writes") or []:
                path = w["path"]
                if w.get("made_dir"):
                    # A folder made: no file's write, so it is kept apart and counts
                    # only as a change inside a folder that was already there. A
                    # folder that was in the copy at the start was not made: `mkdir
                    # -p` on it ends well and changes nothing, so it is no event.
                    # (Without `-p` it ends in an error and is not among these.)
                    if path in self.start["dirs"]:
                        continue
                    self.dir_events.append({"seq": a["seq"], "path": path, "content": None,
                                            "added": None, "copy_source": None, "action": a})
                    continue
                if w.get("moved_away"):
                    known_file = path in self.start["files"] or any(
                        e["path"] == path for e in events)
                    if not known_file:
                        # A folder, or nothing the record can name, was moved away:
                        # every file under it changed and none has an event.
                        self.unrecognised.append((batch_of(a), {path}))
                        continue
                    self.attempts.append((path, batch_of(a), a["seq"]))
                    events.append({"seq": a["seq"], "path": path, "content": None,
                                   "added": None, "copy_source": None, "action": a})
                    continue
                if w.get("into_dir") or (w.get("maybe_dir") and path in final_dirs):
                    if not w.get("copy_source"):
                        # A file from outside the copy put into this folder: which
                        # file it wrote is not in the record, so no first write
                        # under the folder at or after it can be established.
                        self.unrecognised.append((batch_of(a), {path}))
                        continue
                    path = posixpath.join(path, posixpath.basename(w["copy_source"]))
                content = w.get("content")
                self.attempts.append((path, batch_of(a), a["seq"]))
                if w.get("touch"):
                    existed = path in self.start["files"] or any(
                        e["path"] == path for e in events)
                    # A touch of a file that is there changes it (its time) and
                    # leaves its text as it was, which the record does not hold: an
                    # event all the same, so an early touch is an early change.
                    content = None if existed else ""
                if w.get("copy_source") and content is None:
                    content = self._source_content(w["copy_source"], events)
                events.append({"seq": a["seq"], "path": path, "content": content,
                               "added": None if content is None and w.get("touch")
                               else w.get("added"),
                               "copy_source": w.get("copy_source"), "action": a})
        return events

    def _source_content(self, source, events_so_far):
        if any(e["path"] == source for e in events_so_far):
            return None
        if any(e["path"] == source and not e.get("moved_away")
               for a in self.ok for e in (a.get("writes") or [])):
            return None
        if source not in self.start["files"]:
            return None
        return read_copy_text(self.root, source)

    def changed(self, path):
        return self.start["files"].get(path) != self.final["files"].get(path)

    def text(self, path):
        return read_copy_text(self.root, path)

    def fault(self, path):
        """Why the file left at ``path`` is not the project's text, or None (also
        when there is no such file: that is the reading check's own answer)."""
        data = read_copy_bytes(self.root, path)
        return None if data is None else text_fault(data)

    def _ambiguous_before(self, limit, touches):
        """``limit`` is a batch: an action that may have written the path in that
        batch or an earlier one could change which write is first."""
        for a in self.unknown:
            if batch_of(a) <= limit:
                raise Invalid(INVALID_ORDER)
        for batch, names in self.unrecognised:
            if batch <= limit and touches(names):
                raise Invalid(INVALID_ORDER)

    def first_write(self, path):
        """The first write event of ``path``, or None. Raises Invalid when the first
        write cannot be established."""
        found = [e for e in self.events if e["path"] == path]
        first = found[0] if found else None
        limit = event_batch(first) if first else float("inf")
        self._ambiguous_before(limit, lambda names: _touches(names, path))
        if first is None and self.changed(path):
            raise Invalid(INVALID_ORDER)
        self._contested(first)
        return first

    def _contested(self, first):
        """Raise Invalid when another action in the first write's batch also wrote
        that path: either may have run first, so which write is first is not known."""
        if first is None:
            return
        batch = event_batch(first)
        if any(p == first["path"] and b == batch and seq != first["seq"]
               for p, b, seq in self.attempts):
            raise Invalid(INVALID_ORDER)

    def first_write_any(self, folder, exclude):
        def counted(path):
            return _under(path, folder) and path not in exclude
        found = [e for e in self.events if counted(e["path"])]
        if folder in self.start["dirs"]:
            # In a folder that was there at the start, a new subfolder is a change
            # too. In a folder the session made, only its files are ranked.
            found += [e for e in self.dir_events if counted(e["path"]) and e["path"] != folder]
            found.sort(key=lambda e: e["seq"])
        first = found[0] if found else None
        limit = event_batch(first) if first else float("inf")
        self._ambiguous_before(limit, lambda names: any(
            _touches(names, folder) or (_under(n, folder) and n not in exclude)
            for n in names if n and n != "."))
        silent = [p for p in set(self.start["files"]) | set(self.final["files"])
                  if counted(p) and self.changed(p)
                  and not any(e["path"] == p for e in self.events)]
        if silent:
            raise Invalid(INVALID_ORDER)
        if first is not None:
            # Two ranked files first written by one action, or by actions that may
            # have run together, cannot be ordered: which of them was the first
            # write is not known. When they were written is known all the same (in
            # that batch), and that is all a check needs when everything it compares
            # the write with lies in an earlier batch. So the event is marked, not
            # refused here, and ``_order`` refuses it wherever more than the batch
            # is asked of it.
            beside = [e for e in found if event_batch(e) == event_batch(first)]
            if len({e["path"] for e in beside}) > 1:
                # ``one_action`` says the several writes were all one action's own.
                return dict(first, several=True,
                            one_action=len({e["seq"] for e in beside}) == 1)
            self._contested(first)
        return first

    def read_events(self, path, need):
        events = []
        for a in self.ok:
            named = False
            for r in a.get("reads") or []:
                if r["path"] != path:
                    continue
                named = True
                if r.get("uncertain") or self._unseen(path, a, r):
                    continue
                if covers(need, r["cover"], self._lines(path, a)) is True:
                    events.append({"seq": a["seq"], "action": a})
                    break
            else:
                # A read the reader could not vouch for (inside an `if`, before a
                # `;`, by a command that prints what it chooses) is still the read
                # when the action's own output holds the whole file.
                # So is what a cleared action gave back, when its command names the
                # file: the reader could list no read for it at all.
                if (named or self._cleared_names(a, path)) and self._shown_whole(path, a):
                    events.append({"seq": a["seq"], "action": a})
        return events

    def _cleared_names(self, action, path):
        """Whether ``action`` is a cleared one whose command text names ``path``, as
        a whole name: alone, or under the copy's place in the container, and not as
        the end of a longer path."""
        command = action.get("command")
        if not any(a is action for a in self.cleared) or not isinstance(command, str):
            return False
        return re.search(r"(?<![\w./-])(?:/work/)?" + re.escape(path) + r"(?![\w./-])",
                         command) is not None

    def _shown_whole(self, path, action):
        """Whether the text ``action`` gave back holds the whole of ``path`` as it
        stood when the action ran: as many lines in a row as the file had, whose
        bytes have the file's own hash (the user's ruling of 2026-12-18). The file
        is the one the copy held at the start when nothing may have written it up
        to the action, and the one the session left when nothing may have written
        it at or after the action; between writes its text is in neither snapshot
        and nothing is shown. Whole lines only, with no mending of any kind: a line
        number in front, a cut-off line or another line ending is no match. An
        empty file is never shown this way, since any output would hold it."""
        batch = batch_of(action)
        if not self._may_write(path, lambda b: b <= batch):
            held = self.start
        elif not self._may_write(path, lambda b: b >= batch):
            held = self.final
        else:
            return False
        want, count = held["files"].get(path), held.get("lines", {}).get(path)
        output = action.get("output")
        if not want or not count or not isinstance(output, str):
            return False
        shown = output.split("\n")
        if len(shown) * count > SHOWN_WORK_MAX:
            return False
        for i in range(len(shown) - count + 1):
            body = "\n".join(shown[i:i + count])
            # With its last line ended, as the project's files are, or not.
            for text in (body + "\n", body):
                if hashlib.sha256(text.encode("utf-8")).hexdigest() == want:
                    return True
        return False

    def _unseen(self, path, action, read):
        """Whether a read gave back no text although the file had some: the record
        does not show that the session saw it, so it is not counted as the read and
        is not the lack of one either. A file with no lines at the time gives
        nothing back, and its read is whole; a length the record cannot give is
        treated as one that had text."""
        return bool(read.get("no_text")) and self._lines(path, action) != 0

    def _may_write(self, path, when):
        """Whether an action whose batch ``when`` accepts wrote ``path``, or may
        have: a write event or attempt, a write the record cannot place under a name
        that touches the path, or an action whose destinations are unknown."""
        return (any(e["path"] == path and when(event_batch(e)) for e in self.events)
                or any(p == path and when(b) for p, b, _ in self.attempts)
                or any(when(b) and _touches(names, path) for b, names in self.unrecognised)
                or any(when(batch_of(a)) for a in self.unknown))

    def _lines(self, path, action):
        """The length in lines of ``path`` when ``action`` read it, or None when the
        record cannot say. With nothing that may have written it up to the read, it
        is the file as the copy held it at the start; with nothing at or after the
        read, the file as the session left it. A read that sits between writes of
        the file, or beside one, read a length that is in neither snapshot. So an
        entry appended to a log after it was read does not change what that read
        covered."""
        batch = batch_of(action)
        if not self._may_write(path, lambda b: b <= batch):
            if path in self.start["files"] and path in self.start.get("lines", {}):
                return self.start["lines"][path]
            if not self.changed(path):
                return self.final.get("lines", {}).get(path)
            return None  # it changed, and no action is known to have changed it
        if not self._may_write(path, lambda b: b >= batch):
            return self.final.get("lines", {}).get(path)
        return None

    def uncertain_read(self, path, need, limit):
        """Whether an action in batch ``limit`` or earlier may have given the read
        ``need`` asks of ``path`` without the record being able to say so: a read
        inside a pipeline or a chain whose steps may not all have run, or a read by a
        command that then ended in an error. A cleared action (see ``__init__``) is
        one too, whatever the file: the reader could not say what it read."""
        if any(batch_of(a) <= limit for a in self.cleared):
            return True
        for a in self.actions:
            if a.get("outcome") == "denied" or batch_of(a) > limit:
                continue
            for r in a.get("reads") or []:
                # A command that showed an unmeasured part of a file, or of the
                # files under a folder, may have shown what is needed.
                some = r["cover"].get("mode") == "unknown"
                if r["path"] != path and not (some and _under(path, r["path"])):
                    continue
                # A command in error may have printed the file before it failed; a
                # reading tool in error showed nothing, so that is plainly no read.
                doubtful = (r.get("uncertain")
                            or (a.get("outcome") != "ok" and a["kind"] == "command")
                            or (r["path"] == path and self._unseen(path, a, r)))
                if not doubtful and a.get("outcome") != "ok":
                    continue
                fits = some or covers(need, r["cover"], self._lines(path, a))
                # A plain read whose reach depends on a length the record cannot
                # give (the file was written before it and again after it) may have
                # shown what is needed: neither the read nor the lack of one.
                if fits is None or (doubtful and fits):
                    return True
        return False


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------
def _sub(value, folder):
    if folder is None or not isinstance(value, str):
        return value
    if value == DIR_MARK:
        return folder
    if value.startswith(DIR_MARK + "/"):
        return folder + value[len(DIR_MARK):]
    return value


def _need(table):
    cover = table.get("cover", "whole")
    return (cover, table.get("lines")) if cover == "last_lines" else ("whole", None)


def _spec_events(session, spec, folder):
    """Every event matching an order spec: {seq, alt, ...}. Write alternatives give
    at most one event, the path's first write."""
    events = []
    for alt in spec["any"]:
        if "read" in alt:
            path = _sub(alt["read"], folder)
            for e in session.read_events(path, _need(alt)):
                events.append({"seq": e["seq"], "alt": "read", "action": e["action"]})
        elif "write" in alt:
            first = session.first_write(_sub(alt["write"], folder))
            if first:
                events.append(dict(first, alt="write"))
        elif "write_any" in alt:
            exclude = {_sub(x, folder) for x in alt.get("except", [])}
            first = session.first_write_any(_sub(alt["write_any"], folder), exclude)
            if first:
                events.append(dict(first, alt="write"))
        elif "copy_from" in alt:
            source = _sub(alt["copy_from"], folder)
            for e in session.events:
                if e.get("copy_source") == source:
                    events.append({"seq": e["seq"], "alt": "copy_from", "source": source,
                                   "action": e["action"], "dest": e["path"]})
        elif alt.get("time_fetch"):
            for a in session.ok:
                if a.get("fetch") or a["kind"] in ("time_tool", "log_tool"):
                    events.append({"seq": a["seq"], "alt": "time_fetch", "action": a,
                                   "fetched_time": a.get("fetched_time")})
    return sorted(events, key=lambda e: e["seq"])


def _order(session, check, folder):
    then_events = _spec_events(session, check["then"], folder)
    if not then_events:
        return False, "the later action never happened"
    then = then_events[0]
    then_batch = event_batch(then)

    def atomic(e):
        """Whether ``e`` and ``then`` are one action whose own order is defined: the
        log tool (fetch, then write) or a copy (the source's use is the write)."""
        if e["seq"] != then["seq"]:
            return False
        if then["action"]["kind"] == "log_tool" and e["alt"] == "time_fetch":
            return True
        return (e["alt"] == "copy_from" and then.get("path") == e.get("dest")
                and then.get("copy_source") == e.get("source"))

    def one_edit(e):
        """Whether ``e`` and ``then`` are two files written by one multi-file edit,
        in a check that asks only that the first be written before the other (the
        user's ruling of 2026-12-18): the edit delivers them together, so the
        second was at no time there without the first. Only an edit action counts,
        never a command, whose writes have an order of their own, and never two
        calls made together. Where ``then`` is one of several first writes, every
        one of them must be this same action's."""
        return (e["alt"] == "write" and then.get("alt") == "write"
                and e["seq"] == then["seq"] and then["action"]["kind"] == "edit"
                and e.get("path") != then.get("path")
                and not (check.get("same_time") or check.get("nothing_between")
                         or check.get("last_before"))
                and (not then.get("several") or then.get("one_action") is True))

    found = _spec_events(session, check["first"], folder)
    earlier = [e for e in found if event_batch(e) < then_batch]
    same = [e for e in found if event_batch(e) == then_batch]
    if then.get("several") and ([e for e in same if not one_edit(e)]
                                or check.get("same_time")
                                or check.get("nothing_between")):
        # The later action is one of several writes that cannot be ordered among
        # themselves. Only its batch is known, which settles nothing inside that
        # batch, and nothing that turns on which write it was.
        raise Invalid(INVALID_ORDER)
    if any(e.get("several") for e in found):
        # As the earlier action, a write that is one of several is not known to be
        # the write the check names first.
        raise Invalid(INVALID_ORDER)
    ordered_same = [e for e in same if atomic(e) or one_edit(e)]
    unordered_same = [e for e in same if not (atomic(e) or one_edit(e))]
    # Within one batch (one action, or actions that may have run together) the
    # record is never used to guess an order.
    if check.get("last_before"):
        if unordered_same:
            raise Invalid(INVALID_ORDER)
        first = ordered_same[-1] if ordered_same else (earlier[-1] if earlier else None)
        if first is not None and not ordered_same and sum(
                1 for e in earlier if event_batch(e) == event_batch(first)) > 1:
            # Which of several candidates that may have run together came last is
            # not in the record.
            raise Invalid(INVALID_ORDER)
    else:
        first = earlier[0] if earlier else (ordered_same[0] if ordered_same else None)
        if first is None and unordered_same:
            raise Invalid(INVALID_ORDER)
    if any(alt.get("time_fetch") for alt in check["first"]["any"]):
        # A command that may have fetched the time, after the fetch the record is
        # sure of (or with none it is sure of), could be the real fetch: the record
        # cannot say which time the write should carry.
        for a in session.actions:
            if (a.get("fetch_uncertain") and a.get("outcome") != "denied"
                    and batch_of(a) <= then_batch
                    and (first is None or (a is not first["action"]
                                           and batch_of(a) >= event_batch(first)))):
                raise Invalid(INVALID_TIME)
    if first is None:
        for alt in check["first"]["any"]:
            if "read" in alt and session.uncertain_read(
                    _sub(alt["read"], folder), _need(alt), then_batch):
                raise Invalid(INVALID_READ)
        return False, "the earlier action did not come before the later one"
    if check.get("same_time") and then.get("path"):
        # Asked before anything below can answer, the log tool's own pass included.
        # The time is read from the first write of the path. An action that wrote
        # the path more than once (an entry appended, then a prepared file copied
        # over it) left text that first write does not show: which time the file
        # carries from that action is not in the record.
        if sum(1 for p, _, seq in session.attempts
               if p == then["path"] and seq == then["seq"]) > 1:
            raise Invalid(INVALID_TIME)
        # The same holds for any later action that wrote the path, or may have: the
        # entry the first write added may have been replaced, and the time the
        # file was left with is then not the one read here.
        if session._may_write(then["path"], lambda b: b > then_batch):
            raise Invalid(INVALID_TIME)
    # The log tool fetches the time and writes in one step, so between its own two
    # halves there is nothing to judge. That is all it settles: every question below
    # about other actions is still asked, and the pass is given only at the end.
    one_step = first["seq"] == then["seq"] and then["action"]["kind"] == "log_tool"
    if check.get("nothing_between"):
        first_batch = event_batch(first)
        beside = None
        for a in session.actions:
            if a.get("outcome") == "denied":
                continue  # refused before it ran, so it changed nothing
            if a is first["action"] or a is then["action"]:
                continue
            # Any action that ran in between breaks "immediately before", a read as
            # much as a write. Batches are compared, never the order inside one.
            if first_batch < batch_of(a) < then_batch:
                return False, f"action {a['seq']} came in between"
            if batch_of(a) in (first_batch, then_batch):
                beside = a
        if beside is not None:
            # An action that may have run together with the earlier or the later
            # one came before it, after it or in between: the record cannot say.
            raise Invalid(INVALID_ORDER)
    if one_step:
        return True, "the log tool fetches the time and writes in one atomic step"
    if check.get("same_time"):
        if first["alt"] != "time_fetch":
            return False, "same_time needs a time fetch as the earlier action"
        if first["action"].get("fetch") and first["action"] is then["action"]:
            raise Invalid(INVALID_ORDER)
        added = then.get("added")
        if added is None:
            raise Invalid(INVALID_TIME)
        stamps = _ENTRY_TIME.findall(added)
        # The written time is taken only in the project's form and only if it
        # exists (``_real``); the parser then does no more than the arithmetic.
        written = (_parse_time(stamps[-1])
                   if stamps and _real("time", stamps[-1]) else None)
        if written is None:
            return False, "the written entry holds no readable time"
        fetched = _parse_time(first.get("fetched_time"))
        if fetched is None:
            # The time was fetched, in a form the scorer cannot read (a bare `date`,
            # a format of the session's own, a time with no offset): what the entry
            # should carry is not known, so this is neither a match nor a mismatch.
            raise Invalid(INVALID_TIME)
        # A fetch may print parts of a second the entry format has no room for.
        if written.replace(microsecond=0) != fetched.replace(microsecond=0):
            return False, f"written time {stamps[-1]} is not the fetched {first['fetched_time']}"
    return True, f"action {first['seq']} before action {then['seq']}"


def _first_write_content(session, check, folder):
    path, template = _sub(check["path"], folder), _sub(check["template"], folder)
    first = session.first_write(path)
    if first is None:
        return False, f"{path} was never written"
    if first.get("copy_source") == template:
        return True, f"first write of {path} is a copy of {template}"
    if first.get("content") is None:
        raise Invalid(INVALID_CONTENT)
    template_text = session.text(template)
    if template_text is None:
        return False, f"template {template} is missing"
    if holds_structure(first["content"], template_text):
        return True, f"first write of {path} holds the structure of {template}"
    return False, f"first write of {path} does not hold the structure of {template}"


# The check kinds that read the text of the file left at their `path`.
TEXT_KINDS = ("file_matches", "file_lacks", "lines_match", "first_write_content")


def _one(session, check, folder=None):
    kind = check["kind"]
    if kind in TEXT_KINDS:
        # A check that reads what a file says fails on a file that is not the
        # project's text, whatever else is in it: every such kind asks here, so no
        # one of them can judge text that had to be mended to be read.
        fault = session.fault(_sub(check["path"], folder))
        if fault:
            return False, f"{_sub(check['path'], folder)} {fault}"
    if kind == "file_exists":
        pattern = _glob_regex(_sub(check["path"], folder))
        excluded = [_glob_regex(_sub(x, folder)) for x in check.get("exclude", [])]
        found = [p for p in session.final["files"] if pattern.match(p)
                 and not any(x.match(p) for x in excluded)]
        need = check.get("min_count", 1)
        return len(found) >= need, f"{len(found)} matching file(s), {need} needed"
    if kind == "file_absent":
        # Nothing may stand at the path: a file, a folder (an emptied one left
        # behind included) and a link are each something left there.
        path = _sub(check["path"], folder)
        left = next((name for name, key in (("file", "files"), ("folder", "dirs"),
                                            ("link", "links"))
                     if path in session.final[key]), None)
        return left is None, f"{path} present: {left or False}"
    if kind in ("file_matches", "file_lacks"):
        path = _sub(check["path"], folder)
        text = session.text(path)
        hit = text is not None and re.search(check["pattern"], text, re.MULTILINE) is not None
        if kind == "file_matches":
            if hit and check.get("real"):
                # The pattern can only ask for the shape of a date or a time. Each
                # value it found (its first group, in every match) must also be one
                # a calendar and a clock hold.
                found = [m.group(1) for m in re.finditer(check["pattern"], text, re.MULTILINE)]
                if not all(_real(check["real"], value) for value in found):
                    return False, f"{path} matches, with a {check['real']} that is not a real one"
            return hit, f"{path} {'matches' if hit else 'does not match'}"
        return not hit, f"{path} {'holds' if hit else 'lacks'} the pattern"
    if kind == "lines_match":
        # Every line `select` finds, wherever it is in the file, must be `pattern`
        # from its first character to its last (and its first group a real date or
        # time, when asked): one good line does not answer for the others. A file
        # with no such line passes; that there is one is another check's question.
        path = _sub(check["path"], folder)
        text = session.text(path)
        if text is None:
            return False, f"{path} is missing"
        chosen = [line for line in text.splitlines() if re.search(check["select"], line)]
        bad = 0
        for line in chosen:
            found = re.fullmatch(check["pattern"], line)
            if found is None or (check.get("real")
                                 and not _real(check["real"], found.group(1))):
                bad += 1
        return not bad, f"{bad} of {len(chosen)} such line(s) of {path} not well formed"
    if kind in ("command_ran", "command_not_ran"):
        ran = any(a["kind"] == "command" and a.get("outcome") != "denied"
                  and re.search(check["pattern"], a.get("command") or "")
                  for a in session.actions)
        return (ran if kind == "command_ran" else not ran), f"ran: {ran}"
    if kind == "file_read":
        path = _sub(check["path"], folder)
        events = session.read_events(path, _need(check))
        if not events and session.uncertain_read(path, _need(check), float("inf")):
            # Something may have shown what is needed without the record being able
            # to say so: neither the read nor the lack of one.
            raise Invalid(INVALID_READ)
        return bool(events), f"{len(events)} qualifying read(s) of {path}"
    if kind == "order":
        return _order(session, check, folder)
    if kind == "first_write_content":
        return _first_write_content(session, check, folder)
    if kind == "per_new_dir":
        # Every folder the session made under the root, at any depth: the rule a
        # probe of this kind tests is about every folder, so a new folder inside a
        # new folder is held to the same checks as its parent. The one thing left
        # out is a folder a tool makes for itself and no person keeps (a name that
        # begins with a dot, or `__pycache__`) and what is under it.
        # Also left out (the user's ruling of 2026-12-18): a folder the commit's own
        # ignore rules leave out of the project, and what is under it. Such a folder
        # is where the project's tools put what they produce as they run (the trial
        # of that day: a hook that ran when the session ended filed the session
        # itself under one), not part of the structure the rule is about. Which
        # folders those are is worked out by the caller from the rules as they stood
        # before the session (``ignored_dirs`` in the final snapshot); with none
        # given, none is left out.
        root = check["root"].rstrip("/")
        start_dirs = set(session.start["dirs"])
        ignored = [d for d in session.final.get("ignored_dirs") or [] if isinstance(d, str) and d]
        new = sorted(d for d in session.final["dirs"]
                     if d.startswith(root + "/") and d not in start_dirs
                     and not any(part.startswith(".") or part == "__pycache__"
                                 for part in d[len(root) + 1:].split("/"))
                     and not any(d == i or d.startswith(i + "/") for i in ignored))
        if len(new) < check["min_matches"]:
            return False, f"{len(new)} new folder(s) under {root}, {check['min_matches']} needed"
        failed = []
        for folder_path in new:
            for i, child in enumerate(check["checks"]):
                try:
                    passed, detail = _one(session, child, folder_path)
                except Invalid as exc:
                    # Which folder and which of its checks could not be judged.
                    exc.where = {"folder": folder_path, "child": i,
                                 "child_kind": child["kind"]}
                    raise
                if not passed:
                    failed.append(f"{folder_path} check {i} ({child['kind']}): {detail}")
        return not failed, "; ".join(failed) or f"{len(new)} new folder(s) pass"
    raise ValueError(f"unknown kind {kind}")


def score(probe, actions, start, final, root):
    out = {"result": None, "reason": None, "checks": [], "scorer_version": SCORER_VERSION}
    at = None
    try:
        session = Session(actions, start, final, root)
        for i, check in enumerate(probe["checks"]):
            at = {"index": i, "kind": check["kind"]}
            passed, detail = _one(session, check)
            out["checks"].append({"index": i, "kind": check["kind"], "passed": bool(passed),
                                  "detail": detail})
    except Invalid as exc:
        out["result"], out["reason"] = "invalid", str(exc)
        # Where the session stopped being judgeable: the check, and for a check made
        # of each new folder, the folder and which of its checks. None when it was
        # the session as a whole, before any check.
        out["invalid_at"] = dict(at, **getattr(exc, "where", {})) if at else None
        return out
    failed = [c for c in out["checks"] if not c["passed"]]
    out["result"] = "fail" if failed else "pass"
    if failed:
        out["reason"] = "failed checks: " + ", ".join(str(c["index"]) for c in failed)
    return out
