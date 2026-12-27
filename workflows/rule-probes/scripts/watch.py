#!/usr/bin/env python3
"""
watch.py - watch one session's copy from the host while the session runs.

Some actions give the reader no way to say what they wrote: a command that runs
code of its own, a tool the reader does not know. Until now every such action that
came at or before a ranked first write made the session invalid. The watcher gives
the scorer one more fact about such an action: whether anything in the copy changed
while it ran.

``Watcher`` looks at the whole copy again and again (``poll``), on the host, from
before the provider is started until the session's last action has ended. A look
records, for every folder, file and link under the copy (`.git` included, no link
followed), its kind, its size, its modified time, its mode, its change time and
(on Windows) its attributes, as the host reports them, and counts what differs from
the look before. ``quiet(begin, end)`` is true only when a look ended at or before
``begin``, a look began at or after ``end``, and no look after the first of those,
up to and including the second, counted a change. Anything else is false: a watcher
that broke, a window no look brackets, a folder that could not be read.
``verdict(begin, end)`` gives the same answer as one of a fixed list of words
(``VERDICTS``), so a result can say why a window was not vouched for; ``quiet`` is
true exactly when the verdict is ``UNCHANGED``. ``gaps(begin, end)`` gives two
lengths of time for a window, from the last look that counted a change before it
and to the first such look after it, so the allowances can be measured against
real sessions; it judges nothing.

What a look does not count, because the project's own hooks do it on any tool call
and it is no write of the session's: anything in a `__pycache__` folder, that
folder itself, and the modified time of a folder in which a `__pycache__` folder
appeared in the same look.

What the watcher cannot see, and so what ``quiet`` never vouches for:

- a write anywhere outside the copy (the session's home, the container's own
  files): the host sees the copy and nothing else of the container;
- a change the host's file system does not report: a permission changed inside
  the container shows only where Docker's file sharing passes it to the host's
  own mode or attributes, which on a Windows host is not known to happen;
- a file rewritten with the same size and its modified time set back, on a host
  whose change time does not move with a write (Windows, where it is the time
  the file was made);
- a file made and removed again between two looks, in a folder whose own time
  was set back or in which a `__pycache__` folder appeared in that same look;
- a write the container made that the host's file system had not yet shown when
  the closing look was taken (the caller waits ``SETTLE`` first);
- a process the action left running, which writes after the window has closed.

The watcher reads names and times only. It opens no file, writes nothing, and
keeps no path: ``summary`` gives counts. Standard library only.
"""

import os
import stat
import threading
import time
from pathlib import Path

# Seconds between the end of one look and the start of the next.
PAUSE = 0.2
# Seconds allowed before an action's first sign in the provider's stream: the tool
# stamps an event when it reads it, which is at or after the provider wrote it, so
# an action may have begun a little before its stamp.
LEAD = 0.5
# Seconds allowed after an action's result was read, for a write made in the
# container to show on the host.
SETTLE = 1.0
# The longest ``stop`` waits for its closing look to be late enough.
MAX_WAIT = 5.0
# The longest ``stop`` waits for a look already under way and the closing look
# after it, together, to end.
JOIN_TIMEOUT = 120.0
IGNORED_DIR = "__pycache__"

# What ``Watcher.verdict`` answers for a window. Only the first clears an action;
# each of the others says why the looks do not show the copy unchanged. A look that
# could not read a folder or an entry counts as a change, so ``CHANGED`` covers it.
UNCHANGED = "unchanged"
CHANGED = "a look counted a change"
NO_LOOK_BEFORE = "no look ended before the window began"
NO_LOOK_AFTER = "no look began after the window ended"
# The look that began at or after the window's end is no later than the one that
# ended at or before its start: one look of no length at a window of no length.
NOT_BRACKETED = "no two looks bracket the window"
BROKEN = "the watcher broke"
NOT_STOPPED = "the watcher was not stopped"
NO_WINDOW = "the window could not be read"
VERDICTS = (UNCHANGED, CHANGED, NO_LOOK_BEFORE, NO_LOOK_AFTER, NOT_BRACKETED, BROKEN,
            NOT_STOPPED, NO_WINDOW)

_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def scan(root):
    """({path: (kind, size, modified time in ns)}, unreadable) for everything under
    ``root``, the root itself under the empty path. No link is followed and no file
    is opened. ``unreadable`` counts the folders and entries that could not be
    looked at for any reason but having gone since they were listed."""
    root = str(root)
    state, unreadable = {}, 0
    info = os.lstat(root)
    state[""] = ("dir", 0, info.st_mtime_ns, *_marks(info))
    stack = [("", root)]
    while stack:
        rel, folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                listed = [(entry.name, entry.path) for entry in entries]
        except FileNotFoundError:
            continue
        except OSError:
            unreadable += 1
            continue
        for name, path in listed:
            child = f"{rel}/{name}" if rel else name
            try:
                # Asked of the file itself, never taken from the folder's listing:
                # on Windows the listing can hold a size and a time from before the
                # last write.
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError:
                unreadable += 1
                continue
            # A junction, or any other Windows reparse point, is a link here too.
            link = stat.S_ISLNK(info.st_mode) or bool(
                getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)
            if link:
                state[child] = ("link", 0, info.st_mtime_ns, *_marks(info))
            elif stat.S_ISDIR(info.st_mode):
                state[child] = ("dir", 0, info.st_mtime_ns, *_marks(info))
                stack.append((child, path))
            else:
                state[child] = ("file", info.st_size, info.st_mtime_ns, *_marks(info))
    return state, unreadable


def _marks(info):
    """What the host keeps of an entry beside its size and modified time, so a
    change that leaves both alone is still a change (cross-review round 69, R69-1:
    a `chmod` moved neither): its mode, the time the host calls its change time
    (on Windows, the time it was made), and on Windows its attributes."""
    return (info.st_mode, info.st_ctime_ns, getattr(info, "st_file_attributes", None))


def _ignored(path):
    return IGNORED_DIR in path.split("/")


def changes(old, new):
    """How many paths differ between two looks, leaving out what the module's
    docstring says a look does not count."""
    differing = [p for p in old.keys() | new.keys() if old.get(p) != new.get(p)]
    # Folders in which a `__pycache__` folder appeared in this look: making it
    # moved the folder's own time.
    gained = set()
    for path in differing:
        if path.rsplit("/", 1)[-1] == IGNORED_DIR and path not in old:
            gained.add(path.rsplit("/", 1)[0] if "/" in path else "")
    count = 0
    for path in differing:
        if _ignored(path):
            continue
        before, after = old.get(path), new.get(path)
        if (path in gained and before and after and before[0] == after[0] == "dir"
                and (before[3], before[5]) == (after[3], after[5])):
            # Only its times moved: its mode and attributes are as they were.
            continue
        count += 1
    return count


class Watcher:
    """``check`` runs directly before every look and raises when the copy must not
    be read (the folders above it have become links). A look that cannot be made
    breaks the watcher for good: from then on ``quiet`` is false for every window.
    ``start`` makes the first look itself, so one look has always ended before the
    provider is started. Nothing here raises to the caller except ``poll`` being
    interrupted."""

    def __init__(self, copy, check=None, clock=time.monotonic, pause=PAUSE,
                 sleep=time.sleep):
        self.copy = Path(copy)
        self.check = check or (lambda: None)
        self.clock, self.pause, self.sleep = clock, pause, sleep
        self.polls = []  # (began, ended, changes counted against the look before)
        self.state = None
        self.broken = None
        self.stopped = False
        self._stop = threading.Event()
        self._thread = None

    def poll(self):
        if self.broken:
            return
        try:
            self.check()
            began = self.clock()
            state, unreadable = scan(self.copy)
            ended = self.clock()
        except Exception as exc:  # noqa: BLE001 - any failed look breaks the watcher
            # Only the fault's kind is kept: its message can hold a path.
            self.broken = type(exc).__name__
            return
        counted = 0 if self.state is None else changes(self.state, state)
        # What could not be read may have changed.
        self.polls.append((began, ended, counted + unreadable))
        self.state = state

    def start(self):
        self.poll()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while not self._stop.wait(self.pause):
            self.poll()
            if self.broken:
                return
        # The closing look, begun after ``stop`` asked for it. It is made here and
        # not by ``stop`` itself, so that the caller waits for it no longer than
        # ``JOIN_TIMEOUT`` (cross-review round 73, R73-1: made by the caller, a look
        # that stalled held the session's result back for good).
        self.poll()

    def stop(self, after=None):
        """End the watching with one closing look, begun at or after ``after`` where
        that is no more than ``MAX_WAIT`` away. Safe to call twice. No look is made
        by the caller: the watcher's thread makes the closing look, and one that has
        not ended ``JOIN_TIMEOUT`` after it was asked for breaks the watcher, so
        ``stop`` always returns."""
        if self.stopped:
            return
        self.stopped = True
        try:
            if after is not None:
                wait = min(max(0.0, after - self.clock()), MAX_WAIT)
                if wait > 0:
                    self.sleep(wait)
            self._stop.set()
            if self._thread is None:
                # Never started: the closing look is the only one, and it is still
                # made on a thread so that it cannot hold the caller.
                self._thread = threading.Thread(target=self.poll, daemon=True)
                self._thread.start()
            self._thread.join(JOIN_TIMEOUT)
            if self._thread.is_alive():
                self.broken = "a look did not end"
        except Exception as exc:  # noqa: BLE001 - the session must still be recorded
            self.broken = type(exc).__name__

    def looking(self):
        """Whether the watcher's thread is still running. After ``stop`` it is so
        only when a look, the closing one included, did not end within
        ``JOIN_TIMEOUT``: that look may still be reading the copy, and the caller
        must not remove the copy under it."""
        return self._thread is not None and self._thread.is_alive()

    def verdict(self, begin, end):
        """One of ``VERDICTS``: ``UNCHANGED`` when the looks show the copy unchanged
        from ``begin`` to ``end``, else the first reason, in the order asked here,
        that they do not. A fixed word: it names no path and holds no time."""
        if self.broken:
            return BROKEN
        if not self.stopped:
            return NOT_STOPPED
        if not all(type(v) in (int, float) for v in (begin, end)) or end < begin:
            return NO_WINDOW
        before = [i for i, poll in enumerate(self.polls) if poll[1] <= begin]
        after = [i for i, poll in enumerate(self.polls) if poll[0] >= end]
        if not before:
            return NO_LOOK_BEFORE
        if not after:
            return NO_LOOK_AFTER
        first, last = before[-1], after[0]
        if last <= first:
            return NOT_BRACKETED
        if any(self.polls[i][2] != 0 for i in range(first + 1, last + 1)):
            return CHANGED
        return UNCHANGED

    def gaps(self, begin, end):
        """How far the looks that counted a change stood from the window
        ``begin`` to ``end``, in whole milliseconds, or ``None`` where the watcher
        cannot say (it broke, was not stopped, or the window cannot be read).
        ``changed_look_before_ms`` is from the end of the last such look that ended
        at or before ``begin`` to ``begin``; ``first_change_after_ms`` is from
        ``end`` to the beginning of the first such look that ended after ``begin``,
        and is below 0 where that look began before ``end``. Each is ``None`` where
        there is no such look. Lengths of time only: no path, no time of day.

        Nothing reads these to judge a session. They are kept so the two
        allowances, ``LEAD`` and ``SETTLE``, can be measured against real sessions:
        for an action known to have written, the second says how long after its
        result the host first showed a change, and the first, where the action
        before it ended long ago, says whether a change showed before its call."""
        if (self.broken or not self.stopped
                or not all(type(v) in (int, float) for v in (begin, end)) or end < begin):
            return None
        changed = [poll for poll in self.polls if poll[2] != 0]
        before = [poll[1] for poll in changed if poll[1] <= begin]
        after = [poll[0] for poll in changed if poll[1] > begin]
        return {"changed_look_before_ms": int((begin - max(before)) * 1000) if before else None,
                "first_change_after_ms": int((min(after) - end) * 1000) if after else None}

    def quiet(self, begin, end):
        """Whether the looks show the copy unchanged from ``begin`` to ``end``."""
        return self.verdict(begin, end) == UNCHANGED

    def summary(self):
        """Counts only: nothing here names a path or holds a time of day."""
        lengths = [ended - began for began, ended, _ in self.polls]
        return {"looks": len(self.polls),
                "looks_with_a_change": sum(1 for poll in self.polls if poll[2]),
                "longest_look_ms": int(max(lengths) * 1000) if lengths else None,
                "broken": self.broken}
