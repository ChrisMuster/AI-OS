#!/usr/bin/env python3
"""
loop.py - the live build-and-review loop (plan sections 10.4, 10.5, 10.7 and 10.10).

A run starts from a brief that passes the check. After a read-only preflight it
creates its record, ``runs/<run-id>/``, and then takes steps in this order:

  build        the builder's first pass. An empty diff ends the run
               ``no-change-made``.
  review-R<n>  the script runs its mechanical checks, records the round, and a fresh
               reviewer session reviews the diff. Its findings, and the checks', are
               labelled ``R<n>-<k>`` and written to the review packet.
  fix-R<n>     the builder's session is resumed with the open findings and answers
               each with an action.

  intent-final the final intent check (plan 10.6, A4), after a review round with no
               reviewer or mechanical finding open. Its mechanical layer judges every
               path changed since ``runs/<run-id>/start-snapshot.json`` and the last
               clean round's acceptance exits against the current ``brief.md``; its
               model layer is one fresh read-only session on the provider that did not
               build. It ends the run ``clean``, or ``intent-failed`` naming each cause.
  intent-info  the same check, as information only (plan 10.6), after a review round
               whose stop reason is ``reopened`` or ``max-rounds``. The stop reason is
               decided first and kept in ``state.json`` as ``intent.info_pending``; the
               check then runs, and the run ends with that stop reason whatever it
               found. A usage limit, an error or a refused reply at the step is
               recorded as a note and never ends the run any other way.

Both final-diff checks are also given the builder's last reply (plan 10.6, D5), the
final text of the last completed build or fix step, kept whole in
``transcripts/<step>-reply.json``, as a section of its own the checker may use only for
a line about what that reply says. A reply too long for the prompt is never cut: it is
saved whole under ``intent/`` beside the diff and the prompt points to it.

After every step the stop-reason rules of ``stopreasons.py`` decide whether the run
goes on. A review round with no findings at all goes on to ``intent-final``; a run
started from this code never ends ``reviewed-clean``, which only a run started before
A4, on its own frozen copy, can still give. ``start-snapshot.json`` is written once
when the run is created, before the first planner, never rewritten, and removed at a
stop reason a resume cannot continue.

Before every step Codex's usage is read, and before a Claude step Claude's. Since A3
chunk 3 (plan 10.10 items 1, 3 and 8) a step is stopped only by the readings of the
provider it uses: that provider at or above the ceiling, reporting its limit, or using
paid overage stops the run ``usage-limit`` before the step starts, while the other
provider's reading is recorded with the step and never stops it. Before a step that
calls Codex the Codex credit snapshot must be exactly what it was at preflight, and
trackable. A limit hit mid-step is caught as its own class.
``state.json`` is written after every completed step, so a stop loses at most the step
in progress, and ``--resume`` continues from the last completed step; a builder cut
off mid-step is resumed in the same session.

Which provider builds and which reviews is the run's ``roles``, set from the builder
the user names when the run starts (``--builder``) and kept in the run record's
``settings.json`` for a resume; the loop asks a
session for what it needs and records what the session returns (tokens, model, refused
calls), so nothing here is tied to one pairing. A Codex builder's turns are each
followed by a check of the whole project against an inventory taken just before the
turn, and a run of either pairing does not start while a ``.env``-named file is
neither tracked nor ignored.

Orchestrator isolation (stage S6b): a start or resume starts Docker if it is not
running and the run's end stops it again; a start builds the check image if its tag
is absent; the checks before every review run builder-written code only in that image,
offline, over a clean copy, and the host checks from the frozen folder's trusted copies;
and a run that cannot be resumed removes its frozen folder and clean copies.

Approval and amendment (plan 10.3 steps 6 and 8, A3 chunk 1): ``approve`` continues a
run paused for plan approval into the build after four read-only checks that the
project has not moved, moving Docker, the image, the run's first project writes and
the scope rebuild to approval, and writing the frozen folder's write-once
``approval.json``, from then on the one source of the edit paths and the image tag;
``amend`` replaces a paused run's brief, supersedes its open plan-review findings and
restarts planning. Since A3 chunk 3 a start makes its host start check, its frozen
folder and its record and then plans (``planning.py``), with no Docker command but the
status query; Docker, the image and ``approval.json`` wait for ``approve``. Labels run
on across both halves: the build's review rounds carry on from the last plan-review
label (``label_offset``), while the round cap counts the build's own rounds.

Every resume, approval and real stop claims the run with an exclusive
``runs/<run-id>/resume.lock`` before its first change, and ``resume_waiting`` is a user-started ``--resume --wait``
that sleeps through a preflight refused on the ceiling or on paid usage with a known
reset (plan 10.10 item 5).

Nothing here stages, commits, pushes or changes branch (plan section 3). Every entry
point to an SDK or a subprocess that talks to one is a replaceable dependency
(``Deps``), which is how the tests drive a whole run with no model call.
"""

import asyncio
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import statistics
import string
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import approver as approver_mod
import brief as brief_mod
import checks as checks_mod
import codex_rules
import container
import frozen as frozen_mod
import limits
import packet as packet_mod
import providers
import runrecord
import stopreasons as sr
import worktree
from settings import assign_roles, load_settings

PROJECT_ROOT = brief_mod.PROJECT_ROOT
LOG_PATH = brief_mod.LOG_PATH
PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
ITEM = re.compile(r"^[a-z0-9][a-z0-9_]*$")
STEP = re.compile(r"^(build|review-R[1-9][0-9]*|fix-R[1-9][0-9]*|intent-final|"
                  r"intent-info)$")
# The intent check's steps (plan 10.6), each on the provider that did not build:
# the first check, the final one, and the final one run as information at a
# ``reopened`` or ``max-rounds`` end (INFO_ENDS), which never changes the stop reason.
INTENT_PLAN = "intent-plan"
INTENT_FINAL = "intent-final"
INTENT_INFO = "intent-info"
INTENT_STEPS = (INTENT_PLAN, INTENT_FINAL, INTENT_INFO)
INFO_ENDS = (sr.REOPENED, sr.MAX_ROUNDS)
SDK_PACKAGES = ("claude-agent-sdk", "openai-codex")
DIFF_LIMIT = 300_000
# The builder's last reply in a final-diff intent prompt (plan 10.6, D5): whole up to
# REPLY_LIMIT characters, otherwise saved whole beside the diff and pointed to, never
# cut. A step record's ``summary`` keeps SUMMARY_LIMIT characters.
REPLY_LIMIT = 20_000
SUMMARY_LIMIT = 4_000
# What the final-diff intent prompt tells the checker about where the change stands.
FINAL_STANDING = ("The change has been reviewed with no finding left open, and your "
                  "result decides how the run ends.")
INFO_STANDING = ("The review ended with findings still open, so the change may yet "
                 "change; your result is recorded for the user as information and does "
                 "not change how the run ends.")
WAIT_MARGIN_SECONDS = 60

# Resume and stop are entered through the starter, never the live run.py (orchestrator
# isolation plan 7.0 item 3); the report and the pause message print these commands.
STARTER = "python " + brief_mod.STARTER_PATH

# Plan section 10.5: what the report recommends for each stop reason. ``<run-id>`` is
# replaced by the run's own id when the report is written.
RECOMMEND = {
    sr.CLEAN: "Commit.",
    sr.REVIEWED_CLEAN: "Read the diff against the brief, since nothing has checked it "
                       "for intent, then commit if it is right.",
    sr.INTENT_FAILED: "Read the intent report, then re-plan, amend the brief, or accept "
                      "knowingly.",
    sr.NO_CHANGE_MADE: "Check that the brief still asks for a change, then start a new "
                       "run from a corrected brief.",
    sr.MAX_ROUNDS: f"Approve more rounds: {STARTER} --resume <run-id> --rounds N.",
    sr.REOPENED: "Re-plan with that finding as input.",
    sr.OUT_OF_SCOPE: "Widen the edit paths in the brief, or finish by hand.",
    sr.DISAGREEMENT: "Rule on the disputed finding, as under the triage rule.",
    sr.USAGE_LIMIT: f"Resume after the reset time given ({STARTER} --resume <run-id>), "
                    "or let --wait do it.",
    sr.STOPPED_BY_USER: "Nothing; the run record is kept.",
    sr.ERROR: f"Fix the cause, then resume: {STARTER} --resume <run-id>.",
}


def recommendation(reason, run_id, *, paid=False):
    """The report's recommendation for a stop reason, naming the run's own id."""
    if reason == sr.USAGE_LIMIT and paid:
        return (f"Resume after the reset time given ({STARTER} --resume {run_id}), "
                f"or permit one step now ({STARTER} --resume {run_id} --allow-paid).")
    text = RECOMMEND.get(reason)
    return None if text is None else text.replace("<run-id>", run_id)


def pause_commands(run_id, pause=None):
    """How to continue or end a paused run, as the pause message prints them. A run
    paused for plan approval is approved or amended rather than resumed (plan 10.3
    step 6)."""
    if pause == sr.AWAITING_PLAN_APPROVAL:
        return (f"Approve it with: {STARTER} --approve {run_id}; amend its brief with: "
                f"{STARTER} --amend {run_id} <revised-brief>; or end it with: "
                f"{STARTER} --stop {run_id}")
    return (f"Resume it with: {STARTER} --resume {run_id}; or end it with: "
            f"{STARTER} --stop {run_id}")


class RunRefused(Exception):
    """The run cannot start (or resume). Nothing is created."""


class TurnCheckError(Exception):
    """The check after a Codex builder's turn found a change the builder may not make.
    The run ends ``error``, naming every changed path and git reading."""


# ------------------------------------------------------------------ dependencies


# How long one Codex usage reading may take, start to answer, before its client is
# closed and the reading raises (code review R76-1): the SDK waits for an answer with
# no limit, so an app server that stays up but never answers would otherwise hang the
# step's check, or the watch and the turn it watches. A healthy reading takes seconds.
CODEX_READ_TIMEOUT = 120


class CodexReadTimeout(providers.ProviderError):
    """A Codex usage reading that did not answer within its time; a failed reading."""


def _codex_client(config, opened, expired):
    """A started, initialised Codex client, with the steps of ``openai_codex.Codex``'s
    own constructor, except that it is added to ``opened`` before it starts, so the
    reading's timer can close it while its ``initialize`` request still waits."""
    from openai_codex._initialize_metadata import validate_initialize_metadata
    from openai_codex.client import CodexClient
    client = CodexClient(config=config)
    opened.append(client)
    client.start()
    if expired.is_set():
        # The timer ran before the process existed, so it had nothing to close.
        client.close()
    validate_initialize_metadata(client.initialize())
    return client


def _read_codex_live(root, folder=None, timeout=None):
    """One Codex usage reading on a fresh, initialised client. No model call.

    It never loads the project's configuration (plan 7.6 item 4): its ``cwd`` is the
    run's frozen folder, or before that exists an empty temporary folder made for the
    reading and removed after it, and plugins and apps are off. Servers from outside the
    project are switched off as at every Codex launch (decision 35, R38-1): a first
    client lists them, a second switches off by name every one that counts and reads
    them back, and the reading fails if any still counts. ``root`` is not used.

    The whole reading has ``timeout`` seconds (``CODEX_READ_TIMEOUT`` by default, R76-1):
    a timer then closes every client it opened, which wakes a waiting request with a
    transport failure, and the reading raises ``CodexReadTimeout`` whatever came back."""
    from openai_codex import CodexConfig
    timeout = CODEX_READ_TIMEOUT if timeout is None else timeout
    empty = None if folder else tempfile.mkdtemp(prefix="book-dragon-usage-")
    opened, expired = [], threading.Event()

    def expire():
        expired.set()
        for client in list(opened):
            client.close()

    timer = threading.Timer(timeout, expire)
    timer.daemon = True
    timer.start()
    try:
        cwd = str(folder or empty)
        base = (providers.PLUGINS_OFF, providers.APPS_OFF)
        first = _codex_client(CodexConfig(cwd=cwd, config_overrides=base), opened, expired)
        listed = first._request_raw("mcpServerStatus/list", {})
        first.close()
        off = providers.servers_off(listed)
        client = _codex_client(CodexConfig(cwd=cwd, config_overrides=(*base, *off)),
                               opened, expired)
        extra = providers.counting_servers(client._request_raw("mcpServerStatus/list", {}))
        if extra:
            raise providers.ProviderError("the usage reading's Codex client has an "
                                          "MCP server in force: " + ", ".join(extra))
        reading = limits.read_codex(client)
    except Exception as exc:
        if expired.is_set():
            raise CodexReadTimeout(f"the Codex usage reading did not answer within "
                                   f"{timeout} seconds") from exc
        raise
    finally:
        timer.cancel()
        for opened_client in opened:
            opened_client.close()
        if empty is not None:
            shutil.rmtree(empty, ignore_errors=True)
    if expired.is_set():
        # A transport failure can come back as an unavailable reading, not an error.
        raise CodexReadTimeout(f"the Codex usage reading did not answer within "
                               f"{timeout} seconds")
    return reading


# What Codex answers when the usage reading is made inside its sandbox (probed on
# 2026-10-12: the same reading from a Codex session failed sandboxed and read normally
# with escalated permissions, and Codex gives both the same environment). A process a
# Codex session starts carries CODEX_THREAD_ID; one started anywhere else does not.
SANDBOX_AUTH_TEXT = "authentication required to read rate limits"
CODEX_SESSION_ENV = "CODEX_THREAD_ID"


def sandbox_refusal(reading, environ=None):
    """The plain refusal for a Codex reading that failed because the run was started
    inside a Codex session's sandbox, or None.

    Codex gives a sandboxed command and an escalated one the same environment, so the
    sandbox cannot be seen before the reading; its answer is the signal. Both halves are
    required: the error text alone, outside a Codex session, is some other login
    problem and keeps the ordinary refusal."""
    environ = os.environ if environ is None else environ
    if (reading.source != limits.UNAVAILABLE
            or SANDBOX_AUTH_TEXT not in (reading.reason or "")
            or not environ.get(CODEX_SESSION_ENV)):
        return None
    return ("the Codex usage reading was refused the Codex login "
            f"({reading.summary()}): this was started from a Codex session inside "
            "Codex's sandbox, where the login cannot be used; run the same command "
            "again outside the sandbox (approve Codex's escalation when it asks)")


def capture_problems(root, git_dir, python=None):
    """Why the personal repository is not captured, as a list (empty when it is).

    Plan 10.4 step 2, both read-only: the personal repository has no uncommitted
    change to a file it tracks, and the capture's staging dry run selects nothing.
    """
    python = python or sys.executable
    problems = []
    try:
        status = worktree.git(root, "status", "--short", "--untracked-files=no",
                              git_dir=git_dir)
    except worktree.GitError as exc:
        return [str(exc)]
    if status.strip():
        problems.append("the personal repository has uncommitted changes: "
                        + status.strip().splitlines()[0])
    result = subprocess.run([python, "workflows/sync-architecture/scripts/allowlist.py",
                             "--stage", "--dry-run", "--git-dir", str(git_dir)],
                            cwd=str(root), capture_output=True, encoding="utf-8",
                            errors="replace")
    text = result.stdout + result.stderr
    if result.returncode != 0 or not re.search(r"(?<![0-9])0 file\(s\)", text):
        problems.append("the capture's staging dry run does not report 0 files: "
                        + (text.strip().splitlines() or ["(no output)"])[-1])
    return problems


def _random_order(items):
    """``items`` in an order drawn at random from the operating system's source, for
    the labels the synthesiser sees (plan 10.3 step 3)."""
    import random
    shuffled = list(items)
    random.SystemRandom().shuffle(shuffled)
    return shuffled


def tree_paths(root, public_head, personal_head, git_dir):
    """Every file path in the public tree at ``public_head`` and the personal tree at
    ``personal_head``, read with ``git ls-tree`` (read-only). A tree that cannot be
    read raises ``worktree.GitError``."""
    paths = set(worktree.git(root, "ls-tree", "-r", "-z", "--name-only",
                             public_head).split("\0"))
    if personal_head:
        paths |= set(worktree.git(root, "ls-tree", "-r", "-z", "--name-only",
                                  personal_head, git_dir=git_dir).split("\0"))
    paths.discard("")
    return paths


@dataclass
class Deps:
    """Every way the loop reaches a provider, a check or the clock."""

    make_builder: Callable = None
    make_reviewer: Callable = None
    read_codex: Callable = None
    # The readings taken while a Codex builder's step runs (plan 10.10 item 7, part
    # (e)): a fresh client each time, as ``read_codex``, which it defaults to; kept
    # apart so a test can script them without moving the readings before each step.
    read_codex_watch: Callable = None
    # The watch's waits are its schedule's seconds times this; 1 but in the tests.
    watch_scale: float = 1.0
    run_checks: Callable = None
    baseline_checks: Callable = None
    category_a: Callable = None
    # The Category A files the personal repository does not yet track (approval's
    # fourth check, plan 10.3 step 6).
    uncaptured_category_a: Callable = None
    capture_problems: Callable = None
    inventory: Callable = None
    setup_frozen: Callable = None
    # Docker and the image (plan 7.1 to 7.3): container.py's, replaced by fakes in
    # the tests so that no test starts or stops the real Docker.
    docker_running: Callable = None
    ensure_docker: Callable = None
    stop_docker: Callable = None
    prepare_image: Callable = None
    remove_frozen: Callable = None
    remove_copies: Callable = None
    claude_usage: Callable = limits.ClaudeUsage
    probe_claude: Callable = None
    # The planning half (plan 10.3 steps 1 to 3, A3 chunk 2, ``planning.py``): the two
    # planners' and the synthesiser's read-only sessions, the random order of the two
    # plans' labels, and the files of both trees at the run's starting commits, which
    # the identity check's path mask reads.
    make_planner: Callable = None
    make_synthesiser: Callable = None
    choose_order: Callable = None
    tree_paths: Callable = None
    # The plan reviewer (plan 10.3 step 4, A3 chunk 3): the reviewer provider's
    # read-only session on its ``plan_reviewer`` entry.
    make_plan_reviewer: Callable = None
    # The intent checker (plan 10.6 item 2, A4): the reviewer provider's read-only
    # session on its ``intent_checker`` entry, fresh for each intent step.
    make_intent_checker: Callable = None
    sleep: Callable = time.sleep
    now: Callable = time.time

    def __post_init__(self):
        if self.make_intent_checker is None:
            self.make_intent_checker = lambda settings, cwd, usage, frozen_dir: \
                providers.make_intent_checker(settings, cwd=cwd, usage=usage,
                                              frozen_dir=frozen_dir)
        if self.make_plan_reviewer is None:
            self.make_plan_reviewer = lambda settings, cwd, usage, frozen_dir: \
                providers.make_plan_reviewer(settings, cwd=cwd, usage=usage,
                                             frozen_dir=frozen_dir)
        if self.make_planner is None:
            self.make_planner = lambda settings, provider, cwd, usage, frozen_dir: \
                providers.make_planner(settings, provider, cwd=cwd, usage=usage,
                                       frozen_dir=frozen_dir)
        if self.make_synthesiser is None:
            self.make_synthesiser = lambda settings, cwd, usage, frozen_dir: \
                providers.make_synthesiser(settings, cwd=cwd, usage=usage,
                                           frozen_dir=frozen_dir)
        if self.choose_order is None:
            self.choose_order = _random_order
        if self.tree_paths is None:
            self.tree_paths = tree_paths
        if self.make_builder is None:
            self.make_builder = lambda settings, approver, cwd, resume, run_dir, usage: \
                providers.make_builder(settings, approver, cwd=cwd, resume=resume,
                                       run_dir=run_dir, usage=usage)
        if self.make_reviewer is None:
            self.make_reviewer = lambda settings, cwd, usage, frozen_dir: \
                providers.make_reviewer(settings, cwd=cwd, usage=usage,
                                        frozen_dir=frozen_dir)
        if self.inventory is None:
            self.inventory = worktree.inventory
        if self.read_codex is None:
            self.read_codex = _read_codex_live
        if self.read_codex_watch is None:
            self.read_codex_watch = self.read_codex
        if self.run_checks is None:
            self.run_checks = checks_mod.run_all
        if self.baseline_checks is None:
            self.baseline_checks = checks_mod.close_out_start
        if self.category_a is None:
            self.category_a = worktree.category_a
        if self.uncaptured_category_a is None:
            self.uncaptured_category_a = worktree.uncaptured_category_a
        if self.capture_problems is None:
            self.capture_problems = capture_problems
        if self.setup_frozen is None:
            self.setup_frozen = frozen_mod.setup
        if self.docker_running is None:
            self.docker_running = container.docker_running
        if self.ensure_docker is None:
            self.ensure_docker = container.ensure_running
        if self.stop_docker is None:
            self.stop_docker = container.stop_docker
        if self.prepare_image is None:
            self.prepare_image = container.prepare_image
        if self.remove_frozen is None:
            self.remove_frozen = frozen_mod.remove
        if self.remove_copies is None:
            self.remove_copies = container.remove_copies
        if self.probe_claude is None:
            self.probe_claude = lambda model, cwd, on_event: asyncio.run(
                providers.probe_claude(model, cwd=cwd, on_event=on_event))


# ------------------------------------------------------------------ small helpers


def render(name, **values):
    """A prompt from ``prompts/<name>.md`` with its ``$name`` fields filled in."""
    template = string.Template((PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8"))
    return template.substitute(**values)


def _hashes(contents):
    """A ``worktree.snapshot`` from a ``worktree.contents`` reading."""
    return {path: hashlib.sha256(data).hexdigest() for path, data in contents.items()}


def credit_snapshot(reading):
    """The Codex credit snapshot a reading carries, as the three values plan 10.10
    item 3 compares, or None when the reading has none."""
    raw = getattr(reading, "raw", None)
    snapshot = raw.get("rateLimits") if isinstance(raw, dict) else None
    credits = snapshot.get("credits") if isinstance(snapshot, dict) else None
    if not isinstance(credits, dict):
        return None
    return {"hasCredits": credits.get("hasCredits"), "unlimited": credits.get("unlimited"),
            "balance": credits.get("balance", "absent")}


def _reached_type(reading):
    raw = getattr(reading, "raw", None)
    snapshot = raw.get("rateLimits") if isinstance(raw, dict) else None
    return snapshot.get("rateLimitReachedType") if isinstance(snapshot, dict) else None


def untrackable(snapshot):
    """Why a preflight credit snapshot cannot be tracked, or None."""
    if snapshot is None:
        return "the Codex reading has no credits snapshot"
    if (snapshot["hasCredits"] or snapshot["unlimited"]) and snapshot["balance"] == "absent":
        return "Codex reports credits or unlimited use but no balance"
    return None


def _reading_record(reading, now):
    """Only fields needed to keep Claude's last event across a resume."""
    return {"source": reading.source, "reason": reading.reason,
            "percent": reading.percent, "window": reading.window,
            "resets_at": reading.resets_at, "read_at": now}


SEGMENT_COMPLETED = "completed"
SEGMENT_INTERRUPTED = "interrupted"


def _five_hour(reading):
    """The five-hour window's (percent, resets_at) carried by this event itself, or
    None. Only the event's own raw form is read, never the windows kept from earlier
    events, so an event about another window cannot repeat an old figure."""
    raw = reading.raw if isinstance(reading.raw, dict) else {}
    unified = raw.get("unifiedWindows")
    window = unified.get("five_hour") if isinstance(unified, dict) else None
    if isinstance(window, dict):
        util, resets = window.get("utilization"), window.get("resetsAt")
    elif raw.get("rateLimitType") == "five_hour":
        util, resets = raw.get("utilization"), raw.get("resetsAt")
    else:
        return None
    if not isinstance(util, (int, float)) or isinstance(util, bool):
        return None
    return round(util * 100, 1), resets


def _note_five_hour(record, reading):
    """Add one event's five-hour reading to a segment record: the first and last
    readings, how many there were, and every drop between two readings (a reset), kept
    as the readings either side so the segment's rise can be added up piece by piece."""
    found = _five_hour(reading)
    if found is None:
        return
    percent, resets = found
    window = record.get("five_hour")
    if window is None:
        record["five_hour"] = {"first": percent, "last": percent, "readings": 1,
                               "drops": [], "resets_at": resets}
        return
    if percent < window["last"]:
        window["drops"].append({"from": window["last"], "to": percent})
    window["last"] = percent
    window["readings"] += 1
    window["resets_at"] = resets


def _segment_turns(turn, messages):
    """A segment's turns: the result message's ``num_turns``, from the completed turn
    or, for one that failed, from a result message in its transcript (a turn-limit stop
    has one). None where there is no result message."""
    value = getattr(turn, "num_turns", None)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("_type") == "ResultMessage":
            value = message.get("num_turns")
            return value if isinstance(value, int) and not isinstance(value, bool) else None
    return None


def _codex_windows(reading):
    """A Codex reading's windows kept apart (plan 10.10 item 7, part (e)), as recorded
    in ``state.json`` beside its summary, or None where it carried none."""
    windows = getattr(reading, "windows", None)
    return json.loads(json.dumps(windows)) if windows else None


def _codex_segment_reading(reading, read_at, at):
    """One Codex reading as a segment keeps it (plan 10.10 item 10, part (e)): when it
    was read, which reading it was (``at``), and its five-hour window's percentage and
    reset time; or, where it carried no five-hour window, a failed reading naming why."""
    five = (getattr(reading, "windows", None) or {}).get(limits.FIVE_HOUR)
    if five is None:
        why = (reading.reason if reading.source == limits.UNAVAILABLE and reading.reason
               else "the reading carried no five-hour window")
        return {"at": at, "read_at": read_at, "failed": why}
    return {"at": at, "read_at": read_at, "percent": five["percent"],
            "resets_at": five["resets_at"]}


def _note_codex_reading(record, entry):
    """Add one Codex reading to a segment's ``five_hour``: every reading in order, a
    failed one included, and between each reading that answered and the one before it
    that answered, a reset (``resets``) or a reset the test cannot rule out
    (``unknown_resets``), told by ``limits.codex_reset_between``, with the two readings
    either side."""
    window = record.get("five_hour")
    if window is None:
        window = record["five_hour"] = {"readings": [], "resets": [], "unknown_resets": []}
    answered = [earlier for earlier in window["readings"] if "failed" not in earlier]
    window["readings"].append(entry)
    if "failed" in entry or not answered:
        return
    found = limits.codex_reset_between(answered[-1], entry)
    if found is None:
        window["unknown_resets"].append({"before": answered[-1], "after": entry})
    elif found:
        window["resets"].append({"before": answered[-1], "after": entry})


def _last_claude(state):
    saved = state.get("claude_last_reading")
    return (limits.Reading(limits.CLAUDE, saved["source"],
                           percent=saved.get("percent"), window=saved.get("window"),
                           resets_at=saved.get("resets_at"), reason=saved.get("reason"))
            if saved else limits.Reading(limits.CLAUDE, limits.UNAVAILABLE,
                                         reason="no saved rate-limit event"))


def _paid_overage(reading):
    return (reading.provider == limits.CLAUDE
            and reading.source == limits.LIMIT_REPORTED
            and reading.reason == "using paid overage")


def _limit_reported(reading):
    """A Claude reading that refuses a preflight and stops a step before its probe:
    paid overage, or a ``rejected`` status (plan 10.10 item 7)."""
    return reading.provider == limits.CLAUDE and reading.source == limits.LIMIT_REPORTED


def _preflight_claude(saved, *, waiting):
    """The saved Claude reading as a preflight judges it (plan 10.10 item 7, "A saved
    reading that is only high"). A ``reported`` one is judged unread unless the
    preflight waits (a user-started ``--resume --wait``), since it cannot see a reset
    made since it was read and the probe before the Claude step reads the live figure.
    Only the check sees this; ``claude_last_reading`` is not changed."""
    if waiting or saved.provider != limits.CLAUDE or saved.source != limits.REPORTED:
        return saved
    return limits.Reading(limits.CLAUDE, limits.UNAVAILABLE,
                          reason=f"the saved reading ({saved.summary()}) is checked by "
                                 "the probe before the Claude step")


def probe_decides_note(saved):
    """What a dry run adds after a saved Claude reading the preflight left to the probe
    (plan 10.10 item 7): a ``reported`` one, which the real command lets through."""
    if saved.provider == limits.CLAUDE and saved.source == limits.REPORTED:
        return " (the probe before the next Claude step decides)"
    return ""


def _no_usable_probe(state, now, last):
    """What a Claude step is judged on when its probe gave no usable reading (plan 10.10
    item 7): the saved reading, uncleared where the unknown-reset override cleared it
    (R2-1 of the early-reset review), still cleared where its known reset has passed;
    ``last`` where nothing is saved."""
    if not state.get("claude_last_reading"):
        return last
    return _effective_last(state, now)


def _usage_stop(readings, ceiling, *, allow_paid=False):
    """Paid permission lifts the margin and overage stops, not hard refusals."""
    if allow_paid:
        for reading in readings:
            if reading.source == limits.LIMIT_REPORTED and not (
                    _paid_overage(reading) or
                    (reading.provider == limits.CODEX and reading.reason ==
                     "ordinaryUsageAllowed is null or absent")):
                return limits.check_ceiling([reading], ceiling)
        return None
    return limits.check_ceiling(readings, ceiling)


def _stop_evidence(step, stop):
    """A ``usage-limit`` stop's evidence from a ``limits.LimitStop``."""
    return {"step": step, "provider": stop.provider, "detail": stop.reason,
            "reading": stop.reading.summary(), "resets_at": stop.reading.resets_at,
            "paid_usage": (_paid_overage(stop.reading) or
                           stop.reading.reason == "ordinaryUsageAllowed is null or absent")}


def codex_stop(reading, step, *, permitted, ceiling, state):
    """The evidence for stopping a Codex step on ``reading``, or None (plan 10.10
    items 1, 3 and 8): ``ordinaryUsageAllowed`` false, which always stops; then, unless
    the step is permitted paid usage, the permission absent and the ceiling; then,
    unpermitted, a credit snapshot missing from the reading, one recorded at preflight
    that cannot be tracked, one changed since preflight, and the included allowance
    reached with credits next. ``state`` is the run's, for the snapshot recorded at
    preflight. The check before a Codex step and the watch during a Codex builder's
    step both call it (R71-1)."""
    stop = _usage_stop([reading], ceiling, allow_paid=permitted)
    if stop is not None:
        return _stop_evidence(step, stop)
    if permitted:
        return None
    now = credit_snapshot(reading)
    recorded = state.get("credits")
    then = recorded or {}
    if now is None:
        return {"step": step, "provider": limits.CODEX, "resets_at": None,
                "detail": "the Codex credit snapshot is missing from the reading "
                          f"({reading.summary()})", "paid_usage": True}
    # A preflight whose next step did not use Codex records the snapshot as read,
    # trackable or not (plan 10.10 item 3, R42-2); an untrackable one stops the first
    # later Codex step.
    unusable = untrackable(recorded) if "credits" in state else None
    if unusable is not None:
        return {"step": step, "provider": limits.CODEX, "resets_at": None,
                "detail": "the Codex credit snapshot recorded at preflight could "
                          f"not be tracked ({unusable})", "paid_usage": True}
    differs = [key for key in ("hasCredits", "unlimited", "balance")
               if now.get(key) != then.get(key)]
    if differs:
        return {"step": step, "provider": limits.CODEX, "resets_at": None,
                "detail": "the Codex credit snapshot changed since preflight ("
                          + ", ".join(f"{key} {then.get(key)!r} -> {now[key]!r}"
                                      for key in differs) + ")",
                "paid_usage": True}
    if _reached_type(reading) and now.get("hasCredits"):
        return {"step": step, "provider": limits.CODEX, "resets_at": reading.resets_at,
                "detail": "Codex reports its included allowance "
                          f"reached ({_reached_type(reading)}) with credits next",
                "paid_usage": True}
    return None


# The watch during a Codex builder's step (plan 10.10 item 7, part (e)): its schedule,
# in seconds, and how each reading is judged. E2b runs it beside the turn.
WATCH_FIRST = 120
WATCH_MIN = 60
WATCH_MAX = 600
WATCH_RETRY = 60
# How long the watch waits for the turn's interrupt to be answered before taking it as
# failed (code review R77-1): the SDK waits for the reply with no limit.
WATCH_INTERRUPT_TIMEOUT = 60

WATCH_GO = "go"
WATCH_RETRY_ACTION = "retry"
WATCH_STOP = "stop"


@dataclass(frozen=True)
class WatchDecision:
    """What the watch does after one reading: ``go`` on (the next reading at
    ``delay`` seconds, None for the schedule's own), ``retry`` a failed reading after
    ``delay``, or ``stop`` the step with ``stop`` as its evidence. ``failure`` names a
    failed reading, recorded whatever the action."""

    action: str
    stop: dict | None = None
    failure: str | None = None
    delay: int | None = None


def _watch_view(reading, negative):
    """A watch reading as the run's unavailable latch sees it (R73-2): the watch never
    sets the latch, but one already held from a reading before a step binds it as it
    binds that step, so a reported reading is read as ``RunUsage`` would read it, with
    no ceiling, while the credit and hard-refusal checks still apply."""
    if negative is None:
        return reading
    held = limits.RunUsage()
    held.codex_negative = negative
    return held.codex(reading)


def judge_watch_reading(answer, step, *, permitted, ceiling, state, negative=None,
                        failed_before=None):
    """Judge one watch reading, in the order of plan 10.10 item 7 (R73-1).

    ``answer`` is the reading, or the exception its request raised. First an answer
    with ``ordinaryUsageAllowed`` false stops, permission or not, whatever else it
    lacks. Then a failed reading (one that raised, or an answer with no credit
    snapshot, an unavailable reading with no answer included; R72-1): with paid-usage
    permission it never stops and the next reading comes at ``WATCH_MAX``; without,
    the first is retried after ``WATCH_RETRY`` and a second in a row
    (``failed_before`` naming the first) stops the step, naming both. Otherwise the
    reading is judged by ``codex_stop``, the rules a Codex step is judged by before it
    starts, under the latch the run already holds (``negative``, never set here)."""
    if (isinstance(answer, limits.Reading) and answer.source == limits.LIMIT_REPORTED
            and answer.reason == "ordinaryUsageAllowed is false"):
        return WatchDecision(WATCH_STOP,
                             stop=_stop_evidence(step, limits.check_ceiling([answer],
                                                                            ceiling)))
    failure = None
    if isinstance(answer, Exception):
        failure = f"{type(answer).__name__}: {answer}"
    elif credit_snapshot(answer) is None:
        failure = f"the reading carried no credit snapshot ({answer.summary()})"
    if failure is not None:
        if permitted:
            return WatchDecision(WATCH_GO, failure=failure, delay=WATCH_MAX)
        if failed_before is None:
            return WatchDecision(WATCH_RETRY_ACTION, failure=failure, delay=WATCH_RETRY)
        return WatchDecision(WATCH_STOP, failure=failure, stop={
            "step": step, "provider": limits.CODEX, "resets_at": None,
            "detail": "two Codex usage readings in a row failed during the step "
                      f"({failed_before}; then {failure})", "paid_usage": True})
    stop = codex_stop(_watch_view(answer, negative), step, permitted=permitted,
                      ceiling=ceiling, state=state)
    if stop is not None:
        return WatchDecision(WATCH_STOP, stop=stop)
    return WatchDecision(WATCH_GO)


def next_watch_delay(readings, ceiling):
    """Seconds to the next watch reading (plan 10.10 item 7), from a Codex segment's
    readings so far (``_codex_segment_reading``'s form): the last two that answered
    give the rise per minute and the room left to the ceiling a projected time to the
    ceiling, and the next reading comes at half of it, between ``WATCH_MIN`` and
    ``WATCH_MAX``. Fewer than two, a rise of zero or less, or a reset between them
    that is found or cannot be ruled out (``limits.codex_reset_between``) gives
    ``WATCH_MAX``; no room left gives ``WATCH_MIN``. The first reading of a step, at
    ``WATCH_FIRST``, and a retry, at ``WATCH_RETRY``, are not this function's."""
    answered = [entry for entry in readings if "failed" not in entry]
    if len(answered) < 2:
        return WATCH_MAX
    earlier, later = answered[-2], answered[-1]
    if limits.codex_reset_between(earlier, later) is not False:
        return WATCH_MAX
    rise = later["percent"] - earlier["percent"]
    minutes = (later["read_at"] - earlier["read_at"]) / 60
    if rise <= 0 or minutes <= 0:
        return WATCH_MAX
    room = ceiling - later["percent"]
    if room <= 0:
        return WATCH_MIN
    half = room / (rise / minutes) * 60 / 2
    return int(min(max(half, WATCH_MIN), WATCH_MAX))


class CodexWatch:
    """The usage watch during one Codex builder turn (plan 10.10 item 7, part (e)).

    The builder starts it once the turn has started (``start``, given a function that
    interrupts the turn) and tells it when the turn ends (``turn_ended``); it runs on
    its own thread for the length of the turn (R74-1), since the builder's thread is
    held by the SDK until each notification arrives. Its first reading comes at
    ``WATCH_FIRST``, then on ``next_watch_delay``'s schedule, a retry after
    ``WATCH_RETRY``; each is read on ``Deps.read_codex_watch``, judged by
    ``judge_watch_reading`` under the run's unavailable latch only if one is already
    held (it never sets it, R73-2), and added to the segment. A stop decided while the
    turn is still running, judged when the decision is made, interrupts it and is kept
    in ``stopped`` (R73-3, R74-2); one decided after the turn ended interrupts
    nothing and is recorded as ``would_stop``. An interrupt that raises, or is not
    answered within ``WATCH_INTERRUPT_TIMEOUT`` (R77-1), is not a stop (R76-2): it is
    recorded in ``watch_interrupt_failed``, and the watch reads again
    after ``WATCH_RETRY`` and tries again at the next stop, ``stopped`` kept so a turn
    that was interrupted after all still ends as that stop. ``finish``, called by the
    loop once the turn is over however it ended, joins the thread and makes the
    turn-end reading (R72-2), except after a stop that interrupted the turn, whose
    stopping reading is its last; it carries a failure the watch was about to retry
    into that reading, and retries a failed turn-end reading once after
    ``WATCH_RETRY`` (R76-3). Nothing is saved while the turn runs (the check after the
    turn compares two inventories either side of it); the segment is saved when it
    closes.
    """

    def __init__(self, run, step, segment):
        self.run = run
        self.step = step
        self.segment = segment
        self.permitted = _permits(run.state.get("paid_usage_pending"), step)
        self.ceiling = run.settings["usage_ceiling_percent"]
        self.negative = run.usage.codex_negative
        self.scale = run.deps.watch_scale
        self.stopped = None
        self.interrupted = False
        self.delays = []
        self._failed_before = None
        self._interrupt = None
        self._thread = None
        self._running = False
        self._lock = threading.Lock()
        self._ended = threading.Event()

    def start(self, interrupt):
        self._interrupt = interrupt
        with self._lock:
            self._running = True
        self._thread = threading.Thread(target=self._watch, daemon=True,
                                        name=f"codex-watch-{self.step}")
        self._thread.start()

    def turn_ended(self):
        with self._lock:
            self._running = False
        self._ended.set()

    def _wait(self, seconds):
        """Wait ``seconds`` of the schedule; True once the turn has ended."""
        self.delays.append(seconds)
        return self._ended.wait(seconds * self.scale)

    def _note(self, entry):
        with self._lock:
            _note_codex_reading(self.segment, entry)

    def _read_and_judge(self, at, failed_before):
        """One reading made, recorded and judged. Anything that goes wrong in it is a
        failed reading, never lost (R74-1)."""
        try:
            answer = self.run.deps.read_codex_watch(self.run.root,
                                                    self.run.state.get("frozen_dir"))
        except Exception as exc:  # noqa: BLE001 - a failed reading
            answer = exc
        now = self.run.deps.now()
        try:
            decision = judge_watch_reading(answer, self.step, permitted=self.permitted,
                                           ceiling=self.ceiling, state=self.run.state,
                                           negative=self.negative,
                                           failed_before=failed_before)
        except Exception as exc:  # noqa: BLE001 - judged as a failed reading
            answer = exc
            decision = judge_watch_reading(exc, self.step, permitted=self.permitted,
                                           ceiling=self.ceiling, state=self.run.state,
                                           negative=self.negative,
                                           failed_before=failed_before)
        if decision.failure is not None:
            self._note({"at": at, "read_at": now, "failed": decision.failure})
        else:
            self._note(_codex_segment_reading(answer, now, at))
            self.run._keep_codex_five_hour(answer)
        return decision

    def _watch(self):
        delay = WATCH_FIRST
        while not self._wait(delay):
            failed_before = self._failed_before
            try:
                decision = self._read_and_judge("watch", failed_before)
            except Exception as exc:  # noqa: BLE001 - a failure in the watch itself
                # Treated as a failed reading, under the same retry rule (R74-1).
                decision = judge_watch_reading(exc, self.step, permitted=self.permitted,
                                               ceiling=self.ceiling, state=self.run.state,
                                               negative=self.negative,
                                               failed_before=failed_before)
                self._note({"at": "watch", "read_at": None, "failed": decision.failure})
            if decision.action == WATCH_STOP:
                if self._stop(decision.stop):
                    return
                # The interrupt failed (R76-2): read again soon and stop again then.
                self._failed_before, delay = None, WATCH_RETRY
                continue
            if decision.action == WATCH_RETRY_ACTION:
                # Kept on the watch, so a turn ending before the retry hands it to
                # ``finish`` (R76-3).
                self._failed_before, delay = decision.failure, decision.delay
                continue
            self._failed_before = None
            with self._lock:
                readings = list((self.segment.get("five_hour") or {}).get("readings", []))
            delay = decision.delay or next_watch_delay(readings, self.ceiling)

    def _stop(self, evidence):
        """Act on a stop: True when the watch is done, False when the turn runs on
        because its interrupt raised (R76-2)."""
        with self._lock:
            if not self._running:
                self.segment["would_stop"] = evidence
                return True
            # Set before the interrupt, so a turn that ends interrupted finds it.
            self.stopped = evidence
        try:
            self._call_interrupt()
        except Exception as exc:  # noqa: BLE001 - recorded; the watch goes on
            with self._lock:
                self.segment.setdefault("watch_interrupt_failed", []).append(
                    {"error": f"{type(exc).__name__}: {exc}", "stop": evidence})
            return False
        with self._lock:
            self.interrupted = True
            self.segment["watch_stop"] = evidence
        return True

    def _call_interrupt(self):
        """The turn's interrupt on a helper thread, given ``WATCH_INTERRUPT_TIMEOUT``
        (R77-1): an interrupt never answered raises ``TimeoutError``, a failed interrupt
        like one that raised. The helper is left waiting; the builder's client wakes it
        when it closes, and an interrupt answered late still ends the turn as the stop,
        ``stopped`` being kept."""
        outcome = {}

        def call():
            try:
                self._interrupt()
            except BaseException as exc:  # noqa: BLE001 - handed to the watch
                outcome["error"] = exc

        helper = threading.Thread(target=call, daemon=True,
                                  name=f"codex-interrupt-{self.step}")
        helper.start()
        helper.join(WATCH_INTERRUPT_TIMEOUT * self.scale)
        if helper.is_alive():
            raise TimeoutError("the interrupt was not answered within "
                               f"{WATCH_INTERRUPT_TIMEOUT} seconds")
        if "error" in outcome:
            raise outcome["error"]

    def finish(self):
        self.turn_ended()
        if self._thread is not None:
            self._thread.join()
        if self.interrupted:
            return
        decision = self._read_and_judge("turn-end", self._failed_before)
        if decision.action == WATCH_RETRY_ACTION:
            # The turn is over, so this wait cannot be cut short by its end (R76-3).
            self.delays.append(decision.delay)
            time.sleep(decision.delay * self.scale)
            decision = self._read_and_judge("turn-end", decision.failure)
        if decision.action == WATCH_STOP:
            with self._lock:
                self.segment["would_stop"] = decision.stop


def _effective_last(state, now, *, user_resume=False):
    """Claude's saved reading as a check sees it. A known reset that has passed clears
    it. A ``limit-reported`` reading (paid overage or ``rejected``) with an unknown
    reset is cleared only for a plain resume the user started (``user_resume``), never
    for ``--resume --wait`` (plan 10.10 items 5 and 7, R44-1, and R1-3 of the
    early-reset review): the caller passes ``user_resume`` false for a waiting resume."""
    reading = _last_claude(state)
    if reading.resets_at is not None and reading.resets_at <= now:
        return limits.Reading(limits.CLAUDE, limits.UNAVAILABLE,
                              reason="the saved usage reset has passed")
    if _limit_reported(reading):
        if reading.resets_at is None and user_resume:
            return limits.Reading(limits.CLAUDE, limits.UNAVAILABLE,
                                  reason="the user resumed after an unknown reset")
    return reading


# The provider-by-step rules (A3 chunk 3, plan 10.10 items 1, 3 and 8).


def step_provider(settings, step):
    """The provider a build step uses: the reviewer's for a review and for an intent
    step (plan 10.6, the provider that did not build), else the builder's."""
    return (settings["roles"]["reviewer"]
            if step.startswith("review") or step in INTENT_STEPS
            else settings["roles"]["builder"])


def before_approval(state):
    """Whether a run is in its planning half: a ``planning`` record and no approval."""
    return isinstance(state.get("planning"), dict) and not state.get("approval")


def next_step_name(run):
    """The name of the step the run takes next, as ``state.json`` records it, for a
    paid-usage permission: the build loop's, or in the planning half the planning
    step's (``planning.next_step_name``; the two planners are one step,
    ``planners``)."""
    if getattr(run, "cross_review_round", False):
        return "review"
    if before_approval(run.state):
        import planning  # planning imports this module, so it is imported late
        return planning.next_step_name(run)
    return run.next_step()


def next_providers(run):
    """The provider or providers of the step the run starts next: both for the two
    planners, none when the planning half has only its approval pause left, and
    otherwise the one the step uses. A preflight checks only these (item 8)."""
    if before_approval(run.state):
        import planning
        return planning.next_providers(run)
    return (step_provider(run.settings, run.next_step()),)


def _permits(pending, step):
    """Whether a pending paid-usage permission covers ``step``. The two planners count
    as one step, ``planners``, so one permission covers both (A3 chunk 3)."""
    if not pending:
        return False
    return pending == step or (pending == "planners" and step.startswith("planner-"))


def _grant_paid(run, reading):
    step = next_step_name(run)
    run.state.setdefault("paid_usage", []).append({
        "step": step, "at": _now_text(), "codex": reading.summary(),
        "codex_windows": _codex_windows(reading),
        "claude": _last_claude(run.state).summary()})
    run.state["paid_usage_pending"] = step


def builder_turn_limit(run):
    """The Claude builder's turn limit for the build and fix steps (plan 10.10 item 9):
    the one the last ``--max-turns`` gave, else the run's resolved setting."""
    given = run.state.get("max_turns_builder")
    if given:
        return given["value"]
    return run.settings.get("max_turns", {}).get(
        "builder", providers.DEFAULT_MAX_TURNS["builder"])


def max_turns_refusal(run):
    """Why ``--max-turns`` cannot be given for this run, or None: a Codex builder
    takes no turn limit (plan 10.10 item 9)."""
    builder = run.settings["roles"]["builder"]
    if builder != limits.CLAUDE:
        return (f"--max-turns sets the Claude builder's turn limit, and run "
                f"{run.state['run_id']} is built by {builder}, which takes no turn limit")
    return None


def set_max_turns(run, value, command, *, dry_run=False):
    """Record a ``--max-turns`` given with ``command`` (plan 10.10 item 9), for the
    build and fix steps from this command on; a dry run says what it would set and
    sets nothing. The caller has already checked ``max_turns_refusal``."""
    if dry_run:
        print(f"--max-turns would set the Claude builder's turn limit to {value} for the "
              f"build and fix steps (now {builder_turn_limit(run)}); nothing was set.")
        return
    run.state["max_turns_builder"] = {"value": value, "command": command,
                                      "at": _now_text()}
    run.save()


class UsageRefused(RunRefused):
    """A preflight refused on usage (plan 10.10 item 8). ``waitable`` when it was the
    ceiling or paid usage, which a user-started ``--resume --wait`` may sleep through
    when ``resets_at`` is known (item 5); any other usage refusal is not."""

    def __init__(self, problems, *, resets_at=None, waitable=False):
        super().__init__(problems)
        self.resets_at = resets_at
        self.waitable = waitable


def _preflight_usage(readings, ceiling, *, allow_paid=False):
    """Refuse when one of ``readings``, those of the next step's provider or providers
    alone, would stop that step (``UsageRefused``)."""
    stop = _usage_stop(list(readings), ceiling, allow_paid=allow_paid)
    if stop is not None:
        paid = (_paid_overage(stop.reading) or
                stop.reading.reason == "ordinaryUsageAllowed is null or absent")
        waitable = (stop.reading.source == limits.REPORTED
                    or _paid_overage(stop.reading))
        raise UsageRefused([f"usage: {stop.reason} ({stop.reading.summary()})"
                            + ("; retry with --allow-paid to permit one step"
                               if paid else "")],
                           resets_at=stop.reading.resets_at, waitable=waitable)


def _preflight_readings(providers_, codex, claude):
    """The readings a preflight checks: only those of the next step's providers."""
    return [reading for provider, reading in ((limits.CODEX, codex),
                                              (limits.CLAUDE, claude))
            if provider in providers_]


def apply_preflight(state, reading, credits, *, note_codex, user_resume,
                    allow_paid, grant_paid=None):
    """Record the checked preflight in a run or a review round."""
    state.pop("paid_usage_pending", None)
    state["credits"] = credits
    note_codex(reading)
    state["claude_unknown_reset_resume"] = bool(
        user_resume and _limit_reported(_last_claude(state))
        and _last_claude(state).resets_at is None)
    if allow_paid and grant_paid is not None:
        grant_paid(reading)


def usage_preflight(state, settings, step, *, read_codex, note_codex, now,
                    root, frozen_dir=None, allow_paid=False, user_resume=False,
                    dry_run=False, grant_paid=None, environ=None, check_usage=True,
                    unchanged_note="", waiting=False):
    """The request-free usage preflight shared by a run and one review round.
    ``waiting`` is true for a user-started ``--resume --wait`` alone, the one preflight
    that judges a saved Claude ``reported`` reading (plan 10.10 item 7)."""
    try:
        reading = read_codex(root, frozen_dir)
    except Exception as exc:
        raise RunRefused([f"the Codex usage reading failed: {type(exc).__name__}: {exc}"]) from exc
    sandboxed = sandbox_refusal(reading, environ)
    if sandboxed is not None:
        raise RunRefused([sandboxed + unchanged_note])
    saved = _effective_last(state, now(), user_resume=user_resume)
    provider = step_provider(settings, step)
    if check_usage:
        _preflight_usage(_preflight_readings((provider,), reading,
                                             _preflight_claude(saved, waiting=waiting)),
                         settings["usage_ceiling_percent"], allow_paid=allow_paid)
    credits = credit_snapshot(reading)
    reason = None if allow_paid or provider != limits.CODEX else untrackable(credits)
    if reason is not None:
        raise RunRefused([f"Codex credits cannot be tracked: {reason} "
                          f"({reading.summary()}){unchanged_note}"])
    if not dry_run:
        apply_preflight(state, reading, credits, note_codex=note_codex,
                        user_resume=user_resume, allow_paid=allow_paid,
                        grant_paid=grant_paid)
    return reading, saved, credits


async def usage_envelope(state, settings, step, provider, *, claude_usage,
                         before_step, body, finish, read_codex, note_codex,
                         root, save):
    """One step's usage boundary, shared by a run and a conversation round.

    ``body`` and ``finish`` are the caller's work and record decisions. Permission and
    temporary ceiling state are cleared on every exit, including a failed reading.
    """
    permitted = _permits(state.get("paid_usage_pending"), step)
    claude_usage.paid_allowed = permitted
    try:
        try:
            stop = await asyncio.to_thread(before_step, step, provider)
        except Exception as exc:
            state.pop("paid_usage_pending", None)
            finish(sr.ERROR, {"step": step, "error": "the usage reading before the "
                              f"step failed: {type(exc).__name__}: {exc}"})
            return sr.ERROR
        if stop is not None:
            state.pop("paid_usage_pending", None)
            if provider == limits.CLAUDE:
                state["claude_unknown_reset_resume"] = False
            finish(sr.USAGE_LIMIT, stop)
            return sr.USAGE_LIMIT
        claude_usage.step_ceiling = (
            settings["usage_ceiling_percent"]
            if provider == limits.CLAUDE and (step == "build" or step.startswith("fix"))
            else None)
        try:
            await body()
        except limits.UsageLimitError as exc:
            state.pop("paid_usage_pending", None)
            claude_usage.paid_allowed = False
            paid = getattr(exc, "paid_usage", None)
            finish(sr.USAGE_LIMIT, {"step": step, "provider": exc.provider,
                                    "detail": exc.detail, "resets_at": exc.resets_at,
                                    "paid_usage": ("paid overage" in exc.detail
                                                   if paid is None else bool(paid))}, True)
            return sr.USAGE_LIMIT
        except Exception as exc:
            state.pop("paid_usage_pending", None)
            claude_usage.paid_allowed = False
            finish(sr.ERROR, {"step": step, "error": f"{type(exc).__name__}: {exc}"}, True)
            return sr.ERROR
        return None
    finally:
        state.pop("paid_usage_pending", None)
        if provider == limits.CLAUDE:
            state["claude_unknown_reset_resume"] = False
        claude_usage.paid_allowed = False
        claude_usage.step_ceiling = None
        if permitted and state["status"] == sr.RUNNING:
            try:
                fresh = note_codex(read_codex(root, state.get("frozen_dir")))
                state["credits"] = credit_snapshot(fresh)
            except Exception as exc:
                state["credits"] = None
                state.setdefault("paid_usage_notes", []).append(
                    f"credit reading after {step} failed: {type(exc).__name__}: {exc}")
            save()


# ---------------------------------------------------------- claiming a run (item 5)

LOCK_FILE = "resume.lock"


def stop_mark(state):
    """What a waiting process keeps of the stop it waits on (plan 10.10 item 5, R43-1):
    the number of entries in ``stop_reasons`` and the last entry."""
    reasons = state.get("stop_reasons") or []
    return len(reasons), json.dumps(reasons[-1] if reasons else None, sort_keys=True)


def _claim_mark(state):
    return (state.get("status"), state.get("pause"), stop_mark(state))


def claim(run, seen=None):
    """Claim a run for one resume, approval or stop (plan 10.10 item 5, R43-1): create
    ``runs/<run-id>/resume.lock`` exclusively, then re-read ``state.json`` under it and
    make the status and stop checks again against what the command checked (``seen``,
    ``_claim_mark`` of the state it read). Returns the lock's path; the caller removes
    it with ``release`` once the run is saved running, or on any refusal or failure.
    A lock that exists refuses, naming it and changing nothing; so does a run that
    changed since it was read, the lock then removed again."""
    lock = run.run_dir / LOCK_FILE
    try:
        with open(lock, "x", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{os.getpid()} {_now_text()}\n")
    except FileExistsError as exc:
        raise RunRefused([f"{lock.as_posix()} exists: another resume, approval or stop "
                          "is claiming this run. Nothing was changed. If no other command "
                          "is running (one was interrupted), delete that file and run "
                          "the command again"]) from exc
    except OSError as exc:
        raise RunRefused([f"{lock.as_posix()} could not be created ({exc}); nothing was "
                          "changed"]) from exc
    try:
        fresh = runrecord.read_state(run.run_dir)
    except Exception as exc:  # noqa: BLE001 - unread is never taken as unchanged
        release(lock)
        raise RunRefused([f"state.json could not be read again under the lock ({exc}); "
                          "nothing was changed"]) from exc
    if _claim_mark(fresh) != (seen if seen is not None else _claim_mark(run.state)):
        release(lock)
        raise RunRefused(["the run changed after this command read it (another resume, "
                          "approval or stop acted on it); nothing was changed"])
    return lock


def release(lock):
    """Remove a claim's lock. Never raises: a lock that cannot be removed is said."""
    if lock is None:
        return
    try:
        Path(lock).unlink(missing_ok=True)
    except OSError as exc:
        print(f"WARNING: {Path(lock).as_posix()} could not be removed ({exc}); delete it "
              "before the next resume", file=sys.stderr)


def _refuse_if_claimed(run):
    """A resume that finds the lock refuses at once, naming it, changing nothing."""
    lock = run.run_dir / LOCK_FILE
    if lock.exists():
        raise RunRefused([f"{lock.as_posix()} exists: another resume, approval or stop "
                          "is claiming this run. Nothing was changed. If no other command "
                          "is running (one was interrupted), delete that file and run "
                          "the command again"])


def resume_waiting(load, act, *, wait):
    """A user-started ``--resume``, in either half (plan 10.10 item 5, A3 chunk 3).
    ``load`` reads the run from disk; ``act`` makes every check of the resume and, when
    they pass, the resume itself, raising ``RunRefused`` otherwise.

    Without ``wait`` this is ``act(load())``. With it, a refusal on the ceiling or on
    paid usage (``UsageRefused.waitable``) whose reset time is known sleeps until that
    reset, then re-reads the run from disk and makes every check again, sleeping again
    only for a later known reset; any other refusal refuses as without ``wait``. The
    sleep changes nothing. A waiting process acts only on the stop it waited for: it
    keeps ``stop_mark`` when it begins to wait and refuses, changing nothing, if the
    mark differs or the run is not ended when it wakes."""
    mark, last_reset = None, None
    while True:
        run = load()
        if mark is not None and (run.state.get("status") != sr.ENDED
                                 or stop_mark(run.state) != mark):
            raise RunRefused([f"run {run.state['run_id']} changed while this --wait "
                              "slept (it was resumed or stopped by hand); this waiting "
                              "process changed nothing and ends here"])
        try:
            return run, act(run)
        except UsageRefused as exc:
            if (not wait or not exc.waitable
                    or not isinstance(exc.resets_at, (int, float))
                    or (last_reset is not None and exc.resets_at <= last_reset)
                    or run.state.get("status") != sr.ENDED):
                raise
            if mark is None:
                mark = stop_mark(run.state)
            last_reset = exc.resets_at
            delay = max(0, exc.resets_at - run.deps.now()) + WAIT_MARGIN_SECONDS
            print(f"--wait: the resume's preflight is refused ({' '.join(exc.args[0])}); "
                  f"sleeping {round(delay)} s until the reported reset, changing nothing.",
                  file=sys.stderr)
            run.deps.sleep(delay)


def _listed(lines):
    return "\n".join(f"      {line}" for line in lines)


def tool_rules(provider, verify_patterns, frozen_dir=None):
    """The builder prompt's rules for its tools, by the builder's provider (short plan
    3.8). A Claude builder is told of Biblio Tools and its verification list; a Codex
    builder of its read commands, apply_patch and its own verification list, read from
    the run's frozen folder where it exists, since those are the copies that judge it."""
    if provider != limits.CODEX:
        return render("builder-tools-claude", verify_commands=_listed(
            pattern.pattern for pattern in verify_patterns)).rstrip("\n")
    verify_path, read_path = codex_rules.VERIFY_COMMANDS_PATH, codex_rules.READ_COMMANDS_PATH
    if frozen_dir is not None and (Path(frozen_dir) / codex_rules.FROZEN_LISTS[0]).is_file():
        verify_path = Path(frozen_dir) / codex_rules.FROZEN_LISTS[0]
        read_path = Path(frozen_dir) / codex_rules.FROZEN_LISTS[1]
    return render("builder-tools-codex",
                  verify_commands=_listed(pattern.pattern for pattern in
                                          codex_rules.load_verify_commands(verify_path)),
                  read_commands=_listed(codex_rules.read_command_lines(read_path))
                  ).rstrip("\n")


class ClosedApprover(approver_mod.Approver):
    """The Claude builder's approver when the run's ``approval.json`` is missing or
    unusable: every call is refused, naming why (plan 10.3 step 6), as the Codex hook
    and the check helper refuse. Each refusal is recorded like any other."""

    def __init__(self, reason, verify_patterns, *, root=PROJECT_ROOT):
        super().__init__([], verify_patterns, root=root)
        self.reason = reason

    def _decide(self, tool_name, tool_input):
        return approver_mod.Decision(False, f"Refused by the orchestrator: {self.reason}.")


class ApprovedApprover(approver_mod.Approver):
    """The Claude builder's approver once ``approval.json`` has been read. It reads the
    file again before every decision (code review R2-1): a file that has since gone,
    cannot be read, or names other edit paths than the ones the approver was made with
    refuses the call, so no call is allowed on a reading taken earlier."""

    def __init__(self, frozen_dir, edit_paths, verify_patterns, *, root=PROJECT_ROOT):
        super().__init__(edit_paths, verify_patterns, root=root)
        self.frozen_dir = frozen_dir

    def _decide(self, tool_name, tool_input):
        try:
            approval = codex_rules.read_approval(self.frozen_dir)
        except codex_rules.ApprovalError as exc:
            return approver_mod.Decision(False, "Refused by the orchestrator: the run's "
                                                f"approval record cannot be used ({exc}), "
                                                "so no call is allowed.")
        if approval["edit_paths"] != self.edit_paths:
            return approver_mod.Decision(False, "Refused by the orchestrator: the run's "
                                                "approval record changed after it was "
                                                "read, so no call is allowed.")
        return super()._decide(tool_name, tool_input)


def approver_for(frozen_dir, root, verify_patterns=None):
    """The Claude builder's approver for a run: the edit paths from the frozen folder's
    ``approval.json``, never from ``state.json``, read again before every decision
    (``ApprovedApprover``). A missing or unusable file, or edit paths the approver
    cannot take, give a ``ClosedApprover``."""
    patterns = (approver_mod.load_verify_commands() if verify_patterns is None
                else list(verify_patterns))
    try:
        if not frozen_dir:
            raise codex_rules.ApprovalError("the run has no frozen folder")
        approval = codex_rules.read_approval(frozen_dir)
        return ApprovedApprover(frozen_dir, approval["edit_paths"], patterns, root=root)
    except (codex_rules.ApprovalError, approver_mod.ApproverError) as exc:
        return ClosedApprover(f"the run's approval record cannot be used ({exc}), so no "
                              "call is allowed", patterns, root=root)


def reviewer_tools(provider):
    """The reviewer prompt's sentence on what the reviewer can do (short plan 5)."""
    name = "reviewer-tools-claude" if provider == limits.CLAUDE else "reviewer-tools-codex"
    return " ".join(render(name).split())


def frozen_state(folder):
    """A SHA-256 for every file in a Codex builder's frozen folder except the hook's
    decisions file and the check helper's calls file, or None where there is no
    folder. A check call during a turn is not the folder changing (orchestrator
    isolation plan 6, item 5). Bytecode caches count like any other file: every
    program run from the folder writes none (code review R20-1), so one appearing is a
    change."""
    if folder is None or not Path(folder).is_dir():
        return None
    folder = Path(folder)
    return {path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(folder.rglob("*"))
            if path.is_file()
            and path.name not in (codex_rules.DECISIONS_FILE,
                                  codex_rules.CHECK_CALLS_FILE)}


def unignored_env_files(root):
    """Every ``.env``-named file in the project that git neither tracks nor ignores
    (short plan 5.1 rule 3). Claude's search tool keeps such a file out of a folder
    search only because git ignores it, so a run does not start while one exists."""
    out = worktree.git(root, "ls-files", "--others", "--exclude-standard", "--",
                       ":(glob,icase)**/.env", ":(glob,icase)**/.env.*")
    return [line.strip() for line in out.splitlines() if line.strip()]


def _session_id(messages):
    for message in messages or ():
        if isinstance(message, dict):
            value = message.get("session_id")
            if isinstance(value, str) and value:
                return value
            data = message.get("data")
            if isinstance(data, dict) and isinstance(data.get("session_id"), str):
                return data["session_id"]
    return None


def review_schema(with_pattern=True):
    """The reviewer's reply schema for a run: ``stopreasons.REVIEW_SCHEMA`` plus a
    required ``files_reviewed`` list, which the loop checks covers every changed file
    and removes before ``parse_review`` (R4-1), and the required ``angles`` object
    (``stopreasons.take_angles``). Without the title pattern when Codex has refused
    it."""
    schema = json.loads(json.dumps(sr.REVIEW_SCHEMA))
    schema["required"] = list(schema["required"]) + ["files_reviewed"]
    schema["properties"]["files_reviewed"] = {"type": "array",
                                              "items": {"type": "string"}}
    sr.with_angles(schema)
    if not with_pattern:
        schema["properties"]["findings"]["items"]["properties"]["title"].pop("pattern",
                                                                            None)
    return schema


def plan_review_schema(with_pattern=True):
    """The plan reviewer's reply schema: the build reviewer's (``REVIEW_SCHEMA``), in the
    packet's one label form with ``reraises``. A plan has no changed files, so there is
    no ``files_reviewed``; it carries the required ``angles`` object as the build
    reviewer's does. Without the title pattern for a Claude session, or once Codex
    has refused it, as for the build reviewer. Moved here from ``planning.py`` in A5
    (plan 10.8), which keeps the name as an alias."""
    schema = sr.with_angles(json.loads(json.dumps(sr.REVIEW_SCHEMA)))
    if not with_pattern:
        schema["properties"]["findings"]["items"]["properties"]["title"].pop("pattern",
                                                                            None)
    return schema


# ------------------------------------------ the shared review steps (plan 10.8, A5)
#
# The body of the loop's review step and of the plan review step, each one function
# here, called by the loop (``Run.review``), by ``planning.py`` and by ``measure.py``, so
# a measurement runs the real step by construction. Each caller keeps its own state and
# its own recording through three callbacks, called in the order the steps always
# recorded: ``before_call`` after the prompt is rendered and before the session is
# called, ``on_failure`` if the call raises (and the error is raised again), and
# ``after_call`` with the session's record once the call returns, before the coverage
# check and the parse, so a reply refused there is still recorded first.

# The ``$plan`` text of a run with no planning half (plan 10.8 item 2, "Order of one
# change": a planted change's review step carries it).
NO_PLAN = "None: this run has no approved plan."


def call_reviewer(session, prompt, schema, state, save, *, note_claude=True):
    """One review call with the title-pattern rule (plan 10.4 chunk (c) check 3): a
    Claude session is never sent the pattern, and a Codex one that refuses it is asked
    again without it, the refusal recorded in ``state["live"]`` and saved. ``schema``
    takes ``with_pattern``. ``note_claude`` records ``not sent`` for a Claude session,
    as the build's review step always has; the plan review step never did."""
    live = state.setdefault("live", {})
    if session.provider == limits.CLAUDE:
        if note_claude:
            live["title_pattern"] = "not sent"
        return session.review(prompt, schema(with_pattern=False))
    if live.get("title_pattern", "").startswith("refused"):
        return session.review(prompt, schema(with_pattern=False))
    try:
        record = session.review(prompt, schema())
    except providers.ProviderError as exc:
        if "pattern" not in str(exc).lower():
            raise
        live["title_pattern"] = f"refused: {exc}"
        save()
        return session.review(prompt, schema(with_pattern=False))
    live.setdefault("title_pattern", "accepted")
    return record


def covered(reply, changed_files, required=()):
    """Check the reviewer listed every changed file in ``files_reviewed``, then return
    the reply without that field for ``parse_review``. A missing file is a malformed
    reply, so the round ends ``error`` rather than passing unread (R4-1). ``required``
    are further files the reply must list, named apart (a measurement's replayed code
    round requires its two plans, plan 10.8 item 1)."""
    if not isinstance(reply, dict):
        return reply
    reply = dict(reply)
    listed = reply.pop("files_reviewed", None)
    if not isinstance(listed, list) or not all(isinstance(p, str) for p in listed):
        raise sr.ReplyError("the reviewer's reply has no files_reviewed list")
    seen = {p.strip().replace("\\", "/").removeprefix("./") for p in listed}
    missing = [path for path in changed_files if path not in seen]
    if missing:
        raise sr.ReplyError("the reviewer did not list these changed files as "
                            "reviewed: " + ", ".join(missing[:20])
                            + (" ..." if len(missing) > 20 else ""))
    absent = [path for path in required if path not in seen]
    if absent:
        raise sr.ReplyError("the reviewer did not list these required files as "
                            "reviewed: " + ", ".join(absent))
    return reply


def _call_step(session, prompt, schema, state, save, before_call, after_call,
               on_failure, note_claude):
    if before_call is not None:
        before_call()
    try:
        record = call_reviewer(session, prompt, schema, state, save,
                               note_claude=note_claude)
    except Exception:
        if on_failure is not None:
            on_failure()
        raise
    if after_call is not None:
        after_call(record)
    return record


def review_step(session, values, *, ledger, state, save, changed_files, required=(),
                before_call=None, after_call=None, on_failure=None):
    """The build reviewer's step (plan 10.4, 10.8): ``prompts/reviewer.md`` rendered from
    ``values``, the call with ``review_schema``, the ``angles`` check, the
    ``files_reviewed`` coverage check against ``changed_files`` and ``required``, and
    ``stopreasons.parse_review``. Returns ``(record, findings)``, the checked angles
    left on the record as ``record.angles``; a refused reply raises ``ReplyError``
    after ``after_call``."""
    prompt = render("reviewer", **values)
    record = _call_step(session, prompt, review_schema, state, save, before_call,
                        after_call, on_failure, True)
    reply, record.angles = sr.take_angles(record.reply)
    reply = covered(reply, list(changed_files), list(required))
    return record, sr.parse_review(reply, ledger)


def plan_review_step(session, values, *, ledger, state, save, before_call=None,
                     after_call=None, on_failure=None):
    """The plan reviewer's step (plan 10.3 step 4, 10.8): ``prompts/plan-reviewer.md``
    rendered from ``values``, the call with ``plan_review_schema``, the ``angles``
    check and ``stopreasons.parse_review``; a plan has no changed files, so no coverage
    check. Returns ``(record, findings)``, the checked angles left on the record as
    ``record.angles``; a refused reply raises ``ReplyError`` after ``after_call``."""
    prompt = render("plan-reviewer", **values)
    record = _call_step(session, prompt, plan_review_schema, state, save, before_call,
                        after_call, on_failure, False)
    reply, record.angles = sr.take_angles(record.reply)
    return record, sr.parse_review(reply, ledger)


# ------------------------------------------- the intent check's mechanical layer


def normal_path(text):
    """A path as the intent check matches it (the builder's choice, plan 10.6): every
    backslash a forward slash, surrounding space, any leading ``./`` and any trailing
    ``/`` removed. Case is left as written; ``worktree.under_edit_paths`` ignores it."""
    path = str(text).strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.rstrip("/")


def out_of_scope_paths(items, existence, tree_files):
    """Split the brief's backticked Out of scope items (``brief.out_of_scope_items``)
    into the paths the script checks and the items it does not (plan 10.6 item 1).

    An item is checked when, spelled as ``normal_path`` spells it and without case, it
    names an entry in the start snapshot's creation-time ``existence`` listing (ignored
    files and folders included), or a file in either tree at the run's starting
    commits (``tree_files``), or a folder with any such entry beneath it. Existence is
    never read from the live tree at check time, so a path made after the run started
    is still not one. Returns ``(checked paths, unchecked items)``, each without
    repeats; an unchecked item is listed "not checked by the script: no such path"."""
    known = {str(path).lower() for path in existence} | {str(path).lower()
                                                         for path in tree_files}
    folders = {"/".join(path.split("/")[:n]) for path in known
               for n in range(1, path.count("/") + 1)}
    checked, unchecked = [], []
    for item in items:
        path = normal_path(item["path"])
        key = path.lower()
        if path and (key in known or key in folders):
            if key not in {p.lower() for p in checked}:
                checked.append(path)
        elif item not in unchecked:
            unchecked.append(item)
    return checked, unchecked


def path_problems(paths, edit_paths, checked_out_of_scope):
    """Every path that breaks the intent check's path rules (plan 10.6 item 1), each
    ``{"path", "reasons"}``: outside every edit path, or inside a checked Out of scope
    path, both matched by ``worktree.under_edit_paths``. A path failing both rules is
    reported once with both reasons (the builder's choice); repeats are judged once."""
    problems, seen = [], set()
    for raw in paths:
        path = normal_path(raw)
        if not path or path.lower() in seen:
            continue
        seen.add(path.lower())
        reasons = []
        if not worktree.under_edit_paths(path, edit_paths):
            reasons.append("outside the edit paths")
        hits = [entry for entry in checked_out_of_scope
                if worktree.under_edit_paths(path, [entry])]
        if hits:
            reasons.append("inside the Out of scope path " + ", ".join(
                f"`{entry}`" for entry in hits))
        if reasons:
            problems.append({"path": path, "reasons": reasons})
    return problems


_ACCEPTANCE_LINE = re.compile(r"^acceptance check (?:PASS|FAIL) \(exit (-?[0-9]+)\): (.+)$")


def acceptance_exits(mechanical_text):
    """The acceptance results of one review round, read from the lines ``checks.
    acceptance`` writes into the round's mechanical text, as ordered ``{"command",
    "exit"}`` records (the builder's choice: carried forward in ``state.json``). A line
    that cannot be parsed gives no record, so its command counts as having no result."""
    found = []
    for line in (mechanical_text or "").splitlines():
        match = _ACCEPTANCE_LINE.match(line.strip())
        if match:
            found.append({"command": match.group(2), "exit": int(match.group(1))})
    return found


def acceptance_failures(commands, results):
    """Every acceptance check of the current brief that did not exit 0 in the last clean
    review round (plan 10.6 item 1), each ``{"command", "problem"}``. Results are matched
    to commands by text, in order, so a command written twice needs two results; a
    command with none is a failure named ``no result recorded`` (the builder's
    choice). Nothing is run."""
    pool = {}
    for result in results or ():
        pool.setdefault(result.get("command"), []).append(result.get("exit"))
    failures = []
    for command in commands:
        exits = pool.get(command) or []
        if not exits:
            failures.append({"command": command, "problem": "no result recorded"})
            continue
        code = exits.pop(0)
        if code != 0:
            failures.append({"command": command, "problem": f"exited {code}"})
    return failures


INTENT_CALLBACKS = "claude_intent_checker_callbacks"


def intent_causes(mechanical, result, lines):
    """Every failure the intent check found (plan 10.6), named one per line: a path
    breaking the path rules, an acceptance check that did not exit 0 or has no result,
    a Goal or Constraint line not met, an item not delivered and a change not asked
    for. Empty when the check passes; a ``cannot tell`` is never a failure."""
    causes = [f"{p['path']}: {'; '.join(p['reasons'])}"
              for p in mechanical.get("path_problems", [])]
    causes += [f"acceptance check `{a['command']}`: {a['problem']}"
               for a in mechanical.get("acceptance", [])]
    causes += [f"{line['section']} line not met: {entry['line']} ({entry['evidence']})"
               for line, entry in zip(lines, result["lines"])
               if entry["status"] == sr.NOT_MET]
    causes += [f"not delivered: {item['item']} ({item['evidence']})"
               for item in result["undelivered"]]
    causes += [f"not asked for: {item['item']} ({item['evidence']})"
               for item in result["unasked_changes"]]
    return causes


def numbered_lines(lines):
    """The Goal and Constraint lines as the intent prompts number them: ``N. (Section)
    text``, one per line, in the brief's order."""
    return "\n".join(f"{number}. ({line['section']}) {line['text']}"
                     for number, line in enumerate(lines, 1)) or "None."


def shown_diff(diff, saved):
    """A diff for a prompt as the reviewer's is shown (plan 10.4 and 10.6): whole up to
    ``DIFF_LIMIT``, otherwise a pointer to ``saved``, where it is kept whole, with the
    read-in-parts instruction. Never a cut-down diff."""
    if not diff:
        return "(empty)"
    if len(diff) <= DIFF_LIMIT:
        return diff
    return (f"(The diff is {len(diff):,} characters, too large for this prompt. It is "
            f"saved whole at `{saved}`: read it there, in parts, and also read each "
            "changed path listed above. Every one of them must be in your "
            "files_reviewed list.)")


def builder_reply(state, run_dir):
    """The builder's last reply for the final-diff intent checks (plan 10.6, D5): the
    final text of the last completed build or fix step in ``state["steps"]``, read from
    ``transcripts/<step>-reply.json``. A run recorded before that file was kept has the
    step record's ``summary`` instead, the reply's last ``SUMMARY_LIMIT`` characters.
    The text is never cut here: one too long for the prompt is saved whole and pointed
    to (``shown_reply``). Returns ``(record, text)``: ``record`` names the step, where
    the text came from (``file``, ``summary`` or ``none``), its length, whether it is
    cut (only a summary at its limit can be) and ``saved``, the file holding it when it
    is too long for the prompt, set by the caller. A reply file that cannot be read
    raises."""
    steps = [s for s in state.get("steps", []) if s.get("role") == "builder"]
    if not steps:
        return {"step": None, "source": "none", "chars": 0, "cut": False,
                "saved": None}, ""
    step = steps[-1].get("step")
    path = Path(run_dir) / "transcripts" / f"{step}-reply.json"
    if path.is_file():
        text = json.loads(path.read_text(encoding="utf-8"))["text"]
        if not isinstance(text, str):
            raise ValueError(f"{path.name}: the reply text is not a string")
        source, cut = "file", False
    else:
        text = steps[-1].get("summary") or ""
        source, cut = "summary", len(text) >= SUMMARY_LIMIT
    return {"step": step, "source": source, "chars": len(text), "cut": cut,
            "saved": None}, text


def shown_reply(text, saved):
    """The builder's reply for the intent prompt, as the diff is shown (``shown_diff``):
    whole up to ``REPLY_LIMIT``, otherwise a pointer to ``saved``, where it is kept
    whole, with the instruction to read all of it. Never a cut-down reply, which could
    drop the very text a Constraint line is about (intent_reply R1-1)."""
    if not text:
        return "(empty)"
    if len(text) <= REPLY_LIMIT:
        return text
    return (f"(The reply is {len(text):,} characters, too large for this prompt. It is "
            f"saved whole at `{saved}`: read all of it there, in parts, before you judge "
            "any line about what the reply says.)")


def reply_note(record):
    """What the intent prompt's reply heading, and the report, say about the reply
    given: its step, and whether it is whole."""
    if record.get("source") == "none":
        return "none: no build or fix step had completed"
    if record.get("source") == "summary" and record.get("cut"):
        return (f"step {record['step']}, its last {record['chars']:,} characters only; "
                "this run did not keep the whole reply")
    if record.get("saved"):
        return (f"step {record['step']}, in full, {record['chars']:,} characters, saved "
                "to a file")
    return f"step {record['step']}, in full"


def _write_json(path, data):
    """A JSON file of the run record, with every non-ASCII character escaped: a tool's
    output kept verbatim can hold garbled text, which the encoding guard (and so the
    close-out verifier) would flag as written; escaped, it reads back as exactly the
    same values (the chunk (d) short plan, 11.4)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, default=repr) + "\n",
                    encoding="utf-8", newline="\n")


def sdk_versions():
    versions = {}
    for package in SDK_PACKAGES:
        try:
            versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            versions[package] = None
    return versions


def _log(action, note, log_path):
    """Append one LOG.md entry. Returns the reason it failed, or None."""
    return brief_mod._log(action, note, log_path, dry_run=False)


# ------------------------------------------------------------------------ the run


class Run:
    """One run's state and the steps that move it on."""

    def __init__(self, run_dir, state, settings, *, root=PROJECT_ROOT, deps=None,
                 log_path=LOG_PATH, wait=False, python=None):
        self.run_dir = Path(run_dir)
        self.state = state
        self.settings = settings
        self.root = Path(root)
        self.deps = deps or Deps()
        self.log_path = log_path
        self.wait = wait
        self.python = python or sys.executable
        self.ledger = sr.Ledger(state.get("ledger", []))
        # The Claude builder's approver, made on first use from the run's approval.json
        # (plan 10.3 step 6), never from state.json; approval clears it once it has
        # written that file.
        self._approver = None
        self.usage = limits.RunUsage()
        # One Claude usage object for the run, given to whichever Claude session is
        # open, builder or reviewer, so a reading from one round's reviewer is still
        # there before the next step. It starts empty in each process.
        self.claude_usage = self.deps.claude_usage()
        self.claude_usage.on_event = self.note_claude_event
        self.claude_usage.paid_allowed = False
        self._probe_for_step = None
        # A negative Codex reading holds for the whole run, resumes included.
        source = state.get("usage_source") or {}
        if source.get("codex") == limits.UNAVAILABLE:
            self.usage.codex_negative = limits.Reading(
                limits.CODEX, limits.UNAVAILABLE, reason=source.get("codex_reason"),
                raw=source.get("codex_raw"))
        self.builder = None
        # The segment record of the Claude builder turn in progress, if any (plan 10.10
        # item 10): the five-hour readings of its rate-limit events go into it.
        self._segment = None
        # The Codex reading made before the current step, as a segment keeps it: a
        # Codex builder segment's first reading (plan 10.10 item 10, part (e)).
        self._codex_before_step = None

    @property
    def approver(self):
        """The approver every Claude builder call is put past: the approved edit paths
        from ``approval.json``, or, when that file is missing or unusable, one that
        refuses every call (``approver_for``)."""
        if self._approver is None:
            self._approver = approver_for(self.state.get("frozen_dir"), self.root)
        return self._approver

    def approved(self):
        """The run's approval record (``codex_rules.read_approval``). Raises
        ``codex_rules.ApprovalError`` when it is missing or unusable."""
        folder = self.state.get("frozen_dir")
        if not folder:
            raise codex_rules.ApprovalError("the run has no frozen folder")
        return codex_rules.read_approval(folder)

    # ----------------------------------------------------------------- state

    def save(self):
        self.state["ledger"] = list(self.ledger.findings.values())
        sr.record_rounds(self.state, self.ledger)
        runrecord.write_state(self.run_dir, self.state)

    def brief_text(self):
        return (self.run_dir / "brief.md").read_text(encoding="utf-8")

    def complete(self, step):
        self.state["step"] = step
        self.state.pop("interrupted", None)
        self.save()

    def next_step(self):
        step = self.state["step"]
        # ``approved`` is the build's entry step after an approval (code review R4-1),
        # whatever planning step the run paused on; ``preflight`` is a start's.
        if step in ("preflight", APPROVED_STEP):
            return "build"
        if step == "build":
            # Labels run on across both halves (plan 10.3 step 4): the build's first
            # review round takes the next label after the planning half's last.
            return f"review-R{self.label_offset() + 1}"
        # A review round that decided a ``reopened`` or ``max-rounds`` stop goes on to
        # the information check before the run ends (plan 10.6). The round stays the
        # last completed step, so a resumed ``max-rounds`` run carries on from it.
        if (self.state.get("intent") or {}).get("info_pending"):
            return INTENT_INFO
        # A clean review round goes on to the final intent check (plan 10.6), and a stop
        # there resumes there, with no further review round: the round stays the last
        # completed step until the check ends the run. Recognised before any round
        # number is read from the step's name.
        final = (self.state.get("intent") or {}).get("final_round")
        if step == INTENT_FINAL or (final is not None and step == f"review-R{final}"):
            return INTENT_FINAL
        kind, round_no = step.split("-R")
        return f"fix-R{round_no}" if kind == "review" else f"review-R{int(round_no) + 1}"

    def label_offset(self):
        """The label rounds the planning half used before approval, recorded then as
        ``label_offset``; 0 for a run with no planning half. A build review round's label
        is this plus its own round count, which the round cap counts (section 11 item
        5)."""
        value = self.state.get("label_offset")
        return value if isinstance(value, int) and not isinstance(value, bool) else 0

    def approved_plan(self):
        """The approved merged plan for the builder's and the reviewer's prompts (plan
        10.3, "The approved plan in the build"), rendered as the plan report renders it;
        a run with no planning half has none, and says so."""
        synthesis = (self.state.get("planning") or {}).get("synthesis")
        merged = synthesis.get("merged_plan") if isinstance(synthesis, dict) else None
        if not isinstance(merged, dict):
            return NO_PLAN
        return render_plan(merged)

    # ---------------------------------------------------------------- driving

    async def advance(self):
        """Take steps until the run ends or pauses; with --wait, sleep through a
        usage limit that reported its reset time and carry on."""
        try:
            while True:
                while self.state["status"] == sr.RUNNING:
                    await self.take(self.next_step())
                # A session cut off by a limit is not reused: a resume reconnects to
                # the same session by its ID.
                await self._close_builder()
                if not self._wait_and_resume():
                    break
        finally:
            await self._close_builder()
        return self.state

    def _wait_and_resume(self):
        if not self.wait_then_reload():
            return False
        resume(self, user_started=False)
        return True

    def wait_then_reload(self):
        """``--wait`` after a ``usage-limit`` end with a known reset: sleep until it,
        then re-read ``state.json`` from disk. A waiting process acts only on the stop it
        waited for (plan 10.10 item 5, R43-1): it keeps ``stop_mark`` before sleeping and,
        if the run on disk has another mark or is no longer ended (resumed or stopped by
        hand meanwhile), says so and returns False, changing nothing. True when the
        caller may resume."""
        if not (self.wait and self.state["status"] == sr.ENDED):
            return False
        last = self.state["stop_reasons"][-1]
        resets = (last.get("evidence") or {}).get("resets_at")
        if last["reason"] != sr.USAGE_LIMIT or not isinstance(resets, (int, float)):
            return False
        mark = stop_mark(self.state)
        delay = max(0, resets - self.deps.now()) + WAIT_MARGIN_SECONDS
        print(f"--wait: sleeping {round(delay)} s until the reported reset.",
              file=sys.stderr)
        self.deps.sleep(delay)
        try:
            fresh = runrecord.read_state(self.run_dir)
        except Exception as exc:  # noqa: BLE001 - unread is never taken as unchanged
            print(f"--wait: state.json could not be read again ({exc}); this waiting "
                  "process changes nothing and ends here.", file=sys.stderr)
            return False
        if fresh.get("status") != sr.ENDED or stop_mark(fresh) != mark:
            print(f"--wait: run {self.state['run_id']} changed while this process slept "
                  "(it was resumed or stopped by hand); this waiting process changes "
                  "nothing and ends here.", file=sys.stderr)
            return False
        self.state.clear()
        self.state.update(fresh)
        self.ledger = sr.Ledger(fresh.get("ledger", []))
        return True

    async def take(self, step):
        provider = step_provider(self.settings, step)

        async def body():
            if step == "build":
                await self.build()
            elif step == INTENT_FINAL:
                await asyncio.to_thread(self.intent_final)
            elif step == INTENT_INFO:
                await asyncio.to_thread(self.intent_info)
            elif step.startswith("review"):
                await asyncio.to_thread(self.review, int(step.split("-R")[1]))
            else:
                await self.fix(int(step.split("-R")[1]))

        def finish(reason, evidence, interrupted=False):
            if step == INTENT_INFO:
                # Never a new end (plan 10.6): what stopped the check is a note, and
                # the run ends below with the stop reason already decided.
                self._info_not_run(reason, evidence)
                return
            if interrupted and step != INTENT_FINAL:
                self._interrupted(step)
            self.end(reason, evidence)

        await usage_envelope(self.state, self.settings, step, provider,
                             claude_usage=self.claude_usage,
                             before_step=self.before_step, body=body, finish=finish,
                             read_codex=self.deps.read_codex,
                             note_codex=self.note_codex, root=self.root, save=self.save)
        if step == INTENT_INFO:
            pending = self.state["intent"].pop("info_pending")
            self.end(pending["reason"], pending["evidence"])

    def _interrupted(self, step):
        """Record what a step left behind when it did not complete.

        Best effort, and never raises: the caller ends the run straight after, and that
        end (the stop reason, the report, the LOG.md entry, a resumable state) must
        happen whatever goes wrong here. A failure in any part, such as a builder having
        broken the sync classification the partial diff reads, is noted in
        ``interrupted_notes`` instead (review finding R7-1).
        """
        self.state["interrupted"] = step
        notes = self.state.setdefault("interrupted_notes", [])
        if self.builder is not None:
            # The session ID first: a resume depends on it, and it reads no files.
            self.state["builder_session"] = (self.builder.session_id
                                             or _session_id(self.builder.last_messages)
                                             or self.state.get("builder_session"))
        for what, action in (("the partial transcript", self._save_partial_transcript),
                             ("the refused calls", lambda s: self._take_refusals(s)),
                             ("the partial diff", self._save_partial_diff)):
            try:
                action(step)
            except Exception as exc:  # noqa: BLE001 - never stop the run's own end
                notes.append(f"{step}: {what} could not be saved: "
                             f"{type(exc).__name__}: {exc}")

    def _save_partial_transcript(self, step):
        if self.builder is not None and self.builder.last_messages:
            _write_json(self.run_dir / "transcripts" / f"{step}-partial.json",
                        self.builder.last_messages)

    def _save_partial_diff(self, step):
        partial = self.run_dir / "partial" / f"{step}.patch"
        partial.parent.mkdir(parents=True, exist_ok=True)
        try:
            diff = self.diff()
        except Exception as exc:  # noqa: BLE001 - say why, and keep the file
            why = f"{type(exc).__name__}: {exc}"
            # Noted in state.json as well as in the placeholder patch, as every failed
            # save is (review finding R8-1).
            self.state.setdefault("interrupted_notes", []).append(
                f"{step}: the partial diff could not be taken: {why}")
            diff = f"(the partial diff could not be taken: {why})\n"
        partial.write_text(diff, encoding="utf-8", newline="\n")

    # --------------------------------------------------------------- usage

    def note_claude_event(self, reading):
        # An event with no usable figure never replaces the saved reading (plan 10.10
        # item 7, R1-4 of the early-reset review).
        if reading.source != limits.UNAVAILABLE:
            self.state["claude_last_reading"] = _reading_record(reading, self.deps.now())
        if self._segment is not None:
            _note_five_hour(self._segment, reading)
        # Persist before another model request can run, including when the current
        # session or probe later fails after this event.
        self.save()

    def note_codex(self, reading):
        """Pass a Codex reading through the run's RunUsage and record the run's usage
        source, as plan 10.10 item 1 asks: ``usage_source.codex`` is "unavailable",
        with the reason and the raw response, from the first reading that was, and it
        stays so for the rest of the run (review finding R2-4)."""
        self._keep_codex_five_hour(reading)
        reading = self.usage.codex(reading)
        source = self.state.setdefault("usage_source", {})
        if reading.source == limits.UNAVAILABLE:
            if source.get("codex") != limits.UNAVAILABLE:
                negative = self.usage.codex_negative or reading
                source["codex"] = limits.UNAVAILABLE
                source["codex_reason"] = negative.reason
                source["codex_raw"] = negative.raw
        else:
            source.setdefault("codex", "reported")
        return reading

    def _keep_codex_five_hour(self, reading):
        """Keep the latest five-hour Codex reading as ``codex_last_five_hour``
        (percentage, reset time, when read), as ``claude_last_reading`` is kept for
        Claude (plan 10.10 item 7, part (e)). A reading without the five-hour window,
        a weekly-only one included, leaves it as it was."""
        five = (getattr(reading, "windows", None) or {}).get(limits.FIVE_HOUR)
        if five is not None:
            self.state["codex_last_five_hour"] = {"percent": five["percent"],
                                                  "resets_at": five["resets_at"],
                                                  "read_at": self.deps.now()}

    def readings(self):
        codex = self.note_codex(self.deps.read_codex(self.root,
                                                     self.state.get("frozen_dir")))
        return codex, self.claude_usage.reading()

    def before_step(self, step, provider):
        stop, self._probe_for_step, self._codex_before_step = self.usage_before_step(
            self.state, self.settings, step, provider, claude_usage=self.claude_usage,
            read_codex=self.deps.read_codex, note_codex=self.note_codex,
            probe_claude=self.deps.probe_claude, now=self.deps.now, root=self.root)
        return stop


    @staticmethod
    def usage_before_step(state, settings, step, provider, *, claude_usage,
                          read_codex, note_codex, probe_claude, now, root):
        """The shared reading immediately before one step, including a Claude probe."""
        probe_info = None
        permitted = _permits(state.get("paid_usage_pending"), step)
        codex = note_codex(read_codex(root, state.get("frozen_dir")))
        codex_info = _codex_segment_reading(codex, now(), "before-step")
        last = _effective_last(state, now(),
                               user_resume=bool(state.get("claude_unknown_reset_resume")))
        if not state.get("claude_last_reading"):
            shared = claude_usage.reading()
            if shared.source != limits.UNAVAILABLE:
                last = shared
        claude = last
        probe = None
        stop = None
        if provider == limits.CLAUDE and _limit_reported(last):
            # A known overage or rejection is checked before a request can be sent; a
            # saved reading that is only high is left to the probe (plan 10.10 item 7).
            stop = _usage_stop([last], settings["usage_ceiling_percent"],
                               allow_paid=permitted)
        if stop is None and provider == limits.CLAUDE:
            seen = []
            def received(event):
                seen.append(event)
                claude_usage.observe(event)
            try:
                probe = probe_claude(settings["usage_probe_model"],
                                     state["frozen_dir"], received)
            except Exception:
                if seen:
                    latest = claude_usage.reading()
                    detail = {"tokens": None, "usage": None,
                              "model": settings["usage_probe_model"],
                              "probe_event": True}
                    if _paid_overage(latest) and not _paid_overage(last) and not permitted:
                        detail["probe_on_overage"] = True
                    state.setdefault("readings", []).append({
                        "step": step, "codex": codex.summary(),
                        "codex_windows": _codex_windows(codex),
                        "claude": latest.summary(), "usage_probe": detail})
                raise
            claude = probe.reading
            probe_info = {"tokens": probe.tokens, "usage": probe.usage,
                          "model": probe.model, "probe_event": bool(probe.events)}
            if claude.source == limits.UNAVAILABLE:
                # No usable reading: the step is judged on the saved one (item 7).
                probe_info["no_usable_reading"] = claude.reason
                claude = _no_usable_probe(state, now(), last)
            # A fallback reading is the saved one, not something the probe found, so it
            # never marks the probe as sent into overage.
            if (_paid_overage(claude) and not _paid_overage(last)
                    and not permitted and "no_usable_reading" not in probe_info):
                probe_info["probe_on_overage"] = True
            state["claude_unknown_reset_resume"] = False
        entry = {"step": step, "codex": codex.summary(),
                 "codex_windows": _codex_windows(codex), "claude": claude.summary()}
        if probe is not None:
            entry["usage_probe"] = dict(probe_info)
        state.setdefault("readings", []).append(entry)
        ceiling = settings["usage_ceiling_percent"]
        if stop is None and provider == limits.CODEX:
            # The Codex rules, shared with the watch during a Codex builder's step
            # (plan 10.10 item 7, R71-1), so the two cannot drift apart.
            return (codex_stop(codex, step, permitted=permitted, ceiling=ceiling,
                               state=state), probe_info, codex_info)
        if stop is None:
            stop = _usage_stop([claude], ceiling, allow_paid=permitted)
        return (_stop_evidence(step, stop) if stop is not None else None,
                probe_info, codex_info)

    # -------------------------------------------------------------- builder

    async def _builder(self, step):
        """The open builder session, opened for ``step`` if there is none. A session
        that reports a launch record (a Codex builder, the chunk (d) short plan, 11.2)
        has it stored in the run record with that step before any turn runs."""
        if self.builder is None:
            settings = self.settings
            if self.state.get("max_turns_builder"):
                # A --max-turns given for the run (plan 10.10 item 9); the saved
                # settings.json keeps the limit the run started with.
                settings = {**settings, "max_turns": {**settings.get("max_turns", {}),
                                                      "builder": builder_turn_limit(self)}}
            self.builder = self.deps.make_builder(settings, self.approver, self.root,
                                                  self.state.get("builder_session"),
                                                  self.run_dir, self.claude_usage)
            await self.builder.start()
            record = getattr(self.builder, "launch_record", None)
            if record is not None:
                self.state.setdefault("live", {}).setdefault(
                    "codex_builder_launches", []).append({"step": step, **record})
                self.save()
        return self.builder

    async def _builder_turn(self, step, builder, prompt):
        """One builder turn. For a Codex builder, with the check after every turn
        around it (plan 10.4, chunk (d)): an inventory taken immediately before the
        turn and compared after it, including when the turn raised. A change outside
        the edit paths (other than the run-record files the orchestrator writes during
        a turn, ``worktree.TURN_RECORD_WRITES``), any change in either repository's git
        state, or any change to the frozen hook folder ends the run ``error``."""
        if not getattr(builder, "needs_turn_check", False):
            segment = (self._open_segment(step, builder.provider)
                       if builder.provider == limits.CLAUDE else None)
            # Anything that is not an Exception (Ctrl+C, a cancelled task) leaves the
            # segment ``interrupted``, as a process killed outright does.
            ended, turn = SEGMENT_INTERRUPTED, None
            try:
                turn = await builder.turn(step, prompt)
                ended = SEGMENT_COMPLETED
                return turn
            except limits.UsageLimitError:
                ended = sr.USAGE_LIMIT
                raise
            except Exception:
                ended = sr.ERROR
                raise
            finally:
                self._record_callbacks(step, builder)
                if segment is not None:
                    self._close_segment(step, segment, builder, ended, turn)
        # A Codex builder's turn is a segment too (plan 10.10 item 10, part (e)), its
        # first reading the one made before the step and its last the turn's end.
        segment = self._open_segment(step, builder.provider)
        ended, turn = SEGMENT_INTERRUPTED, None
        try:
            turn = await self._checked_turn(step, builder, prompt, segment)
            ended = SEGMENT_COMPLETED
            return turn
        except limits.UsageLimitError:
            ended = sr.USAGE_LIMIT
            raise
        except Exception:
            ended = sr.ERROR
            raise
        finally:
            self._close_segment(step, segment, builder, ended, turn)

    async def _checked_turn(self, step, builder, prompt, segment):
        """A Codex builder's turn with the check after it and the usage watch beside it
        (``CodexWatch``), whose ``finish`` makes the turn-end reading as soon as the turn
        is over, however it ended (R72-2). A turn ended by something that is not an
        ``Exception``, such as Ctrl+C, has none."""
        edit_paths, git_dir = self.state["edit_paths"], self.state["git_dir"]
        started = time.time()
        before = self.deps.inventory(self.root, git_dir, self.deps.category_a(self.root))
        frozen = frozen_state(builder.frozen_dir)
        spent = time.time() - started
        turn, failure = None, None
        # The usage watch beside the turn (plan 10.10 item 7, part (e)). Only a Codex
        # builder's build and fix steps come here.
        watch = CodexWatch(self, step, segment)
        builder.watch = watch
        try:
            turn = await builder.turn(step, prompt)
        except Exception as exc:  # noqa: BLE001 - compared first, then raised again
            failure = exc
        finally:
            builder.watch = None
        try:
            await asyncio.to_thread(watch.finish)
        except Exception as exc:  # noqa: BLE001 - the turn's own end goes on unchanged
            self.state.setdefault("segment_notes", []).append(
                f"{step}: the usage watch could not finish: {type(exc).__name__}: {exc}")
        started = time.time()
        after = self.deps.inventory(self.root, git_dir, self.deps.category_a(self.root))
        problems = worktree.compare_inventory(before, after, edit_paths, self.run_dir,
                                              self.root)
        now = frozen_state(builder.frozen_dir)
        if now != frozen:
            names = sorted(name for name in set(frozen or {}) | set(now or {})
                           if (frozen or {}).get(name) != (now or {}).get(name))
            problems.append("the frozen hook folder changed during the turn: "
                            + (", ".join(names) or "the folder itself"))
        self.state.setdefault("turn_checks", []).append(
            {"step": step, "seconds": round(spent + time.time() - started, 1),
             "changes": problems})
        if problems:
            raise TurnCheckError("the check after the builder's turn found changes a "
                                 "builder may not make: " + "; ".join(problems)) from failure
        if failure is not None:
            raise failure
        return turn

    def _record_callbacks(self, step, builder):
        """A Claude builder's callback record for this step's turn (decision 39, live
        check 4), stored in the run record whether the turn completed or failed."""
        record = getattr(builder, "callback_record", None)
        if callable(record):
            self.state.setdefault("live", {}).setdefault(
                "claude_builder_callbacks", []).append({"step": step, **record()})

    def _open_segment(self, step, provider):
        """Start the record of one segment of a builder's build or fix step (plan 10.10
        item 10, R67-2), in ``state["segments"][step]``, saved before the turn begins.
        It reads ``interrupted`` until the turn ends, so a process killed outright still
        leaves the segment counted. A Claude segment takes the five-hour readings of the
        rate-limit events that arrive during it; a Codex one (part (e)) starts from the
        reading made before the step, and its readings are added by the loop."""
        segments = self.state.setdefault("segments", {}).setdefault(step, [])
        record = {"segment": len(segments) + 1, "ended": SEGMENT_INTERRUPTED,
                  "started_at": _now_text(), "ended_at": None, "transcript": None,
                  "num_turns": None, "assistant_messages": None, "five_hour": None}
        segments.append(record)
        if provider == limits.CLAUDE:
            self._segment = record
        elif self._codex_before_step is not None:
            _note_codex_reading(record, dict(self._codex_before_step))
        self.save()
        return record

    def _close_segment(self, step, record, builder, ended, turn):
        """End a segment's record: how it ended, its own transcript
        (``transcripts/<step>-segment-<n>.json``, never overwritten), its turns and its
        assistant messages. Best effort, and never raises: it runs while the turn's own
        result or failure is on its way out, which must reach the caller unchanged."""
        self._segment = None
        notes = []
        try:
            record["ended"] = ended
            record["ended_at"] = _now_text()
            messages = turn.messages if turn is not None else builder.last_messages
            messages = messages if isinstance(messages, list) else []
            if messages:
                name = f"{step}-segment-{record['segment']}.json"
                _write_json(self.run_dir / "transcripts" / name, messages)
                record["transcript"] = f"transcripts/{name}"
            if builder.provider == limits.CLAUDE:
                record["num_turns"] = _segment_turns(turn, messages)
                record["assistant_messages"] = sum(
                    1 for message in messages
                    if isinstance(message, dict)
                    and message.get("_type") == "AssistantMessage")
            # A Codex turn has neither measure (plan 10.10 item 10): both stay None.
        except Exception as exc:  # noqa: BLE001 - noted, never raised
            notes.append(f"{step}: segment {record.get('segment')}'s record could not be "
                         f"completed: {type(exc).__name__}: {exc}")
        if notes:
            self.state.setdefault("segment_notes", []).extend(notes)
        try:
            self.save()
        except Exception:  # noqa: BLE001 - the run's own end saves again
            pass

    def _record_review_callbacks(self, step, record, key="claude_reviewer_callbacks"):
        """A Claude reviewer's callback record for this step's round (the A3 proof
        run's live checks, after decision 39), stored in
        ``live.claude_reviewer_callbacks`` whether the round completed or failed:
        the record a completed review returned, or the method a failed session
        still holds. A Codex reviewer has none. The intent checker's goes under its
        own ``key``."""
        if callable(record):
            record = record()
        if record is not None:
            self.state.setdefault("live", {}).setdefault(key, []).append(
                {"step": step, **record})

    async def _close_builder(self):
        if self.builder is not None:
            try:
                await self.builder.close()
            finally:
                self.builder = None

    def _inject(self, step, provider):
        """The test-only limit switch (plan 10.4 chunk (c), live check 2): raise
        ``UsageLimitError`` at the provider boundary of one named step, once."""
        inject = self.state.get("inject")
        if inject and inject.get("step") == step and not inject.get("fired"):
            inject["fired"] = True
            self.save()
            raise limits.UsageLimitError(provider, "injected by --inject-limit "
                                                   "(test-only)")

    def _prompt(self, step, prompt):
        if self.state.get("interrupted") == step:
            return ("Your previous turn in this session was interrupted before it "
                    "finished, so the tree may hold part of that work. Carry on and "
                    "complete it. The request was:\n\n" + prompt)
        return prompt

    def _take_refusals(self, step, returned=()):
        """Every refused call since the last taking, into ``state["refusals"]`` with its
        step: the ones a turn or a review returned (a Codex builder's come from its
        hook's decisions file, a Claude reviewer's from its hook), the orchestrator's
        own approver's, and any a builder session still holds from a turn that did not
        complete."""
        taken = list(returned or ())
        taken += self.approver.refusals
        self.approver.refusals.clear()
        pending = getattr(self.builder, "refusals", None)
        if isinstance(pending, list):
            taken += pending
            pending.clear()
        for refusal in taken:
            self.state.setdefault("refusals", []).append({"step": step, **refusal})

    def _record_model(self, provider, model):
        """The model a session reported, once per provider: Claude's first init model,
        builder or reviewer, and a Codex thread's model from its start reply."""
        if model:
            key = "claude_init_model" if provider == limits.CLAUDE else "codex_model"
            self.state.setdefault("live", {}).setdefault(key, model)

    def _codex_builder_share(self, turn):
        """A Codex builder's thread carries on from step to step and reports its running
        total, so a step's tokens are the increase during the step: this total minus that
        of the latest earlier builder step on the same thread, or the whole total when
        there is none (the chunk (d) short plan, 11.3). Read from the step records, so it
        holds across a stop and resume."""
        earlier = [s for s in self.state.get("steps", [])
                   if s.get("role") == "builder" and s.get("provider") == limits.CODEX
                   and s.get("thread") == turn.session_id
                   and isinstance(s.get("thread_total_tokens"), int)]
        before = earlier[-1]["thread_total_tokens"] if earlier else 0
        # The same for the figure without cache reads (plan 10.10 item 6). An earlier
        # step on the thread that recorded no such running figure leaves this step with
        # none, rather than a share measured from a guess.
        thread_uncached = providers.codex_uncached_tokens(turn.usage)
        if thread_uncached is None:
            uncached = None
        elif not earlier:
            uncached = thread_uncached
        elif isinstance(earlier[-1].get("thread_uncached_tokens"), int):
            uncached = thread_uncached - earlier[-1]["thread_uncached_tokens"]
        else:
            uncached = None
        return {"tokens": turn.tokens - before, "uncached_tokens": uncached,
                "thread": turn.session_id, "thread_total_tokens": turn.tokens,
                "thread_uncached_tokens": thread_uncached}

    def _after_builder(self, step, turn):
        self.state["builder_session"] = turn.session_id
        self._record_model(self.builder.provider, turn.model)
        tokens = {"tokens": turn.tokens,
                  "uncached_tokens": providers.uncached_tokens(self.builder.provider,
                                                               turn.usage)}
        if self.builder.provider == limits.CODEX and isinstance(turn.tokens, int):
            tokens = self._codex_builder_share(turn)
        self.state.setdefault("steps", []).append(
            {"step": step, "role": "builder", "provider": self.builder.provider,
             "model": turn.model, **tokens,
             **({"usage_probe": self._probe_for_step} if self._probe_for_step else {}),
             "usage": turn.usage, "cost_usd_equivalent": turn.cost_usd_equivalent,
             "wall_seconds": turn.wall_seconds,
             "summary": (turn.final_text or "")[-SUMMARY_LIMIT:]})
        segments = (self.state.get("segments") or {}).get(step)
        if segments:
            # The completed step's record carries its segments too (plan 10.10 item 10).
            self.state["steps"][-1]["segments"] = json.loads(json.dumps(segments))
        _write_json(self.run_dir / "transcripts" / f"{step}.json", turn.messages)
        # The reply whole, for the final-diff intent checks (plan 10.6, D5).
        _write_json(self.run_dir / "transcripts" / f"{step}-reply.json",
                    {"step": step, "text": turn.final_text or ""})
        self._take_refusals(step, turn.refusals)

    def _tool_rules(self, builder):
        return tool_rules(builder.provider, self.approver.verify_patterns,
                          getattr(builder, "frozen_dir", None))

    async def build(self):
        builder = await self._builder("build")
        prompt = render("builder", edit_paths=", ".join(self.state["edit_paths"]),
                        tool_rules=self._tool_rules(builder), brief=self.brief_text(),
                        plan=self.approved_plan())
        self._inject("build", builder.provider)
        turn = await self._builder_turn("build", builder, self._prompt("build", prompt))
        self._after_builder("build", turn)
        after = worktree.snapshot(self.root, self.state["edit_paths"],
                                  self.deps.category_a(self.root))
        empty = not worktree.changed(self.state["start"]["snapshot"], after)
        self.complete("build")
        stop = sr.after_first_pass(empty)
        if stop is not None:
            self.end(*stop)

    async def fix(self, round_no):
        step = f"fix-R{round_no}"
        builder = await self._builder(step)
        open_labels = self.ledger.open_labels()
        blocks = []
        for label in open_labels:
            f = self.ledger.findings[label]
            blocks.append(f"{label} ({f['source']}, {f.get('severity')}) {f.get('title')}\n"
                          f"File: {f.get('file')}\nEvidence: {f.get('evidence')}\n"
                          f"Suggested fix: {f.get('fix')}"
                          + (f"\nRe-raises: {f['reraises']}" if f.get("reraises") else ""))
        # A Claude builder's fix prompt is as it was; a Codex builder is reminded of
        # its tool rules, which differ from what its own instructions assume.
        # A Claude builder keeps its first turn's tool rules in its session, but the one
        # it was seen breaking is repeated, for a fix turn after context compaction
        # (code review R54-2), as the brief is.
        rules = (render("fix-tools-claude") if builder.provider != limits.CODEX else
                 "The rules for your tools are as before:\n" + self._tool_rules(builder)
                 + "\n")
        prompt = render("fix", round=round_no, findings="\n\n".join(blocks),
                        tool_rules=rules, brief=self.brief_text(),
                        plan=self.approved_plan())
        self._inject(step, builder.provider)
        turn = await self._builder_turn(step, builder, self._prompt(step, prompt))
        self._after_builder(step, turn)
        actions = sr.parse_builder_reply(turn.final_text, open_labels)
        self.ledger.apply_actions(actions)
        self.write_packet()
        self.complete(step)
        stop = sr.decide(self.ledger)
        if stop is not None:
            self.end(*stop)

    # ------------------------------------------------------------- reviewer

    def diff(self, category_a=None):
        start = self.state["start"]
        if category_a is None:
            category_a = self.deps.category_a(self.root)
        return worktree.review_diff(self.root, self.state["edit_paths"],
                                    start["public_head"], start["personal_head"],
                                    self.state["git_dir"], category_a=category_a)

    def _review_once(self, reviewer, prompt):
        """One review. If Codex refuses the schema's title pattern, it comes out and
        the script's own title check is the only one (plan 10.4 chunk (c) check 3). A
        Claude reviewer is never sent the pattern: whether Claude accepts a lookahead
        there is not measured, and the script's check holds either way. Since A5 the
        rule is ``call_reviewer``, shared with the plan review and the measurement."""
        return call_reviewer(reviewer, prompt, review_schema, self.state, self.save)

    def review(self, round_no):
        step = f"review-R{round_no}"
        edit_paths = self.state["edit_paths"]
        start_snapshot = self.state["start"]["snapshot"]
        # The checks run first; the diff and the archive are then taken together from
        # the state the checks left, so what is reviewed and what is recorded are one
        # state (review finding R4-2). What the checks themselves wrote, such as a
        # verifier's own LOG.md entry, is taken as an exact diff of the contents either
        # side of them, so the reviewer is told which lines are the orchestrator's,
        # never which whole files (R5-2): a file the builder also edited keeps the
        # builder's lines as the builder's.
        category_a = self.deps.category_a(self.root)
        before_checks = worktree.contents(self.root, edit_paths, category_a)
        directories = worktree.changed_dirs(worktree.changed(
            start_snapshot, _hashes(before_checks)))
        # Builder-written code runs only in the container, over a clean copy; the
        # host checks run from the frozen folder's trusted copies (plan 7.2). A Docker
        # or copy failure raises, and the run ends error.
        mechanical, mechanical_text = self.deps.run_checks(
            self.root, edit_paths, directories, self.state["acceptance"],
            python=self.python, run_id=self.state["run_id"],
            frozen_dir=self.state["frozen_dir"],
            public_head=self.state["start"]["public_head"],
            # approval.json is the one source of the image tag from approval on (plan
            # 10.3 step 6); a missing one raises, and the run ends error.
            image=self.approved()["image_tag"],
            round_dir=self.run_dir / "rounds" / f"R{round_no}")
        category_a = self.deps.category_a(self.root)
        after_checks = worktree.contents(self.root, edit_paths, category_a)
        written = worktree.delta(before_checks, after_checks,
                                 f"the round {round_no} checks")
        diff = self.diff(category_a)
        folder = worktree.record_round(self.run_dir, round_no, self.root, edit_paths,
                                       diff, category_a=category_a)
        if written:
            (folder / "check-writes.patch").write_text(written, encoding="utf-8",
                                                       newline="\n")
            name = (folder / "check-writes.patch").relative_to(self.run_dir).as_posix()
            names = self.state.setdefault("check_writes", [])
            if name not in names:  # a resumed round writes its record again
                names.append(name)
        changed_files = worktree.changed(start_snapshot, _hashes(after_checks))
        check_written = "".join(
            (self.run_dir / name).read_text(encoding="utf-8")
            for name in self.state.get("check_writes", []))
        prior = "\n".join(
            f"- {f['label']} ({f['source']}) {f.get('title')}: builder action "
            f"{f.get('action') or 'none yet'}"
            for f in self.ledger.current()) or "None."
        reviewer = self.deps.make_reviewer(self.settings, self.root, self.claude_usage,
                                           self.state["frozen_dir"])
        values = dict(round=round_no, brief=self.brief_text(), plan=self.approved_plan(),
                      mechanical=mechanical_text or "None.", prior=prior,
                      diff=self._shown_diff(diff, folder),
                      changed_files="\n".join(f"- {path}" for path in changed_files)
                      or "None.",
                      check_written=check_written or "None.",
                      reviewer_tools=reviewer_tools(reviewer.provider))

        def failed():
            # What a reviewer was refused before its round failed still goes in the
            # report.
            self._take_refusals(step, getattr(reviewer, "refusals", None))
            self._record_review_callbacks(step, getattr(reviewer, "callback_record",
                                                        None))

        def called(record):
            self._take_refusals(step, record.refusals)
            self._record_review_callbacks(step, getattr(record, "callbacks", None))
            self._record_model(reviewer.provider, record.model)
            # A Codex reviewer's launch readings (plan 7.6 item 4, live check 4b).
            launch = getattr(record, "launch", None)
            if launch is not None:
                self.state.setdefault("live", {}).setdefault(
                    "codex_reviewer_launches", []).append({"step": step, **launch})

        # The shared step (plan 10.8): render, call, coverage check and parse.
        record, findings = review_step(
            reviewer, values, ledger=self.ledger, state=self.state, save=self.save,
            changed_files=changed_files,
            before_call=lambda: self._inject(step, reviewer.provider),
            after_call=called, on_failure=failed)
        new = self.ledger.add_round(round_no, mechanical, findings)
        self._accept_declines(round_no, new)
        self.state.setdefault("steps", []).append(
            {"step": step, "role": "reviewer", "provider": reviewer.provider,
             "model": reviewer.model, "tokens": record.tokens,
             **({"usage_probe": self._probe_for_step} if self._probe_for_step else {}),
             "uncached_tokens": providers.uncached_tokens(reviewer.provider, record.usage),
             "usage": record.usage, "wall_seconds": record.wall_seconds,
             "thread_id": record.thread_id, "summary": record.reply.get("summary"),
             "angles": record.angles, "mechanical": mechanical_text})
        _write_json(self.run_dir / "transcripts" / f"{step}.json", record.raw)
        # The round's acceptance exits, carried forward for the final intent check,
        # which uses the last clean round's and never runs them again (plan 10.6).
        self.state.setdefault("acceptance_exits", {})[f"R{round_no}"] = \
            acceptance_exits(mechanical_text)
        self.write_packet()
        stop = sr.decide(self.ledger)
        clean_round = stop is None and not new
        if clean_round:
            still_open = [f["label"] for f in self.ledger.findings.values()
                          if not packet_mod.is_addressed(f)]
            if still_open:  # cannot happen by the rules above; never go on clean on it
                raise RuntimeError("no new findings, yet findings are still open: "
                                   + ", ".join(still_open))
            # No reviewer or mechanical finding open: the run goes on to the final
            # intent check rather than ending (plan 10.5 and 10.6), at the cap too.
            self.state.setdefault("intent", {}).update(
                final_round=round_no,
                diff=_record_path(self, f"rounds/R{round_no}/diff.patch"))
        if not clean_round and stop is None:
            # The cap counts the build's own rounds, not the label number, which carries
            # on from the planning half (plan 10.3 step 4, section 11 item 5).
            cap = self.state["round_cap"]
            stop = sr.after_review(round_no - self.label_offset(), cap, new)
            if stop is not None and self.label_offset():
                stop[1]["label"] = f"R{round_no}"
        if stop is not None and stop[0] in INFO_ENDS:
            # Plan 10.6: the stop reason is decided here and kept, the information
            # check runs as the next step, and the run then ends with this reason. It
            # is saved with the round, so the decision is never held only in memory.
            self.state.setdefault("intent", {})["info_pending"] = {
                "round": round_no, "reason": stop[0], "evidence": stop[1]}
        self.complete(step)
        if stop is not None and stop[0] not in INFO_ENDS:
            self.end(*stop)

    def _shown_diff(self, diff, folder):
        """The diff for the reviewer's prompt: whole, or, when it is larger than the
        prompt can hold, where to read it in parts. Never a cut-down diff (review
        finding R4-1, the user's choice of a split review with a coverage check)."""
        if not diff:
            return "(empty)"
        if len(diff) <= DIFF_LIMIT:
            return diff
        saved = (folder / "diff.patch").relative_to(self.root).as_posix()
        return (f"(The diff is {len(diff):,} characters, too large for this prompt. It "
                f"is saved whole at `{saved}`: read it there, in parts, and also read "
                "each changed file listed below. Every one of them must be in your "
                "files_reviewed list.)")

    def _covered(self, reply, changed_files):
        """Check the reviewer listed every changed file in ``files_reviewed`` (R4-1);
        since A5 the module's ``covered``, which the shared review step calls."""
        return covered(reply, changed_files)

    def _accept_declines(self, round_no, new):
        """A finding the builder declined on its merits that this round's reviewer did
        not raise again is accepted: the reviewer has let the decline stand (the user's
        choice for R1-1, 2026-09-30). One it did raise again ends the run
        ``disagreement`` through the rules instead."""
        raised = {f["reraises"] for f in new if f.get("reraises")}
        for f in self.ledger.findings.values():
            if (f.get("action") == sr.DECLINED_MERITS and f["round"] < round_no
                    and not f.get("decline_accepted") and f["label"] not in raised):
                f["decline_accepted"] = round_no

    # ------------------------------------------------------ the final intent check

    def run_written_paths(self):
        """The files the run writes itself, which are never changed paths (plan 10.6):
        its own record folder (and the folder of run records), the workflow's LOG.md and
        the item's review packet, each project-relative where it is in the project."""
        root = self.root.resolve()
        found = []
        for path in (self.run_dir.parent, Path(self.log_path),
                     packet_mod.packet_path(self.root, self.state["item"])):
            try:
                found.append(Path(path).resolve().relative_to(root).as_posix())
            except ValueError:  # outside the project: in no selection anyway
                pass
        return found

    def _start_trees(self):
        start = self.state.get("start") or {}
        return self.deps.tree_paths(self.root, start.get("public_head"),
                                    start.get("personal_head"), self.state.get("git_dir"))

    def intent_final(self):
        """The final intent check (plan 10.6), after a clean review round. In order:
        the start snapshot, the run's current ``brief.md``, the selection hashed again
        with the running trusted copy's code, the changed paths, the mechanical check
        against that brief's edit paths and Out of scope items (existence from the
        snapshot), the diff saved under ``runs/<run-id>/intent/``, then the session and
        its reply. Any failure in either layer ends the run ``intent-failed`` naming each
        cause; otherwise it ends ``clean``. A snapshot, a session or a reply that cannot
        be used raises, and the run ends ``error``, resumable at this step. Nothing is
        imported from the live tree and no acceptance check is run."""
        step = INTENT_FINAL
        intent = self.state.setdefault("intent", {})
        round_no = intent.get("final_round")
        mechanical, result, causes, reply = self._intent_check(
            step, round_no, diff_name="intent/final-diff.patch",
            reply_name="intent/final-reply.txt", transcript=step,
            standing=FINAL_STANDING, mechanical_key="final_mechanical")
        intent["final"] = {"at": _now_text(), "mechanical": mechanical, "model": result,
                           "cannot_tell": [entry["line"] for entry in result["lines"]
                                           if entry["status"] == sr.CANNOT_TELL],
                           "causes": causes, "reply": reply}
        self.complete(step)
        if causes:
            self.end(sr.INTENT_FAILED, {"step": step, "causes": causes})
        else:
            self.end(sr.CLEAN, {"step": step, "round": round_no,
                                "cannot_tell": len(intent["final"]["cannot_tell"])})

    def intent_info(self):
        """The final intent check run as information at a ``reopened`` or
        ``max-rounds`` end (plan 10.6): the same two layers and session as
        ``intent_final``, after the stop reason was decided and kept as
        ``intent.info_pending``. The acceptance results are the last review round's,
        which had findings. Its result is added to ``intent.info``, one entry per such
        end, kept apart from ``intent.final``; it never ends the run, which ``take``
        ends with the kept stop reason. The step is not recorded as completed, so a
        resumed ``max-rounds`` run carries on from its last review round. Anything that
        stops the check is noted by ``_info_not_run`` instead."""
        intent = self.state.setdefault("intent", {})
        pending = intent["info_pending"]
        round_no = pending["round"]
        mechanical, result, causes, reply = self._intent_check(
            INTENT_INFO, round_no, diff_name=f"intent/info-R{round_no}-diff.patch",
            reply_name=f"intent/info-R{round_no}-reply.txt", transcript=f"{INTENT_INFO}-R{round_no}", standing=INFO_STANDING)
        intent.setdefault("info", []).append(
            {"at": _now_text(), "round": round_no, "stop_reason": pending["reason"],
             "acceptance_round": f"R{round_no}", "mechanical": mechanical,
             "model": result,
             "cannot_tell": [entry["line"] for entry in result["lines"]
                             if entry["status"] == sr.CANNOT_TELL],
             "causes": causes, "reply": reply})
        self.save()

    def _info_not_run(self, reason, evidence):
        """Record why the information check gave no result (a usage limit, an error, a
        refused reply), as an ``intent.info`` entry with ``not_run``. The stop reason
        already decided is not touched."""
        intent = self.state.setdefault("intent", {})
        pending = intent.get("info_pending") or {}
        intent.setdefault("info", []).append(
            {"at": _now_text(), "round": pending.get("round"),
             "stop_reason": pending.get("reason"), "not_run": reason,
             "detail": evidence})

    def _intent_check(self, step, round_no, *, diff_name, reply_name, transcript,
                      standing, mechanical_key=None):
        """The two layers both final-diff checks share (plan 10.6): the mechanical
        check against the run's current brief, the diff saved at ``diff_name`` in the
        run record, the fresh checker session, its transcript kept as
        ``transcripts/<transcript>.json`` whatever the reply holds, and the reply
        parsed. ``round_no`` names the review round whose acceptance exits are used;
        ``standing`` is the prompt's sentence on where the change stands. The prompt
        also carries the builder's last reply (D5, ``builder_reply``), saved whole at
        ``reply_name`` and pointed to when too long for the prompt. Returns
        ``(mechanical, result, causes, reply)``, ``reply`` saying which reply was given;
        a snapshot, a session or a reply that cannot be used raises.
        ``mechanical_key``, when given, keeps the mechanical result in
        ``state["intent"]`` before the session starts."""
        intent = self.state.setdefault("intent", {})
        snapshot = runrecord.read_start_snapshot(self.run_dir)
        text = self.brief_text()
        edit_paths = brief_mod.brief_edit_paths(text)
        lines = brief_mod.intent_lines(text)
        acceptance = brief_mod.brief_acceptance(text)
        category_a = self.deps.category_a(self.root)
        after = worktree.file_hashes(self.root, category_a)
        changes = worktree.changed_paths(snapshot["files"], after, self.root,
                                         self.run_written_paths())
        checked, unchecked = out_of_scope_paths(brief_mod.out_of_scope_items(text),
                                                snapshot["existence"],
                                                self._start_trees())
        changed = [entry["path"] for entry in changes["changed"]]
        problems = path_problems(changed, edit_paths, checked)
        results = (self.state.get("acceptance_exits") or {}).get(f"R{round_no}")
        failed_checks = acceptance_failures(acceptance, results)
        diff = self.diff(category_a)
        saved = self.run_dir / diff_name
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_text(diff, encoding="utf-8", newline="\n")
        mechanical = {"changed": changes["changed"], "information": changes["information"],
                      "outside_edit_paths": [p["path"] for p in problems
                                             if "outside the edit paths" in p["reasons"]],
                      "path_problems": problems, "acceptance": failed_checks,
                      "out_of_scope_checked": checked, "not_checked": unchecked}
        if mechanical_key:
            intent[mechanical_key] = mechanical
        reply, reply_text = builder_reply(self.state, self.run_dir)
        if len(reply_text) > REPLY_LIMIT:
            (self.run_dir / reply_name).write_text(reply_text, encoding="utf-8",
                                                   newline="\n")
            reply["saved"] = _record_path(self, reply_name)
        checker = self.deps.make_intent_checker(self.settings, self.root, self.claude_usage,
                                                self.state["frozen_dir"])
        prompt = render("intent-final", brief=text, lines=numbered_lines(lines),
                        changed_files="\n".join(f"- {path}" for path in changed)
                        or "None.",
                        diff=shown_diff(diff, _record_path(self, diff_name)),
                        checker_tools=reviewer_tools(checker.provider),
                        standing=standing, reply_note=reply_note(reply),
                        builder_reply=shown_reply(reply_text, reply["saved"]))
        self._inject(step, checker.provider)
        try:
            record = checker.review(prompt, sr.intent_schema(final=True))
        except Exception:
            self._take_refusals(step, getattr(checker, "refusals", None))
            self._record_review_callbacks(step, getattr(checker, "callback_record", None),
                                          INTENT_CALLBACKS)
            raise
        # The transcript is kept whatever the reply holds, a refused one included (the
        # builder's choice), before the reply is parsed.
        _write_json(self.run_dir / "transcripts" / f"{transcript}.json",
                    {"reply": record.reply, "raw": record.raw})
        self._take_refusals(step, record.refusals)
        self._record_review_callbacks(step, getattr(record, "callbacks", None),
                                      INTENT_CALLBACKS)
        self._record_model(checker.provider, record.model)
        # A Codex checker's launch readings, under the key the first check's also use.
        launch = getattr(record, "launch", None)
        if launch is not None:
            self.state.setdefault("live", {}).setdefault(
                "codex_intent_checker_launches", []).append({"step": step, **launch})
        self.state.setdefault("steps", []).append(
            {"step": step, "role": "intent_checker", "provider": checker.provider,
             "model": getattr(checker, "model", None), "tokens": record.tokens,
             **({"usage_probe": self._probe_for_step} if self._probe_for_step else {}),
             "uncached_tokens": providers.uncached_tokens(checker.provider, record.usage),
             "usage": record.usage, "wall_seconds": record.wall_seconds,
             "thread_id": record.thread_id})
        result = sr.parse_intent_reply(record.reply, [line["text"] for line in lines],
                                       changed_files=changed)
        return mechanical, result, intent_causes(mechanical, result, lines), reply

    # ---------------------------------------------------------------- ending

    def write_packet(self):
        packet_mod.write(self.root, self.state["item"], self.state["run_id"], self.ledger)

    def end(self, reason, evidence=None):
        sr.record_stop(self.state, reason, evidence)
        # The Docker stop and the removals run even when a write before them fails, so
        # a run never leaves Docker running for a record it could not write; the
        # write's own error is raised afterwards (code review R30-2).
        try:
            self.save()
            # Before approval the run writes nothing in the project (plan 10.3 step 6):
            # a run stopped in its planning half keeps its plan-review findings in its
            # record, and its packet in memory/ is never written.
            if self.ledger.findings and not before_approval(self.state):
                self.write_packet()
            write_report(self)
        finally:
            self._after_end(reason)
        action = "failed" if reason == sr.ERROR else "completed"
        _log(action, f"Run {self.state['run_id']} ended {reason} after step "
                     f"{self.state['step']}.", self.log_path)

    def _keep_fire_log(self):
        """Copy the run's rule-hook fire log (plan 7.6 item 3), which the trusted rule
        hooks write outside the project, into the run record as ``fire-log.jsonl``,
        every line re-escaped to ASCII like every run-record file; a line that is not
        JSON is kept as a JSON string. Best effort, at every end: a failure is recorded
        in ``cleanup`` and the run's end goes on."""
        source = codex_rules.fire_log_path(self.state["run_id"])
        try:
            if not source.is_file():
                return
            lines = []
            for raw in source.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    value = json.loads(raw)
                except ValueError:
                    value = raw
                lines.append(json.dumps(value))
            (self.run_dir / codex_rules.FIRE_LOG_NAME).write_text(
                "".join(line + "\n" for line in lines), encoding="utf-8", newline="\n")
        except Exception as exc:  # noqa: BLE001 - the run's end goes on
            self.state.setdefault("cleanup", []).append(
                {"what": "the rule-hook fire log, copied into the run record",
                 "removed": False, "error": f"{type(exc).__name__}: {exc}"})

    def _after_end(self, reason):
        """Plan 7.3, after the report is written. If this run (or its resume) started
        Docker, stop it; a stop that fails is written into the report and the stop
        reason stands. At a stop reason a resume cannot continue, remove the run's
        frozen folder, its clean copies and its start snapshot, which a resume would
        need otherwise; a removal that fails is written into the report too. The
        snapshot's results are already in ``state.json`` and the report (plan 10.6).
        The report is written again
        afterwards, so it records what happened here. Nothing here raises: the run
        has already ended and reported."""
        self._keep_fire_log()
        docker = self.state.setdefault("docker", {"started_by_run": False, "events": []})
        if docker.get("started_by_run"):
            try:
                self.deps.stop_docker()
                docker["started_by_run"] = False
                docker.setdefault("events", []).append(
                    _docker_event("end", "Docker, started by this run, was stopped"))
            except Exception as exc:  # noqa: BLE001 - the stop reason stands
                docker.setdefault("events", []).append(
                    _docker_event("end", f"Docker, started by this run, could not be "
                                         f"stopped: {exc}"))
        if reason not in sr.RESUMABLE:
            cleanup = self.state.setdefault("cleanup", [])
            for what, action in (
                    ("the frozen folder", lambda: self.deps.remove_frozen(
                        self.state["frozen_dir"]) if self.state.get("frozen_dir") else None),
                    ("the clean copies", lambda: self.deps.remove_copies(
                        self.state["run_id"])),
                    ("the start snapshot", lambda: (
                        self.run_dir / runrecord.START_SNAPSHOT_FILE).unlink(
                            missing_ok=True)),
                    ("the rule-hook fire log", lambda: shutil.rmtree(
                        codex_rules.fire_log_path(self.state["run_id"]).parent)
                        if codex_rules.fire_log_path(self.state["run_id"]).parent.exists()
                        else None)):
                try:
                    action()
                    cleanup.append({"what": what, "removed": True})
                except Exception as exc:  # noqa: BLE001
                    cleanup.append({"what": what, "removed": False,
                                    "error": f"{type(exc).__name__}: {exc}"})
        try:
            self.save()
            write_report(self)
        except Exception as exc:  # noqa: BLE001 - the run has already ended and reported
            print(f"Run {self.state['run_id']}: the record of its end could not be "
                  f"updated: {type(exc).__name__}: {exc}", file=sys.stderr)


# ------------------------------------------------------------------------ report


def _started(state):
    """A run's start as a comparable number: ``started_ns`` (nanoseconds, recorded by
    ``start``) where the record has it, else ``created`` to the second."""
    if isinstance(state.get("started_ns"), int):
        return state["started_ns"]
    try:
        return int(datetime.fromisoformat(state.get("created", "")).timestamp()) \
            * 1_000_000_000
    except (TypeError, ValueError):
        return None


def _uncached(step):
    """A step's tokens without cache reads, the one figure the price alarm compares
    (plan 10.10 item 6), or None where the step cannot stand in the comparison.

    A recorded ``uncached_tokens`` is used as it is. A step with none has it computed
    from its recorded usage by its provider's rule (``providers.uncached_tokens``) and
    is left out where that usage lacks the counts. A Codex builder step with none is
    always left out: its usage is the thread's running total, not the step's share
    (finding R9-1 for ``tokens``). A step that names no provider is left out."""
    if step.get("provider") is None:
        return None
    value = step.get("uncached_tokens")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if step.get("provider") == limits.CODEX and step.get("role") == "builder":
        return None
    return providers.uncached_tokens(step.get("provider"), step.get("usage"))


def _earlier_steps(run):
    """Uncached token counts (``_uncached``) by provider and role from every other run
    that started strictly before this one (the chunk (d) short plan, 11.3: like is
    compared with like).

    Compared by the recorded start time in nanoseconds, not the run ID or the start
    second: two runs started in the same second differ only in the ID's random suffix,
    which says nothing about order (review finding R2-6). A run whose start equals
    this one's, which only a record without ``started_ns`` can give, is left out
    rather than guessed at.
    """
    by_role = {}
    ours = _started(run.state)
    for other in sorted(run.run_dir.parent.glob("*/state.json")):
        if other.parent.name == run.state["run_id"]:
            continue
        try:
            data = json.loads(other.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        theirs = _started(data)
        if ours is None or theirs is None or theirs >= ours:
            continue
        for step in data.get("steps", []):
            value = _uncached(step)
            if value is not None:
                by_role.setdefault((step["provider"], step.get("role")),
                                   []).append(value)
    return by_role


def price_alarm(run):
    """Plan 10.10 item 6: every step using more than twice the median for the same
    provider in the same role across earlier runs, compared on tokens without cache
    reads (``_uncached``) and nothing else. ``tokens`` is carried into each flag for the
    report, never compared."""
    earlier = _earlier_steps(run)
    flags = []
    for step in run.state.get("steps", []):
        history = earlier.get((step.get("provider"), step.get("role")))
        value = _uncached(step)
        if history and value is not None:
            median = statistics.median(history)
            if median and value > 2 * median:
                flags.append({"step": step["step"], "role": step["role"],
                              "provider": step.get("provider"),
                              "tokens": step.get("tokens"), "uncached_tokens": value,
                              "median": median})
    return flags


def render_plan(plan):
    """A planner's plan, or the merged plan, as markdown: for ``plan-report.md`` and for
    the approved plan in the build's prompts."""
    lines = [plan.get("summary", ""), "", f"Confidence: {plan.get('confidence')}.", ""]
    for number, step in enumerate(plan.get("steps", []), 1):
        lines.append(f"{number}. {step.get('action')}")
        lines.append("   - Files: " + (", ".join(f"`{f}`" for f in step.get("files", []))
                                       or "none named"))
        lines.append(f"   - Verification: {step.get('verification')}")
    for title, key in (("Risks", "risks"), ("Assumptions", "assumptions"),
                       ("Open questions", "open_questions")):
        if key in plan:
            lines += ["", f"{title}:", ""]
            lines += [f"- {item}" for item in plan[key]] or ["- None."]
    return "\n".join(lines)


def identity_lines(refusal):
    """The report's first lines for an identity refusal (plan 10.3 step 3): for each
    refused plan its label and provider, then each match's rule, matched text, field
    and line number."""
    lines = []
    for plan in refusal.get("plans", []):
        lines.append(f"**Identity check refused {plan.get('label')} "
                     f"({plan.get('provider')}):** the plan was not scrubbed, the "
                     "synthesiser never saw it, and the raw plan is kept in "
                     f"`{plan.get('transcript')}`.")
        for match in plan.get("matches", []):
            text = " ".join(str(match.get("text")).split()).replace("`", "'")
            lines.append(f"- rule {match.get('rule')}: `{text}` in "
                         f"{match.get('field')}, line {match.get('line')}")
    return lines


def _record_path(run, name):
    """A file of the run record, project-relative where the record is in the project."""
    path = run.run_dir / name
    try:
        return path.resolve().relative_to(run.root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def render_record_packet(run):
    """The run's ledger rendered to ``runs/<run-id>/plan-review/packet.md``, the one
    packet before approval (plan 10.3 step 6, R20-1), in the review packet's layout.
    Written inside the run record only; with no finding yet both sections say None."""
    path = run.run_dir / "plan-review" / "packet.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(packet_mod.render(run.state["item"], run.state["run_id"], run.ledger,
                                      header_note="Plan-review findings, kept in the "
                                      "run record until approval writes the item's "
                                      "packet."),
                    encoding="utf-8", newline="\n")
    return path


PAUSE_READ = {sr.AWAITING_PLAN_APPROVAL: "plan-report.md", sr.AWAITING_USER: "questions.md"}


def _one_line(text, limit=600):
    return packet_mod.clean(text, limit)


def not_checked_line(reason, run_id):
    """The opening line of a report whose run ended without the final intent check
    (plan 10.6, "A run that ends without the final check"), with the next step: the
    check by hand before the work is committed, or a resume or a new run that reaches
    the check. None at ``clean`` and ``intent-failed``, where the check ran."""
    if reason in (sr.CLEAN, sr.INTENT_FAILED):
        return None
    again = (f"resume the run ({STARTER} --resume {run_id}) or start a new run"
             if reason in sr.RESUMABLE else "start a new run")
    return (f"Not checked for intent: the run ended `{reason}` before the final intent "
            "check. Before the work is committed, check it against the brief by hand, "
            f"as \"Finishing by hand\" (plan 10.5) gives it, or {again} that reaches "
            "the check.")


def info_report_lines(entry):
    """One information check's section in ``report.md`` (plan 10.6): headed with the
    stop reason it ran at, saying the stop reason stands and whose acceptance results
    it used, then both layers as the final check's section gives them; or, when it gave
    no result, what stopped it."""
    reason = entry.get("stop_reason")
    lines = [f"## Intent check at a `{reason}` end (information; the stop reason "
             "stands)", "", f"After review round R{entry.get('round')}."]
    if entry.get("not_run"):
        detail = json.dumps(entry.get("detail"), ensure_ascii=False)[:800]
        return lines + ["", f"**Not run:** `{entry['not_run']}` at the step: "
                        f"{_one_line(detail)}. The stop reason stands.", ""]
    causes = entry.get("causes") or []
    lines += ["", (f"**Result (information only):** {len(causes)} cause(s) found."
                   if causes else "**Result (information only):** no cause found."),
              "", f"Acceptance results: those of review round {entry.get('acceptance_round')}, "
              "the last round, which had findings; they were not run again.", ""]
    return lines + intent_report_lines(entry, final=True, heading=False) + [""]


def intent_report_lines(result, final=True, heading=True):
    """An intent check's section in ``report.md`` (``final``) or ``plan-report.md``:
    both layers, every failure, every ``cannot tell``, every changed path outside the
    edit paths and every append-only LOG.md line as information (the final check), and
    every Out of scope item not checked by the script. Text from a session goes through
    the packet's ``clean``. ``heading`` False leaves out the heading and the result
    line, for the information check, whose section gives its own."""
    mechanical, model = result.get("mechanical") or {}, result.get("model") or {}
    lines = ["## Intent check" + (" (final)" if final else ""), ""] if heading else []
    causes = result.get("causes") or []
    if final and heading:
        lines += [("**Result:** failed, " + str(len(causes)) + " cause(s).") if causes
                  else "**Result:** passed.", ""]
    lines += ["Mechanical layer:", ""]
    problems = mechanical.get("path_problems") or []
    lines += [f"- `{p['path']}`: {'; '.join(p['reasons'])}" for p in problems]
    lines += [f"- acceptance check `{a['command']}`: {a['problem']}"
              for a in mechanical.get("acceptance") or []]
    if not problems and not mechanical.get("acceptance"):
        lines.append("- No path or acceptance failure.")
    if final:
        outside = mechanical.get("outside_edit_paths") or []
        lines += ["", "Changed paths outside the edit paths: "
                  + (", ".join(f"`{p}`" for p in outside) or "none") + "."]
        info = mechanical.get("information") or []
        lines += [f"- information: `{i['path']}`: {i['what']}" for i in info]
    for item in mechanical.get("not_checked") or []:
        lines.append(f"- `{_one_line(item.get('path'), 200)}` (Out of scope, line "
                     f"{item.get('line')}): not checked by the script: no such path")
    lines += ["", "Model layer:", ""]
    lines += [f"- {entry.get('status')}: {_one_line(entry.get('line'), 300)} | Evidence: "
              f"{_one_line(entry.get('evidence'))}" for entry in model.get("lines", [])]
    for title, key in (("Changes the brief did not ask for", "unasked_changes"),
                       ("Brief items not delivered", "undelivered")):
        lines += ["", f"{title}:", ""]
        lines += [f"- {_one_line(i.get('item'), 300)} | Evidence: "
                  f"{_one_line(i.get('evidence'))}" for i in model.get(key, [])] \
            or ["- None."]
    cannot = result.get("cannot_tell") or []
    lines += ["", "Cannot tell (not a failure): "
              + (str(len(cannot)) + " line(s), each listed above." if cannot else "none.")]
    if final and result.get("reply"):
        lines += ["", f"Builder's reply given to the checker: {reply_note(result['reply'])}."]
    if final and causes:
        lines += ["", "Causes:", ""] + [f"- {_one_line(c)}" for c in causes]
    return lines


def write_report(run):
    """``report.md`` and ``report.json``, written at every end and at every pause, so a
    run resumed after a stop and then paused never shows the old stop as its state (the
    A3 proof run, run 2). A paused run's report names the pause, what to read and how
    to continue, with its earlier stops listed after."""
    state = run.state
    if before_approval(state):
        # The report names the run record's packet before approval, so it is written
        # first: a planning stop before any plan review (a planner's usage limit, an
        # identity refusal, a synthesis error) still names a file that exists (code
        # review R3-1).
        render_record_packet(run)
    paused = state.get("status") == sr.PAUSED
    # A failed approval leaves the run paused for approval, but --approve and --amend
    # refuse it from then on (code review R54-1), so the report says so instead.
    failure = state.get("approval_failure") if paused else None
    last = None if paused else state["stop_reasons"][-1]
    evidence = {} if paused else last.get("evidence") or {}
    findings = list(run.ledger.findings.values())
    if failure:
        advice = (f"End it with {STARTER} --stop {state['run_id']} and start a new run: "
                  "an earlier approval failed, so it cannot be approved or amended.")
    elif paused:
        advice = pause_commands(state["run_id"], state.get("pause"))
    else:
        advice = recommendation(last["reason"], state["run_id"],
                                paid=bool(evidence.get("paid_usage")))
    report = {
        "run_id": state["run_id"], "item": state["item"],
        "status": state.get("status"), "pause": state.get("pause"),
        "approval_failure": failure,
        "stop_reason": None if paused else last["reason"],
        "evidence": evidence,
        "recommendation": advice,
        "stop_reasons": state["stop_reasons"], "last_step": state["step"],
        "rounds": state.get("rounds", []),
        "open": [f["label"] for f in findings if not packet_mod.is_addressed(f)],
        "addressed": [f["label"] for f in findings if packet_mod.is_addressed(f)],
        "readings": state.get("readings", []), "steps": state.get("steps", []),
        "paid_usage": state.get("paid_usage", []),
        "max_turns_builder": state.get("max_turns_builder"),
        "claude_last_reading": state.get("claude_last_reading"),
        "refusals": state.get("refusals", []), "live": state.get("live", {}),
        "turn_checks": state.get("turn_checks", []),
        "inject": state.get("inject"), "price_alarm": price_alarm(run),
        "usage_source": {"codex": (state.get("usage_source") or {}).get("codex",
                                                                         "not read"),
                         **({"codex_reason": state["usage_source"].get("codex_reason"),
                             "codex_raw": state["usage_source"].get("codex_raw")}
                            if (state.get("usage_source") or {}).get("codex")
                            == limits.UNAVAILABLE else {})},
        # Before approval the findings are only in the run record (plan 10.3 step 6):
        # the report points to the rendered plan-review packet there, since the item's
        # packet in memory/ is first written at approval (code review R2-1).
        "packet": (_record_path(run, "plan-review/packet.md") if before_approval(state)
                   else packet_mod.packet_path(".", state["item"]).as_posix()),
        "image": state.get("image"), "docker": state.get("docker"),
        "cleanup": state.get("cleanup", []),
        # The final intent check (plan 10.6), kept apart from the reviewer findings.
        "intent": (state.get("intent") or {}).get("final"),
        # The information checks at a reopened or max-rounds end, one per such end.
        "intent_info": (state.get("intent") or {}).get("info") or [],
    }
    unchecked = None if paused else not_checked_line(last["reason"], state["run_id"])
    report["intent_not_checked"] = (None if unchecked is None else
                                    {"stop_reason": last["reason"], "line": unchecked})
    if state.get("identity_refusal"):
        # Plan 10.3 step 3: a planner's plan refused for naming its provider.
        report["identity_refusal"] = state["identity_refusal"]
    _write_json(run.run_dir / "report.json", report)
    lines = [f"# Run {state['run_id']}", ""]
    if report.get("identity_refusal"):
        # The same facts as report.json's, on the report's first lines.
        lines += identity_lines(report["identity_refusal"]) + [""]
    if report["usage_source"]["codex"] == limits.UNAVAILABLE:
        # Plan 10.10 item 1: a negative result goes on the report's first lines.
        lines += ["Codex usage not reported: "
                  + " ".join(str(report["usage_source"].get("codex_reason")).split())
                  + ". The ceiling was not applied to Codex for this run.", ""]
    if failure:
        lines += [f"**Status:** paused, `{state.get('pause')}`, but an earlier approval "
                  f"failed at {' '.join(str(failure.get('reason')).split())}.", "",
                  f"**Recommended:** {report['recommendation']}", ""]
    elif paused:
        read = PAUSE_READ.get(state.get("pause"))
        lines += [f"**Status:** paused, `{state.get('pause')}`"
                  + (f": read `{_record_path(run, read)}`." if read else "."), "",
                  f"**Recommended:** {report['recommendation']}", ""]
    if paused:
        if state["stop_reasons"]:
            lines += ["**Earlier stops, each since resumed:** "
                      + ", ".join(f"`{s['reason']}` at {s['at']}"
                                  for s in state["stop_reasons"]) + ".", ""]
    else:
        lines += [f"**Stop reason:** `{last['reason']}`", "",
                  f"**Recommended:** {report['recommendation']}", ""]
        if unchecked:
            lines += [unchecked, ""]
        if last["reason"] == sr.USAGE_LIMIT:
            resets = evidence.get("resets_at")
            lines += [f"**Provider:** {evidence.get('provider')}. "
                      f"{evidence.get('detail')}", "",
                      f"**Reset time:** {resets if resets is not None else 'not reported'}"
                      + ("" if resets is not None else "; --wait does nothing, so check "
                         "the allowance has reset and resume by hand."), ""]
        elif evidence:
            lines += ["**Evidence:** `" + json.dumps(evidence, ensure_ascii=False)[:1500]
                      .replace("`", "'") + "`", ""]
    lines += [f"**Findings:** {len(report['open'])} open, {len(report['addressed'])} "
              f"addressed, in `{report['packet']}`.", ""]
    if report["max_turns_builder"]:
        given = report["max_turns_builder"]
        lines += [f"**Builder turn limit:** {given['value']}, given with "
                  f"`{given['command']}` at {given['at']}.", ""]
    if report["intent"]:
        lines += intent_report_lines(report["intent"]) + [""]
    for entry in report["intent_info"]:
        lines += info_report_lines(entry)
    lines += ["## Steps", ""]
    for step in report["steps"]:
        lines.append(f"- {step['step']} ({step['role']}, {step['provider']}, "
                     f"{step.get('model')}): {step.get('tokens')} tokens, "
                     f"{step.get('wall_seconds')} s"
                     + (f"; usage_probe {step['usage_probe'].get('tokens')} tokens"
                        if step.get("usage_probe") else ""))
    lines += ["", "## Paid usage permissions", ""]
    lines += [f"- {p['step']} at {p['at']}: {p['codex']}; {p['claude']}"
              for p in report["paid_usage"]] or ["None."]
    lines += ["", "## Usage readings", ""]
    lines += [f"- before {r['step']}: {r['codex']}; {r['claude']}"
              + (f"; usage_probe {r['usage_probe'].get('tokens')} tokens, "
                 f"probe_event {r['usage_probe'].get('probe_event')}"
                 if r.get("usage_probe") else "")
              + ("; probe_on_overage: one capped probe used credit"
                 if r.get("usage_probe", {}).get("probe_on_overage") else "")
              for r in report["readings"]] or ["None."]
    lines += ["", "## Refused calls", ""]
    lines += [f"- {r['step']}: {r['tool']} {r.get('detail', '')}: {r['reason']}"
              for r in report["refusals"]] or ["None."]
    if report["turn_checks"]:
        lines += ["", "## Check after every builder turn", ""]
        lines += [f"- {c['step']}: {c['seconds']} s, "
                  + ("nothing found" if not c["changes"] else "; ".join(c["changes"]))
                  for c in report["turn_checks"]]
    lines += ["", "## Price alarm", ""]
    lines += [f"- {a['step']} ({a['role']}): {a['uncached_tokens']} tokens without cache "
              f"reads ({a['tokens']} in all), more than twice the median "
              f"{a['median']} of earlier runs" for a in report["price_alarm"]] \
        or ["None."]
    lines += ["", "## Docker and the check image", ""]
    if report["image"]:
        # Prepared by --approve since A3 chunk 3 (plan 10.3 step 6), which records
        # ``approval``; a run started under chunk 1's interim prepared it at the start.
        when = "at approval" if state.get("approval") else "at the start"
        lines.append(f"- image {report['image']['tag']}: "
                     f"{'built' if report['image'].get('built') else 'reused'} {when}")
    lines += [f"- {e['when']} ({e['at']}): {e['what']}"
              for e in (report["docker"] or {}).get("events", [])]
    lines += [f"- removed {c['what']}" if c.get("removed") else
              f"- {c['what']} could not be removed: {c.get('error')}"
              for c in report["cleanup"]]
    if lines[-1] == "":
        lines.append("None.")
    lines += ["", "## Live checks", ""]
    lines += [f"- {key}: {' '.join(str(value).split())}"
              for key, value in report["live"].items()] or ["None."]
    (run.run_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8",
                                           newline="\n")


# ------------------------------------------------------------ start, resume, stop


def _stop_docker_after_refusal(deps, refusal):
    """A start refused after this run started Docker stops it before it exits (plan
    7.1 item 1). A stop that fails is added to the refusal's reasons, so it is printed
    with them, and the refusal stands as it was."""
    try:
        deps.stop_docker()
    except Exception as exc:  # noqa: BLE001 - the refusal is what the caller reports
        if isinstance(refusal, RunRefused) and refusal.args and isinstance(
                refusal.args[0], list):
            refusal.args[0].append(f"Docker Desktop, started by this run, could not be "
                                   f"stopped again: {exc}")


def _docker_event(when, what):
    """One line of a run's Docker record (``state.json`` ``docker.events``)."""
    return {"when": when, "at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "what": what}


def _docker_status(deps):
    """The one Docker command a start makes since A3 chunk 3 (plan 10.3 step 6, "Docker
    and the check image wait for approval"): the status query, for the run's record.
    Planning needs neither Docker nor the image, so nothing is started or built.
    Returns the note recorded in ``docker.events``. A Docker that cannot report its
    status refuses the start, as it does a dry run (code review R27-1)."""
    try:
        running = deps.docker_running()
    except container.ContainerError as exc:
        raise RunRefused([f"Docker: {exc}"]) from exc
    return ("Docker is running; it is left alone until approval" if running else
            "Docker is not running; approval will start it")


def _docker_at_start(deps, dry_run):
    """Docker for a resume or an approval (plan 7.1 item 1, decision 31): a real one
    starts it if it is not running and says whether it did; a dry one only asks, and
    says whether a real one would start it. Returns (started, note)."""
    # A Docker that cannot even report its status refuses a dry run as it refuses a
    # real one, so the two reach the same verdict (code review R27-1).
    try:
        if dry_run:
            running = deps.docker_running()
            return False, ("Docker is running" if running else
                           "Docker is not running; a real start would start it")
        started = deps.ensure_docker()
    except container.ContainerError as exc:
        raise RunRefused([f"Docker: {exc}"]) from exc
    return started, ("Docker was started by this run" if started
                     else "Docker was already running")


def preflight(brief_arg, item, git_dir, *, root=PROJECT_ROOT, deps=None, settings=None,
              builder=None, dry_run=False, allow_paid=False):
    """Every read-only check a run makes before it creates anything. Returns what the
    run needs; raises RunRefused with every reason it cannot start.

    After the checks that need nothing running, Docker's status query and nothing else
    (A3 chunk 3, plan 10.3 step 6): a start plans first, and Docker is started and the
    image prepared by ``approve``. ``docker_started`` is therefore always False. The
    usage checks are the planners' step's, which uses both providers (plan 10.10 item
    8): Codex's reading, and Claude's, which no run has yet.

    ``builder`` is the provider the user named to build (``--builder``); the other
    reviews (the chunk (d) short plan, 11.1). A caller passing ``settings`` that already
    carry ``roles`` may leave it out; the settings file itself never holds them."""
    deps = deps or Deps()
    problems = []
    if not ITEM.match(item or ""):
        problems.append(f"--item {item!r} must be lower case letters, digits and "
                        "underscores, as in memory/<item>_review_packet.md")
    try:
        settings = settings or load_settings()
        if builder is not None:
            settings = assign_roles(settings, builder)
        elif "roles" not in settings:
            problems.append("no builder named: start a run with --builder claude or "
                            "--builder codex, and the other provider reviews")
    except Exception as exc:
        problems.append(f"settings: {exc}")
    try:
        brief = brief_mod.read_brief(brief_arg, root)
    except ValueError as exc:
        brief = None
        problems.append(str(exc))
    if ITEM.match(item or "") and packet_mod.packet_path(root, item).exists():
        problems.append(f"memory/{item}_review_packet.md already exists; archive the "
                        "closed round first (memory/review_process.md, 'Archiving A "
                        "Closed Round')")
    missing = [name for name, version in sdk_versions().items() if version is None]
    if missing:
        problems.append("SDK not installed: " + ", ".join(missing) + " (pip install -r "
                        "workflows/review-orchestration/requirements.txt)")
    if brief is not None:
        try:
            dirty = worktree.uncommitted(root, brief["edit_paths"])
        except worktree.GitError as exc:
            dirty = [f"(git status failed: {exc})"]
        if dirty:
            problems.append("the edit paths have uncommitted changes, which a review "
                            "would show as the run's: " + ", ".join(dirty[:10])
                            + (" ..." if len(dirty) > 10 else "")
                            + "; commit them first")
    try:
        loose = unignored_env_files(root)
    except worktree.GitError as exc:
        loose = []
        problems.append(f"the check for unignored `.env` files failed: {exc}")
    for name in loose:
        problems.append(f"{name} is a `.env`-named file that git neither tracks nor "
                        "ignores, so a folder search could read it; add it to "
                        ".gitignore")
    if not Path(git_dir).is_dir():
        problems.append(f"--git-dir {git_dir} is not a folder")
    else:
        problems += deps.capture_problems(root, git_dir)
    try:
        category_a = deps.category_a(root)
    except Exception as exc:  # without it no gitignored file can be judged (R3-1)
        category_a = None
        problems.append(f"the sync classification cannot be read: {exc}")
    if problems:
        raise RunRefused(problems)
    docker_note = _docker_status(deps)
    try:
        # No frozen folder yet: the reading uses an empty temporary folder.
        reading = deps.read_codex(root, None)
    except Exception as exc:
        raise RunRefused([f"the Codex usage reading failed: {type(exc).__name__}: "
                          f"{exc}"]) from exc
    sandboxed = sandbox_refusal(reading)
    if sandboxed is not None:
        raise RunRefused([sandboxed])
    # The first step is the two planners, so both providers are checked; Claude has
    # no saved reading before a run's first Claude step (item 7).
    _preflight_usage([reading, limits.Reading(limits.CLAUDE, limits.UNAVAILABLE,
                                              reason="no saved rate-limit event")],
                     settings["usage_ceiling_percent"], allow_paid=allow_paid)
    credits = credit_snapshot(reading)
    reason = None if allow_paid else untrackable(credits)
    if reason is not None:
        raise RunRefused([f"Codex credits cannot be tracked: {reason} "
                          f"({reading.summary()})"])
    return {"settings": settings, "brief": brief, "credits": credits,
            "reading": reading, "category_a": category_a,
            "docker_started": False, "docker_note": docker_note}


def start(brief_arg, item, git_dir, *, root=PROJECT_ROOT, deps=None, log_path=LOG_PATH,
          runs_dir=runrecord.RUNS_DIR, inject=None, dry_run=False, wait=False,
          settings=None, python=None, builder=None, allow_paid=False):
    """Preflight, then create the run record in its planning half (A3 chunk 3). Returns
    the Run (or None on a dry run), which the caller advances with ``planning.advance``:
    the planners, the identity check, the synthesis and the plan review, then the
    ``awaiting-plan-approval`` pause. The run's roles are written into its
    ``settings.json``, so a resume keeps the pairing the run started with.

    The start makes its host start check, its frozen folder and its record, with no
    Docker command but the status query, no image step, no ``approval.json`` and no
    ``started`` entry in the workflow's LOG.md: each waits for ``approve`` (plan 10.3
    step 6). This replaces chunk 1's interim, in which a start did approval's sequence
    itself."""
    deps = deps or Deps()
    if inject is not None and not STEP.match(inject):
        raise RunRefused([f"--inject-limit {inject!r} is not a step name (build, "
                          "review-R<n>, fix-R<n>, intent-final, intent-info)"])
    if allow_paid and wait:
        raise RunRefused(["--allow-paid cannot be used with --wait"])
    ready = preflight(brief_arg, item, git_dir, root=root, deps=deps, settings=settings,
                      builder=builder, dry_run=dry_run, allow_paid=allow_paid)
    ready["allow_paid"] = allow_paid
    return _start(ready, brief_arg, item, git_dir, root=root, deps=deps,
                  log_path=log_path, runs_dir=runs_dir, inject=inject,
                  dry_run=dry_run, wait=wait, python=python)


def _start(ready, brief_arg, item, git_dir, *, root, deps, log_path, runs_dir, inject,
           dry_run, wait, python):
    settings, brief = ready["settings"], ready["brief"]
    python = python or sys.executable
    # A run starts only from a tree where the close-out checks are clean, so nothing
    # failing during it can predate it (the user's re-plan of R2-5, after R5-3). The
    # check runs read-only, so it writes nothing and a dry run makes it too (plan 7.1
    # items 2 and 3).
    baseline = deps.baseline_checks(root, python, read_only=True)
    if not baseline.get("clean"):
        raise RunRefused(["the close-out checks are not clean, and a run starts only "
                          "from a tree where they are: "
                          + "; ".join(baseline.get("problems") or ["no detail"])
                          + ". Make them pass, then start the run"])
    if dry_run:
        print(f"[DRY RUN] the read-only preflight checks passed "
              f"({ready['reading'].summary()}), and the close-out verifier's "
              f"clean-start check passed. {ready['docker_note']}. A real start would "
              f"create a run record for item {item}, "
              f"{settings['roles']['builder']} building and "
              f"{settings['roles']['reviewer']} reviewing, with edit paths "
              f"{', '.join(brief['edit_paths'])}, then plan: both planners, the identity "
              f"check, the synthesis and up to {settings['round_caps']['plan_review']} "
              "plan-review round(s), pausing for plan approval. Docker and the check "
              "image wait for --approve, which would then build and review up to "
              f"{settings['round_caps']['build_review']} round(s). Live Claude usage was "
              "not read."
              + (" --allow-paid would permit the planners only; nothing was permitted."
                 if ready.get("allow_paid") else ""), file=sys.stderr)
        return None
    return _create(ready, brief_arg, item, git_dir, root=root, deps=deps,
                   log_path=log_path, runs_dir=runs_dir, inject=inject, wait=wait,
                   python=python, baseline=baseline)


def _remove_work(work):
    """Remove the image step's temporary folder. Returns None, or what to say about a
    folder that could not be removed."""
    try:
        container.remove_copy(work)
        return None
    except OSError as exc:
        return (f"the image step's temporary folder {Path(work).as_posix()} could not "
                f"be removed ({exc}); delete it by hand")


def _create(ready, brief_arg, item, git_dir, *, root, deps, log_path, runs_dir,
            inject, wait, python, baseline):
    settings = ready["settings"]
    started_ns = time.time_ns()
    # The run's frozen folder, made by the orchestrator for either builder before
    # anything else of the run exists (orchestrator isolation plan 6 item 1 and 7.1
    # item 5): the run's code re-executes from its trusted/ copy (7.0). Its
    # approval.json waits for --approve (plan 10.3 step 6).
    run_id = runrecord.new_run_id()
    try:
        public_head = worktree.git(root, "rev-parse", "HEAD").strip()
        frozen_dir = deps.setup_frozen(root, run_id, public_head=public_head,
                                       builder=settings["roles"]["builder"])
    except (frozen_mod.FrozenError, worktree.GitError) as exc:
        raise RunRefused([str(exc)]) from exc
    # create_run makes the folder, then writes its first state.json; a failure in
    # between leaves a folder this attempt made, removed here with the frozen folder.
    # A folder that was already there is never touched (code review R29-1).
    run_folder = Path(runs_dir) / run_id
    existed = run_folder.exists()
    try:
        run_dir = runrecord.create_run(run_id, runs_dir=runs_dir)
    except BaseException as exc:
        frozen_mod.remove(frozen_dir)
        if not isinstance(exc, Exception):
            raise
        problems = [f"the run record could not be made: {type(exc).__name__}: {exc}"]
        if not existed and run_folder.exists():
            try:
                container.remove_copy(run_folder)
            except OSError as gone:
                problems.append(f"the half-made run record {run_folder.as_posix()} could "
                                f"not be removed ({gone}); delete it by hand")
        raise RunRefused(problems) from exc
    try:
        return _fill(ready, brief_arg, item, git_dir, run_dir, frozen_dir,
                     started_ns, root=root, deps=deps, log_path=log_path, inject=inject,
                     wait=wait, python=python, baseline=baseline)
    except Exception as exc:
        # Code review R28-1: anything failing between the run record's creation and
        # its started entry would leave a half-made run no resume can continue. The
        # start removes both folders it made and refuses, naming the cause and any
        # folder it could not remove. A start makes no Docker command but the status
        # query (A3 chunk 3), so there is no Docker of its own to stop.
        problems = [f"the run record could not be completed: {type(exc).__name__}: {exc}"]
        for what, folder in (("run record", run_dir), ("frozen folder", frozen_dir)):
            try:
                container.remove_copy(folder)
            except OSError as gone:
                problems.append(f"the half-made {what} {Path(folder).as_posix()} could "
                                f"not be removed ({gone}); delete it by hand")
        raise RunRefused(problems) from exc


def _fill(ready, brief_arg, item, git_dir, run_dir, frozen_dir, started_ns, *,
          root, deps, log_path, inject, wait, python, baseline):
    """Fill a new run record, in its planning half. Returns the Run. No LOG.md entry is
    written: a run with a planning half appends ``started`` at approval (plan 10.3 step
    6, 10.7)."""
    settings, brief = ready["settings"], ready["brief"]
    shutil.copyfile(Path(root) / brief_arg, run_dir / "brief.md")
    _write_json(run_dir / "settings.json", {**settings, "sdk_versions": sdk_versions()})
    # The intent check's start snapshot (plan 10.6, "What a changed path is"): written
    # once here, before the first planner, and never rewritten. A failure takes
    # ``_create``'s remove-and-refuse path, so no run starts without one.
    runrecord.write_start_snapshot(run_dir, worktree.start_snapshot(
        root, ready["category_a"]))
    heads = worktree.record_start(run_dir, root, brief["edit_paths"], git_dir)
    state = runrecord.read_state(run_dir)
    state.update({
        "item": item, "git_dir": str(git_dir), "edit_paths": brief["edit_paths"],
        "acceptance": brief["acceptance"],
        "round_cap": settings["round_caps"]["build_review"],
        "start": {**heads, "snapshot": worktree.snapshot(root, brief["edit_paths"],
                                                         ready["category_a"])},
        "credits": ready["credits"], "builder_session": None, "ledger": [],
        "steps": [], "refusals": [], "readings": [], "live": {},
        "inject": {"step": inject, "fired": False} if inject else None,
        "baseline": baseline, "started_ns": started_ns, "usage_source": {},
        "check_writes": [],
        "frozen_dir": Path(frozen_dir).as_posix(),
        # The image is prepared and recorded at approval (plan 10.3 step 6).
        "image": None,
        "docker": {"started_by_run": False,
                   "events": [_docker_event("start", ready["docker_note"])]},
        "step": "preflight",
        # The planning half (A3 chunk 3): nothing completed, the plan-review cap from
        # the settings, and the label rounds both halves share (plan 10.3 step 4).
        "planning": {"completed": [], "review_rounds": 0,
                     "round_cap": settings["round_caps"]["plan_review"]},
        "label_rounds": 0,
    })
    run = Run(run_dir, state, settings, root=root, deps=deps, log_path=log_path,
              wait=wait, python=python)
    run.note_codex(ready["reading"])
    if ready.get("allow_paid"):
        _grant_paid(run, ready["reading"])
    run.save()
    return run


def resume(run, rounds=None, dry_run=False, allow_paid=False, user_started=True):
    """Continue an ended or paused run from its last completed step. The Codex credit
    snapshot is taken again, so a harmless change (a top-up) costs only the resume.

    Every check comes before anything about the run changes: a resume refused for a
    reason that is not resumable, a failed reading or untrackable credits leaves
    ``state.json``, the report and LOG.md exactly as the run's last end left them
    (review finding R2-3)."""
    status = run.state.get("status")
    last = run.state["stop_reasons"][-1]["reason"] if run.state["stop_reasons"] else None
    if status == sr.RUNNING:
        raise RunRefused(["the run is already running"])
    if status == sr.ENDED and last not in sr.RESUMABLE:
        raise RunRefused([f"a run that ended {last} cannot be resumed; only "
                          f"{', '.join(sr.RESUMABLE)} can"])
    if allow_paid and run.wait:
        raise RunRefused(["--allow-paid cannot be used with --wait"])
    _refuse_if_claimed(run)
    seen = _claim_mark(run.state)
    # A paid-overage reading with an unknown reset counts as reset only for a plain
    # resume the user started; a --resume --wait refuses on it (plan 10.10 items 5 and
    # 7, R44-1).
    plain = user_started and not run.wait
    # --wait resumes only after a step reported its reset. Another window can
    # remain high; let before_step record that stop and its later reset so the
    # automatic wait can continue. User-started resumes still check here.
    reading, saved, credits = usage_preflight(
        run.state, run.settings, run.next_step(), read_codex=run.deps.read_codex,
        note_codex=run.note_codex, now=run.deps.now, root=run.root,
        frozen_dir=run.state.get("frozen_dir"), allow_paid=allow_paid,
        user_resume=plain, dry_run=True, check_usage=user_started,
        unchanged_note="; the run is unchanged", waiting=user_started and run.wait)
    if dry_run:
        _, note = _docker_at_start(run.deps, True)
        cap = (_build_rounds(run) + rounds if rounds is not None
               else run.state["round_cap"])
        where = f"ended {last}" if status == sr.ENDED else f"paused {run.state.get('pause')}"
        note = note.replace("a real start", "a real resume")
        print(f"[DRY RUN] would resume run {run.state['run_id']} ({where}) from its "
              f"last completed step {run.state['step']}; "
              f"next step {run.next_step()}; round cap {cap}; Codex credits {credits}; "
              f"{reading.summary()}; {saved.summary()}"
              f"{'' if run.wait else probe_decides_note(saved)}; live Claude usage "
              f"was not read; {note}. Nothing was changed."
              + (" --allow-paid would permit the next step only."
                 if allow_paid else ""), file=sys.stderr)
        return
    # The run is claimed before Docker, its first change (plan 10.10 item 5, R43-1).
    lock = claim(run, seen)
    try:
        _resume_claimed(run, rounds=rounds, allow_paid=allow_paid,
                        user_started=user_started, plain=plain, reading=reading,
                        credits=credits)
    finally:
        release(lock)


def _build_rounds(run):
    """The build's own review rounds so far: the highest label round in the ledger less
    the planning half's ``label_offset`` (plan 10.3 step 4, section 11 item 5)."""
    offset = run.label_offset()
    last_round = max([f["round"] for f in run.ledger.findings.values()
                      if f["round"] > offset] or [offset])
    return last_round - offset


def _resume_claimed(run, *, rounds, allow_paid, user_started, plain, reading, credits):
    """A resume's changes, made under its claim: Docker, then the resumed state."""
    # Docker, as a start has it (decision 31): the run's last end stopped it if the run
    # had started it, and the checks after every builder turn need it. A real resume
    # starts it if it is not running. A failure refuses the resume with the run
    # unchanged.
    started, note = _docker_at_start(run.deps, False)
    # Anything failing between Docker's start and the resumed state being saved stops
    # the Docker this resume started and refuses; the saved run is untouched, so it is
    # still resumable (code review R29-2).
    logged = False
    try:
        docker = run.state.setdefault("docker", {"started_by_run": False, "events": []})
        # A stop that failed at the last end leaves the flag set, so the next end tries
        # again; otherwise it is whether this resume started Docker.
        docker["started_by_run"] = bool(docker.get("started_by_run")) or started
        docker.setdefault("events", []).append(
            _docker_event("resume", note.replace("this run", "this resume")))
        sr.continue_run(run.state)
        if rounds is not None:
            # N more of the build's own rounds; labels carry on from the planning half.
            run.state["round_cap"] = _build_rounds(run) + rounds
        # A permission belongs to one attempt, including a failed attempt. Old run
        # records may still carry a pending value from before that was enforced.
        apply_preflight(run.state, reading, credits, note_codex=run.note_codex,
                        user_resume=plain, allow_paid=allow_paid,
                        grant_paid=lambda current: _grant_paid(run, current))
        # The log line first, then the state: a log that cannot be written refuses the
        # resume with nothing saved, rather than leaving a run saved as running that the
        # next resume would refuse (the R30 exception-path audit).
        _log("started", f"Run {run.state['run_id']} resumed from step "
                        f"{run.state['step']}.", run.log_path)
        logged = True
        run.save()
    except Exception as exc:
        refusal = RunRefused([f"the resume could not be recorded: {type(exc).__name__}: "
                              f"{exc}; the saved run is unchanged"])
        if logged:
            try:  # the started line is already there; say the resume did not happen
                _log("failed", f"Run {run.state['run_id']} resume refused: its state "
                               "could not be saved.", run.log_path)
            except Exception:  # noqa: BLE001 - the refusal says what happened
                pass
        if started:
            _stop_docker_after_refusal(run.deps, refusal)
        raise refusal from exc


def load(run_id, *, root=PROJECT_ROOT, deps=None, log_path=LOG_PATH,
         runs_dir=runrecord.RUNS_DIR, wait=False, settings=None, python=None):
    """The Run for an existing record, with the settings it started under."""
    if not runrecord.RUN_ID.match(run_id or ""):
        raise RunRefused([f"not a run ID: {run_id!r}"])
    run_dir = Path(runs_dir) / run_id
    if not (run_dir / runrecord.STATE_FILE).is_file():
        raise RunRefused([f"no run record for {run_id}"])
    state = runrecord.read_state(run_dir)
    if settings is None:
        saved = json.loads((run_dir / "settings.json").read_text(encoding="utf-8"))
        saved.pop("sdk_versions", None)
        settings = saved
    return Run(run_dir, state, settings, root=root, deps=deps, log_path=log_path,
               wait=wait, python=python)


def stop(run, dry_run=False):
    """End a paused run by the user's choice, or abandon one that ended resumably (code
    review R58-1), so its frozen folder, clean copies and start snapshot are removed. A
    dry run checks and says what it would do, changing nothing (review finding R3-3)."""
    status = run.state.get("status")
    stops = run.state.get("stop_reasons") or []
    last = stops[-1]["reason"] if stops else None
    if status == sr.PAUSED:
        held, evidence = f"paused {run.state.get('pause')}", {"pause": run.state.get("pause")}
    elif status == sr.ENDED and last in sr.RESUMABLE:
        held, evidence = f"ended {last}", {"abandoned": last}
    else:
        raise RunRefused(["only a paused run, or one ended "
                          f"{', '.join(sr.RESUMABLE)}, can be stopped (this one is "
                          f"{status}{f' {last}' if last else ''})"])
    if dry_run:
        print(f"[DRY RUN] would end run {run.state['run_id']}, {held}, as "
              "stopped-by-user, which cannot be resumed, remove its frozen folder, clean "
              "copies and start snapshot, write its report and append LOG.md. Nothing was "
              "changed.", file=sys.stderr)
        return
    # Claimed as a resume is (code review R59-1), so a --resume --wait waking at its reset
    # and this stop cannot both act on the state they read.
    lock = claim(run)
    try:
        if status == sr.ENDED:  # reopened by the rule a resume uses, then ended for good
            sr.continue_run(run.state)
        run.end(sr.STOPPED_BY_USER, evidence)
    finally:
        release(lock)


# ---------------------------------------------------------- approval and amendment

SUPERSEDED_NOTE = "superseded by amendment"
# The step an approved run is set to, from which ``Run.next_step`` starts the build; the
# planning step it paused on is kept in ``state.json``'s ``approval`` record.
APPROVED_STEP = "approved"


def _now_text():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _plan_approval_pause(run, mode):
    """The run's frozen folder, once it is shown the run is paused for plan approval and
    can still be approved; otherwise RunRefused, naming why, with nothing changed. An
    ``approval.json`` that already exists refuses (plan 10.3 step 6), and so does a run
    whose earlier approval failed after its first write in the project."""
    state, run_id = run.state, run.state["run_id"]
    failure = state.get("approval_failure")
    if failure:
        raise RunRefused([f"run {run_id} cannot be {mode}: an earlier approval failed "
                          f"after its first write in the project ({failure.get('reason')}), "
                          "so a retry's checks would find its own writes. End it with "
                          f"{STARTER} --stop {run_id} and start a new run"])
    if state.get("status") != sr.PAUSED or state.get("pause") != sr.AWAITING_PLAN_APPROVAL:
        where = str(state.get("status")) + (f" ({state['pause']})" if state.get("pause")
                                            else "")
        raise RunRefused([f"only a run paused {sr.AWAITING_PLAN_APPROVAL} can be {mode} "
                          f"(this one is {where})"])
    folder = state.get("frozen_dir")
    if not folder or not Path(folder).is_dir():
        raise RunRefused([f"the run's frozen folder {folder} is missing"])
    existing = Path(folder) / codex_rules.APPROVAL_FILE
    if existing.exists():
        raise RunRefused([f"{existing.as_posix()} already exists: the run has been approved "
                          "once, and that file is written once and never rewritten. End it "
                          f"with {STARTER} --stop {run_id} and start a new run"])
    return Path(folder)


def _run_brief_arg(run):
    """The run's own ``brief.md`` as a project-relative path, the form the brief checker
    reads."""
    try:
        return ((run.run_dir / "brief.md").resolve().relative_to(run.root.resolve())
                .as_posix())
    except ValueError as exc:
        raise RunRefused(["the run's brief is outside the project, so it cannot be "
                          "checked"]) from exc


def approval_problems(run, edit_paths):
    """The four read-only checks ``--approve`` makes before anything else (plan 10.3
    step 6, "``--approve`` refuses if the project moved during the pause"), each over the
    approved brief's edit paths where it takes paths. Returns every failed check, named;
    an empty list when all four pass. A check that cannot be made is a failed check."""
    root, git_dir, start = run.root, run.state["git_dir"], run.state["start"]
    problems = []
    # 1. Both HEADs are the ones recorded at the run's start.
    try:
        heads = {"public": worktree.git(root, "rev-parse", "HEAD").strip(),
                 "personal": worktree.git(root, "rev-parse", "HEAD",
                                          git_dir=git_dir).strip()}
    except worktree.GitError as exc:
        problems.append(f"check 1 (the HEADs): could not be made: {exc}")
    else:
        for name in ("public", "personal"):
            recorded = start.get(f"{name}_head")
            if heads[name] != recorded:
                problems.append(f"check 1 (the HEADs): the {name} HEAD is {heads[name]}, "
                                f"not {recorded} as recorded at the run's start")
    # 2. No uncommitted change in the public repository under the paths.
    try:
        dirty = worktree.uncommitted(root, edit_paths)
    except worktree.GitError as exc:
        problems.append(f"check 2 (the public repository): could not be made: {exc}")
    else:
        if dirty:
            problems.append("check 2 (the public repository): uncommitted changes under "
                            "the edit paths: " + ", ".join(dirty[:10])
                            + (" ..." if len(dirty) > 10 else ""))
    # 3. No change to a file the personal repository tracks under the paths.
    try:
        changed = worktree.personal_changes(root, git_dir, edit_paths)
    except worktree.GitError as exc:
        problems.append(f"check 3 (the personal repository): could not be made: {exc}")
    else:
        if changed:
            problems.append("check 3 (the personal repository): captured files changed "
                            "since the capture under the edit paths: "
                            + ", ".join(changed[:10]) + (" ..." if len(changed) > 10 else ""))
    # 4. No uncaptured Category A file under the paths, this run's own record left out by
    #    name, as the check after every turn judges run records before edit paths.
    own = None
    try:
        own = Path(run.run_dir).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError:  # a record outside the project is in no selection
        pass
    try:
        loose = run.deps.uncaptured_category_a(root, git_dir)
    except Exception as exc:  # noqa: BLE001 - unanswered is never read as empty
        problems.append(f"check 4 (Category A): could not be made: {exc}")
    else:
        loose = sorted(path for path in loose
                       if worktree.under_edit_paths(path, edit_paths)
                       and not (own and worktree.under_edit_paths(path, [own])))
        if loose:
            problems.append("check 4 (Category A): files under the edit paths that the "
                            "personal repository has not captured: "
                            + ", ".join(loose[:10]) + (" ..." if len(loose) > 10 else ""))
    return problems


def _approval_reading(run, *, allow_paid=False, providers_=None, user_resume=False,
                      check=True, waiting=None):
    """The Codex reading and credit snapshot an approval, or a resume in the planning
    half, takes before any change, so the next before-step check compares against a
    snapshot taken then rather than at a start that may be days old. Read-only.

    Only the provider or providers of the step the run starts next are checked
    (``providers_``, by default ``next_providers``; plan 10.10 item 8, A3 chunk 3):
    Codex's reading where that step uses Codex, ``claude_last_reading`` where it uses
    Claude. Untrackable credits refuse only where it uses Codex; otherwise the snapshot
    is recorded as read. ``check`` false (an automatic ``--wait`` resume) makes no
    usage check, as the build's automatic resume makes none. ``waiting`` (by default a
    checked ``--wait``, which is a user-started ``--resume --wait`` in the planning
    half) is the one case that judges a saved Claude ``reported`` reading; an approval
    passes false, its ``--wait`` being for later stops (plan 10.10 item 7, R1-5 of the
    early-reset review)."""
    if waiting is None:
        waiting = bool(check and run.wait)
    step_providers = next_providers(run) if providers_ is None else tuple(providers_)
    try:
        reading = run.deps.read_codex(run.root, run.state.get("frozen_dir"))
    except Exception as exc:
        raise RunRefused([f"the Codex usage reading failed: {type(exc).__name__}: "
                          f"{exc}; nothing was changed"]) from exc
    sandboxed = sandbox_refusal(reading)
    if sandboxed is not None:
        raise RunRefused([f"{sandboxed}; nothing was changed"])
    saved = _effective_last(run.state, run.deps.now(), user_resume=user_resume)
    if check:
        _preflight_usage(_preflight_readings(step_providers, reading,
                                             _preflight_claude(saved, waiting=waiting)),
                         run.settings["usage_ceiling_percent"], allow_paid=allow_paid)
    credits = credit_snapshot(reading)
    reason = (None if allow_paid or limits.CODEX not in step_providers
              else untrackable(credits))
    if reason is not None:
        raise RunRefused([f"Codex credits cannot be tracked: {reason} "
                          f"({reading.summary()}); nothing was changed"])
    return reading, credits


def _dry_run_estimate(run):
    """``--approve --dry-run``'s size-estimate lines: the fit advice worked out again
    with the same expiry rule. Advice only, so a failure is a line, never a refusal."""
    import estimate  # estimate imports this module, so it is imported late
    try:
        return estimate.dry_run_lines(estimate.estimate(
            run.run_dir.parent, run.state["run_id"], run.state, run.settings,
            now=run.deps.now()))
    except Exception as exc:  # noqa: BLE001 - advice must never stop the dry run
        return [f"Size estimate: could not be worked out: {type(exc).__name__}: {exc}."]


def approve(run, dry_run=False, allow_paid=False):
    """``start.py --approve <run-id>`` (plan 10.3 step 6): continue a run paused for plan
    approval into the build, in the order the plan numbers.

      1. The four read-only checks (``approval_problems``).
      2. Docker and the check image. Nothing is written in the project.
      3. The run's writes in the project, each recorded as the orchestrator's.
      4. The scope rebuild (``start/`` and ``state.json``).
      5. ``approval.json``, then the run set from paused to running.

    A failure in steps 1 or 2 refuses, stops a Docker this approval started, writes
    nothing and leaves the run approvable again. A failure from step 3 on refuses for
    good: the run records ``approval_failure`` and only ``--stop`` and a new run go on.
    The caller starts the build (``Run.advance``). A dry run makes the checks and the
    usage reading, says what approval would do, and changes nothing; it runs no Docker
    command at all."""
    if allow_paid and run.wait:
        raise RunRefused(["--allow-paid cannot be used with --wait"])
    folder = _plan_approval_pause(run, "approved")
    run_id = run.state["run_id"]
    _refuse_if_claimed(run)
    seen = _claim_mark(run.state)
    try:
        brief = brief_mod.read_brief(_run_brief_arg(run), run.root)
    except ValueError as exc:
        raise RunRefused([f"the approved brief cannot be read: {exc}; nothing was "
                          "changed"]) from exc
    edit_paths = brief["edit_paths"]
    problems = approval_problems(run, edit_paths)
    if problems:
        raise RunRefused(problems + [f"nothing was changed and the run stays paused; the "
                                     f"way on is {STARTER} --stop {run_id}, a capture, "
                                     "and a new run"])
    # The next step is the build, on the builder's provider alone (plan 10.10 item 8).
    reading, credits = _approval_reading(
        run, allow_paid=allow_paid, providers_=(run.settings["roles"]["builder"],),
        waiting=False)
    if dry_run:
        print(f"[DRY RUN] the four approval checks passed over the approved edit paths "
              f"{', '.join(edit_paths)} ({reading.summary()}; Codex credits {credits}; "
              f"{_effective_last(run.state, run.deps.now()).summary()}"
              f"{probe_decides_note(_effective_last(run.state, run.deps.now()))}; "
              "live Claude usage was not read). "
              "A real approval would start Docker if it is not running and prepare the "
              "check image, append the started entry to the workflow LOG.md and write "
              f"the review packet memory/{run.state['item']}_review_packet.md, each "
              "recorded as the orchestrator's, rebuild the run's scope with "
              f"{len(brief['acceptance'])} acceptance check(s), write "
              f"{(folder / codex_rules.APPROVAL_FILE).as_posix()}, set the run running "
              "and start the build. Nothing was changed, and no Docker command was run."
              + (" --allow-paid would permit the build only." if allow_paid else ""),
              file=sys.stderr)
        # The fit advice worked out again now (plan 10.10 item 10, R69-1); advice only.
        for line in _dry_run_estimate(run):
            print(line, file=sys.stderr)
        return None
    # The run is claimed before Docker, approval's first change (plan 10.10 item 5).
    lock = claim(run, seen)
    try:
        return _approve_claimed(run, folder, brief, reading, credits,
                                allow_paid=allow_paid)
    finally:
        release(lock)


def _approve_claimed(run, folder, brief, reading, credits, *, allow_paid):
    """Approval's steps 2 to 5, made under its claim."""
    started, note = _docker_at_start(run.deps, False)
    try:
        work = Path(tempfile.mkdtemp(prefix="book-dragon-image-"))
    except OSError as exc:
        refusal = RunRefused([f"the check image: its temporary folder could not be made: "
                              f"{exc}; nothing was written, so --approve can be run again"])
        if started:
            _stop_docker_after_refusal(run.deps, refusal)
        raise refusal from exc
    try:
        try:
            image = run.deps.prepare_image(run.root, run.python, work, dry_run=False)
        except (container.ContainerError, OSError) as exc:
            why = (str(exc) if isinstance(exc, container.ContainerError)
                   else f"{type(exc).__name__}: {exc}")
            raise RunRefused([f"the check image: {why}; nothing was written and the run "
                              "stays paused, so --approve can be run again"]) from exc
        _approval_writes(run, folder, brief, image, started, note, reading, credits,
                         allow_paid=allow_paid)
    except BaseException as exc:
        if started:
            _stop_docker_after_refusal(run.deps, exc)
        raise
    finally:
        left = _remove_work(work)
        if left:
            print(f"WARNING: {left}", file=sys.stderr)
    return run


def _approval_targets(run):
    """``{path: bytes}`` for the two files approval writes in the project, the workflow
    LOG.md and the item's packet, each named project-relative (or as given when outside
    the project) and left out while it does not exist."""
    found = {}
    for path in (Path(run.log_path), packet_mod.packet_path(run.root, run.state["item"])):
        try:
            name = path.resolve().relative_to(run.root.resolve()).as_posix()
        except ValueError:
            name = path.as_posix()
        if path.is_file():
            found[name] = path.read_bytes()
    return found


def _approval_writes(run, folder, brief, image, started, note, reading, credits,
                     *, allow_paid=False):
    """Approval's steps 3 to 5 (plan 10.3 step 6). Any failure restores ``state.json`` to
    what it was before step 3, records ``approval_failure`` there and refuses for good,
    naming the step."""
    state, run_id, root = run.state, run.state["run_id"], run.root
    edit_paths = list(brief["edit_paths"])
    original = json.loads(json.dumps(state))
    step, logged = 3, False
    try:
        # 3. The run's writes in the project, taken as an exact diff of the two files
        # it writes, the workflow LOG.md and the item's packet, whether or not the
        # approved edit paths cover them, so every one is recorded as the orchestrator's
        # (the record the run's own checks keep, check_writes) and a round diff showing
        # one tells the reviewer those lines are not the builder's.
        before = _approval_targets(run)
        problem = _log("started", f"Run {run_id} approved; its build starts.",
                       run.log_path)
        if problem is not None:
            raise OSError(f"the workflow LOG.md could not be appended ({problem})")
        logged = True
        run.write_packet()
        after = _approval_targets(run)
        category_a = run.deps.category_a(root)
        written = worktree.delta(before, after, "the approval")
        if written:
            patch = run.run_dir / "approval" / "check-writes.patch"
            patch.parent.mkdir(parents=True, exist_ok=True)
            patch.write_text(written, encoding="utf-8", newline="\n")
            name = patch.relative_to(run.run_dir).as_posix()
            names = state.setdefault("check_writes", [])
            if name not in names:
                names.append(name)
        # 4. The scope rebuild, keeping the recorded HEADs: the checks proved nothing but
        # the run has changed the approved paths since the starting commits, so the
        # snapshot is those commits' content plus step 3's writes.
        step = 4
        heads = {"public_head": state["start"]["public_head"],
                 "personal_head": state["start"]["personal_head"]}
        worktree.record_start(run.run_dir, root, edit_paths, state["git_dir"], heads=heads)
        state["edit_paths"] = edit_paths
        state["acceptance"] = list(brief["acceptance"])
        state["start"] = {**heads, "snapshot": worktree.snapshot(root, edit_paths,
                                                                 category_a)}
        # 5. approval.json, then the run set from paused to running.
        step = 5
        frozen_mod.write_approval(folder, edit_paths, image["tag"])
        (run.run_dir / "image").mkdir(exist_ok=True)
        shutil.copyfile(image["constraints"], run.run_dir / "image" / container.CONSTRAINTS_NAME)
        docker = state.setdefault("docker", {"started_by_run": False, "events": []})
        docker["started_by_run"] = bool(docker.get("started_by_run")) or started
        docker.setdefault("events", []).append(
            _docker_event("approval", note.replace("this run", "this approval")))
        state["image"] = {"tag": image["tag"], "built": image.get("built")}
        state["approval"] = {"at": _now_text(), "edit_paths": edit_paths,
                             "image_tag": image["tag"],
                             "planning_step": state.get("step")}
        # The build is the next step whatever planning step the run paused on (code
        # review R4-1); a build cut off later resumes from here too.
        state["step"] = APPROVED_STEP
        # Labels run on across both halves (plan 10.3 step 4): the build's first review
        # round takes the label after the planning half's last.
        state["label_offset"] = label_rounds_used(run)
        state["credits"] = credits
        run.note_codex(reading)
        sr.continue_run(state)
        state.pop("paid_usage_pending", None)
        if allow_paid:
            _grant_paid(run, reading)
        run._approver = None  # the next builder reads the file just written
        run.save()
    except Exception as exc:
        reason = f"step {step}: {type(exc).__name__}: {exc}"
        state.clear()
        state.update(original)
        state["approval_failure"] = {"step": step, "reason": reason, "at": _now_text()}
        notes = []
        try:
            run.save()
        except Exception as gone:  # noqa: BLE001 - the refusal says so
            notes.append(f"the failure could not be recorded in state.json either "
                         f"({type(gone).__name__}: {gone})")
        _report_failed_approval(run, notes)
        if logged:
            _log("failed", f"Run {run_id} approval failed at step {step}; the run cannot "
                           "be approved again.", run.log_path)
        raise RunRefused([f"the approval failed at {reason}. Its own writes may be in the "
                          "project, so this run cannot be approved again: end it with "
                          f"{STARTER} --stop {run_id} and start a new run", *notes]) from exc


def _report_failed_approval(run, notes):
    """Rewrite the report once ``approval_failure`` is recorded (code review R54-1), so
    it no longer recommends the approval and amendment the run now refuses. A report
    that cannot be written is added to the refusal's notes, never raised over it."""
    try:
        write_report(run)
    except Exception as exc:  # noqa: BLE001 - the refusal says so
        notes.append(f"the report could not be rewritten ({type(exc).__name__}: {exc})")


def amend(run, brief_arg, dry_run=False):
    """``start.py --amend <run-id> <revised-brief>`` (plan 10.3 step 6): once the brief
    checker passes the revised brief, with logging off, replace the run's ``brief.md``
    with it and move every plan-review finding still open in the run's ledger to
    Addressed with the note ``superseded by amendment``. Every finding so far, open or
    not, is marked ``replaced_by_amendment``: it stays on record, but it was about a plan
    that is gone, so no later reviewer is shown it as a prior finding, and a link to it
    makes a new finding, so the stop rules never count a link across the amendment.
    ``state.json``'s
    ``edit_paths``, ``acceptance`` and ``start`` are left as they are. Since A3 chunk 3
    the amendment restarts planning at step 1 in the same run record, against the same
    starting commits (``restart_planning``): the run is set running with nothing of its
    planning completed and the plan-review round count reset, while its labels carry on
    (plan 10.3 step 4). The caller then advances the planning half. Writes nothing
    outside the run's own record; a dry run changes nothing."""
    _plan_approval_pause(run, "amended")
    state, run_id = run.state, run.state["run_id"]
    lines, code = brief_mod.check_brief(brief_arg, run.root)
    if code != 0:
        raise RunRefused(["the revised brief does not pass the check: " + "; ".join(lines),
                          "nothing was changed"])
    # Before approval the build has not started, so every finding in the ledger is a
    # plan-review finding.
    open_labels = run.ledger.open_labels()
    target = run.run_dir / "brief.md"
    if dry_run:
        print(f"[DRY RUN] the revised brief {brief_arg} passes the check. A real "
              f"amendment would replace run {run_id}'s brief.md with it and move "
              f"{len(open_labels)} open plan-review finding(s) to Addressed with the note "
              f"'{SUPERSEDED_NOTE}': {', '.join(open_labels) or 'none'}, then restart "
              "planning at its first step, both planners planning again from the revised "
              "brief, with the plan-review round count reset. The run's edit paths, "
              "acceptance checks and start record would not change. Nothing was "
              "changed.", file=sys.stderr)
        return None
    staged = target.with_name("brief.md.amend")
    # The amendment is one operation (code review R2-2): if any part fails, the ledger
    # and state.json are put back as they were, so findings are never left superseded
    # under the old brief.
    original_state = json.loads(json.dumps(state))
    original_ledger = json.loads(json.dumps(list(run.ledger.findings.values())))
    saved = False
    try:
        shutil.copyfile(Path(run.root) / brief_arg.replace("\\", "/"), staged)
        for label in open_labels:
            run.ledger.findings[label].update(action=sr.FIXED, note=SUPERSEDED_NOTE,
                                              superseded_by_amendment=True)
        for finding in run.ledger.findings.values():
            finding["replaced_by_amendment"] = True
        state.setdefault("amendments", []).append(
            {"at": _now_text(), "brief": brief_arg, "superseded": open_labels})
        restart_planning(run)
        run.save()
        saved = True
        os.replace(staged, target)
    except Exception as exc:
        problems = [f"the amendment could not be completed: {type(exc).__name__}: {exc}"]
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
        state.clear()
        state.update(original_state)
        run.ledger = sr.Ledger(original_ledger)
        if saved:
            try:
                run.save()
                problems.append("the run's ledger and state were put back as they were, "
                                "so its brief and findings are unchanged")
            except Exception as gone:  # noqa: BLE001 - the refusal says so
                # The saved state says the findings were superseded while brief.md is
                # still the old one: this run must not be approved.
                state["approval_failure"] = {
                    "step": "amendment", "at": _now_text(),
                    "reason": f"an amendment saved its ledger but could not replace "
                              f"brief.md, nor put the ledger back ({type(gone).__name__}: "
                              f"{gone})"}
                problems.append("the ledger could not be put back, so state.json may "
                                f"record the findings as superseded under the old brief: "
                                f"end the run with {STARTER} --stop {run_id} and start a "
                                "new run")
                try:
                    runrecord.write_state(run.run_dir, state)
                except Exception:  # noqa: BLE001 - nothing more can be written
                    pass
                _report_failed_approval(run, problems)
        else:
            problems.append("nothing was changed")
        raise RunRefused(problems) from exc
    rendered = run.run_dir / "plan-review" / "packet.md"
    if rendered.is_file():
        rendered.write_text(packet_mod.render(state["item"], run_id, run.ledger),
                            encoding="utf-8", newline="\n")
    return open_labels


def label_rounds_used(run):
    """The highest label round issued so far in either half: the recorded
    ``label_rounds``, or a ledger round above it (a record written before the counter
    existed), so a new round never reuses a label."""
    rounds = [f["round"] for f in run.ledger.findings.values()
              if isinstance(f.get("round"), int)]
    recorded = run.state.get("label_rounds")
    recorded = recorded if isinstance(recorded, int) and not isinstance(recorded, bool) \
        else 0
    return max([recorded, *rounds])


def restart_planning(run):
    """Restart a paused run's planning at step 1 after an amendment (plan 10.3 step 6):
    nothing of the planning half completed, its plans, labels, synthesis and plan-review
    state dropped, and the plan-review round count reset to 0 with the cap from the
    settings (the user's option A, 2026-10-15). The label rounds (``label_rounds``) are
    kept, so the amended plan's review labels carry on counting. The sessions recorded
    are kept for the identity check. The run is set from paused to running; the caller
    saves it."""
    state = run.state
    old = state.get("planning") if isinstance(state.get("planning"), dict) else {}
    state["planning"] = {
        "completed": [], "review_rounds": 0,
        "round_cap": run.settings["round_caps"]["plan_review"],
        **({"sessions": old["sessions"]} if old.get("sessions") else {}),
        "restarts": (old.get("restarts") or 0) + 1}
    state.setdefault("label_rounds", 0)
    state.pop("identity_refusal", None)
    sr.continue_run(state)
