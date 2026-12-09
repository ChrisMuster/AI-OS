#!/usr/bin/env python3
"""
providers.py - the builder and reviewer sessions a run drives (Stage A2).

Roles are named by what they do, not by who does them. A run asks for a builder
session and a reviewer session (``make_builder``, ``make_reviewer``), and the run's
``roles``, set from the builder the user names at the start (``--builder``), says
which provider holds each. Both pairings are built:

  ClaudeBuilder   one Claude session for the whole build, resumed for every fix pass.
                  Every tool call goes through the run's ``Approver`` in a PreToolUse
                  hook, so a call the project's allowlist permits is still checked,
                  and then through the run's trusted rule hooks; rate-limit events
                  feed ``limits.ClaudeUsage``, a limit hit mid-session is raised as
                  ``limits.UsageLimitError``, and a turn that ends in error is raised
                  as ``ProviderError``.
  CodexReviewer   a fresh read-only Codex session for every review round, answering
                  in structured JSON against a schema. The turn's events are read
                  directly, so a limit hit mid-turn keeps its structured code and is
                  raised as ``limits.UsageLimitError``. It runs no project code: its
                  shell's Python processes load the run's tripwire, which its launch
                  proves before any turn.
  CodexBuilder    one Codex thread for the whole build, resumed for every fix pass.
                  It is held by a hook the session supplies when it launches Codex
                  (``codex_hook.py``, run from a frozen copy outside the project), with
                  Codex's sandbox beneath it for file writes and an approval handler
                  that accepts only what the hook allowed. The session does no builder
                  work until Codex reports the hook in force and the project's own
                  hooks off, and it ends the turn if a hook run fails.
  ClaudeReviewer  a fresh read-only Claude session for every review round: only Read,
                  Grep and Glob, under the read rules of ``approver.read_rules``, with
                  the reply's shape enforced by the SDK's ``output_format``.

Every session starts only trusted programs (orchestrator isolation plan 7.4 to 7.6,
stage S7): no project hook or plugin runs in any of them, a builder's one MCP server
is the run's check helper (``check_server.py``, from the frozen folder), and the rule
hooks a builder's calls go through are the frozen folder's trusted copy.

Asking for a provider with no session for the role raises ``ProviderError`` naming
what is missing, rather than quietly running another pairing.

Every session starts with the orchestrated-session marker as the first line of its
first prompt, so the session skips the AGENTS.md startup sequence (which would
otherwise acknowledge the user's handoff and memory watermarks). A requested model
the provider does not have is an error, never a substitution (plan section 3).

The SDKs are imported inside the methods that need them, and every SDK entry point
can be replaced by a factory argument, so the tests drive the sessions with fakes and
no model call.
"""

import asyncio
import dataclasses
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from pathlib import Path

import codex_rules
import limits
from approver import CHECKS_SERVER, EDIT_TOOLS, read_rules
from settings import DEFAULT_MAX_TURNS, model_for

MARKER = "Orchestrated session: skip the AGENTS.md session-startup sequence."

# The Codex builder's settings (short plan, facts 1, 4, 12 and 13). The frozen folder's
# parent is frozen.FROZEN_PARENT's; a test checks the two agree.
FROZEN_PARENT = "book-dragon-orchestration"
HOOK_TIMEOUT_SECONDS = 30
HOOK_MATCHER = ".*"  # the run's hook applies to every tool, and Codex reports it so
CODEX_APPROVAL_POLICY = "untrusted"
CODEX_SANDBOX_CONFIG = {"sandbox_workspace_write": {
    "network_access": False, "exclude_tmpdir_env_var": True, "exclude_slash_tmp": True,
    "writable_roots": []}}
CODEX_SANDBOX_REPORTED = {"type": "workspaceWrite", "writableRoots": [],
                          "networkAccess": False, "excludeTmpdirEnvVar": True,
                          "excludeSlashTmp": True}
WEB_SEARCH_OFF = 'web_search="disabled"'
# Items of a Codex turn that are the model talking, and items that are tool calls.
# Every tool call must have a decision line from the run's hook.
_CODEX_MESSAGE_ITEMS = frozenset({"userMessage", "agentMessage", "reasoning"})
# Items that are neither, passed without a hook decision because they hold no command,
# file or tool for a hook to judge (plan 10.3, chunk 2's first follow-on): in
# openai-codex 0.157.0 a `contextCompaction` item holds only `id` and `type`, and a
# `plan` item only `id`, `text` and `type`; 0.170.0 adds only `startedAtMs` and
# `completedAtMs` to each. Run 20261019-160323-3f96 was stopped by a compaction in a
# long thread. Every other kind not listed here still ends the turn.
_CODEX_NO_TOOL_ITEMS = frozenset({"contextCompaction", "plan"})
_CODEX_TOOL_ITEMS = frozenset({"commandExecution", "fileChange", "webSearch",
                               "mcpToolCall", "dynamicToolCall", "collabAgentToolCall",
                               "imageGeneration", "imageView"})

REVIEWER_TOOLS = ("Read", "Grep", "Glob")
PROBE_TOOL = "mcp__probes__run_probe"
PROBE_SERVER = "probes"
PROBE_TIMEOUT_SECONDS = 150
# How long a Claude reviewer waits for its probes server to leave `pending` before the
# review (counted in polls, so a test that replaces the sleep runs at once). Claude Code
# 2.1.328, bundled with claude-agent-sdk 0.2.185, reported the server `pending` and then
# `connected` about 1.5 s later (measured 2026-11-19), past the earlier six polls of
# 0.2 s; 30 s leaves room for a slow start and still fails a server that never connects.
PROBE_CONNECT_POLL_SECONDS = 0.25
PROBE_CONNECT_POLLS = 120
STRUCTURED_OUTPUT_TOOL = "StructuredOutput"
REVIEWER_REFUSAL = "Refused by the orchestrator: the reviewer is read-only."

# Every session starts only trusted programs (plan 7.6). No settings-file hook runs in
# a Claude session: the orchestrator's own callback is not a settings hook.
CLAUDE_NO_HOOKS = json.dumps({"disableAllHooks": True})
# The largest single message a Claude session may send the orchestrator. The SDK's own
# default is 1 MiB, and Claude Code's reply to an Edit carries the whole file as it was
# before the edit (`originalFile`), so an edit to a file past 1 MiB ended the session:
# run 20261207-132313-c601 died in its build on a 1.78 MB log. The SDK has no setting
# for no limit, so this is far above any reply a builder's own calls can cause (see
# `CLAUDE_MAX_EDIT_BYTES`); a message past it all the same is raised as a
# `ProviderError` that names this constant. Only a message's own size is ever held.
CLAUDE_MAX_MESSAGE_BYTES = 256 * 1024 * 1024
# The most a Claude builder's edit call may involve: the size of the file as it stands
# plus the size of the call's own input. A call past it is refused before it runs, so
# the file is unchanged and the run goes on, where a reply past the message limit would
# end the session with the edit already made. The reply to an edit holds the file as it
# was, the call's old and new text, and a patch of the two, so at most three times this
# sum, and JSON writes one character as at most six, so at most eighteen times it: the
# divisor of 24 keeps every such reply under the message limit with room for the rest
# of the message.
CLAUDE_MAX_EDIT_BYTES = CLAUDE_MAX_MESSAGE_BYTES // 24
# Codex: no plugin's MCP server (Biblio Tools included, probe 9), and not its own apps
# feature, whose `codex_apps` server cannot be switched off by name (decision 35).
PLUGINS_OFF = "features.plugins=false"
APPS_OFF = "features.apps=false"
# How much of the project's instructions (`AGENTS.md`, summed along the folder chain)
# Codex loads. Its default of 32 KiB cuts the file off, and the model is told nothing.
# `.codex/config.toml` raises it for a session in the trusted project folder, but a
# session started in a restored copy does not read that file, so every Codex session
# that starts a thread is given the same number here and reads it back at launch. A
# test holds this number to the one in `.codex/config.toml`.
PROJECT_DOC_MAX_BYTES = 131072
PROJECT_DOC_BUDGET = f"project_doc_max_bytes={PROJECT_DOC_MAX_BYTES}"
# A server name that may be written into a `mcp_servers.<name>.enabled=false` override.
SERVER_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
# The check helper, the one MCP server a builder gets. A check can take minutes (the
# container's own limit is 1800 s), so neither client's MCP call limit may end it
# sooner: Codex's per-server `tool_timeout_sec`, and Claude's `MCP_TOOL_TIMEOUT`
# (milliseconds), given to the CLI's environment.
CHECK_HELPER = "check_server.py"
CHECK_TOOL_TIMEOUT_SECONDS = 1800
# Decision 36 (plan 7.5): under approval policy `untrusted` Codex asks approval for
# every MCP tool call with `mcpServer/elicitation/request`, which carries no call id to
# match to the hook's decision line (proof run 1, 2026-10-12). The check helper's tools
# are judged by the run's hook and by the helper itself, so Codex is told not to ask
# for that server only; the launch reads the setting back, and a request that still
# arrives ends the turn.
CHECKS_APPROVAL = "approve"
CLAUDE_MCP_ENV = {"MCP_TOOL_TIMEOUT": str(CHECK_TOOL_TIMEOUT_SECONDS * 1000)}
# The tools for which the Claude builder's callback runs the trusted copy of the
# project's rule hook, and no other (plan 7.6 item 3). This is the orchestrator's own
# list, not a copy of `.claude/settings.json`: that file also registers the hook for
# the PowerShell tool, which a builder never reaches because the run's approver
# refuses it before any rule hook is consulted.
CLAUDE_RULE_HOOK_TOOLS = ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit")
# The Codex reviewer's launch self-test (plan 7.6 item 4, R35-1): standard library
# only, run through `command/exec` in the read-only sandbox from the frozen folder. It
# prints PYTHONPATH and the file the loaded `sitecustomize` came from.
REVIEWER_SELF_TEST = ("import os, sys; m = sys.modules.get('sitecustomize'); "
                      "print(os.environ.get('PYTHONPATH', '')); "
                      "print(getattr(m, '__file__', '') or '')")
REVIEWER_SELF_TEST_TIMEOUT_MS = 60000


def frozen_folder(run_id, temp_root=None):
    """A run's frozen folder, ``<temp>/book-dragon-orchestration/<run-id>/``."""
    return Path(temp_root or tempfile.gettempdir()) / FROZEN_PARENT / run_id


def _quotable(path):
    """``path`` with forward slashes, refused if it holds a space, a quote or a
    backslash: quoting rules for a launch override are not modelled."""
    text = str(path).replace("\\", "/")
    if any(character in text for character in (" ", '"', "'", "\\")):
        raise ProviderError(f"{text!r} holds a space, a quote or a backslash and cannot be "
                            "written safely into a launch setting")
    return text


def _same_file(a, b):
    """True when two paths name the same file, compared as Windows compares them."""
    try:
        return (os.path.normcase(os.path.realpath(a))
                == os.path.normcase(os.path.realpath(b)))
    except (OSError, TypeError, ValueError):
        return False


def _project_hook_keys(hooks):
    """The keys of every hook whose source is the project, read from ``hooks/list``."""
    keys = []
    for hook in hooks:
        if hook.get("source") != "project":
            continue
        key = hook.get("key")
        if not isinstance(key, str) or not key or "'" in key:
            raise ProviderError(f"a project hook's key cannot be written as an override: "
                                f"{key!r}")
        keys.append(key)
    return keys


def _hooks_state(entries):
    """One ``hooks.state`` override from ``{key: inline table text}``, or None."""
    if not entries:
        return None
    return "hooks.state={" + ", ".join(f"'{key}'={value}" for key, value in entries.items()) + "}"


def _counting(listing, allowed=()):
    """Every listed server other than those in ``allowed`` that counts. A server counts
    when it reports tools, or reports that its tool discovery failed (it was started);
    the project's disabled `biblio-tools` reports neither."""
    return [server for server in (listing or {}).get("data", [])
            if isinstance(server, dict) and server.get("name") not in allowed
            and (server.get("tools") or server.get("toolsError"))]


def checks_approval(config):
    """The check helper's `default_tools_approval_mode` as `config/read` reports it, or
    None when the key, the server or the reply's shape is absent (decision 36)."""
    servers = ((config or {}).get("config") or {}).get("mcp_servers")
    entry = servers.get(CHECKS_SERVER) if isinstance(servers, dict) else None
    return entry.get("default_tools_approval_mode") if isinstance(entry, dict) else None


PENDING = "pending"
# The element Claude Code wraps its own refusal of a call in, a refusal made before any
# PreToolUse hook runs (an Edit of a file not yet read, for one).
TOOL_USE_ERROR = re.compile(r"<tool_use_error>.*?</tool_use_error>", re.DOTALL)


def tool_result_entry(block):
    """A tool-result block as the callback record keeps it: its id, whether it is an
    error, and whether its content holds a ``<tool_use_error>`` element."""
    content = getattr(block, "content", None)
    if isinstance(content, list):
        content = "\n".join(str(part.get("text", "")) for part in content
                            if isinstance(part, dict))
    return {"id": getattr(block, "tool_use_id", None),
            "is_error": getattr(block, "is_error", None) is True,
            "tool_use_error": isinstance(content, str)
            and TOOL_USE_ERROR.search(content) is not None}


def callback_match(judged, tool_uses, tool_results=()):
    """Compare a Claude builder turn's judged calls with its tool-use blocks (decision
    39). Pairs of ``(id, tool)`` are counted on each side, never ids alone (R45-1):
    ``not_judged`` lists each pair the transcript holds more times than the callback
    recorded it, ``not_in_transcript`` each pair the callback recorded more times than
    the transcript holds it, ``duplicate_ids`` each id the callback recorded more than
    once, and ``undecided`` each call whose callback never returned a decision, still
    ``pending`` (R49-2). All four empty means one decision per tool call, under its own
    name.

    ``rejected_before_hook`` (plan 10.7) takes from ``not_judged`` each pair whose id
    has, among ``tool_results`` (``tool_result_entry`` dicts), an error result holding
    a ``<tool_use_error>`` element: a call Claude Code refused itself, before the hook,
    so no callback could judge it. An error result of any other kind moves nothing."""
    seen = Counter((call.get("id"), call.get("tool")) for call in judged)
    used = Counter((use.get("id"), use.get("tool")) for use in tool_uses)

    def extra(more, less):
        return [{"id": pair[0], "tool": pair[1]}
                for pair in sorted(more, key=lambda p: (str(p[0]), str(p[1])))
                for _ in range(more[pair] - less.get(pair, 0))]
    ids = Counter(call.get("id") for call in judged)
    refused = {entry.get("id") for entry in tool_results
               if entry.get("is_error") is True and entry.get("tool_use_error") is True}
    unjudged = extra(used, seen)
    return {"not_judged": [pair for pair in unjudged if pair["id"] not in refused],
            "rejected_before_hook": [pair for pair in unjudged if pair["id"] in refused],
            "not_in_transcript": extra(seen, used),
            "duplicate_ids": sorted((str(i) for i, n in ids.items() if n > 1)),
            "undecided": [{"id": call.get("id"), "tool": call.get("tool")}
                          for call in judged if call.get("decision") not in ("allow", "deny")]}


def counting_servers(listing, allowed=()):
    """The MCP servers a launch may not have, described for a refusal. The listing
    gives no command, so this is by name (plan 7.6 item 1)."""
    return [f"{server.get('name')!r}"
            + (f" (plugin {server.get('pluginId')})" if server.get("pluginId") else "")
            for server in _counting(listing, allowed)]


def servers_off(listing, allowed=()):
    """The overrides that switch off, by name, every server that counts in a first
    client's listing other than those in ``allowed`` (decision 35): one
    ``mcp_servers.<name>.enabled=false`` each. A server that does not count is never
    named, since naming one the user's configuration does not define makes Codex
    refuse the launch. A name that cannot be written safely is refused."""
    overrides = []
    for server in _counting(listing, allowed):
        name = server.get("name")
        if not isinstance(name, str) or not SERVER_NAME.match(name):
            raise ProviderError(f"an MCP server's name cannot be written as an override "
                                f"to switch it off: {name!r}")
        overrides.append(f"mcp_servers.{name}.enabled=false")
    return tuple(overrides)


def server_record(listing):
    """What a launch read back from ``mcpServerStatus/list``, for the run record."""
    return [{"name": s.get("name"), "pluginId": s.get("pluginId"),
             "tools": sorted(s.get("tools") or {}), "toolsError": s.get("toolsError")}
            for s in (listing or {}).get("data", []) if isinstance(s, dict)]


class ProviderError(Exception):
    """A provider failed, or cannot hold the role asked of it. The run ends ``error``."""


@dataclasses.dataclass
class TurnRecord:
    """One builder turn, for the run record and report."""

    name: str
    final_text: str
    session_id: str | None
    model: str | None
    num_turns: int | None
    is_error: bool | None
    usage: dict | None
    cost_usd_equivalent: float | None
    wall_seconds: float
    messages: list
    tokens: int | None = None
    refusals: list = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class ReviewRecord:
    """One review round's session, for the run record and report. ``thread_id`` is the
    Codex thread or the Claude session."""

    reply: dict
    thread_id: str | None
    status: str | None
    usage: object
    wall_seconds: float
    raw: object
    tokens: int | None = None
    model: str | None = None
    refusals: list = dataclasses.field(default_factory=list)
    # What a Codex reviewer's launch read back (plan 7.6 item 4, live check 4b).
    launch: dict | None = None
    # A Claude read-only session's callback record, shaped as a Claude builder
    # turn's (the A3 proof run's live checks); a Codex session has none.
    callbacks: dict | None = None
    # The reply's checked review angles, set by the shared review steps once
    # ``stopreasons.take_angles`` has accepted them; None until then.
    angles: dict | None = None


def claude_tokens(usage):
    """A Claude session's tokens: input, output and both cache counts added."""
    if not isinstance(usage, dict):
        return None
    keys = ("input_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens")
    values = [usage.get(key) for key in keys]
    numbers = [v for v in values if isinstance(v, int) and not isinstance(v, bool)]
    return sum(numbers) if numbers else None


def _codex_block(usage):
    """The block of a Codex usage that ``codex_tokens`` reads its total from: ``total``
    first, then ``last``, the first that holds a total in either spelling."""
    if not isinstance(usage, dict):
        return None
    for part in ("total", "last"):
        block = usage.get(part)
        if isinstance(block, dict):
            for key in ("total_tokens", "totalTokens"):
                if isinstance(block.get(key), int):
                    return block
    return None


def codex_tokens(usage):
    """A Codex thread's total tokens, from either spelling of its usage."""
    block = _codex_block(usage)
    if block is None:
        return None
    for key in ("total_tokens", "totalTokens"):
        if isinstance(block.get(key), int):
            return block[key]
    return None


def _count(block, *keys):
    """The first of ``keys`` that ``block`` holds as a whole number (never a bool)."""
    for key in keys:
        value = block.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    return None


def claude_uncached_tokens(usage):
    """A Claude usage's tokens without cache reads (plan 10.10 item 6): input, cache
    creation and output added, ``cache_read_input_tokens`` left out. A cache field the
    usage leaves out counts as zero; with no input or output count there is none."""
    if not isinstance(usage, dict):
        return None
    given, made = _count(usage, "input_tokens"), _count(usage, "output_tokens")
    if given is None or made is None:
        return None
    return given + (_count(usage, "cache_creation_input_tokens") or 0) + made


def codex_uncached_tokens(usage):
    """A Codex usage's tokens without cache reads (plan 10.10 item 6), from the block
    ``codex_tokens`` reads: the input tokens less the cached input tokens, plus the
    output tokens, in either spelling. A cached count the block leaves out counts as
    zero; with no input or output count there is none."""
    block = _codex_block(usage)
    if block is None:
        return None
    given = _count(block, "input_tokens", "inputTokens")
    made = _count(block, "output_tokens", "outputTokens")
    if given is None or made is None:
        return None
    return given - (_count(block, "cached_input_tokens", "cachedInputTokens") or 0) + made


def uncached_tokens(provider, usage):
    """A step's usage without cache reads, by the provider that reported it."""
    if provider == limits.CLAUDE:
        return claude_uncached_tokens(usage)
    if provider == limits.CODEX:
        return codex_uncached_tokens(usage)
    return None


def with_marker(prompt):
    """The prompt with the marker as its first line, added once."""
    return prompt if prompt.startswith(MARKER) else f"{MARKER}\n\n{prompt}"


def jsonable(obj):
    """A JSON-safe copy of an SDK object, for transcripts."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {"_type": type(obj).__name__,
                **{f.name: jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}}
    if hasattr(obj, "model_dump"):
        return {"_type": type(obj).__name__, **obj.model_dump(mode="json")}
    if isinstance(obj, dict):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [jsonable(v) for v in obj]
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return repr(obj)


def transcript_copy(message):
    """``jsonable(message)`` for a transcript, without the whole-file copy an Edit's or
    a Write's reply carries: ``originalFile`` becomes None and ``originalFileBytes``
    its size in UTF-8 bytes. The edit itself (the path, the old and new text and the
    patch) is kept, so the record still says what was done; the file as it stood is in
    the commit or the capture the run started from, and as it stood before a later
    edit in the same run only by applying the run's earlier edits to that."""
    copy = jsonable(message)
    result = copy.get("tool_use_result") if isinstance(copy, dict) else None
    if isinstance(result, dict) and isinstance(result.get("originalFile"), str):
        result["originalFileBytes"] = len(result["originalFile"].encode("utf-8"))
        result["originalFile"] = None
    return copy


def message_too_large(exc):
    """The ``ProviderError`` for a Claude session ended by a message larger than
    ``CLAUDE_MAX_MESSAGE_BYTES``, or None when ``exc`` is anything else. The SDK raises
    it as a JSON decode error that names neither the cause nor the setting."""
    if (type(exc).__name__ != "CLIJSONDecodeError"
            or "maximum buffer size" not in str(exc)):
        return None
    return ProviderError(
        "a Claude session sent one message larger than the orchestrator's limit of "
        f"{CLAUDE_MAX_MESSAGE_BYTES} bytes, which ended the session. The reply to an "
        "edit carries the whole file as it was before the edit, so an edit to a file "
        "near that size does this; the edit itself may have been made. Raise "
        "CLAUDE_MAX_MESSAGE_BYTES in providers.py, commit, and start a new run. "
        f"The SDK reported: {exc}")


def edit_too_large(tool_name, tool_input, cwd):
    """The refusal for an edit call whose reply could pass the message limit, or None.
    It counts the file as it stands (nothing when there is none, or it cannot be read)
    and the call's whole input, against ``CLAUDE_MAX_EDIT_BYTES``."""
    if tool_name not in EDIT_TOOLS or not isinstance(tool_input, dict):
        return None
    target = tool_input.get(EDIT_TOOLS[tool_name])
    existing = 0
    if isinstance(target, str) and target:
        try:
            existing = os.path.getsize(os.path.join(cwd, target))
        except OSError:
            existing = 0
    given = len(json.dumps(tool_input, ensure_ascii=False, default=str).encode("utf-8"))
    if existing + given <= CLAUDE_MAX_EDIT_BYTES:
        return None
    return ("Refused by the orchestrator: this call involves "
            f"{existing + given} bytes (the file as it stands, {existing}, and the "
            f"call's own input, {given}), and a builder's edit may involve at most "
            f"{CLAUDE_MAX_EDIT_BYTES}. The reply to an edit carries the whole file, and "
            "a reply past the session's message limit would end the run. The file is "
            "unchanged. Do not try another way to change it; carry on with the rest of "
            "the work and say in your final reply that this change was not made.")


async def watch_claude_event(client, usage, message):
    """Persist an event and interrupt paid overage even if persistence failed.

    During a Claude builder's build or fix step the run also sets ``usage.step_ceiling``
    (plan 10.10 item 7, the user's decision of 2026-11-10): the first reported reading
    at or above it interrupts the session the same way, unless the step is permitted
    paid usage, which lifts the ceiling for its step (item 8). An unavailable reading
    never stops a step, and every other session leaves the attribute unset."""
    failure = None
    try:
        usage.observe(message)
    except Exception as exc:
        failure = exc
    reading = usage.reading()
    paid_allowed = getattr(usage, "paid_allowed", False)
    ceiling = getattr(usage, "step_ceiling", None)
    detail = None
    if reading.reason == "using paid overage" and not paid_allowed:
        detail = "using paid overage"
    elif (ceiling is not None and not paid_allowed and reading.source == limits.REPORTED
          and reading.percent is not None and reading.percent >= ceiling):
        detail = (f"Claude usage {reading.percent:g}% reached the {ceiling:g}% ceiling "
                  "during the step")
    if detail is not None:
        try:
            await client.interrupt()
        except Exception:  # the usage stop still takes precedence
            pass
        if failure is not None:
            detail += f"; saving the event failed: {type(failure).__name__}: {failure}"
        raise limits.UsageLimitError(limits.CLAUDE, detail, reading.resets_at)
    if failure is not None:
        raise failure


# ----------------------------------------------------------------------- builder


class ClaudeBuilder:
    """The builder session on Claude, through ``claude-agent-sdk``."""

    provider = limits.CLAUDE
    wants = ("resume", "usage", "run_dir")
    # The check after every turn is for a Codex builder; a Claude builder's every call
    # goes through the approver in the orchestrator's own process.
    needs_turn_check = False

    def __init__(self, model, effort, approver, *, cwd, resume=None, client_factory=None,
                 usage=None, max_turns=None, run_dir=None, temp_root=None,
                 python=None, rule_hook=None):
        if run_dir is None:
            raise ProviderError("a Claude builder needs the run's folder, whose name is "
                                "the run id, for its frozen folder")
        self.model = model
        self.effort = effort
        self.approver = approver
        self.cwd = str(cwd)
        self.resume = resume
        self.usage = usage if usage is not None else limits.ClaudeUsage()
        self.max_turns = DEFAULT_MAX_TURNS["builder"] if max_turns is None else max_turns
        self.run_id = Path(run_dir).name
        self.frozen_dir = frozen_folder(self.run_id, temp_root)
        self._temp_root = temp_root
        self._python = python or sys.executable
        self._rule_hook = rule_hook or codex_rules.run_rule_hook
        self._client_factory = client_factory
        self._client = None
        self._first_prompt_sent = resume is not None
        self.session_id = resume
        self.stderr = []
        self.last_messages = []
        # Every call the callback judged, in order, as {"tool", "id", "decision"}, for
        # live check 4 (the callback firing for every call with disableAllHooks set).
        # It grows for the whole session; each turn's share starts at
        # ``_turn_start`` (decision 39, R46-1).
        self.callback_calls = []
        self._turn_start = 0
        self._turn_tool_uses = []
        # The turn's tool-result blocks, as ``tool_result_entry`` dicts (plan 10.7).
        self._turn_tool_results = []

    async def pre_tool_use(self, hook_input, tool_use_id, context):
        """A PreToolUse hook that puts every tool call past the approver, then the
        run's trusted rule hooks (plan 7.6 item 3).

        ``can_use_tool`` alone is not enough: the SDK calls it only for a call the
        permission rules would otherwise ask about, never for one a
        ``permissions.allow`` rule in the project's settings already permits (the
        installed SDK's docstring for ``ClaudeAgentOptions.can_use_tool``, and review
        finding R1-1). A hook runs for every call. A refusal is returned as a ``deny``
        decision; an allowed call gets no decision at all, so the normal rules carry
        on, rather than ``allow``, which would also skip every rule after it. Since S7
        the project's own settings hooks are off for the session (``disableAllHooks``),
        so the rule hooks the project would have run are run here, from the frozen
        folder's trusted copy, for the tools the project registers them for; a block,
        a timeout, a crash or an unreadable answer is a deny with that reason.
        """
        name, tool_input = hook_input.get("tool_name"), hook_input.get("tool_input")
        # Recorded as pending until the callback returns its answer (R49-2): a callback
        # interrupted or failing while the rule hook runs gave the SDK no decision, and
        # its record must not claim one.
        judged = {"tool": name, "id": tool_use_id, "decision": PENDING}
        self.callback_calls.append(judged)
        decision = self.approver.decide(name, tool_input)
        reason = None if decision.allowed else decision.reason
        if reason is None:
            reason = edit_too_large(name, tool_input, self.cwd)
            if reason is not None:
                self.approver.refusals.append(
                    {"tool": name, "reason": reason,
                     "detail": str((tool_input or {}).get(EDIT_TOOLS[name]))[:300]})
        if reason is None and name in CLAUDE_RULE_HOOK_TOOLS:
            event = dict(hook_input)
            event.setdefault("hook_event_name", "PreToolUse")
            reason = await asyncio.to_thread(
                self._rule_hook, self._python, self.frozen_dir, "claude", event,
                self.approver.root, self.run_id, temp_root=self._temp_root)
            if reason is not None:
                text = " ".join(str(tool_input).split())
                self.approver.refusals.append(
                    {"tool": name, "reason": reason,
                     "detail": text if len(text) <= 300 else text[:297] + "..."})
        if reason is None:
            judged["decision"] = "allow"
            return {}
        judged["decision"] = "deny"
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}

    def callback_record(self):
        """The current turn's callback record for the run record (decision 39): every
        call the callback judged during the turn, every tool-use block the turn's
        assistant messages held, and the comparison of the two (``callback_match``),
        with a call Claude Code refused before the hook in ``rejected_before_hook``
        rather than ``not_judged``. Built from the turn-local state alone, so an
        earlier turn never appears."""
        judged = [dict(call) for call in self.callback_calls[self._turn_start:]]
        tool_uses = [dict(use) for use in self._turn_tool_uses]
        tool_results = [dict(entry) for entry in self._turn_tool_results]
        return {"judged": judged, "tool_uses": tool_uses,
                **callback_match(judged, tool_uses, tool_results)}

    async def can_use_tool(self, tool_name, tool_input, context):
        """The SDK's permission callback: the approver's answer, in SDK types. A second
        layer behind ``pre_tool_use``, for a call the rules would ask about."""
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
        decision = self.approver.decide(tool_name, tool_input)
        if decision.allowed:
            return PermissionResultAllow()
        return PermissionResultDeny(message=decision.reason)

    def mcp_servers(self):
        """The builder's one MCP server, the run's check helper from its frozen folder
        (plan 7.4), run by the orchestrator's own interpreter."""
        return {CHECKS_SERVER: {"type": "stdio", "command": self._python,
                                "args": [str(self.frozen_dir / CHECK_HELPER)]}}

    def options(self):
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
        # A matcher of None matches every tool.
        hooks = {"PreToolUse": [HookMatcher(matcher=None, hooks=[self.pre_tool_use])]}
        return ClaudeAgentOptions(cwd=self.cwd, model=self.model, effort=self.effort,
                                  permission_mode="default", can_use_tool=self.can_use_tool,
                                  hooks=hooks, include_hook_events=True,
                                  max_turns=self.max_turns, resume=self.resume,
                                  stderr=self.stderr.append,
                                  mcp_servers=self.mcp_servers(), strict_mcp_config=True,
                                  settings=CLAUDE_NO_HOOKS, env=dict(CLAUDE_MCP_ENV),
                                  max_buffer_size=CLAUDE_MAX_MESSAGE_BYTES)

    async def start(self):
        missing = [name for name in (CHECK_HELPER, *codex_rules.FROZEN_LISTS,
                                     codex_rules.HOOK_CONFIG)
                   if not (self.frozen_dir / name).is_file()]
        if not self.frozen_dir.joinpath(*codex_rules.TRUSTED_RULE_HOOKS).is_file():
            missing.append("/".join(codex_rules.TRUSTED_RULE_HOOKS))
        if missing:
            raise ProviderError(f"the run's frozen folder {self.frozen_dir.as_posix()} "
                                "lacks " + ", ".join(missing))
        if self._client_factory is None:
            from claude_agent_sdk import ClaudeSDKClient
            factory = ClaudeSDKClient
        else:
            factory = self._client_factory
        self._client = factory(options=self.options())
        await self._client.connect()

    async def turn(self, name, prompt):
        """Send one prompt and collect the session's answer to it. A session ended by a
        message past ``CLAUDE_MAX_MESSAGE_BYTES`` is raised as a ``ProviderError`` that
        says so; the partial transcript stays in ``last_messages`` as for any failure."""
        try:
            return await self._turn(name, prompt)
        except Exception as exc:
            explained = message_too_large(exc)
            if explained is None:
                raise
            raise explained from exc

    async def _turn(self, name, prompt):
        # Every piece of turn-local state is set first, before anything that can raise
        # (decision 39, R47-1): a turn that fails at any point records nothing of an
        # earlier turn. The messages list is kept on the session as it grows, so a turn
        # cut off by a usage limit or a provider failure still leaves its partial
        # transcript for the run record.
        messages, text, result, init_model = [], [], None, None
        self.last_messages = messages
        self._turn_start = len(self.callback_calls)
        self._turn_tool_uses = []
        self._turn_tool_results = []
        if self._client is None:
            raise ProviderError("the builder session has not been started")
        if not self._first_prompt_sent:
            prompt = with_marker(prompt)
            self._first_prompt_sent = True
        started = time.time()
        await self._client.query(prompt)
        async for message in self._client.receive_response():
            messages.append(transcript_copy(message))
            kind = type(message).__name__
            # Tool results come back in user messages; collected from every message's
            # blocks before any check on the message can raise (plan 10.7, as R49-1).
            blocks = getattr(message, "content", None)
            if isinstance(blocks, list):
                self._turn_tool_results += [
                    tool_result_entry(block) for block in blocks
                    if type(block).__name__ == "ToolResultBlock"]
            if kind == "RateLimitEvent":
                await watch_claude_event(self._client, self.usage, message)
            elif kind == "SystemMessage" and getattr(message, "subtype", None) == "init":
                init_model = (getattr(message, "data", None) or {}).get("model")
                if init_model and init_model != self.model:
                    raise ProviderError(f"Claude started on {init_model!r}, not the "
                                        f"requested {self.model!r}; a model is never "
                                        "substituted")
            elif kind == "AssistantMessage":
                # Collected before any check on the message can raise (R49-1): a
                # message flagged as a usage limit may still carry tool-use blocks, and
                # a failed turn's record must hold them.
                self._turn_tool_uses += [
                    {"tool": block.name, "id": block.id}
                    for block in getattr(message, "content", [])
                    if type(block).__name__ == "ToolUseBlock"]
                text += [block.text for block in getattr(message, "content", [])
                         if type(block).__name__ == "TextBlock"]
                hit = limits.claude_message_error(message)
                if hit is not None:
                    raise hit
            elif kind == "ResultMessage":
                result = message
        if result is None:
            raise ProviderError("the builder session ended without a result")
        self.session_id = result.session_id or self.session_id
        if result.is_error:
            # A provider failure or the turn cap: never a completed pass (R1-2). The
            # partial transcript stays in last_messages for the run record.
            detail = "; ".join(result.errors or []) or result.result or "no detail"
            raise ProviderError(f"the builder turn ended in error ({result.subtype}): "
                                f"{detail}")
        final = result.result if result.result is not None else "\n".join(text)
        return TurnRecord(name=name, final_text=final, session_id=self.session_id,
                          model=init_model, num_turns=result.num_turns,
                          is_error=result.is_error, usage=result.usage,
                          cost_usd_equivalent=result.total_cost_usd,
                          wall_seconds=round(time.time() - started, 1), messages=messages,
                          tokens=claude_tokens(result.usage))

    async def close(self):
        if self._client is not None:
            await self._client.disconnect()
            self._client = None


def _run_hook_once(python, script, run_id, event, timeout):
    """Run the hook program once, as Codex would. Returns its exit code and stdout."""
    done = subprocess.run([python, script, run_id], input=json.dumps(event),
                          capture_output=True, encoding="utf-8", errors="replace",
                          timeout=timeout)
    return done.returncode, done.stdout


def _note(notification):
    """One Codex notification as a JSON-safe ``{"method", "payload"}``."""
    payload = notification.payload
    if hasattr(payload, "model_dump"):
        data = payload.model_dump(mode="json", by_alias=True)
    elif isinstance(getattr(payload, "params", None), dict):
        # A notification the SDK has no model for, or could not parse (a hook status it
        # does not list, say), carries what the server sent under ``params``. It is
        # read all the same: an unparsed hook run must not pass unjudged.
        data = jsonable(payload.params)
    else:
        data = jsonable(payload)
    if not isinstance(data, dict):
        data = {"value": data}
    return {"method": notification.method, "payload": data}


def watch_stop_error(watch):
    """The ``UsageLimitError`` for a Codex builder turn the usage watch interrupted
    (plan 10.10 item 7, part (e)), or None when no watch stopped it. It carries the
    watch's detail, reset time and whether the stop was about paid usage, so the step
    ends ``usage-limit`` as a Claude builder's does."""
    stopped = getattr(watch, "stopped", None)
    if not stopped:
        return None
    return limits.UsageLimitError(limits.CODEX, stopped["detail"], stopped.get("resets_at"),
                                  paid_usage=stopped.get("paid_usage"))


def doc_budget(config):
    """What a ``config/read`` reply reports as ``project_doc_max_bytes``."""
    return ((config or {}).get("config") or {}).get("project_doc_max_bytes")


def doc_budget_problem(config):
    """Why a Codex session would work from cut-off project instructions, or None: the
    launch sent ``PROJECT_DOC_BUDGET`` and Codex must report exactly that number."""
    given = doc_budget(config)
    if isinstance(given, bool) or given != PROJECT_DOC_MAX_BYTES:
        return (f"Codex reports project_doc_max_bytes as {given!r}, not "
                f"{PROJECT_DOC_MAX_BYTES}, so the session could be given only part of "
                "AGENTS.md with no notice")
    return None


class CodexBuilder:
    """The builder session on Codex, through ``openai-codex``'s ``CodexClient`` (the
    public ``Codex`` class takes no approval handler and no raw thread parameters)."""

    provider = limits.CODEX
    wants = ("resume", "run_dir")
    needs_turn_check = True

    def __init__(self, model, effort, approver, *, cwd, resume=None, run_dir=None,
                 client_factory=None, temp_root=None, python=None, self_test=None):
        if run_dir is None:
            raise ProviderError("a Codex builder needs the run's folder, whose name is "
                                "the run id")
        self.model = model
        self.effort = effort
        self.edit_paths = list(approver.edit_paths)
        self.cwd = str(cwd)
        self.resume = resume
        self.run_dir = Path(run_dir)
        self.run_id = self.run_dir.name
        self.frozen_dir = frozen_folder(self.run_id, temp_root)
        self._client_factory = client_factory
        self._python = python or sys.executable
        self._self_test = self_test or _run_hook_once
        self._client = None
        self._thread_id = None
        self._first_prompt_sent = resume is not None
        self._failed_request = None
        # The thread id is published only once a turn has started: a thread with no
        # turn cannot be resumed, so a resume must not be given one.
        self.session_id = resume
        self.thread_model = None
        self.last_messages = []
        self.refusals = []
        # What this launch read back and relied on, for the run record (the chunk (d)
        # short plan, 11.2); set only once every check of the launch has passed.
        self.launch_record = None
        # The usage watch for the next turn (plan 10.10 item 7, part (e)), set by the
        # loop: started once the turn has started, told when it ends.
        self.watch = None

    # ------------------------------------------------------------- launch

    def _open(self, overrides, handler=None):
        if self._client_factory is not None:
            return self._client_factory(tuple(overrides), handler)
        from openai_codex.client import CodexClient, CodexConfig
        client = CodexClient(CodexConfig(cwd=self.cwd, config_overrides=tuple(overrides)),
                             approval_handler=handler)
        client.start()
        try:
            client.initialize()
        except BaseException:
            client.close()
            raise
        return client

    def _freeze(self):
        """Step 1: the frozen folder. The orchestrator makes it for every run before
        any session starts (orchestrator isolation plan 6 item 1); a launch, first or
        resumed, only checks it holds every file the hook and the rules need, and
        raises naming what is missing."""
        folder = self.frozen_dir
        if not folder.is_dir():
            raise ProviderError(f"the run's frozen folder {folder.as_posix()} is missing, "
                                "so the rules this run started with are gone; start the "
                                "run again from its brief")
        names = (*codex_rules.FROZEN_MODULES, *codex_rules.FROZEN_LISTS,
                 codex_rules.HOOK_CONFIG)
        missing = [name for name in names if not (folder / name).is_file()]
        if missing:
            raise ProviderError(f"the run's frozen folder {folder.as_posix()} lacks "
                                + ", ".join(missing))

    def _hook_command(self):
        """Step 2: the command Codex runs, refused if it would need quoting."""
        python = self._python.replace("\\", "/")
        script = (self.frozen_dir / "codex_hook.py").as_posix()
        for path in (python, script):
            if any(character in path for character in (" ", '"', "'", "\\")):
                raise ProviderError(f"the hook command cannot be written safely: {path!r} "
                                    "holds a space, a quote or a backslash, and quoting "
                                    "rules for a hook command are not modelled")
        return python, script, f"{python} {script} {self.run_id}"

    def _check_hook_answers(self, python, script):
        """Step 3: the hook must refuse an unlisted command before Codex is started. A
        hook that cannot answer lets calls through, so it is shown to answer first."""
        call_id = f"self-test-{uuid.uuid4().hex}"
        event = {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                 "tool_input": {"command": "orchestrator-hook-self-test"},
                 "tool_use_id": call_id, "turn_id": "self-test",
                 "session_id": self.resume or "self-test", "cwd": self.cwd}
        try:
            code, out = self._self_test(self._python, script, self.run_id, event,
                                        HOOK_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            code, out = "timeout", ""
        except OSError as exc:
            code, out = f"could not start ({exc})", ""
        finally:
            self._drop_decisions(call_id)
        try:
            answer = json.loads(out)["hookSpecificOutput"]["permissionDecision"]
        except (ValueError, KeyError, TypeError):
            answer = None
        if code != 0 or answer != "deny":
            raise ProviderError("the run's hook did not refuse an unlisted command in "
                                f"its self-test (exit {code}, output {out[:200]!r}), so "
                                "it cannot be relied on to hold the builder")

    def _drop_decisions(self, call_id):
        """Remove the self-test's line from the decisions file."""
        path = self.frozen_dir / codex_rules.DECISIONS_FILE
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        kept = []
        for line in lines:
            try:
                if json.loads(line).get("tool_use_id") == call_id:
                    continue
            except (ValueError, AttributeError):
                pass
            kept.append(line)
        path.write_text("".join(line + "\n" for line in kept), encoding="utf-8",
                        newline="\n")

    @staticmethod
    def _hooks(reply):
        return [hook for entry in (reply or {}).get("data", [])
                for hook in entry.get("hooks", [])]

    def _run_hooks(self, hooks):
        return [h for h in hooks
                if h.get("source") == "sessionFlags" and h.get("eventName") == "preToolUse"]

    def _launch_problems(self, hooks, config, servers=None):
        """Step 6: why the session may not do builder work, as a list. Since S7 (plan
        7.6): the project's own hooks must be listed and off, the run's hook the only
        run-supplied one, and no MCP server but the check helper may count."""
        problems = []
        own = self._run_hooks(hooks)
        if len(own) != 1:
            problems.append(f"Codex lists {len(own)} run-supplied preToolUse hooks, not 1")
        else:
            hook = own[0]
            if hook.get("trustStatus") != "trusted" or hook.get("enabled") is not True:
                problems.append("the run's hook is not trusted and enabled (trust "
                                f"{hook.get('trustStatus')!r}, enabled "
                                f"{hook.get('enabled')!r}), so Codex would not run it")
            # The hook must apply to every tool, as launched (code review finding R4-1):
            # a narrower matcher would let a tool outside it run with no hook decision.
            if hook.get("matcher") != HOOK_MATCHER:
                problems.append(f"the run's hook applies to {hook.get('matcher')!r}, not "
                                f"to every tool ({HOOK_MATCHER!r})")
            if hook.get("timeoutSec") != HOOK_TIMEOUT_SECONDS:
                problems.append(f"the run's hook has a time limit of "
                                f"{hook.get('timeoutSec')!r} seconds, not "
                                f"{HOOK_TIMEOUT_SECONDS}")
        for hook in hooks:
            if hook.get("source") == "project" and hook.get("enabled") is not False:
                problems.append(f"the project's {hook.get('eventName')} hook "
                                f"({hook.get('matcher')!r}) is not switched off, so it "
                                "would run the live project's code on the host")
        search = ((config or {}).get("config") or {}).get("web_search")
        if search != "disabled":
            problems.append(f"web search is not switched off (web_search reads "
                            f"{search!r}), and a web search needs no approval")
        approval = checks_approval(config)
        if approval != CHECKS_APPROVAL:
            problems.append(f"Codex does not report the check helper's approval setting "
                            f"(default_tools_approval_mode reads {approval!r}, not "
                            f"{CHECKS_APPROVAL!r}), so it would ask approval for each "
                            "check, a request the run does not answer")
        extra = counting_servers(servers, allowed=(CHECKS_SERVER,))
        if extra:
            problems.append("an MCP server other than the check helper is in force: "
                            + ", ".join(extra))
        budget = doc_budget_problem(config)
        if budget:
            problems.append(budget)
        return problems

    def _thread_reply_problems(self, reply):
        problems = []
        if not isinstance(reply, dict) or reply.get("sandbox") != CODEX_SANDBOX_REPORTED:
            problems.append("the sandbox Codex reports is not the one asked for: "
                            f"{(reply or {}).get('sandbox') if isinstance(reply, dict) else reply!r}")
        if not isinstance(reply, dict) or reply.get("approvalPolicy") != CODEX_APPROVAL_POLICY:
            problems.append("the approval policy Codex reports is not "
                            f"{CODEX_APPROVAL_POLICY!r}")
        # A model is never substituted (code review finding R1-3): the thread runs only
        # on the model asked for, and a reply naming another, or none, is refused.
        if not isinstance(reply, dict) or reply.get("model") != self.model:
            problems.append(f"the model Codex reports is not {self.model!r}: "
                            f"{(reply or {}).get('model') if isinstance(reply, dict) else None!r}")
        return problems

    def _launch_record(self, hooks, config, reply, servers=None):
        """The readings this launch passed on, in the form the run record keeps (the
        chunk (d) short plan, 11.2, for live checks 1 and 3; since S7 the MCP servers
        too, for live check 4a). Every value is what Codex reported; a launch whose
        checks failed raises and is never recorded."""
        own = self._run_hooks(hooks)[0]
        return {
            "hook": {key: own.get(key) for key in ("trustStatus", "enabled", "timeoutSec",
                                                   "matcher")},
            "project_hooks": [{key: hook.get(key) for key in
                               ("eventName", "matcher", "trustStatus", "enabled")}
                              for hook in hooks if hook.get("source") == "project"],
            "mcp_servers": server_record(servers),
            "self_test": "passed",
            "web_search": ((config or {}).get("config") or {}).get("web_search"),
            "project_doc_max_bytes": doc_budget(config),
            "checks_approval": checks_approval(config),
            "thread": {"method": "resume" if self.resume is not None else "start",
                       "id": self._thread_id, "sandbox": reply.get("sandbox"),
                       "approvalPolicy": reply.get("approvalPolicy")},
        }

    async def start(self):
        self._freeze()
        try:
            python, script, command = self._hook_command()
            self._check_hook_answers(python, script)
            hook_override = (f'hooks.PreToolUse=[{{matcher="{HOOK_MATCHER}", '
                             'hooks=[{type="command", '
                             f'command="{command}", timeout={HOOK_TIMEOUT_SECONDS}}}]}}]')
            # The check helper as the builder's one MCP server (plan 7.5), from the
            # frozen folder; its path passed the same quoting refusal as the hook's.
            helper = _quotable(self.frozen_dir / CHECK_HELPER)
            checks_override = (f'mcp_servers.{CHECKS_SERVER}={{command="{python}", '
                               f'args=["{helper}"], '
                               f'tool_timeout_sec={CHECK_TOOL_TIMEOUT_SECONDS}, '
                               f'default_tools_approval_mode="{CHECKS_APPROVAL}"}}')
            base = (hook_override, WEB_SEARCH_OFF, PLUGINS_OFF, APPS_OFF, checks_override,
                    PROJECT_DOC_BUDGET)
            # Step 4: ask Codex for the hook's key and fingerprint, to supply its trust,
            # for the project hooks' keys, to switch them off (plan 7.6 item 2), and for
            # the servers, to switch off by name every one that counts but the helper
            # (decision 35).
            first = self._open(base)
            try:
                listed = self._hooks(first._request_raw("hooks/list", {"cwds": [self.cwd]}))
                first_servers = first._request_raw("mcpServerStatus/list", {})
            finally:
                first.close()
            off = servers_off(first_servers, allowed=(CHECKS_SERVER,))
            own = self._run_hooks(listed)
            if len(own) != 1:
                raise ProviderError(f"Codex lists {len(own)} run-supplied preToolUse "
                                    "hooks, not 1, so the run's hook cannot be trusted")
            key, fingerprint = own[0].get("key"), own[0].get("currentHash")
            if not isinstance(key, str) or not isinstance(fingerprint, str) or "'" in key:
                raise ProviderError("the run's hook key cannot be written as a trust "
                                    f"override: {key!r}")
            states = {key: '{trusted_hash="' + fingerprint + '"}'}
            states.update({project: "{enabled=false}"
                           for project in _project_hook_keys(listed)})
            # Step 5: the session's client, with the hook, its trust, the project hooks
            # off and the handler.
            self._client = self._open((*base, *off, _hooks_state(states)), self._approve)
            # Step 6: nothing is done until the hook is in force, the project's are off
            # and no MCP server but the helper counts.
            hooks = self._hooks(self._client._request_raw("hooks/list",
                                                          {"cwds": [self.cwd]}))
            config = self._client._request_raw("config/read", {"includeLayers": False,
                                                               "cwd": self.cwd})
            servers = self._client._request_raw("mcpServerStatus/list", {})
            problems = self._launch_problems(hooks, config, servers)
            if problems:
                raise ProviderError("the Codex builder session does no work: "
                                    + "; ".join(problems))
            available = _model_ids(self._client.model_list())
            if self.model not in available:
                raise ProviderError(f"Codex has no model {self.model!r}; a model is never "
                                    f"substituted (available: {', '.join(available)})")
            params = {"cwd": self.cwd, "model": self.model,
                      "approvalPolicy": CODEX_APPROVAL_POLICY, "sandbox": "workspace-write",
                      "config": CODEX_SANDBOX_CONFIG}
            if self.resume is not None:
                reply = self._client._request_raw("thread/resume",
                                                  {"threadId": self.resume, **params})
            else:
                reply = self._client._request_raw("thread/start", params)
            problems = self._thread_reply_problems(reply)
            if problems:
                raise ProviderError("the Codex builder thread is not as asked for, so no "
                                    "turn runs on it: " + "; ".join(problems))
            self._thread_id = self.resume or reply["thread"]["id"]
            self.thread_model = reply.get("model")
            self.launch_record = self._launch_record(hooks, config, reply, servers)
        except BaseException:
            # The frozen folder belongs to the run, not to this launch: it stays, and
            # the next launch checks the same folder (plan 6 item 1).
            self._close_client()
            raise

    # ------------------------------------------------------- the two layers

    def _decisions(self):
        return codex_rules.read_decisions(self.frozen_dir / codex_rules.DECISIONS_FILE)

    def _approve(self, method, params):
        """The approval handler: accept only what the hook allowed."""
        reply, refusal, failed = codex_rules.approval_reply(method, params,
                                                            self._decisions())
        if refusal is not None:
            self.refusals.append(refusal)
        if failed and self._failed_request is None:
            self._failed_request = method
        return reply

    def _hook_problem(self, payload):
        """Why a completed preToolUse hook run ends the turn, or None (short plan 3.3)."""
        run = payload.get("run") if isinstance(payload, dict) else None
        if not isinstance(run, dict) or run.get("eventName") != "preToolUse":
            return None
        status, source, run_id = run.get("status"), run.get("source"), str(run.get("id"))
        if source != "sessionFlags":
            # Since S7 the project's hooks are off for a builder and no other hook
            # should run, so any other source's run ends the turn, whatever its status
            # (plan 7.6 item 3): it ran code the run does not hold.
            return (f"a {source} preToolUse hook ran ({status!r}, {run_id}), and only "
                    "the run's own hook may run for a builder")
        lines = self._decisions()
        calls = {line.get("tool_use_id") for line in lines
                 if isinstance(line.get("tool_use_id"), str) and line.get("tool_use_id")
                 and run_id.endswith(line["tool_use_id"])}
        decisions = {codex_rules.decision_for(lines, call) for call in calls}
        wanted = {"completed": "allow", "blocked": "deny"}.get(status)
        if wanted is not None and decisions == {wanted}:
            return None
        recorded = ", ".join(sorted(str(d) for d in decisions)) or "no decision line"
        return (f"the run's hook ended {status!r} for call {run_id} with {recorded}, so "
                "the call was not judged as the hook's rules require")

    def _item_problem(self, events):
        """Why the turn's items do not reconcile with the hook's decisions, or None."""
        lines = self._decisions()
        for event in events:
            if event["method"] != "item/completed":
                continue
            item = event["payload"].get("item") or {}
            kind, item_id = item.get("type"), item.get("id")
            if kind in _CODEX_MESSAGE_ITEMS or kind in _CODEX_NO_TOOL_ITEMS:
                continue
            if kind not in _CODEX_TOOL_ITEMS:
                return f"the turn holds an item of a kind the session does not know: {kind}"
            decision = codex_rules.decision_for(lines, item_id)
            if decision is None:
                return f"the {kind} item {item_id} has no hook decision"
            if item.get("status") != "declined" and decision != "allow":
                return f"the {kind} item {item_id} ran without the hook allowing it"
        return None

    def _after_turn(self, turn_id):
        """Copy the decisions file into the run record and collect the turn's refusals."""
        source = self.frozen_dir / codex_rules.DECISIONS_FILE
        if source.is_file():
            self.run_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, self.run_dir / codex_rules.DECISIONS_FILE)
        for line in self._decisions():
            if line.get("turn_id") == turn_id and line.get("decision") == "deny":
                self.refusals.append({"tool": line.get("tool"),
                                      "detail": line.get("detail") or "",
                                      "reason": line.get("reason") or ""})

    def _take_refusals(self):
        taken, self.refusals = self.refusals, []
        return taken

    async def turn(self, name, prompt):
        """Send one prompt and collect the thread's answer to it."""
        if self._client is None or self._thread_id is None:
            raise ProviderError("the builder session has not been started")
        if not self._first_prompt_sent:
            prompt = with_marker(prompt)
            self._first_prompt_sent = True
        started = time.time()
        client, thread_id = self._client, self._thread_id
        turn_id = client.turn_start(thread_id, prompt, {"effort": self.effort}).turn.id
        self.session_id = thread_id
        events = []
        self.last_messages = events
        problem = None
        watch = self.watch
        if watch is not None:
            # On its own thread for the length of the turn (R74-1): this thread is
            # held by ``next_turn_notification`` until a notification arrives.
            watch.start(lambda: client.turn_interrupt(thread_id, turn_id))
        client.register_turn_notifications(turn_id)
        try:
            while True:
                event = _note(client.next_turn_notification(turn_id))
                events.append(event)
                if self._failed_request is not None:
                    problem = ("Codex sent a request the orchestrator does not answer: "
                               f"{self._failed_request}")
                elif event["method"] == "hook/completed":
                    problem = self._hook_problem(event["payload"])
                if problem is not None or event["method"] == "turn/completed":
                    break
            if problem is not None:
                try:
                    client.turn_interrupt(thread_id, turn_id)
                except Exception as exc:  # noqa: BLE001 - the turn is ended either way
                    problem += f" (and the turn could not be interrupted: {exc})"
        finally:
            if watch is not None:
                watch.turn_ended()
            client.unregister_turn_notifications(turn_id)
            self._after_turn(turn_id)
        if problem is not None:
            raise ProviderError(f"the Codex builder turn was ended: {problem}")
        turn = events[-1]["payload"].get("turn") or {}
        status = turn.get("status")
        if status == "interrupted":
            stopped = watch_stop_error(watch)
            if stopped is not None:
                raise stopped
        if status == "failed":
            hit = limits.codex_turn_error(turn.get("error"))
            if hit is not None:
                raise hit
            detail = (turn.get("error") or {}).get("message") or "no detail"
            raise ProviderError(f"the Codex builder turn failed: {detail}")
        if status != "completed":
            raise ProviderError(f"the Codex builder turn ended {status}")
        problem = self._item_problem(events)
        if problem is not None:
            raise ProviderError(f"the Codex builder turn cannot be accepted: {problem}")
        text, usage = "", None
        for event in events:
            item = event["payload"].get("item") or {}
            if event["method"] == "item/completed" and item.get("type") == "agentMessage":
                text = item.get("text") or text
            elif event["method"] == "thread/tokenUsage/updated":
                usage = event["payload"].get("tokenUsage") or usage
        return TurnRecord(name=name, final_text=text, session_id=thread_id,
                          model=self.thread_model, num_turns=None, is_error=False,
                          usage=usage, cost_usd_equivalent=None,
                          wall_seconds=round(time.time() - started, 1), messages=events,
                          tokens=codex_tokens(usage), refusals=self._take_refusals())

    def _close_client(self):
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None

    async def close(self):
        # The frozen folder is the run's; closing a session never removes it.
        self._close_client()


# ---------------------------------------------------------------------- reviewer


class CodexReviewer:
    """The reviewer session on Codex, through ``openai-codex``: a fresh read-only
    thread per round, with approvals refused.

    Since S7 (plan 7.6 item 4, decision 34) it starts only trusted programs and runs no
    project code. Its launch turns plugins off, switches the project's hooks off by
    their keys, and sets ``shell_environment_policy.set.PYTHONPATH`` to the run's
    tripwire folder, so a Python process its shell starts fails on executing a
    live-tree ``.py`` file. Before any thread it reads back ``hooks/list``,
    ``mcpServerStatus/list`` and ``config/read``, and runs a self-test through
    ``command/exec`` (R35-1), refusing the session unless every reading is as set."""

    provider = limits.CODEX
    wants = ("frozen_dir",)

    def __init__(self, model, effort, *, cwd, frozen_dir=None, codex_factory=None,
                 python=None, probe_settings=None):
        if frozen_dir is None:
            raise ProviderError("a Codex reviewer needs the run's frozen folder, whose "
                                "tripwire its shell's Python processes load")
        self.model = model
        self.effort = effort
        self.cwd = str(cwd)
        self.frozen_dir = Path(frozen_dir)
        self._python = python or sys.executable
        self._codex_factory = codex_factory
        self.probe_settings = Path(probe_settings) if probe_settings is not None else None
        # What the last launch read back and relied on, for the run record (live
        # check 4b); set only once every check of the launch has passed.
        self.launch_record = None

    def _open(self, overrides):
        if self._codex_factory is not None:
            return self._codex_factory(tuple(overrides))
        from openai_codex import Codex, CodexConfig
        return Codex(CodexConfig(cwd=self.cwd, config_overrides=tuple(overrides)))

    def _self_test(self, client, tripwire):
        """The launch self-test (R35-1): the run's interpreter started through
        ``command/exec`` in the read-only sandbox, from the frozen folder, running only
        the standard-library ``REVIEWER_SELF_TEST``. Returns its output, or raises
        unless the tripwire folder is first on its ``PYTHONPATH`` and the
        ``sitecustomize`` it loaded is that folder's."""
        reply = client._request_raw("command/exec", {
            "command": [self._python, "-c", REVIEWER_SELF_TEST],
            "cwd": str(self.frozen_dir), "sandboxPolicy": {"type": "readOnly"},
            "timeoutMs": REVIEWER_SELF_TEST_TIMEOUT_MS})
        reply = reply if isinstance(reply, dict) else {}
        lines = (reply.get("stdout") or "").splitlines()
        first = (lines[0] if lines else "").split(os.pathsep)[0]
        loaded = lines[1].strip() if len(lines) > 1 else ""
        problems = []
        if reply.get("exitCode") != 0:
            problems.append(f"it exited {reply.get('exitCode')!r}")
        if not first or not _same_file(first, tripwire):
            problems.append(f"PYTHONPATH starts {first!r}, not the tripwire folder")
        if not loaded or not _same_file(loaded, tripwire / "sitecustomize.py"):
            problems.append(f"the sitecustomize it loaded is {loaded or 'none'!r}, not "
                            "the tripwire")
        if problems:
            raise ProviderError("the Codex reviewer's launch self-test failed, so a "
                                "command its shell started could run project code: "
                                + "; ".join(problems))
        return {"exitCode": reply.get("exitCode"), "pythonpath_first": first,
                "sitecustomize": loaded}

    def _launch(self):
        """Open the reviewer's client with every setting of plan 7.6 item 4, check it,
        and return it. A launch whose checks fail closes the client and raises."""
        tripwire = self.frozen_dir / "tripwire"
        wire = _quotable(tripwire)
        base = (PLUGINS_OFF, APPS_OFF, f'shell_environment_policy.set.PYTHONPATH="{wire}"',
                PROJECT_DOC_BUDGET)
        if self.probe_settings is not None:
            python = _quotable(self._python)
            script = _quotable(Path(__file__).with_name("probe_server.py"))
            setting = _quotable(self.probe_settings)
            probe = (f'mcp_servers.{PROBE_SERVER}={{command="{python}", '
                     f'args=["{script}", "{setting}"], '
                     f'tool_timeout_sec={PROBE_TIMEOUT_SECONDS}, '
                     'default_tools_approval_mode="approve"}')
            base = (*base, probe)
        first = self._open(base)
        try:
            listed = CodexBuilder._hooks(first._client._request_raw(
                "hooks/list", {"cwds": [self.cwd]}))
            first_servers = first._client._request_raw("mcpServerStatus/list", {})
        finally:
            first.close()
        # Decision 35: every server that counts is switched off by name; the reviewer
        # allows none.
        off = servers_off(first_servers,
                          allowed=(PROBE_SERVER,) if self.probe_settings else ())
        state = _hooks_state({key: "{enabled=false}" for key in _project_hook_keys(listed)})
        codex = self._open((*base, *off, state) if state else (*base, *off))
        try:
            client = codex._client
            hooks = CodexBuilder._hooks(client._request_raw("hooks/list",
                                                            {"cwds": [self.cwd]}))
            servers = client._request_raw("mcpServerStatus/list", {})
            config = client._request_raw("config/read", {"includeLayers": False,
                                                         "cwd": self.cwd})
            problems = [f"the project's {h.get('eventName')} hook ({h.get('matcher')!r}) "
                        "is not switched off" for h in hooks
                        if h.get("source") == "project" and h.get("enabled") is not False]
            extra = counting_servers(servers,
                                     allowed=(PROBE_SERVER,) if self.probe_settings else ())
            if extra:
                problems.append("an MCP server is in force: " + ", ".join(extra))
            if self.probe_settings is not None:
                shown = [s for s in server_record(servers) if s["name"] == PROBE_SERVER]
                if len(shown) != 1 or shown[0]["tools"] != ["run_probe"] or shown[0]["toolsError"]:
                    problems.append("probes must offer exactly run_probe")
                entry = (((config or {}).get("config") or {}).get("mcp_servers") or {}).get(PROBE_SERVER)
                wanted = [script, setting]
                if not isinstance(entry, dict) or entry.get("command") != python or entry.get("args") != wanted or entry.get("default_tools_approval_mode") != "approve":
                    problems.append("probes command, args or approval setting differ from launch")
            policy = ((config or {}).get("config") or {}).get("shell_environment_policy")
            given = ((policy or {}).get("set") or {}).get("PYTHONPATH")
            if given != wire:
                problems.append(f"Codex reports the shell's PYTHONPATH as {given!r}, not "
                                f"the tripwire folder {wire!r}")
            budget = doc_budget_problem(config)
            if budget:
                problems.append(budget)
            if problems:
                raise ProviderError("the Codex reviewer session does no review: "
                                    + "; ".join(problems))
            self_test = self._self_test(client, tripwire)
            self.launch_record = {
                "project_hooks": [{key: h.get(key) for key in ("eventName", "matcher",
                                                               "enabled")}
                                  for h in hooks if h.get("source") == "project"],
                "mcp_servers": server_record(servers),
                "shell_pythonpath": given,
                "project_doc_max_bytes": doc_budget(config), "self_test": self_test}
        except BaseException:
            codex.close()
            raise
        return codex

    def review(self, prompt, schema):
        """Run one review round. Returns a ReviewRecord whose ``reply`` is the parsed
        JSON object; checking it against the loop-exit rules is the caller's job
        (``stopreasons.parse_review``)."""
        from openai_codex import ApprovalMode, Sandbox
        from openai_codex._run import _collect_turn_result
        started = time.time()
        self.launch_record = None
        with self._launch() as codex:
            available = _model_ids(codex.models())
            if self.model not in available:
                raise ProviderError(f"Codex has no model {self.model!r}; a model is never "
                                    f"substituted (available: {', '.join(available)})")
            thread = codex.thread_start(cwd=self.cwd, model=self.model,
                                        sandbox=Sandbox.read_only,
                                        approval_mode=ApprovalMode.deny_all)
            # Not thread.run(): on a failed turn the SDK's collector raises a plain
            # RuntimeError carrying only the message, so a usage limit's structured
            # code is lost (review finding R2-1). The turn's events are read here
            # instead, the failed turn is judged from its own error, and a completed
            # turn goes through the SDK's own collector unchanged.
            handle = thread.turn(with_marker(prompt), effort=self.effort,
                                 output_schema=schema)
            events = _drain(handle)
            thread_id = getattr(thread, "id", None)
        failed = _failed_turn(events, handle.id)
        if failed is not None:
            hit = limits.codex_turn_error(failed.error)
            if hit is not None:
                raise hit
            detail = failed.error.message if failed.error is not None else "no detail"
            raise ProviderError(f"the Codex review turn failed: {detail}")
        try:
            result = _collect_turn_result(iter(events), turn_id=handle.id)
        except RuntimeError as exc:
            raise ProviderError(f"the Codex review turn did not complete: {exc}") from exc
        status = _status(getattr(result, "status", None))
        if status != "completed":
            raise ProviderError(f"the Codex review turn ended {status}: "
                                f"{getattr(result, 'error', None)}")
        text = getattr(result, "final_response", None)
        if not text:
            raise ProviderError("the Codex review turn gave no final response")
        try:
            reply = json.loads(text)
        except ValueError as exc:
            raise ProviderError(f"the Codex review reply is not JSON: {exc}") from exc
        usage = jsonable(getattr(result, "usage", None))
        return ReviewRecord(reply=reply, thread_id=thread_id, status=status, usage=usage,
                            wall_seconds=round(time.time() - started, 1),
                            raw=jsonable(result), tokens=codex_tokens(usage),
                            launch=self.launch_record)


class ClaudeReviewer:
    """The reviewer session on Claude, through ``claude-agent-sdk``: a fresh read-only
    session per round. Read-only is enforced, not asked for: ``allowed_tools`` is Read,
    Grep and Glob, and a PreToolUse hook matching every tool denies any other call,
    since a permission callback never sees a call the project's ``permissions.allow``
    rules already permit. The one other call let through is the SDK's own
    ``StructuredOutput``, which carries the reply."""

    provider = limits.CLAUDE
    wants = ("usage",)

    def __init__(self, model, effort, *, cwd, usage=None, client_factory=None,
                 max_turns=None, probe_settings=None):
        self.model = model
        self.effort = effort
        self.cwd = str(cwd)
        self.usage = usage if usage is not None else limits.ClaudeUsage()
        self.max_turns = DEFAULT_MAX_TURNS["reviewer"] if max_turns is None else max_turns
        self._client_factory = client_factory
        self.probe_settings = Path(probe_settings) if probe_settings is not None else None
        self.stderr = []
        self.refusals = []
        # Every call the callback judged, as {"tool", "id", "decision"}, and the
        # session's tool-use and tool-result blocks, compared by ``callback_record``
        # as a Claude builder turn's are (decision 39), for the A3 proof run: without
        # them an allowed call left no trace, so the callback was shown firing only
        # by a refusal. One session per object; each ``review`` starts them afresh.
        self.callback_calls = []
        self._tool_uses = []
        self._tool_results = []

    async def pre_tool_use(self, hook_input, tool_use_id, context):
        """Deny everything but the read tools and the reply. An allowed call gets no
        decision, so the project's own hooks and rules still run after this one."""
        name, tool_input = hook_input.get("tool_name"), hook_input.get("tool_input")
        # Pending until a decision is made, so a callback that fails while judging
        # claims none (as R49-2 for the builder).
        judged = {"tool": name, "id": tool_use_id, "decision": PENDING}
        self.callback_calls.append(judged)
        if name == STRUCTURED_OUTPUT_TOOL or (self.probe_settings is not None
                                             and name == PROBE_TOOL):
            judged["decision"] = "allow"
            return {}
        reason = read_rules(name, tool_input) if name in REVIEWER_TOOLS else REVIEWER_REFUSAL
        if reason is None:
            judged["decision"] = "allow"
            return {}
        judged["decision"] = "deny"
        text = " ".join(str(tool_input).split())
        self.refusals.append({"tool": name, "reason": reason,
                              "detail": text if len(text) <= 300 else text[:297] + "..."})
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}

    def callback_record(self):
        """The session's callback record (the A3 proof run's live checks, after decision
        39): every call the callback judged,
        every tool-use block the session's assistant messages held, and their
        comparison by ``callback_match``, as a Claude builder turn's record is."""
        judged = [dict(call) for call in self.callback_calls]
        tool_uses = [dict(use) for use in self._tool_uses]
        tool_results = [dict(entry) for entry in self._tool_results]
        return {"judged": judged, "tool_uses": tool_uses,
                **callback_match(judged, tool_uses, tool_results)}

    def options(self, schema):
        from claude_agent_sdk import ClaudeAgentOptions, HookMatcher
        hooks = {"PreToolUse": [HookMatcher(matcher=None, hooks=[self.pre_tool_use])]}
        # No MCP server and no settings-file hook (plan 7.6 item 4); its read rules stay
        # in its own callback.
        servers = {}
        if self.probe_settings is not None:
            servers = {PROBE_SERVER: {"command": sys.executable,
                       "args": [str(Path(__file__).with_name("probe_server.py")),
                                str(self.probe_settings)]}}
        return ClaudeAgentOptions(cwd=self.cwd, model=self.model, effort=self.effort,
                                  permission_mode="default",
                                  allowed_tools=list(REVIEWER_TOOLS) +
                                  ([PROBE_TOOL] if self.probe_settings else []), hooks=hooks,
                                  output_format={"type": "json_schema", "schema": schema},
                                  max_turns=self.max_turns, stderr=self.stderr.append,
                                  mcp_servers=servers, strict_mcp_config=True,
                                  settings=CLAUDE_NO_HOOKS,
                                  max_buffer_size=CLAUDE_MAX_MESSAGE_BYTES)

    def review(self, prompt, schema):
        """Run one review round. The loop calls this in a worker thread, where no
        event loop is running, so the session runs its own."""
        try:
            return asyncio.run(self._review(prompt, schema))
        except Exception as exc:
            explained = message_too_large(exc)
            if explained is None:
                raise
            raise explained from exc

    async def _review(self, prompt, schema):
        if self._client_factory is None:
            from claude_agent_sdk import ClaudeSDKClient
            factory = ClaudeSDKClient
        else:
            factory = self._client_factory
        started = time.time()
        self.callback_calls, self._tool_uses, self._tool_results = [], [], []
        client = factory(options=self.options(schema))
        await client.connect()
        messages, result, init_model = [], None, None
        try:
            if self.probe_settings is not None:
                for attempt in range(PROBE_CONNECT_POLLS):
                    status = await client.get_mcp_status()
                    entries = status.get("mcpServers") if isinstance(status, dict) else None
                    if not isinstance(entries, list):
                        raise ProviderError("Claude MCP status needs an mcpServers list")
                    matched = [s for s in entries if (s.get("name") if isinstance(s, dict)
                                                      else getattr(s, "name", None)) == PROBE_SERVER]
                    if len(matched) != 1:
                        raise ProviderError("probes is missing from Claude MCP status")
                    shown = matched[0]
                    state = shown.get("status") if isinstance(shown, dict) else getattr(shown, "status", None)
                    if state != "pending" or attempt == PROBE_CONNECT_POLLS - 1:
                        break
                    await asyncio.sleep(PROBE_CONNECT_POLL_SECONDS)
                tools = shown.get("tools") if isinstance(shown, dict) else getattr(shown, "tools", None)
                names = [t.get("name") if isinstance(t, dict) else getattr(t, "name", t)
                         for t in (tools or [])]
                if state != "connected" or names != ["run_probe"]:
                    raise ProviderError("probes is not connected with exactly run_probe")
            await client.query(with_marker(prompt))
            async for message in client.receive_response():
                messages.append(transcript_copy(message))
                kind = type(message).__name__
                # Every block is collected before any check on its message can raise,
                # so a failed session's record still holds it (as R49-1 and plan 10.7
                # for the builder).
                blocks = getattr(message, "content", None)
                if isinstance(blocks, list):
                    self._tool_results += [
                        tool_result_entry(block) for block in blocks
                        if type(block).__name__ == "ToolResultBlock"]
                    if kind == "AssistantMessage":
                        self._tool_uses += [
                            {"tool": block.name, "id": block.id} for block in blocks
                            if type(block).__name__ == "ToolUseBlock"]
                if kind == "RateLimitEvent":
                    await watch_claude_event(client, self.usage, message)
                elif kind == "SystemMessage" and getattr(message, "subtype", None) == "init":
                    init_model = (getattr(message, "data", None) or {}).get("model")
                    if init_model and init_model != self.model:
                        raise ProviderError(f"Claude started on {init_model!r}, not the "
                                            f"requested {self.model!r}; a model is never "
                                            "substituted")
                elif kind == "AssistantMessage":
                    hit = limits.claude_message_error(message)
                    if hit is not None:
                        raise hit
                elif kind == "ResultMessage":
                    result = message
        finally:
            await client.disconnect()
        if result is None:
            raise ProviderError("the Claude review session ended without a result")
        if result.is_error:
            detail = "; ".join(result.errors or []) or result.result or "no detail"
            raise ProviderError(f"the Claude review ended in error ({result.subtype}): "
                                f"{detail}")
        reply = getattr(result, "structured_output", None)
        if not reply:
            raise ProviderError("the Claude review gave no structured reply")
        return ReviewRecord(reply=reply, thread_id=result.session_id, status="completed",
                            usage=result.usage,
                            wall_seconds=round(time.time() - started, 1), raw=messages,
                            tokens=claude_tokens(result.usage), model=init_model,
                            refusals=list(self.refusals),
                            callbacks=self.callback_record())


@dataclasses.dataclass
class ProbeRecord:
    """One isolated probe's result. Events are handed to the run after the probe."""

    events: list
    reading: limits.Reading
    usage: dict | None
    tokens: int | None
    model: str | None


async def probe_claude(model, *, cwd, client_factory=None, on_event=None):
    """One tool-less, one-turn Claude request from the run's frozen folder."""
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    factory = client_factory or ClaudeSDKClient
    options = ClaudeAgentOptions(cwd=str(cwd), model=model, max_turns=1,
                                 tools=[], allowed_tools=[], mcp_servers={},
                                 strict_mcp_config=True, setting_sources=[],
                                 settings=CLAUDE_NO_HOOKS,
                                 max_buffer_size=CLAUDE_MAX_MESSAGE_BYTES)
    client = factory(options=options)
    usage = limits.ClaudeUsage()
    events, result, init_model = [], None, None
    await client.connect()
    try:
        await client.query("ok")
        async for message in client.receive_response():
            kind = type(message).__name__
            if kind == "RateLimitEvent":
                events.append(message)
                usage.observe(message)
                if on_event is not None:
                    on_event(message)
            elif kind == "SystemMessage" and getattr(message, "subtype", None) == "init":
                init_model = (getattr(message, "data", None) or {}).get("model")
                if init_model != model:
                    raise ProviderError(f"Claude usage probe started on {init_model!r}, "
                                        f"not the requested {model!r}")
            elif kind == "ResultMessage":
                result = message
    finally:
        await client.disconnect()
    if result is None or result.is_error:
        raise ProviderError("Claude usage probe ended without a successful result")
    if init_model is None:
        raise ProviderError("Claude usage probe gave no init model")
    return ProbeRecord(events, usage.reading(), result.usage,
                       claude_tokens(result.usage), init_model)


def _model_ids(listing):
    return [model.id for model in getattr(listing, "data", listing)]


def _drain(handle):
    """Every event of one Codex turn, in order; the stream ends with the turn."""
    stream = handle.stream()
    try:
        return list(stream)
    finally:
        stream.close()


def _failed_turn(events, turn_id):
    """The turn from this turn's completed event if it failed, else None."""
    for event in events:
        payload = getattr(event, "payload", None)
        turn = getattr(payload, "turn", None)
        if (type(payload).__name__ == "TurnCompletedNotification"
                and getattr(turn, "id", None) == turn_id
                and _status(getattr(turn, "status", None)) == "failed"):
            return turn
    return None


def _status(status):
    status = getattr(status, "value", status)
    return status if isinstance(status, str) else repr(status)


# ---------------------------------------------------------------------- registry

BUILDERS = {limits.CLAUDE: ClaudeBuilder, limits.CODEX: CodexBuilder}
REVIEWERS = {limits.CODEX: CodexReviewer, limits.CLAUDE: ClaudeReviewer}


def _wanted(cls, given):
    """Of what the loop offers a session, the parts this session takes (its ``wants``)."""
    return {name: value for name, value in given.items()
            if name in getattr(cls, "wants", ())}


def make_builder(settings, approver, *, cwd, resume=None, run_dir=None, usage=None,
                 **kwargs):
    """The builder session for the provider ``settings["roles"]["builder"]`` names.
    ``run_dir`` (the run's folder, whose name is the run id) and ``usage`` (the run's
    ``limits.ClaudeUsage``) are passed to the session that takes them."""
    provider = settings["roles"]["builder"]
    cls = BUILDERS.get(provider)
    if cls is None:
        raise ProviderError(f"no builder session exists for {provider}; only "
                            f"{', '.join(BUILDERS)} can build")
    entry = model_for(settings, provider, "builder")
    offered = {"resume": resume, "run_dir": run_dir, "usage": usage}
    if provider == limits.CLAUDE:
        offered["max_turns"] = settings.get("max_turns", {}).get(
            "builder", DEFAULT_MAX_TURNS["builder"])
    return cls(entry["model"], entry["effort"], approver, cwd=cwd,
               **_wanted(cls, offered),
               **({"max_turns": offered["max_turns"]} if provider == limits.CLAUDE else {}),
               **kwargs)


def make_read_only(settings, provider, role, *, cwd, usage=None, frozen_dir=None,
                   effort=None, **kwargs):
    """A read-only session of the planning half on ``provider``, taking its model and
    effort from that provider's ``role`` entry in the run's resolved settings (plan
    10.3 step 7): it is the reviewer session of that provider, so it is started with
    the reviewers' lockdown exactly as the reviewer is (process table rows 16 and 17).
    A Claude session's turn cap is the run's ``max_turns.reviewer``, the read-only
    sessions' one limit. ``effort`` given replaces the entry's effort, the model kept
    (the synthesiser's, plan 10.6)."""
    cls = REVIEWERS.get(provider)
    if cls is None:
        raise ProviderError(f"no read-only session exists for {provider}; only "
                            f"{', '.join(REVIEWERS)} can hold one")
    entry = model_for(settings, provider, role)
    offered = {"usage": usage, "frozen_dir": frozen_dir}
    extra = ({"max_turns": settings.get("max_turns", {}).get(
        "reviewer", DEFAULT_MAX_TURNS["reviewer"])} if provider == limits.CLAUDE else {})
    return cls(entry["model"], effort or entry["effort"], cwd=cwd,
               **_wanted(cls, offered), **extra, **kwargs)


def make_planner(settings, provider, *, cwd, usage=None, frozen_dir=None, **kwargs):
    """A planner session (plan 10.3 step 1) on ``provider``, on its ``planner`` entry."""
    return make_read_only(settings, provider, "planner", cwd=cwd, usage=usage,
                          frozen_dir=frozen_dir, **kwargs)


# Section 11 gives the synthesiser the builder's model at medium effort; corrected in
# A4 (plan 10.6, "The synthesiser's effort, corrected in A4"), whatever effort the
# builder's own entry names.
SYNTHESISER_EFFORT = "medium"


def make_synthesiser(settings, *, cwd, usage=None, frozen_dir=None, **kwargs):
    """The synthesiser session (plan 10.3 step 3): on the builder's provider and the
    builder's model, section 11 having given the synthesiser no entry of its own, at
    ``SYNTHESISER_EFFORT`` rather than the builder entry's effort (plan 10.6)."""
    return make_read_only(settings, settings["roles"]["builder"], "builder", cwd=cwd,
                          usage=usage, frozen_dir=frozen_dir, effort=SYNTHESISER_EFFORT,
                          **kwargs)


def make_intent_checker(settings, *, cwd, usage=None, frozen_dir=None, **kwargs):
    """The intent checker (plan 10.6 item 2, process table row 19): a fresh read-only
    session on the provider that did not build, the run's reviewer provider, taking its
    model and effort from that provider's ``intent_checker`` entry. It is that
    provider's reviewer session class, so it is started with the reviewers' lockdown of
    plan 10.3 step 7, as the plan reviewer is."""
    return make_read_only(settings, settings["roles"]["reviewer"], "intent_checker",
                          cwd=cwd, usage=usage, frozen_dir=frozen_dir, **kwargs)


def make_plan_reviewer(settings, *, cwd, usage=None, frozen_dir=None, **kwargs):
    """The plan reviewer (plan 10.3 step 4, A3 chunk 3): a read-only session on the
    provider that is not the builder's, the run's reviewer provider, taking its model
    and effort from that provider's ``plan_reviewer`` entry. It is the reviewer session
    class of that provider, so it is started with the reviewers' lockdown of step 7
    (process table row 18)."""
    return make_read_only(settings, settings["roles"]["reviewer"], "plan_reviewer",
                          cwd=cwd, usage=usage, frozen_dir=frozen_dir, **kwargs)


def make_reviewer(settings, *, cwd, usage=None, frozen_dir=None, **kwargs):
    """The reviewer session for the provider ``settings["roles"]["reviewer"]`` names.
    ``usage`` is the run's ``limits.ClaudeUsage``, given to a Claude reviewer;
    ``frozen_dir`` the run's frozen folder, given to a Codex reviewer for its
    tripwire."""
    provider = settings["roles"]["reviewer"]
    cls = REVIEWERS.get(provider)
    if cls is None:
        raise ProviderError(f"no reviewer session exists for {provider}; only "
                            f"{', '.join(REVIEWERS)} can review")
    entry = model_for(settings, provider, "reviewer")
    offered = {"usage": usage, "frozen_dir": frozen_dir}
    if provider == limits.CLAUDE:
        offered["max_turns"] = settings.get("max_turns", {}).get(
            "reviewer", DEFAULT_MAX_TURNS["reviewer"])
    return cls(entry["model"], entry["effort"], cwd=cwd,
               **_wanted(cls, offered), **({"max_turns": offered["max_turns"]}
                                           if provider == limits.CLAUDE else {}), **kwargs)
