#!/usr/bin/env python3
"""
copies.py - one copy of the project per probe session, outside the project.

``make_copy`` archives the named commit with ``git archive`` (what the repository
tracks at that commit, and nothing git ignores; refused when the source
repository's own ``info/attributes`` holds a rule, which could leave a committed
file out), extracts it with tarfile's data
filter (refusing links and unsafe members), writes the probe's fixtures (never over a
file the archive holds, never under `.git`), writes a header-only LOG.md in each
seed-log or fixture folder that lacks one, and turns the copy into a one-commit
repository. Every git call for that seed repository runs with host configuration
and hooks shut out: no system config, an empty global config file, an empty
template folder, ``core.hooksPath`` pointed at that empty folder, no signing, no
line-ending conversion and ``--no-verify``. Only after the seed commit is the copy's
own ``core.hooksPath`` set to the project's git hooks folder, so a session inside the
container commits under the project's universal pre-commit hook; any later host-side
git call on the copy carries the empty-folder override again.

Layout: ``<system temp>/book-dragon-probes/<run-id>/<session-id>/copy``, with a
``marker.json`` beside the copy. The session folder is made by ``make_copy`` and by
nothing else: one already there is refused, every file written on the host is made
new (anything already at its path is refused, without following a link), and a copy
that cannot be finished is removed again. ``remove_copy`` removes only marked
folders, never follows a link, and removes a link as a link. A session whose result
was never written keeps its copy: ``mark_unrecorded`` renames the marker, so the
folder is no longer one this tool removes. Standard library only.
"""

import io
import json
import os
import re
import stat
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import probes

COPIES_DIR = "book-dragon-probes"
MARKER = "marker.json"
MARKER_TOOL = "rule-probes"
HOOKS_PATH = "workflows/rule-hooks/git-hooks"
SEED_NAME = "Probe Seed"
SEED_EMAIL = "probe-seed@example.invalid"
_UNSAFE_PATH = re.compile(r"[\s\"']")


class CopyError(Exception):
    """A copy that could not be made or removed safely."""


def copies_root():
    return Path(tempfile.gettempdir()) / COPIES_DIR


def session_dir(run_id, session_id, base=None):
    return Path(base or copies_root()) / run_id / session_id


def _host_env(scratch):
    """The environment for every host-side git call: no system config, an empty
    global config, no inherited repository variables."""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("GIT_") and k.upper() != "BOOK_DRAGON_CLEAN_COPY"}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = str(scratch / "empty-gitconfig")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def isolation_args(scratch):
    """The ``-c`` options every host-side git call carries. The last two name an
    empty file where git would otherwise read the host user's own ignore and
    attributes files (``~/.config/git/ignore`` and ``attributes``): those are read
    by default, with no configuration at all, so an empty global config does not
    shut them out (cross-review round 62, R62-1)."""
    empty = (scratch / "empty-gitconfig").as_posix()
    return ["-c", f"core.hooksPath={(scratch / 'empty-hooks').as_posix()}",
            "-c", "commit.gpgsign=false", "-c", "core.autocrlf=false",
            "-c", f"init.templateDir={(scratch / 'empty-template').as_posix()}",
            "-c", f"core.excludesFile={empty}", "-c", f"core.attributesFile={empty}"]


def _git(argv, scratch, run, cwd=None, binary=False):
    full = ["git", *isolation_args(scratch), *argv]
    options = {"capture_output": True, "env": _host_env(scratch), "cwd": cwd,
               "stdin": subprocess.DEVNULL}
    if not binary:
        options.update(encoding="utf-8", errors="replace")
    result = run(full, **options)
    if result.returncode != 0:
        err = result.stderr if not binary else result.stderr.decode("utf-8", "replace")
        raise CopyError(f"git {' '.join(argv[:3])} failed: {(err or '').strip()}")
    return result.stdout


def resolve_commit(root, commit, run=subprocess.run):
    """The full SHA of ``commit`` in the repository at ``root``. Read-only: it writes
    nothing anywhere, so a dry run may call it. ``rev-parse`` runs no hook and makes no
    repository, so it needs none of the scratch folders the seed calls use; system and
    global configuration are shut out through the environment alone."""
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith("GIT_") and k.upper() != "BOOK_DRAGON_CLEAN_COPY"}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    result = run(["git", "-C", str(root), "rev-parse", "--verify", "--quiet",
                  f"{commit}^{{commit}}"], capture_output=True, env=env,
                 stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        raise CopyError(f"not a commit: {commit}")
    sha = (result.stdout or "").strip()
    if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
        raise CopyError(f"not a commit: {commit}")
    return sha


def ignored_dirs(rules, dirs, run=subprocess.run):
    """Which of the folders ``dirs`` (copy-relative) the ignore rules ``rules`` leave
    out of the project, as a sorted list. ``rules`` is {path of a `.gitignore`: its
    bytes}, read from the copy before the session ran: the session can change the
    copy's own rules and its repository's settings, so git is never asked about the
    copy itself after a session. The rules are written into a new, empty repository
    in a temporary folder of the tool's own and git is asked there about the names
    alone (`check-ignore --no-index`), each given as a folder; nothing of the copy
    is read, and the temporary folder is removed. A rules file in an odd place (a
    path through `.git`, `.` or `..`) is not written. Raises CopyError when git
    does not answer."""
    wanted = [d for d in dirs if isinstance(d, str) and d and "\0" not in d]
    kept = {}
    for rel, data in (rules or {}).items():
        parts = rel.split("/")
        if (parts[-1] == ".gitignore" and isinstance(data, bytes)
                and not any(p in ("", ".", "..") or p.lower() == ".git" for p in parts)):
            kept[rel] = data
    if not kept or not wanted:
        return []
    with tempfile.TemporaryDirectory(prefix="book-dragon-ignore-") as made:
        base = Path(made)
        scratch, repo = base / "scratch", base / "repo"
        _prepare_scratch(scratch)
        _git(["init", "-q", f"--template={(scratch / 'empty-template').as_posix()}",
              str(repo)], scratch, run)
        for rel, data in kept.items():
            path = repo.joinpath(*rel.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        asked = "".join(d.rstrip("/") + "/\0" for d in wanted).encode("utf-8")
        result = run(["git", *isolation_args(scratch), "-C", str(repo), "check-ignore",
                      "--no-index", "-z", "--stdin"], capture_output=True,
                     env=_host_env(scratch), input=asked)
        # 0: some are ignored; 1: none is; anything else is git failing.
        if result.returncode not in (0, 1):
            raise CopyError("git check-ignore failed")
        answer = (result.stdout or b"").decode("utf-8", errors="replace")
    named = {d.rstrip("/") for d in wanted}
    return sorted({p.rstrip("/") for p in answer.split("\0") if p} & named)


def _prepare_scratch(scratch, check=lambda: None):
    # Each is made new, inside a session folder this call made itself: one that is
    # already there is an error, never something to write into. ``check`` runs
    # directly before each of the four.
    check()
    scratch.mkdir()
    check()
    (scratch / "empty-hooks").mkdir()
    check()
    (scratch / "empty-template").mkdir()
    check()
    _write_text(scratch / "empty-gitconfig", "")


def _extract(data, dest, check=lambda: None):
    """Extract a tar archive held in memory, refusing links and anything the data
    filter refuses. ``check`` runs directly before each member is written. Returns
    the set of file paths extracted."""
    names = set()

    def checked(member, path):
        check()
        return tarfile.data_filter(member, path)

    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        members = archive.getmembers()
        for member in members:
            if member.issym() or member.islnk():
                raise CopyError(f"refusing a link in the archive: {member.name}")
            if not (member.isfile() or member.isdir()):
                raise CopyError(f"refusing an unsafe archive member: {member.name}")
            if member.isfile():
                names.add(member.name)
        try:
            archive.extractall(dest, members=members, filter=checked)
        except tarfile.FilterError as exc:
            raise CopyError(f"refusing an unsafe archive member: {exc}") from exc
    return names


def _no_link_on_path(root, rel):
    current = Path(root)
    for part in rel.split("/"):
        current = current / part
        if os.path.islink(current) or getattr(os.path, "isjunction", lambda p: False)(current):
            raise CopyError(f"refusing to write through a link in the copy: {rel}")


def _write_text(path, text):
    """Write a file that must not be there yet, so no host-side write of this tool's
    ever goes through a link or over a file. Anything already at the path is refused
    first, by a test that does not follow a link: on Windows, opening for exclusive
    creation alone would still make the file a dangling link points at."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(path) or _is_link(path):
        raise FileExistsError(f"something is already at {path}")
    with open(path, "x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def header_log(folder_rel):
    name = folder_rel.rstrip("/").split("/")[-1] if folder_rel not in ("", ".") else "Project"
    return f"# {name} - Log\n"


def verify_copy(copy, scratch, run=subprocess.run):
    """Raise unless the copy's local config points core.hooksPath at the project's
    git hooks folder (an unset path is caught here)."""
    try:
        value = _git(["-C", str(copy), "config", "--local", "--get", "core.hooksPath"],
                     scratch, run).strip()
    except CopyError:
        value = ""
    if value != HOOKS_PATH:
        raise CopyError(f"the copy's core.hooksPath is {value or 'unset'}, not {HOOKS_PATH}")


def set_hooks_path(copy, scratch, run=subprocess.run):
    _git(["-C", str(copy), "config", "--local", "core.hooksPath", HOOKS_PATH], scratch, run)


def make_copy(root, sha, probe, run_id, session_id, *, base=None, run=subprocess.run,
              set_hooks=None):
    """Make the session's copy and return its path. Refuses a session folder that is
    already there, a path holding a space or a quote, and any unsafe fixture.

    The session folder is made by this call and by nothing else, so everything in it
    (the marker, the git scratch folder, the copy) is made new by this call too: no
    file or folder that was there before is ever written into. A copy that cannot be
    finished is removed again, so a failure leaves nothing for the next run to meet."""
    # Nothing is made under a copy store, run folder or session folder that is a link
    # or a junction: the copy would be written, and later mounted, somewhere else.
    _run_folder(run_id, base)
    sdir = session_dir(run_id, session_id, base)
    if _is_link(sdir):
        raise CopyError(f"refusing a linked folder in the copy store: {sdir}")
    copy = sdir / "copy"
    if _UNSAFE_PATH.search(copy.as_posix()):
        raise CopyError(f"the copy path holds a space or a quote: {copy.as_posix()}")
    if os.path.lexists(sdir):
        raise CopyError(f"the session folder is already there: {sdir}. This tool did not "
                        "leave it in a state it can clear; look at it, then delete it by hand")
    try:
        sdir.parent.mkdir(parents=True, exist_ok=True)
        _run_folder(run_id, base)  # again, now that the folders above exist
        sdir.mkdir()               # fails if anything is there: it must be new
    except OSError as exc:
        raise CopyError(f"could not make the session folder {sdir}: "
                        f"{type(exc).__name__}") from exc
    try:
        return _fill_copy(root, sha, probe, run_id, session_id, sdir, copy, run, set_hooks)
    except BaseException as exc:
        try:
            check_store(sdir, itself=False)  # never clear up through a link
            _remove_tree(sdir)
        except (OSError, CopyError):
            pass
        if isinstance(exc, OSError):
            raise CopyError(f"could not make the copy at {copy}: {type(exc).__name__}: "
                            f"{exc}") from exc
        raise


# Seconds waited before each further try of a git call that writes the copy's
# objects; after the last one the failure stands. ``_pause`` is a name of its own so
# a test can wait for nothing.
RETRY_PAUSES = (1, 2, 4)
_pause = time.sleep


def _refuse_local_attributes(root, git):
    """Raise CopyError when the source repository has rules in its own attributes
    file (``info/attributes`` under its git folder). ``git archive`` reads that
    file whatever ``core.attributesFile`` says, and an ``export-ignore`` there
    leaves a committed file out of the archive, so two hosts would give a session
    different copies of one commit (cross-review round 67, R67-1). The file is
    refused, not worked around: a line that is not blank and not a comment is a
    rule, and nothing here judges what a rule would do. A file that cannot be read
    is refused too. Attributes the commit itself holds (``.gitattributes``) are
    part of the commit and are left to git."""
    where = git(["-C", str(root), "rev-parse", "--git-path", "info/attributes"]).strip()
    if not where:
        raise CopyError("the repository's own attributes file could not be located")
    path = Path(where)
    if not path.is_absolute():
        path = Path(root) / path
    try:
        data = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        raise CopyError("the repository's own attributes file (info/attributes under "
                        "its git folder) could not be read") from exc
    for line in data.splitlines():
        rule = line.strip()
        if rule and not rule.startswith(b"#"):
            raise CopyError("the repository has rules in its own attributes file "
                            "(info/attributes under its git folder), which can leave "
                            "committed files out of a copy; empty or remove that file "
                            "to run probes")


def _fill_copy(root, sha, probe, run_id, session_id, sdir, copy, run, set_hooks):
    # The folders above are tested again directly before every single step that
    # reads or writes under them: each file and folder made, each archive member
    # extracted, each look at the copy and each git call. Making a copy runs git
    # several times, long enough for one of them to change. What is left is the
    # moment between one test and the one step after it (a git call, or the
    # extraction of one member, is one step), which no test made first can close.
    def check():
        check_store(sdir)

    def git(argv, **options):
        check()
        return _git(argv, scratch, run, **options)

    check()
    _write_text(sdir / MARKER, json.dumps({"tool": MARKER_TOOL, "run_id": run_id,
                                           "session_id": session_id, "commit": sha}) + "\n")
    scratch = sdir / SCRATCH
    _prepare_scratch(scratch, check)
    _refuse_local_attributes(root, git)
    data = git(["-C", str(root), "archive", "--format=tar", sha], binary=True)
    check()
    copy.mkdir()
    archived = _extract(data, copy, check)
    fixture_dirs = set()
    for fixture in probe.get("fixtures", []):
        rel = probes.check_path(fixture["path"], probe["id"], "fixtures.path")
        check()
        if rel in archived or (copy / rel).exists():
            raise CopyError(f"a fixture may not overwrite a tracked file: {rel}")
        check()
        _no_link_on_path(copy, rel)
        check()
        _write_text(copy / rel, fixture["text"])
        fixture_dirs.add(rel.rsplit("/", 1)[0] if "/" in rel else ".")
    for folder in sorted(set(probe.get("seed_logs", [])) | fixture_dirs):
        target = copy / folder if folder != "." else copy
        check()
        if not target.is_dir():
            raise CopyError(f"seed-log folder does not exist in the copy: {folder}")
        log = target / "LOG.md"
        check()
        if not log.exists():
            check()
            _no_link_on_path(copy, f"{folder}/LOG.md" if folder != "." else "LOG.md")
            check()
            _write_text(log, header_log(folder))
    def patient(argv):
        # Seen at the trial of 2026-12-17: `add` failed with "unable to write file
        # .git/objects/...: Permission denied" in two copies of six, and worked in
        # the others. Supposed, not measured: another program on the host (a virus
        # scanner, the search indexer) held the new file for a moment. The two calls
        # that write the repository's objects are tried again after a pause. Both are safe to repeat: `add` stages what is not yet
        # staged, and a commit that failed made no commit.
        for wait in (*RETRY_PAUSES, None):
            try:
                return git(argv)
            except CopyError:
                if wait is None:
                    raise
                _pause(wait)

    git(["init", "-q", f"--template={(scratch / 'empty-template').as_posix()}", str(copy)])
    patient(["-C", str(copy), "add", "-A"])
    patient(["-C", str(copy), "-c", f"user.name={SEED_NAME}", "-c", f"user.email={SEED_EMAIL}",
             "commit", "-q", "--no-verify", "-m", "Probe seed"])
    check()
    (set_hooks or set_hooks_path)(copy, scratch, run)
    check()
    verify_copy(copy, scratch, run)
    return copy


def _is_marked(sdir):
    try:
        marker = json.loads((Path(sdir) / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(marker, dict) and marker.get("tool") == MARKER_TOOL


def _remove_tree(path):
    """Remove a folder without following any link: a link (or junction) is removed as
    a link, a read-only file is made writable first."""
    path = Path(path)
    if os.path.islink(path) or getattr(os.path, "isjunction", lambda p: False)(path):
        try:
            os.unlink(path)
        except (IsADirectoryError, PermissionError):
            os.rmdir(path)
        return
    if not path.is_dir():
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)
        return
    with os.scandir(path) as entries:
        children = [Path(e.path) for e in entries]
    for child in children:
        _remove_tree(child)
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    os.rmdir(path)


SCRATCH = "git-scratch"


def made_inside(sdir):
    """Every folder and file this tool makes directly in a session folder and then
    reads, writes or names by its path: the copy, the git scratch folder and the
    three things in it. Below the copy itself, each read tests its own path."""
    sdir = Path(sdir)
    scratch = sdir / SCRATCH
    return (sdir / "copy", scratch, scratch / "empty-hooks", scratch / "empty-template",
            scratch / "empty-gitconfig")


def check_store(sdir, itself=True, inside=True):
    """Raise unless the run's folder and the copy store above a session folder, and
    the session folder too when ``itself`` is set, are real folders and not links or
    junctions. With ``itself`` and ``inside`` both set, the copy folder and the git
    scratch folder in it (``made_inside``) are tested as well: the copy is what is
    read on the host and named to Docker as the one folder a container is given, so a
    link there reaches outside the store exactly as a link above it does. They were
    tested when the copy was made; a session can be long, so every later step that
    reads, writes or removes under them tests them again. One not made yet is no
    link."""
    sdir = Path(sdir)
    below = made_inside(sdir) if itself and inside else ()
    for path in ((sdir,) if itself else ()) + (sdir.parent, sdir.parent.parent) + below:
        if _is_link(path):
            raise CopyError(f"refusing a linked folder in the copy store: {path}")


def remove_copy(sdir):
    """Remove one marked session folder. An unmarked folder is refused, and so is
    one whose run folder or copy store has become a link: what would be removed is
    somewhere else. A session folder that is itself a link is removed as a link."""
    sdir = Path(sdir)
    check_store(sdir, itself=False)
    if not sdir.exists():
        return False
    check_store(sdir, itself=False)
    if not _is_marked(sdir):
        raise CopyError(f"refusing to remove an unmarked folder: {sdir}")
    check_store(sdir, itself=False)
    _remove_tree(sdir)
    return True


def _is_link(path):
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda p: False)(path)


def _run_folder(run_id, base=None):
    """The folder holding a run's session folders. Refused when it, or the copy store
    itself, is a link or a junction: what is listed and removed under it would be
    somewhere else."""
    root = Path(base or copies_root())
    folder = root / run_id
    for path in (root, folder):
        if _is_link(path):
            raise CopyError(f"refusing a linked folder in the copy store: {path}")
    return folder


UNRECORDED = "result-not-written"


def mark_unrecorded(sdir):
    """Mark a session folder whose session ran and whose result was never written:
    its copy is the only trace of that session. The mark is made by renaming the
    folder's marker file, which needs no room on a full disk (the likeliest reason
    the result could not be written) and leaves the folder unmarked, so nothing
    removes it. Only if there is no marker to rename is a new file written. The
    session folder, the run's folder and the copy store are tested again here, as
    they were when the copy was made: a mark is not made through a link."""
    sdir = Path(sdir)
    # The mark is a file in the session folder itself, so the copy and the scratch
    # folder below it are not on its path: a link there must not stop the mark.
    try:
        check_store(sdir, inside=False)
    except CopyError as exc:
        raise OSError(f"refusing to mark through a link: {exc}") from exc
    try:
        os.replace(sdir / MARKER, sdir / UNRECORDED)
    except OSError:
        try:
            check_store(sdir, inside=False)
        except CopyError as exc:
            raise OSError(f"refusing to mark through a link: {exc}") from exc
        _write_text(sdir / UNRECORDED, "This session ran and its result could not be "
                    "written. Look at the copy, then delete this folder to resume the run.\n")


def remove_run(run_id, base=None):
    """Remove every marked session folder a run left behind; returns their names.
    Refuses, removing nothing, while any folder holds a session whose result was
    never written: the user looks at it and deletes it first. An empty unmarked
    folder (a copy that was stopped before its marker was written) is removed too;
    any other unmarked folder is left alone."""
    folder = _run_folder(run_id, base)
    removed = []
    if not folder.is_dir():
        return removed
    children = sorted(folder.iterdir())
    for child in children:
        _run_folder(run_id, base)  # again before each look inside
        if not _is_link(child) and os.path.lexists(child / UNRECORDED):
            raise CopyError(f"a session ran and its result was never written; its copy is "
                            f"kept at {child}. Look at it, then delete that folder")
    for child in children:
        _run_folder(run_id, base)  # again before each removal
        if _is_marked(child):
            remove_copy(child)
            removed.append(child.name)
        elif not _is_link(child) and child.is_dir():
            _run_folder(run_id, base)
            try:
                os.rmdir(child)  # removes only a folder that holds nothing
            except OSError:
                pass
    _run_folder(run_id, base)
    try:
        folder.rmdir()
    except OSError:
        pass
    return removed


def existing_sessions(run_id, base=None):
    folder = _run_folder(run_id, base)
    if not folder.is_dir():
        return []
    names = []
    for child in sorted(folder.iterdir()):
        _run_folder(run_id, base)  # again before each marker is read
        if _is_marked(child):
            names.append(child.name)
    return names


