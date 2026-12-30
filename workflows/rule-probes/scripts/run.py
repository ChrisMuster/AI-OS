#!/usr/bin/env python3
"""
run.py - the rule-probes command line.

  python workflows/rule-probes/scripts/run.py --image-command
  python workflows/rule-probes/scripts/run.py --trial --commit <sha> [--dry-run]
  python workflows/rule-probes/scripts/run.py --commit <sha> --max-sessions N
        [--probes a,b] [--ai claude|codex] [--repeats 3] [--dry-run]
  python workflows/rule-probes/scripts/run.py --resume <run-id>
  python workflows/rule-probes/scripts/run.py --compare <first-run-id> <second-run-id>
  python workflows/rule-probes/scripts/run.py --coverage

A full run needs ``--max-sessions``; a trial is one session per probe and provider
(twenty-four with the twelve delivered probes). Each session runs in its own container over a
new copy of the commit (see sessions.py). A usage limit, a refreshed sign-in, a
changed provider version, a fault of the tool's own, a sign-in file that cannot be
read or holds nothing to redact, a copy that cannot be made or removed, a container
that cannot be removed, or a result that cannot be written stops the run and keeps
what is written;
``--resume`` carries on with the sessions that have no result file, each in a new
copy, after removing any container and copy the stop left behind. It refuses when the
scorer version, a probe file, the image tag or the image ID has changed, when a
container cannot be removed, and while the copy of a session whose result was never
written is still there (the user looks at it and deletes it first).

A run, new or resumed, is refused before anything is written, started or logged when
the results folder, the workflow's LOG.md, or a folder above either inside the
project is a link or a junction (``refuse_links``): a write through one would land
outside the project. Every later write of a result, the manifest or a log entry makes
the same test first.

The run tries to save the provider's task events for a session beside its result,
cleaned of sign-in values (``stream_path``, written through ``write_json`` like a
result). It tries only where the provider's runner returned its events and the
sign-in file was read again and found unchanged, and the save can fail, so a result
may have no stream beside it: the result's ``stream`` field says which, ``None`` for
no attempt, ``kept`` true for a saved file, ``kept`` false for an attempt that
failed (``sessions.run_session`` and ``sessions.keep_stream``). A stream is no
result: resume goes by result files alone, and a stream found for a session about to
be run is removed first (``clear_stream``), since it is from an attempt that left no
result.

``--compare`` sets two finished runs side by side: for each probe and provider the
passes of each run as counts, with each pair that did worse in the second run
marked. It reads the two runs' manifests and result files and nothing else, and it
refuses, naming what differs, when the two were scored by different scorer versions
or when a probe that is in both was a different file in each: a pass rate measured
by another question is not the same rate moved. ``--coverage`` prints the list of
which AGENTS.md rules have a probe (``rules.py``) and ends with 1 when the list,
the headings of AGENTS.md and the probe files do not agree. Both stand alone, start
no session and need no Docker.

Every real run appends a ``started`` entry and a ``completed`` or ``failed`` entry to
the workflow's LOG.md. ``--dry-run``, ``--image-command``, ``--compare``,
``--coverage`` and argument errors write nothing. The tool never builds or pulls an
image and never passes a flag that allows paid usage. Standard library only.
"""

import argparse
import json
import os
import re
import secrets
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import checks  # noqa: E402
import copies  # noqa: E402
import probes  # noqa: E402
import report  # noqa: E402
import rules  # noqa: E402
import sessions  # noqa: E402
import watch  # noqa: E402

PROJECT_ROOT = SCRIPTS.parent.parent.parent
WORKFLOW = SCRIPTS.parent
RESULTS_DIR = WORKFLOW / "results"
LOG_PATH = WORKFLOW / "LOG.md"
AIS = ("claude", "codex")
TRIAL_REPEATS = 1


class ArgumentProblem(Exception):
    pass


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def now_stamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


class OutputRefused(Exception):
    """An output path that is, or sits under, a link: what is written there would
    land somewhere else."""


def _same(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def refuse_links(path, root):
    """Raise unless ``path``, the folder it is in, and every folder above that up to
    ``root`` (when the path is under it) is a real file or folder, not a link or a
    junction. A path that is not there yet is fine. ``root`` is required: every
    write makes the whole test, not only the run's first one. ``root`` itself and
    what is above it are not tested, and for a path that is not under ``root`` only
    the path and its folder are."""
    path = Path(os.path.abspath(path))
    chain = [path, path.parent]
    above = list(path.parent.parents)
    if any(_same(parent, root) for parent in [path.parent] + above):
        for parent in above:
            if _same(parent, root) or _same(path.parent, root):
                break
            chain.append(parent)
    for item in chain:
        if copies._is_link(item):
            raise OutputRefused(f"refusing to write through a link: {item}")


def append_log(log_path, root, action, note, clock=now_stamp):
    """Append one entry in the AGENTS.md format, its time fetched at the moment of
    writing. A missing log is created with the template header first. A log that is
    a link, or sits under one below ``root``, is refused."""
    log_path = Path(log_path)
    refuse_links(log_path, root)
    if not log_path.exists():
        log_path.parent.mkdir(parents=True, exist_ok=True)
        refuse_links(log_path, root)
        with open(log_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("# Rule Probes - Log\n")
    existing = log_path.read_bytes()
    prefix = "" if existing.endswith(b"\n") or not existing else "\n"
    entry = f"[{clock()}] | Actor: Biblio | Action: {action} | Note: {note}\n"
    with open(log_path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(prefix + entry)


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------
def write_json(path, root, data):
    """Write through a temporary file and a rename, so a file that is there is
    replaced whole. A path that is a link, or sits under one below ``root``, is
    refused before and after its folder is made. The temporary file is made new:
    anything already at its name, a link included, is refused, not written through.
    A write that fails tries to remove its temporary file; where that is refused
    the file stays and the fault raised carries ``part_file_left``."""
    path = Path(path)
    refuse_links(path, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    refuse_links(path, root)
    temporary = path.with_name(path.name + f".{secrets.token_hex(4)}.tmp")
    # Tested without following a link first: on Windows, exclusive creation through
    # a dangling link makes the link's target.
    if os.path.lexists(temporary) or copies._is_link(temporary):
        raise OutputRefused(f"refusing to write over what is already there: {temporary}")
    handle = open(temporary, "x", encoding="utf-8", newline="\n")
    # From here the temporary file is this call's own. If the write, the close or
    # the rename fails, its removal is tried, so that a write that failed (for want
    # of room, or because the rename was refused) does not leave a part file
    # holding the room the next write needs: a session's stream is large, and its
    # result is written after it. The removal can be refused too; the file then
    # stays, and the fault raised says so (see below).
    try:
        try:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        finally:
            handle.close()
        os.replace(temporary, path)
    except BaseException as exc:
        # The removal is tried more than once, since what refused the rename (a
        # sharing violation on Windows) may refuse the removal too for a moment.
        # If the file is still there, the fault that is raised again says so
        # (``part_file_left``), so the caller can record that a file was left
        # and it does not go unreported (cross-review round 87, R87-2).
        if not _remove_temporary(temporary):
            try:
                exc.part_file_left = True
            except Exception:  # noqa: BLE001 - a fault that takes no attribute
                pass
        raise


REMOVE_TRIES = 3
REMOVE_WAIT = 0.1


def _remove_temporary(temporary):
    """Remove a temporary file of this module's own making, trying again after a
    short wait when the removal is refused. True when nothing is left at its name."""
    for attempt in range(REMOVE_TRIES):
        try:
            os.remove(temporary)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if attempt + 1 < REMOVE_TRIES:
                time.sleep(REMOVE_WAIT)
    return not os.path.lexists(temporary)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


# The forms this tool generates. Both become parts of paths, so nothing else is taken.
RUN_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{4}")
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*--[a-z]+--\d+")


def manifest_path(results_dir, run_id):
    return Path(results_dir) / f"{run_id}.run.json"


def result_path(results_dir, run_id, session_id):
    return Path(results_dir) / f"{run_id}--{session_id}.json"


def stream_path(results_dir, run_id, session_id):
    """Where a session's raw provider events are kept, beside its result. A session
    id ends in a number, so this name is no session's result and no run's manifest."""
    return Path(results_dir) / f"{run_id}--{session_id}.stream.json"


def clear_stream(path, root):
    """Remove a stream file left at ``path``. Called for a session about to be run,
    which has no result: a stream found for it is from an attempt that wrote its
    stream and never its result, and left in place it would stand beside the new
    attempt's result as if it were that attempt's. Nothing is removed through a
    link."""
    refuse_links(path, root)
    if os.path.lexists(path):
        os.remove(path)


def load_results(results_dir, run_id, session_ids):
    found = []
    for sid in session_ids:
        path = result_path(results_dir, run_id, sid)
        if path.is_file():
            found.append(read_json(path))
    return found


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------
def parser():
    p = argparse.ArgumentParser(description="Measure whether an AI follows a rule of AGENTS.md.")
    p.add_argument("--commit", help="the commit to test")
    p.add_argument("--probes", help="comma-separated probe ids (default: all)")
    p.add_argument("--ai", choices=AIS, help="only this provider (default: both)")
    p.add_argument("--repeats", type=int, help="sessions per probe and provider (default 3)")
    p.add_argument("--max-sessions", type=int, help="the most sessions to start (required "
                   "outside trial)")
    p.add_argument("--trial", action="store_true", help="one session per probe and provider")
    p.add_argument("--resume", metavar="RUN_ID", help="carry on with a stopped run")
    p.add_argument("--dry-run", action="store_true", help="print each copy and container; "
                   "make and start nothing")
    p.add_argument("--image-command", action="store_true",
                   help="print the docker build command for the image and exit")
    p.add_argument("--compare", nargs=2, metavar=("FIRST_RUN_ID", "SECOND_RUN_ID"),
                   help="set two finished runs side by side and mark what did worse in "
                        "the second; starts nothing")
    p.add_argument("--coverage", action="store_true",
                   help="print which AGENTS.md rules have a probe; starts nothing")
    return p


def plan_sessions(probe_ids, ais, repeats, limit):
    planned = [f"{probe}--{ai}--{n}" for probe in probe_ids for ai in ais
               for n in range(1, repeats + 1)]
    return planned[:limit] if limit is not None else planned


def split_session(session_id):
    probe, ai, n = session_id.rsplit("--", 2)
    return probe, ai, int(n)


def validate(args):
    if args.compare or args.coverage:
        # Each reads what is there and does nothing else, so an option that asks for
        # a run beside one would be accepted and then ignored: it is refused instead.
        if (args.commit or args.trial or args.probes or args.ai or args.resume
                or args.max_sessions is not None or args.repeats is not None
                or args.dry_run or args.image_command
                or (args.compare and args.coverage)):
            raise ArgumentProblem("--compare and --coverage each stand alone, with no "
                                  "other option")
        return
    if args.image_command:
        return
    if args.resume:
        # A resumed run carries on with every unfinished session of its manifest, so
        # a fresh limit would be accepted and then ignored: it is refused instead.
        if (args.commit or args.trial or args.probes or args.ai
                or args.max_sessions is not None or args.repeats is not None):
            raise ArgumentProblem("--resume takes only the run id (and --dry-run); it runs "
                                  "every unfinished session of that run")
        return
    if not args.commit:
        raise ArgumentProblem("--commit is required")
    if args.repeats is None:
        args.repeats = 3
    if args.repeats < 1:
        raise ArgumentProblem("--repeats must be at least 1")
    if args.max_sessions is not None and args.max_sessions < 1:
        raise ArgumentProblem("--max-sessions must be at least 1")
    if not args.trial and args.max_sessions is None:
        raise ArgumentProblem("--max-sessions is required outside --trial: no session is "
                              "started without a stated limit")


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------
def host_codex_config(home):
    base = Path(os.environ.get("CODEX_HOME") or Path(home) / ".codex")
    path = base / "config.toml"
    if not path.is_file():
        return {}
    return tomllib.loads(path.read_text(encoding="utf-8"))


class Env:
    """Everything a run touches outside its arguments, so tests replace it."""

    def __init__(self, root=PROJECT_ROOT, results_dir=RESULTS_DIR, log_path=LOG_PATH,
                 runner=None, copies_base=None, home=None, probes_dir=None,
                 session_fn=None, make_copy=None, out=None, clock=now_stamp,
                 coverage_path=None):
        self.root = Path(root)
        self.results_dir = Path(results_dir)
        self.log_path = Path(log_path)
        # A real run watches each session's copy from the host (`watch.py`); a
        # runner handed in by a test does only what that test gave it.
        self.runner = runner or sessions.Runner(watch=watch.Watcher)
        self.copies_base = copies_base
        self.home = Path(home) if home else Path.home()
        self.probes_dir = probes_dir
        self.session_fn = session_fn or sessions.run_session
        self.make_copy = make_copy or copies.make_copy
        self.out = out or sys.stdout
        self.clock = clock
        self.coverage_path = coverage_path

    def say(self, text):
        print(text, file=self.out)


# ---------------------------------------------------------------------------
# Reading what is there: the coverage list, and two runs side by side
# ---------------------------------------------------------------------------
def show_coverage(env):
    """Print which AGENTS.md rules have a probe. Returns 0 when the list, the
    headings of AGENTS.md and the probe files agree, 1 when they do not, and 2 when
    one of the three cannot be read. Writes nothing."""
    try:
        entries = rules.load(env.coverage_path)
        headings = rules.agents_headings((env.root / "AGENTS.md").read_text(encoding="utf-8"))
        loaded = probes.load_all(None, env.probes_dir)
    except (rules.CoverageError, probes.ProbeError, OSError, UnicodeDecodeError) as exc:
        env.say(f"error: {exc}")
        return 2
    env.say(rules.table(entries))
    found = rules.problems(entries, headings,
                           {pid: probe["rule"] for pid, (probe, _) in loaded.items()})
    if found:
        env.say("")
        env.say(f"The list does not agree with AGENTS.md and the probe files "
                f"({len(found)} difference(s)):")
        for line in found:
            env.say(f"  {line}")
        return 1
    return 0


RESULTS = ("pass", "fail", "invalid")


def _finished_run(env, run_id):
    """The manifest and the results of one run, for comparing. Raises
    ``ArgumentProblem`` when the id is not one this tool makes, when there is no
    such run, or when what is on disk is not what this tool writes."""
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ArgumentProblem("--compare takes two run ids as this tool prints them "
                              "(YYYYMMDD-HHMMSS-xxxx)")
    mpath = manifest_path(env.results_dir, run_id)
    if not mpath.is_file():
        raise ArgumentProblem(f"no run {run_id} in {env.results_dir}")
    try:
        manifest = read_json(mpath)
    except (OSError, ValueError):
        manifest = None
    listed = manifest.get("sessions") if isinstance(manifest, dict) else None
    hashes = manifest.get("probe_hashes") if isinstance(manifest, dict) else None
    named = manifest.get("probes") if isinstance(manifest, dict) else None
    if (not isinstance(manifest, dict) or manifest.get("run_id") != run_id
            or not isinstance(listed, list)
            or not all(isinstance(s, str) and SESSION_ID.fullmatch(s) for s in listed)
            or len(set(listed)) != len(listed)
            or not isinstance(hashes, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in hashes.items())
            or not isinstance(named, list)
            or not all(isinstance(p, str) for p in named)
            or len(set(named)) != len(named)
            # The probes the run names, the probes it holds a hash for and the
            # probes of its sessions are one set as the tool writes them: a
            # session whose probe has no hash could not be held to the rule that
            # two runs are compared on the same probe file.
            or set(named) != set(hashes)
            or not {split_session(s)[0] for s in listed} <= set(hashes)
            or not isinstance(manifest.get("scorer_version"), str)):
        raise ArgumentProblem(f"the manifest of run {run_id} is not one this tool wrote")
    # Each result is read from the file its session's id names and must say it is
    # that session's: a result that names another session, probe or provider would
    # be counted under a pair it was never a session of.
    results = []
    for sid in listed:
        path = result_path(env.results_dir, run_id, sid)
        if not path.is_file():
            continue
        try:
            r = read_json(path)
        except (OSError, ValueError):
            r = None
        probe, ai, _ = split_session(sid)
        if not (isinstance(r, dict) and r.get("session_id") == sid
                and r.get("probe") == probe and r.get("ai") == ai
                # A saved result is one of the three words. A session that was never
                # judged has no result file at all, so an empty or missing result
                # is a file this tool did not write.
                and isinstance(r.get("result"), str)
                and r["result"] in RESULTS and r.get("run_id") == run_id
                # A judged session names the scorer that judged it. Only a session
                # that never reached scoring (an invalid one) may name none.
                and (isinstance(r.get("scorer_version"), str) and r["scorer_version"]
                     if r["result"] != "invalid"
                     else r.get("scorer_version") is None
                     or isinstance(r.get("scorer_version"), str))):
            raise ArgumentProblem(f"a result file of run {run_id} is not one this tool wrote")
        results.append(r)
    return manifest, results


def compare_runs(env, first_id, second_id):
    """Set two runs side by side. Returns 0 when they were compared, 1 when the
    comparison is refused, 2 when a run cannot be found or read. Writes nothing."""
    if first_id == second_id:
        env.say("error: --compare takes two different runs")
        return 2
    try:
        first, first_results = _finished_run(env, first_id)
        second, second_results = _finished_run(env, second_id)
    except ArgumentProblem as exc:
        env.say(f"error: {exc}")
        return 2
    refusals = []
    versions = {}
    for run_id, manifest, results in ((first_id, first, first_results),
                                      (second_id, second, second_results)):
        # A judged result names the scorer that judged it (_finished_run refuses
        # one that does not); an invalid one that names none never reached scoring.
        versions[run_id] = sorted({manifest["scorer_version"]}
                                  | {r["scorer_version"] for r in results
                                     if isinstance(r.get("scorer_version"), str)})
    if len({v for found in versions.values() for v in found}) > 1:
        refusals.append("the sessions were not all scored by one scorer version ("
                        + "; ".join(f"run {run_id}: {', '.join(found)}"
                                    for run_id, found in versions.items()) + ")")
    changed = sorted(pid for pid in set(first["probe_hashes"]) & set(second["probe_hashes"])
                     if first["probe_hashes"][pid] != second["probe_hashes"][pid])
    if changed:
        refusals.append("the probe file differs between the two runs for: "
                        + ", ".join(changed))
    if refusals:
        env.say("refused: " + "; ".join(refusals) + ". Two pass rates are compared only "
                "when the same probe files were scored the same way.")
        return 1
    for word, run_id, manifest, results in (("First", first_id, first, first_results),
                                            ("Second", second_id, second, second_results)):
        env.say(f"{word} run {run_id}: {manifest.get('mode')}, commit "
                f"{str(manifest.get('commit'))[:12]}, {len(results)} of "
                f"{len(manifest['sessions'])} session(s) with a result.")
    env.say("")
    # The pairs each run set out to run, so that a pair neither run saved a result
    # for is still shown, as not compared.
    scheduled = [{split_session(s)[:2] for s in m["sessions"]} for m in (first, second)]
    text, _ = report.compare(first_results, second_results, first_id, second_id, *scheduled)
    env.say(text)
    only = sorted(set(first["probe_hashes"]) ^ set(second["probe_hashes"]))
    if only:
        env.say("In one run only, so not compared: " + ", ".join(only) + ".")
    return 0


def _run_sessions(env, manifest, loaded, todo, run_id):
    """Run the sessions in ``todo``; returns the stop reason, or None."""
    for session_id in todo:
        probe_id, ai, n = split_session(session_id)
        probe, path = loaded[probe_id]
        sdir = copies.session_dir(run_id, session_id, env.copies_base)
        # A sign-in file that cannot be read, or a copy that cannot be made, stops the
        # run with its reason before any session starts, like any other stop.
        try:
            signin = sessions.host_signin_path(ai, env.home).read_bytes()
        except OSError as exc:
            return f"the sign-in file for {ai} could not be read ({type(exc).__name__})"
        spath = stream_path(env.results_dir, run_id, session_id)
        try:
            clear_stream(spath, env.root)
        except (OSError, OutputRefused) as exc:
            return (f"a stream file left by an earlier attempt at session {session_id} "
                    f"could not be removed ({type(exc).__name__})")
        try:
            copy = env.make_copy(env.root, manifest["commit"], probe, run_id, session_id,
                                 base=env.copies_base)
        except copies.CopyError as exc:
            return f"no copy could be made for session {session_id}: {exc}"
        base = {"run_id": run_id, "session_id": session_id, "probe": probe_id, "ai": ai,
                "n": n, "commit": manifest["commit"], "image_id": manifest["image_id"],
                "image_tag": manifest["image_tag"], "scorer_version": checks.SCORER_VERSION,
                "probe_hash": manifest["probe_hashes"][probe_id]}
        versions = manifest["provider_versions"]
        before = dict(versions)
        try:
            env.session_fn(runner=env.runner, probe=probe, provider=ai, copy=copy,
                           session_dir=sdir, run_id=run_id, session_id=session_id,
                           image_tag=manifest["image_tag"], image_id=manifest["image_id"],
                           versions=versions, signin_bytes=signin, live_root=env.root,
                           host_codex_config=host_codex_config(env.home) if ai == "codex" else {},
                           write_result=lambda r: write_json(
                               result_path(env.results_dir, run_id, session_id),
                               env.root, r),
                           write_stream=lambda events, spath=spath: write_json(
                               spath, env.root,
                               {"run_id": run_id, "session_id": session_id,
                                "events": events}),
                           base_result=base)
        except sessions.StopRun as stop:
            return stop.reason
        finally:
            if versions != before:
                write_json(manifest_path(env.results_dir, run_id), env.root, manifest)
    return None


def run(argv=None, env=None):
    env = env or Env()
    args = parser().parse_args(argv)
    try:
        validate(args)
    except ArgumentProblem as exc:
        env.say(f"error: {exc}")
        return 2
    if args.coverage:
        return show_coverage(env)
    if args.compare:
        return compare_runs(env, *args.compare)
    if args.image_command:
        env.say("Run from the project root, with Docker Desktop running (its builder is "
                "BuildKit, which the build needs). The line runs as it is in PowerShell or "
                "a POSIX shell:")
        env.say(sessions.display_command(sessions.image_command(env.root)))
        return 0

    tag = sessions.image_tag(env.root)
    if args.resume:
        run_id = args.resume
        # The id becomes part of file and folder paths, and resume removes folders:
        # anything but an id this tool generates is refused before any lookup.
        if not RUN_ID.fullmatch(run_id):
            env.say("error: --resume takes a run id as this tool prints it "
                    "(YYYYMMDD-HHMMSS-xxxx)")
            return 2
        mpath = manifest_path(env.results_dir, run_id)
        if not mpath.is_file():
            env.say(f"error: no run {run_id} in {env.results_dir}")
            return 2
        manifest = read_json(mpath)
        listed = manifest.get("sessions") if isinstance(manifest, dict) else None
        if (not isinstance(manifest, dict) or manifest.get("run_id") != run_id
                or not isinstance(listed, list)
                or not all(isinstance(s, str) and SESSION_ID.fullmatch(s) for s in listed)):
            env.say(f"error: the manifest of run {run_id} is not one this tool wrote")
            return 2
        try:
            loaded = probes.load_all(manifest["probes"], env.probes_dir)
        except probes.ProbeError as exc:
            env.say(f"error: {exc}")
            return 2
        todo = [s for s in manifest["sessions"]
                if not result_path(env.results_dir, run_id, s).is_file()]
        mode = "resume"
    else:
        try:
            loaded = probes.load_all(args.probes.split(",") if args.probes else None,
                                     env.probes_dir)
            sha = copies.resolve_commit(env.root, args.commit)
        except (probes.ProbeError, copies.CopyError) as exc:
            env.say(f"error: {exc}")
            return 2
        ais = [args.ai] if args.ai else list(AIS)
        repeats = TRIAL_REPEATS if args.trial else args.repeats
        limit = args.max_sessions
        if args.trial and limit is None:
            limit = len(loaded) * len(ais)
        run_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
        manifest = {"run_id": run_id, "mode": "trial" if args.trial else "full",
                    "commit": sha, "probes": sorted(loaded), "ais": ais, "repeats": repeats,
                    "max_sessions": limit, "scorer_version": checks.SCORER_VERSION,
                    "image_tag": tag, "image_id": None, "provider_versions": {},
                    "probe_hashes": {pid: probes.probe_hash(path)
                                     for pid, (_, path) in loaded.items()},
                    "sessions": plan_sessions(sorted(loaded), ais, repeats, limit),
                    "full_sessions": len(loaded) * len(ais) * 3}
        todo = list(manifest["sessions"])
        mode = manifest["mode"]

    if args.dry_run:
        for session_id in todo:
            sdir = copies.session_dir(run_id, session_id, env.copies_base)
            env.say(f"[DRY RUN] would copy commit {manifest['commit']} to {sdir / 'copy'}")
            env.say(f"[DRY RUN] would start container "
                    f"{sessions.container_name(run_id, session_id)} from {tag} with "
                    f"-v {(sdir / 'copy').as_posix()}:/work")
        env.say(f"[DRY RUN] {len(todo)} session(s); nothing was made, started or logged.")
        return 0

    # Every host path this run writes outside the copy store is checked before the
    # first write, the log's own entry included: a link at any of them, or above them
    # inside the project, would carry session records somewhere else.
    try:
        refuse_links(env.log_path, env.root)
        refuse_links(manifest_path(env.results_dir, run_id), env.root)
    except OutputRefused as exc:
        env.say(f"refused: {exc}. Nothing was written, started or logged.")
        return 1

    note = (f"Rule-probes run {run_id} started: mode {mode}, commit {manifest['commit'][:12]}, "
            f"session limit {len(todo)}" + (f", resuming run {run_id}" if args.resume else "")
            + ".")
    append_log(env.log_path, env.root, "started", note, env.clock)
    outcome, reason = "failed", "an unexpected error"
    try:
        try:
            image_id = sessions.preflight(env.runner, tag, env.root)
        except sessions.Refusal as exc:
            reason = str(exc)
            env.say(f"refused: {exc}")
            return 1
        if args.resume:
            changed = []
            if manifest["scorer_version"] != checks.SCORER_VERSION:
                changed.append("scorer version")
            for pid, (_, path) in loaded.items():
                if manifest["probe_hashes"].get(pid) != probes.probe_hash(path):
                    changed.append(f"probe file {pid}")
            if manifest["image_tag"] != tag:
                changed.append("image tag")
            if manifest["image_id"] != image_id:
                changed.append("image ID")
            if changed:
                reason = "resume refused: " + ", ".join(changed) + " changed"
                env.say(f"refused: {reason}")
                return 1
            try:
                removed = sessions.remove_run_containers(env.runner, run_id)
            except sessions.Refusal as exc:
                reason = f"resume refused: {exc}"
                env.say(f"refused: {exc}")
                return 1
            try:
                left = copies.remove_run(run_id, env.copies_base)
            except copies.CopyError as exc:
                reason = f"resume refused: {exc}"
                env.say(f"refused: {exc}")
                return 1
            if removed or left:
                env.say(f"Removed {len(removed)} container(s) and {len(left)} copy folder(s) "
                        "left by the stop.")
        else:
            manifest["image_id"] = image_id
            write_json(manifest_path(env.results_dir, run_id), env.root, manifest)
        for ai in {split_session(s)[1] for s in todo}:
            if not sessions.host_signin_path(ai, env.home).is_file():
                reason = f"no sign-in file for {ai} on the host; sign in there first"
                env.say(f"refused: {reason}")
                return 1
        stop = _run_sessions(env, manifest, loaded, todo, run_id)
        results = load_results(env.results_dir, run_id, manifest["sessions"])
        env.say(report.table(results))
        if manifest["mode"] == "trial":
            env.say("")
            env.say(report.trial_report(results, manifest["full_sessions"]))
        if stop:
            reason = f"{stop}; resume with --resume {run_id}"
            env.say(f"Stopped: {reason}")
            return 1
        found = report.totals(results)
        outcome = "completed"
        reason = (f"{found['pass']} pass, {found['fail']} fail, {found['invalid']} invalid "
                  f"of {len(manifest['sessions'])} session(s)")
        return 0
    except OutputRefused as exc:
        # An output path became a link while the run was going: nothing more is
        # written there, and the run stops like any other stop.
        outcome = "failed"
        reason = f"{exc}; look at that path, then resume with --resume {run_id}"
        env.say(f"Stopped: {reason}")
        return 1
    except Exception as exc:
        reason = f"an unexpected error: {type(exc).__name__}: {exc}"
        raise
    finally:
        note = f"Rule-probes run {run_id} {outcome}: {reason}"
        try:
            append_log(env.log_path, env.root, outcome,
                       note if note.endswith(".") else note + ".", env.clock)
        except OutputRefused as exc:
            # The log itself is now behind a link: say so, and write nothing through it.
            env.say(f"The run's end entry was not logged: {exc}. It would have read: {note}")


def main(argv=None):
    sys.stdout.reconfigure(encoding="utf-8")
    return run(argv)


if __name__ == "__main__":
    sys.exit(main())
