#!/usr/bin/env python3
"""
verify.py — Book Dragon setup verification (doctor pattern).

Checks that the project environment is correctly configured for a given AI.
Returns structured results: each check gets PASS, FAIL, or WARN status.

Usage:
  python workflows/biblio-tools/scripts/verify.py --ai "Claude Code"
  python workflows/biblio-tools/scripts/verify.py --ai "Codex CLI" --json
  python workflows/biblio-tools/scripts/verify.py --list
  python workflows/biblio-tools/scripts/verify.py --ai "Codex Desktop" --dry-run

Standard library only (no MCP dependency), so it runs before the project
environment exists. The project's Python floor is PYTHON_FLOOR below.
"""

import argparse
import importlib.util
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent.parent.parent

# The project's Python floor. It is the version the project runs, so every
# ordinary test run tests it; check_python_version warns when that stops being
# true. setup.py and web-research's run.py state the same floor.
PYTHON_FLOOR = (3, 14)

# ---------------------------------------------------------------------------
# AI requirements mapping
# ---------------------------------------------------------------------------
# Each entry maps an AI name to its requirements.
# wrapper:      path to the AI's wrapper/instruction file (relative to project root)
# mcp_support:  whether the AI supports MCP (and should have .mcp.json configured)
# config_files: additional config files the AI needs (relative to project root)
# agents_md:    how the AI loads AGENTS.md: "native" or "import"
#
# Supported: Claude and Codex. Antigravity CLI is a stub; its readiness_blocker
# replaces the MCP checks with a not-built WARN.
# Retired AIs (Gemini CLI, Copilot, Cursor, Windsurf, Devin, Cline, Aider,
# OpenCode) were removed on 2026-12-03; their config files are in archived/.

AI_REQUIREMENTS: dict = {
    "Claude Code": {
        "wrapper": "CLAUDE.md",
        "mcp_support": True,
        "config_files": [".claude/settings.json"],
        "agents_md": "native",
        "mcp_config": ("mcp-json", ".mcp.json"),
    },
    "Claude Cowork": {
        "wrapper": "CLAUDE.md",
        "mcp_support": True,
        "config_files": [".claude/settings.json"],
        "agents_md": "native",
        "mcp_config": ("mcp-json", ".mcp.json"),
    },
    # Stub only: kept as a placeholder, not built out or tested, so
    # readiness_blocker reports it as not built until it is.
    "Antigravity CLI": {
        "wrapper": "GEMINI.md",
        "mcp_support": False,
        "config_files": [],
        "agents_md": "import",
        "readiness_blocker": (
            "Antigravity MCP migration is not implemented or live-verified. "
            "The expected workspace config is .agents/mcp_config.json; see "
            "the Antigravity CLI stub section in AGENT-SETUP.md."
        ),
    },
    "Codex CLI": {
        "wrapper": None,
        "mcp_support": True,
        "config_files": [".codex/config.toml"],
        "agents_md": "native",
        "mcp_config": ("codex-toml", ".codex/config.toml"),
    },
    "Codex Desktop": {
        "wrapper": None,
        "mcp_support": True,
        "config_files": [".codex/config.toml"],
        "agents_md": "native",
        "mcp_config": ("codex-toml", ".codex/config.toml"),
    },
}


# ---------------------------------------------------------------------------
# Check functions
# ---------------------------------------------------------------------------

def check_agents_md() -> dict:
    """Check that AGENTS.md exists at the project root."""
    path = PROJECT_ROOT / "AGENTS.md"
    if path.exists():
        return {"check": "AGENTS.md exists", "status": "PASS", "detail": str(path.relative_to(PROJECT_ROOT))}
    return {"check": "AGENTS.md exists", "status": "FAIL", "detail": "AGENTS.md not found at project root."}


def floor_result(check: str, version: tuple, subject: str = "Python") -> dict:
    """Judge a (major, minor, micro) version against the project floor.

    Below the floor is a FAIL. Above it is a WARN, not a PASS: the floor is only
    tested because it is the version the project runs, so a newer interpreter
    means the stated floor is no longer being exercised by ordinary test runs.
    That WARN carries "surface": True, because session startup is otherwise
    silent on WARN-only results and this one exists to be seen.
    """
    version_str = ".".join(str(part) for part in version[:3])
    floor_str = f"{PYTHON_FLOOR[0]}.{PYTHON_FLOOR[1]}"
    running = tuple(version[:2])
    if running < PYTHON_FLOOR:
        return {"check": check, "status": "FAIL",
                "detail": f"{subject} {version_str} - {floor_str} or later required."}
    if running > PYTHON_FLOOR:
        return {"check": check, "status": "WARN", "surface": True,
                "detail": f"{subject} {version_str} is newer than the stated floor {floor_str}, "
                          "so the floor is no longer tested by ordinary runs. Raise the floor "
                          "to this version, or test the floor version separately."}
    return {"check": check, "status": "PASS", "detail": f"{subject} {version_str}"}


def check_python_version() -> dict:
    """Check the Python running this script against the project floor."""
    return floor_result(f"Python {PYTHON_FLOOR[0]}.{PYTHON_FLOOR[1]}+",
                        tuple(sys.version_info[:3]))


def check_wrapper_file(ai_name: str, wrapper_path: str | None) -> dict:
    """Check that the AI's wrapper file exists."""
    if wrapper_path is None:
        return {"check": "Wrapper file", "status": "PASS", "detail": f"{ai_name} reads AGENTS.md natively — no wrapper file needed."}
    path = PROJECT_ROOT / wrapper_path
    if path.exists():
        return {"check": "Wrapper file", "status": "PASS", "detail": wrapper_path}
    return {"check": "Wrapper file", "status": "FAIL", "detail": f"{wrapper_path} not found."}


def check_config_files(config_files: list) -> list:
    """Check that AI-specific config files exist."""
    results = []
    for config_path in config_files:
        path = PROJECT_ROOT / config_path
        if path.exists():
            results.append({"check": f"Config: {config_path}", "status": "PASS", "detail": config_path})
        else:
            results.append({"check": f"Config: {config_path}", "status": "FAIL", "detail": f"{config_path} not found."})
    return results


def _load_json(path: Path) -> dict:
    """Load a JSON config file."""
    return json.loads(path.read_text(encoding="utf-8"))


def load_mcp_command(config_kind: str, config_path: str) -> tuple[str, list[str], Path]:
    """Read the selected AI's native config and return its stdio command."""
    path = PROJECT_ROOT / config_path
    if not path.exists():
        raise FileNotFoundError(f"{config_path} not found")
    cwd = PROJECT_ROOT

    if config_kind == "mcp-json":
        server = _load_json(path).get("mcpServers", {}).get("biblio-tools")
        if not isinstance(server, dict):
            raise ValueError("biblio-tools is not registered under mcpServers")
        command = server.get("command")
        args = server.get("args", [])
    elif config_kind == "codex-toml":
        try:
            import tomllib
        except ImportError as exc:
            raise RuntimeError(
                "Python 3.11+ is required to parse Codex TOML config"
            ) from exc
        config = tomllib.loads(path.read_text(encoding="utf-8"))
        server = config.get("mcp_servers", {}).get("biblio-tools")
        if not isinstance(server, dict):
            raise ValueError("biblio-tools is not registered under mcp_servers")
        command = server.get("command")
        args = server.get("args", [])
        configured_cwd = server.get("cwd")
        if configured_cwd is not None:
            if not isinstance(configured_cwd, str) or not configured_cwd:
                raise ValueError("MCP cwd must be a non-empty string")
            cwd_path = Path(configured_cwd)
            cwd = cwd_path if cwd_path.is_absolute() else (path.parent / cwd_path).resolve()
    else:
        raise ValueError(f"Unsupported MCP config kind: {config_kind}")

    if not isinstance(command, str) or not command:
        raise ValueError("MCP command must be a non-empty string")
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("MCP args must be a list of strings")
    return command, args, cwd


def check_mcp_config(
    config_kind: str, config_path: str
) -> tuple[dict, tuple[str, list[str], Path] | None]:
    """Validate the selected AI's native MCP configuration."""
    try:
        command = load_mcp_command(config_kind, config_path)
    except (json.JSONDecodeError, OSError, RuntimeError, ValueError) as exc:
        return (
            {
                "check": f"MCP config ({config_path})",
                "status": "FAIL",
                "detail": str(exc),
            },
            None,
        )

    rendered = " ".join([command[0], *command[1]])
    return (
        {
            "check": f"MCP config ({config_path})",
            "status": "PASS",
            "detail": f"biblio-tools registered: {rendered}; cwd={command[2]}",
        },
        command,
    )


def _codex_cli_env() -> tuple[dict[str, str], str]:
    """Return an environment that points Codex CLI at the likely user config."""
    env = os.environ.copy()
    configured = env.get("CODEX_HOME")
    if configured:
        return env, configured

    candidates: list[Path] = []
    if os.name == "nt":
        userprofile = env.get("USERPROFILE")
        if userprofile:
            candidates.append(Path(userprofile) / ".codex")

    home = env.get("HOME")
    if home:
        candidates.append(Path(home) / ".codex")

    try:
        candidates.append(Path.home() / ".codex")
    except RuntimeError:
        pass

    seen: set[Path] = set()
    for candidate in candidates:
        candidate = candidate.resolve()
        if candidate in seen:
            continue
        seen.add(candidate)
        if (candidate / "config.toml").exists():
            env["CODEX_HOME"] = str(candidate)
            return env, str(candidate)

    fallback = str(candidates[0]) if candidates else ""
    if fallback:
        env["CODEX_HOME"] = fallback
    return env, fallback or "(not set)"


def check_codex_mcp_registry() -> dict:
    """Ask the Codex CLI registry whether the plugin-backed Biblio server is enabled."""
    # Run the path which() resolved, not the bare name: which() honours PATHEXT, so
    # on Windows it finds a `codex.cmd` shim (as Volta installs), while subprocess
    # given the bare name looks only for `codex.exe` and fails with WinError 2.
    codex = shutil.which("codex")
    if codex is None:
        return {
            "check": "Codex MCP registry",
            "status": "WARN",
            "detail": "codex executable not found on PATH; native registry check skipped.",
        }

    env, codex_home = _codex_cli_env()
    try:
        result = subprocess.run(
            [codex, "mcp", "get", "biblio_tools"],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "check": "Codex MCP registry",
            "status": "FAIL",
            "detail": f"codex mcp get biblio_tools failed from CODEX_HOME={codex_home}: {exc}",
        }

    output = "\n".join(part.strip() for part in [result.stdout, result.stderr] if part.strip())
    if result.returncode != 0:
        detail = output or f"codex exited with {result.returncode}"
        return {
            "check": "Codex MCP registry",
            "status": "FAIL",
            "detail": f"CODEX_HOME={codex_home}; {detail}",
        }

    if "biblio_tools" not in result.stdout or "enabled: true" not in result.stdout:
        return {
            "check": "Codex MCP registry",
            "status": "FAIL",
            "detail": f"CODEX_HOME={codex_home}; biblio_tools was not reported as enabled.",
        }

    return {
        "check": "Codex MCP registry",
        "status": "PASS",
        "detail": f"Codex CLI reports plugin-backed biblio_tools enabled from CODEX_HOME={codex_home}.",
    }


# ---------------------------------------------------------------------------
# Codex hook trust
# ---------------------------------------------------------------------------
# Codex runs a project hook only while its stored approval fingerprint matches
# the hook as written. Editing a hook's command silently switches it off until
# the user approves it again, which is how Codex ran unhooked from 2026-07-31 to
# 2026-09-23 with nothing reporting it. So this check asks Codex itself, through
# its app-server's hooks/list request, rather than re-deriving the fingerprint.

CODEX_HOOK_CHECK = "Codex hook trust"
CODEX_HOOK_TIMEOUT = 20


def _codex_binary() -> Path | None:
    """Find an installed Codex executable.

    Searched in order, taking the newest file in the first place that has one:
    `codex` on PATH, the Codex desktop app, then the VS Code Codex extension.
    """
    found = shutil.which("codex")
    if found:
        return Path(found)
    exe = "codex.exe" if os.name == "nt" else "codex"
    groups: list[list[Path]] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        groups.append(list((Path(local) / "OpenAI" / "Codex" / "bin").glob(f"*/{exe}")))
    try:
        home = Path.home()
    except RuntimeError:
        home = None
    if home is not None:
        groups.append(list((home / ".vscode" / "extensions").glob(f"openai.chatgpt-*/bin/*/{exe}")))
    for group in groups:
        files = [path for path in group if path.is_file()]
        if files:
            return max(files, key=lambda path: path.stat().st_mtime)
    return None


def _project_root_spellings() -> list[str]:
    """The project root as Codex may key it. Codex records approval against the
    path as spelled, and on Windows the same folder arrives as `C:` or `c:`
    depending on what opened it, so both spellings are checked."""
    root = str(PROJECT_ROOT)
    if os.name == "nt" and len(root) > 1 and root[1] == ":":
        return [root[0].upper() + root[1:], root[0].lower() + root[1:]]
    return [root]


def _project_codex_hooks() -> list[tuple[str, str | None]]:
    """The project hooks .codex/config.toml defines, as (event, matcher) pairs.

    One pair per command, because hooks/list reports one entry per command
    (its keys end `:<event>:<group>:<command>`), so the two lists compare
    directly. Empty when the file is absent or defines no hooks.
    """
    path = PROJECT_ROOT / ".codex" / "config.toml"
    if not path.is_file():
        return []
    # Imported here so verify.py still loads, and reports the floor FAIL, on a
    # Python too old to have tomllib.
    try:
        import tomllib
    except ImportError as exc:
        raise RuntimeError("Python 3.11+ is required to read .codex/config.toml") from exc

    hooks = tomllib.loads(path.read_text(encoding="utf-8")).get("hooks", {})
    if not isinstance(hooks, dict):
        return []
    defined = []
    for event, groups in hooks.items():
        if event == "state" or not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            commands = group.get("hooks")
            count = len(commands) if isinstance(commands, list) else 0
            defined.extend([(event, group.get("matcher"))] * count)
    return defined


def _hook_identity(event: str, matcher: str | None) -> tuple[str, str | None]:
    """A hook as both sides can name it: the config spells events `PreToolUse`
    and hooks/list spells them `preToolUse`."""
    return event.replace("_", "").lower(), matcher or None


def _hook_label(event: str, matcher: str | None) -> str:
    return event + (f" {matcher}" if matcher else "")


def _isolated_codex_hook_env(scratch: Path) -> dict[str, str]:
    """Copy only project trust and hook state into a writable Codex home.

    Codex creates temporary launcher files under CODEX_HOME even for a read-only
    hooks/list request. A restricted verifier can read the user's config but may
    not write there. Other global settings and credentials are not needed to
    judge this project's hooks and must not be copied into the scratch home.
    """
    env, home = _codex_cli_env()
    source = Path(home) / "config.toml"
    lines: list[str] = []
    if source.exists():
        try:
            import tomllib
        except ImportError as exc:
            raise RuntimeError("Python 3.11+ is required to read Codex hook approvals") from exc
        config = tomllib.loads(source.read_text(encoding="utf-8"))
        projects = config.get("projects", {})
        states = config.get("hooks", {}).get("state", {})
        if not isinstance(projects, dict) or not isinstance(states, dict):
            raise ValueError("Codex project trust or hook state is not a table")
        for name, item in projects.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                raise ValueError("Codex project trust entry is malformed")
            if "trust_level" not in item:
                continue
            trust = item["trust_level"]
            if not isinstance(trust, str):
                raise ValueError("Codex project trust level is malformed")
            lines.extend((f"[projects.{json.dumps(name, ensure_ascii=False)}]",
                          f"trust_level = {json.dumps(trust, ensure_ascii=False)}"))
        for name, item in states.items():
            if not isinstance(name, str) or not isinstance(item, dict):
                raise ValueError("Codex hook approval entry is malformed")
            has_hash = "trusted_hash" in item
            has_enabled = "enabled" in item
            if not (has_hash or has_enabled):
                raise ValueError("Codex hook state has no approval or enabled flag")
            if has_hash and not isinstance(item["trusted_hash"], str):
                raise ValueError("Codex hook approval hash is malformed")
            if has_enabled and not isinstance(item["enabled"], bool):
                raise ValueError("Codex hook enabled flag is malformed")
            lines.append(f"[hooks.state.{json.dumps(name, ensure_ascii=False)}]")
            if has_hash:
                lines.append(f"trusted_hash = {json.dumps(item['trusted_hash'], ensure_ascii=False)}")
            if has_enabled:
                lines.append(f"enabled = {str(item['enabled']).lower()}")
    (scratch / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    env["CODEX_HOME"] = str(scratch)
    return env


def _query_codex_hooks(command: list[str], cwds: list[str], timeout: float = CODEX_HOOK_TIMEOUT) -> list:
    """Ask a Codex app-server for its hooks list and return the `data` entries.

    Speaks the app-server's line-delimited JSON-RPC over stdio: initialize, the
    initialized notification, then hooks/list. No model is called.
    """
    scratch = tempfile.TemporaryDirectory(prefix="book-dragon-codex-hooks-",
                                          ignore_cleanup_errors=True)
    try:
        env = _isolated_codex_hook_env(Path(scratch.name))
        return _query_codex_hooks_in_env(command, cwds, timeout, env)
    finally:
        scratch.cleanup()


def _query_codex_hooks_in_env(command: list[str], cwds: list[str], timeout: float,
                              env: dict[str, str]) -> list:
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        cwd=PROJECT_ROOT,
        env=env,
    )
    lines: queue.Queue = queue.Queue()

    def read_lines() -> None:
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=read_lines, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout

    def send(message: dict) -> None:
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def wait_for(request_id: str):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no answer within {timeout:g} seconds")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                raise TimeoutError(f"no answer within {timeout:g} seconds") from None
            if line is None:
                raise RuntimeError("Codex closed the connection before answering")
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(message, dict) and message.get("id") == request_id:
                if "error" in message:
                    error = message["error"]
                    raise RuntimeError(error.get("message", str(error)) if isinstance(error, dict) else str(error))
                return message.get("result")

    try:
        send({"id": "bd-init", "method": "initialize", "params": {
            "clientInfo": {"name": "book_dragon_verify", "title": "Book Dragon setup verification",
                           "version": "1"},
            "capabilities": {"experimentalApi": True},
        }})
        wait_for("bd-init")
        send({"method": "initialized"})
        send({"id": "bd-hooks", "method": "hooks/list", "params": {"cwds": cwds}})
        result = wait_for("bd-hooks")
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            proc.kill()
        # The reader sees end-of-file once the process has gone; close its pipe
        # after it finishes so no file handle outlives the check.
        reader.join(timeout=2)
        if not reader.is_alive():
            proc.stdout.close()
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        raise ValueError("hooks/list answer had no data list")
    return result["data"]


def judge_codex_hooks(entries: list, defined: list, cwds: list) -> dict:
    """Turn a hooks/list answer into a check result.

    `defined` is what .codex/config.toml declares (see _project_codex_hooks)
    and `cwds` the path spellings asked about. Only the project's own hooks are
    judged; plugin hooks are the user's choice and are ignored. A defined hook
    Codex did not list will not run either, so it is a surfaced FAIL like an
    unapproved one, including when Codex lists none at all. A spelling Codex
    gave no answer for cannot be judged, so it is a surfaced WARN.
    """
    expected = Counter(_hook_identity(event, matcher) for event, matcher in defined)
    labels = {_hook_identity(event, matcher): _hook_label(event, matcher) for event, matcher in defined}
    blocked, missing, errors, answered = [], [], [], set()
    for entry in entries:
        cwd = entry.get("cwd", "?")
        answered.add(cwd)
        errors.extend(str(err.get("message", err)) if isinstance(err, dict) else str(err)
                      for err in entry.get("errors") or [])
        project = [hook for hook in entry.get("hooks") or [] if hook.get("source") == "project"]
        listed = Counter(_hook_identity(hook.get("eventName", "?"), hook.get("matcher"))
                         for hook in project)
        for identity, count in (expected - listed).items():
            missing.append(f"{labels[identity]}{f' x{count}' if count > 1 else ''} under {cwd}")
        for hook in project:
            status = hook.get("trustStatus")
            if status in ("trusted", "managed") and hook.get("enabled", True):
                continue
            name = _hook_label(hook.get("eventName", "?"), hook.get("matcher"))
            state = status if hook.get("enabled", True) else "disabled"
            blocked.append(f"{name} ({state}) under {cwd}")

    failures = []
    if blocked:
        failures.append(f"Codex will not run {len(blocked)} project hook(s): {'; '.join(blocked)}. "
                        "Fix: open Codex in this project, run /hooks, and approve each project "
                        "hook individually with t. Avoid 'trust all', which also approves plugin "
                        "hooks. See AGENT-SETUP.md, Codex hook approval.")
    if missing:
        failures.append(f"Codex does not list {len(missing)} project hook(s) that "
                        f".codex/config.toml defines, so will not run them: {'; '.join(missing)}. "
                        "Check that Codex trusts this project and is loading its config.")
    if failures:
        return {"check": CODEX_HOOK_CHECK, "status": "FAIL", "surface": True,
                "detail": " ".join(failures)}
    if errors:
        return {"check": CODEX_HOOK_CHECK, "status": "WARN", "surface": True,
                "detail": f"Codex reported errors reading its hooks: {'; '.join(errors)}"}
    unanswered = [cwd for cwd in cwds if cwd not in answered]
    if unanswered:
        return {"check": CODEX_HOOK_CHECK, "status": "WARN", "surface": True,
                "detail": f"Codex gave no hooks answer for {', '.join(unanswered)}."}
    return {"check": CODEX_HOOK_CHECK, "status": "PASS",
            "detail": (f"Codex will run all {len(defined)} project hooks "
                       f"(checked under {len(cwds)} path spelling(s)).")}


def check_codex_hooks() -> dict:
    """Ask the installed Codex whether it will run this project's hooks."""
    try:
        defined = _project_codex_hooks()
    except (OSError, RuntimeError, ValueError) as exc:
        return {"check": CODEX_HOOK_CHECK, "status": "WARN", "surface": True,
                "detail": f"Could not read .codex/config.toml: {exc}"}
    if not defined:
        return {"check": CODEX_HOOK_CHECK, "status": "PASS",
                "detail": "No Codex hooks are defined in .codex/config.toml."}
    codex = _codex_binary()
    if codex is None:
        return {"check": CODEX_HOOK_CHECK, "status": "WARN",
                "detail": "Codex is not installed here, so its hook approvals were not checked."}
    cwds = _project_root_spellings()
    try:
        entries = _query_codex_hooks([str(codex), "app-server", "--listen", "stdio://"], cwds)
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        return {"check": CODEX_HOOK_CHECK, "status": "WARN", "surface": True,
                "detail": f"Could not ask Codex ({codex}) whether it will run the project hooks: {exc}"}
    return judge_codex_hooks(entries, defined, cwds)


# ---------------------------------------------------------------------------
# Codex hook output
# ---------------------------------------------------------------------------
# A trusted hook can still fail every run: Codex reports a SessionStart or Stop
# hook as failed unless its stdout is the JSON it documents for that event, and
# until 2026-10-05 both of this project's did, in every Codex session, while the
# trust check above passed. So this check confirms each command names its script
# and Codex mode, and runs the script in that mode to confirm the output is the
# shape Codex accepts. It does not run the configured launcher line itself (doing
# so for Stop would index for real), so a launcher that printed text of its own
# would not be caught here; Codex's own report of the hook run is the proof of
# that, as the 2026-10-05 live probe showed. The Stop mode runs with --dry-run, so
# the check writes nothing.

CODEX_HOOK_OUTPUT_CHECK = "Codex hook output"
# The fields Codex's output schemas allow, each with additionalProperties false
# (codex-rs/hooks/schema/generated/session-start.command.output.schema.json and
# stop.command.output.schema.json, read 2026-10-05). A field outside these is
# rejected by Codex, so it fails this check too.
CODEX_SESSION_START_FIELDS = {"continue", "hookSpecificOutput", "stopReason",
                              "systemMessage", "suppressOutput"}
CODEX_SESSION_START_INNER_FIELDS = {"hookEventName", "additionalContext"}
CODEX_STOP_FIELDS = {"continue", "decision", "reason", "stopReason", "suppressOutput",
                     "systemMessage"}
# Each field's type in those schemas; `null` is allowed for the optional strings.
CODEX_HOOK_FIELD_TYPES = {"continue": bool, "suppressOutput": bool, "stopReason": str,
                          "systemMessage": str, "reason": str, "decision": str}


def _codex_field_type_problems(event: str, data: dict) -> list:
    """Fields present with a value of the wrong type for Codex's schema."""
    problems = []
    for field, kind in CODEX_HOOK_FIELD_TYPES.items():
        if field not in data:
            continue
        value = data[field]
        if kind is str and value is None:
            continue
        if kind is bool and not isinstance(value, bool):
            problems.append(f"{field} must be true or false, not {value!r}")
        elif kind is str and not isinstance(value, str):
            problems.append(f"{field} must be text, not {value!r}")
    if problems:
        return [f"the {event} mode's JSON has values of the wrong type: " + "; ".join(problems)]
    return []
CODEX_HOOK_MODES = {
    "SessionStart": ("rule-hooks", "run.py", "'--reinject', '--ai', 'codex'"),
    "Stop": ("session-search", "index.py", "'--codex-stop-hook'"),
}


def _project_codex_hook_commands() -> dict:
    """{event: [command, ...]} for the SessionStart and Stop hooks in
    .codex/config.toml; empty when the file is absent."""
    path = PROJECT_ROOT / ".codex" / "config.toml"
    if not path.is_file():
        return {}
    import tomllib

    hooks = tomllib.loads(path.read_text(encoding="utf-8")).get("hooks", {})
    found = {}
    for event in CODEX_HOOK_MODES:
        for group in hooks.get(event, []) if isinstance(hooks, dict) else []:
            for hook in (group.get("hooks") or []) if isinstance(group, dict) else []:
                if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                    found.setdefault(event, []).append(hook["command"])
    return found


def judge_codex_hook_output(commands: dict, outputs: dict) -> dict:
    """Turn the configured commands and each mode's stdout into a check result.

    `commands` is {event: [command, ...]} from a .codex/config.toml that exists, so
    both events must be present: a missing hook means the reminder or the indexing
    silently stops. `outputs` is {event: stdout or an exception}. Each output must
    be a JSON object holding only the fields Codex's schema for that event allows.
    A SessionStart output's hookSpecificOutput must name SessionStart and carry
    additionalContext text. A Stop output must not block the stop or ask for
    another turn. A command that does not ask for its Codex mode would print plain
    text, so it fails too.
    """
    problems = []
    for event, (_folder, script, flag) in CODEX_HOOK_MODES.items():
        if event not in commands:
            problems.append(f".codex/config.toml defines no {event} hook, so its "
                            f"{script} step no longer runs in Codex")
            continue
        for command in commands[event]:
            if script not in command or flag not in command:
                problems.append(f"the {event} hook does not run {script} with {flag}, so "
                                "Codex would get plain text and report it as failed")
        output = outputs.get(event)
        if isinstance(output, Exception):
            problems.append(f"the {event} mode could not run: {output}")
            continue
        try:
            data = json.loads(output or "")
        except json.JSONDecodeError:
            problems.append(f"the {event} mode's output is not JSON: {(output or '')[:80]!r}")
            continue
        if not isinstance(data, dict):
            problems.append(f"the {event} mode's output is not a JSON object")
            continue
        allowed = CODEX_SESSION_START_FIELDS if event == "SessionStart" else CODEX_STOP_FIELDS
        extra = sorted(set(data) - allowed)
        if extra:
            problems.append(f"the {event} mode's JSON has fields Codex's schema does not "
                            f"allow: {', '.join(extra)}")
        problems.extend(_codex_field_type_problems(event, data))
        if event == "SessionStart":
            inner = data.get("hookSpecificOutput")
            if (not isinstance(inner, dict) or inner.get("hookEventName") != "SessionStart"
                    or not isinstance(inner.get("additionalContext"), str)):
                problems.append("the SessionStart mode's JSON lacks "
                                "hookSpecificOutput.additionalContext for SessionStart")
            elif set(inner) - CODEX_SESSION_START_INNER_FIELDS:
                problems.append("the SessionStart mode's hookSpecificOutput has fields "
                                "Codex's schema does not allow: "
                                + ", ".join(sorted(set(inner) - CODEX_SESSION_START_INNER_FIELDS)))
        elif data.get("decision") is not None or data.get("continue", True) is not True:
            problems.append("the Stop mode's JSON would block the stop or end the session "
                            "differently (decision or continue set)")
    if problems:
        return {"check": CODEX_HOOK_OUTPUT_CHECK, "status": "FAIL", "surface": True,
                "detail": "Codex will report a project hook as failed: " + "; ".join(problems)
                          + ". See workflows/rule-hooks and workflows/session-search."}
    return {"check": CODEX_HOOK_OUTPUT_CHECK, "status": "PASS",
            "detail": ("The Codex SessionStart and Stop hook commands name their Codex "
                       "modes, and each mode prints the JSON Codex accepts.")}


def check_codex_hook_output() -> dict:
    """Confirm the project's Codex SessionStart and Stop hooks print what Codex
    accepts, by running each one's Codex mode (Stop with --dry-run)."""
    if not (PROJECT_ROOT / ".codex" / "config.toml").is_file():
        return {"check": CODEX_HOOK_OUTPUT_CHECK, "status": "PASS",
                "detail": "There is no .codex/config.toml, so there are no Codex hooks."}
    try:
        commands = _project_codex_hook_commands()
    except (OSError, ValueError, ImportError) as exc:
        return {"check": CODEX_HOOK_OUTPUT_CHECK, "status": "WARN", "surface": True,
                "detail": f"Could not read .codex/config.toml: {exc}"}
    runs = {
        "SessionStart": [PROJECT_ROOT / "workflows" / "rule-hooks" / "scripts" / "run.py",
                         "--reinject", "--ai", "codex"],
        "Stop": [PROJECT_ROOT / "workflows" / "session-search" / "scripts" / "index.py",
                 "--codex-stop-hook", "--dry-run"],
    }
    outputs = {}
    for event in commands:
        try:
            done = subprocess.run([sys.executable, *map(str, runs[event])],
                                  capture_output=True, text=True, encoding="utf-8",
                                  timeout=120, cwd=PROJECT_ROOT)
            outputs[event] = (done.stdout if done.returncode == 0
                              else RuntimeError(f"exit {done.returncode}: "
                                                f"{done.stderr.strip()[-200:]}"))
        except (OSError, subprocess.SubprocessError) as exc:
            outputs[event] = exc
    return judge_codex_hook_output(commands, outputs)


# ---------------------------------------------------------------------------
# Claude hook wiring
# ---------------------------------------------------------------------------
# Claude Code offers no request that reports which hooks a session loaded, so
# this cannot be the live question the Codex trust check asks. It reads what is
# written: every tool the rule-hooks Claude adapter judges must be named by a
# PreToolUse matcher that runs the rule hook, every tool such a matcher names
# must be one the adapter judges, and SessionStart must run the reminder on
# each of its events. A tool with a matcher on one side only is how Claude's
# PowerShell tool ran unchecked until 2026-12-05.

CLAUDE_HOOK_CHECK = "Claude hook wiring"
CLAUDE_SETTINGS = ".claude/settings.json"
CLAUDE_ADAPTER = "workflows/rule-hooks/scripts/adapters/claude.py"
CLAUDE_ADAPTER_TOOL_SETS = ("_SHELL_TOOLS", "_WRITE_TOOLS")
RULE_HOOK_SCRIPT = "workflows/rule-hooks/scripts/run.py"
# The five sources Claude Code's hooks reference lists for the SessionStart
# event. The reminder is needed after each: a compacted, cleared or forked
# session has lost it as surely as a new one. `fork` was added on 2026-12-06
# from the reference alone; no forked session has been seen firing the hook.
CLAUDE_SESSION_START_EVENTS = ("startup", "resume", "clear", "compact", "fork")


def _claude_adapter_tools(source: str) -> set:
    """The tool names the Claude adapter judges, read from its source: the
    string members of its two set literals. Raises ValueError when either set
    is missing or is not a plain set of strings, so a rewritten adapter is
    reported rather than read as judging nothing."""
    import ast

    tree = ast.parse(source)
    found = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id in CLAUDE_ADAPTER_TOOL_SETS:
            try:
                value = ast.literal_eval(node.value)
            except ValueError as exc:
                raise ValueError(f"{target.id} is not a literal") from exc
            if not isinstance(value, (set, frozenset)) or not all(
                    isinstance(item, str) and item for item in value):
                raise ValueError(f"{target.id} is not a set of tool names")
            found[target.id] = set(value)
    missing = [name for name in CLAUDE_ADAPTER_TOOL_SETS if name not in found]
    if missing:
        raise ValueError(f"the adapter does not define {', '.join(missing)}")
    # The literal is the whole set only while nothing else in the file changes
    # it. A second binding (assignment, augmented assignment, deletion, a loop
    # or `with` target, an import) or any attribute or item reached through the
    # name (`_SHELL_TOOLS.add(...)`, `.update`, `.discard`) is refused rather
    # than modelled, so a tool added that way is reported and never missed.
    bindings = Counter()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in CLAUDE_ADAPTER_TOOL_SETS:
            if not isinstance(node.ctx, ast.Load):
                bindings[node.id] += 1
        elif isinstance(node, (ast.Attribute, ast.Subscript)):
            base = node.value
            if isinstance(base, ast.Name) and base.id in CLAUDE_ADAPTER_TOOL_SETS:
                raise ValueError(f"{base.id} is changed or read through an attribute "
                                 "or item after it is defined, so its literal may "
                                 "not be the whole set")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                if name in CLAUDE_ADAPTER_TOOL_SETS:
                    bindings[name] += 1
        elif isinstance(node, ast.alias):
            if (node.asname or node.name) in CLAUDE_ADAPTER_TOOL_SETS:
                bindings[node.asname or node.name] += 1
    for name in CLAUDE_ADAPTER_TOOL_SETS:
        if bindings[name] != 1:
            raise ValueError(f"{name} is bound {bindings[name]} times in the adapter, "
                             "so its literal may not be the whole set")
    return set().union(*found.values())


CLAUDE_HOOK_SCRIPT_WORD = "$CLAUDE_PROJECT_DIR/" + RULE_HOOK_SCRIPT
# The same word as it must be written in a hook command: in double quotes, so
# the shell keeps it whole where the project path holds a space.
CLAUDE_HOOK_QUOTED_SCRIPT = '"' + CLAUDE_HOOK_SCRIPT_WORD + '"'
PYTHON_PROGRAMS = ("python", "python3")
PYTHON_LAUNCHER = "py"
PYTHON_LAUNCHER_VERSION = "-3"


def _program_found(name: str) -> bool:
    """Whether a program named plainly is found on this machine's PATH."""
    return shutil.which(name) is not None


def _interpreter_problem(before: list):
    """Why the words in front of a script path are not a way of running it, or
    None when they are.

    An exact list, not a reading of interpreter options: `python`, `python3`
    or the `py` launcher, named plainly, with nothing between it and the
    script, and the launcher's `-3` as the one allowed extra word. Any other
    word is refused, because an interpreter option can stop the script running
    at all (`-V` prints a version, `-c` and `-m` run something else) and a list
    of the options that do so is a list that can be incomplete.

    An interpreter given by a path is refused too, whatever the path: the name
    at its end says nothing about whether the file is there, and the shipped
    hooks name `python` plainly. The plain name must then be found on this
    machine, so a hook naming a program that is not installed is not counted.
    A legitimate form that is not listed fails the check until it is added
    here, which is the safe direction for a check that reports coverage.
    """
    refused = "the script is not run directly by a Python interpreter named plainly"
    if not before:
        return refused
    program = before[0]
    if program in PYTHON_PROGRAMS:
        if len(before) != 1:
            return refused
    elif program == PYTHON_LAUNCHER:
        if before[1:] not in ([], [PYTHON_LAUNCHER_VERSION]):
            return refused
    else:
        return refused
    if not _program_found(program):
        return f"its interpreter, {program}, is not found on this machine"
    return None


def _rule_hook_options(command):
    """How a hook command runs the rule hook script.

    None when it does not name the script at all. A dict of the options given
    (`ai`, `reinject`) when the command is an interpreter, the script and only
    options `run.py` takes for a hook. A string saying what was not recognised
    otherwise: the command names the script but cannot be shown to run it as
    intended, which the caller reports and never counts as coverage.

    Words are compared whole, so `--ai claude-bad` is an AI named `claude-bad`
    and `--reinject-bad` is an unrecognised word; neither reads as the option
    it starts with.

    Every part is matched exactly: the interpreter (`_interpreter_problem`), the
    script path (CLAUDE_HOOK_SCRIPT_WORD, the project root as Claude Code
    supplies it and nothing else in front), and the options. The path must
    also be written as shipped, in double quotes with forward slashes
    (CLAUDE_HOOK_QUOTED_SCRIPT): unquoted, the shell splits it where the
    project path holds a space, and a backslash is not a separator to it. A path that only
    ends in the script's name is refused, since a wrong folder in front of it
    is a hook that cannot run. A changed hook command therefore fails this
    check until the check is changed with it.
    """
    import shlex

    if not isinstance(command, str):
        return None
    text = command.replace("\\", "/")
    if RULE_HOOK_SCRIPT not in text:
        return None
    if "\\" in command:
        return ("it uses a backslash, which the shell does not read as a path "
                "separator")
    if "'" in text:
        return ("it uses single quotes, inside which the shell does not fill in "
                "the project path")
    try:
        words = shlex.split(text)
    except ValueError:
        return "its quoting cannot be read"
    at = next((index for index, word in enumerate(words)
               if RULE_HOOK_SCRIPT in word), None)
    if at is None or not words[at].endswith(RULE_HOOK_SCRIPT):
        return "the script path is not a word of its own"
    if words[at] != CLAUDE_HOOK_SCRIPT_WORD:
        return f"the script path is not exactly {CLAUDE_HOOK_SCRIPT_WORD}"
    if CLAUDE_HOOK_QUOTED_SCRIPT not in command:
        return ("the script path is not written in double quotes as "
                f"{CLAUDE_HOOK_QUOTED_SCRIPT}, so the shell splits it where the "
                "project path holds a space")
    problem = _interpreter_problem(words[:at])
    if problem:
        return problem
    options, rest, index = {}, words[at + 1:], 0
    while index < len(rest):
        word = rest[index]
        if word == "--reinject" and "reinject" not in options:
            options["reinject"] = True
        elif word == "--ai" and "ai" not in options and index + 1 < len(rest):
            options["ai"] = rest[index + 1]
            index += 1
        elif word.startswith("--ai=") and "ai" not in options:
            options["ai"] = word[len("--ai="):]
        else:
            return f"unrecognised word {word!r}"
        index += 1
    return options


def _judges_as_claude(options) -> bool:
    return options == {"ai": "claude"}


def _reminds_claude(options) -> bool:
    return options in ({"reinject": True}, {"reinject": True, "ai": "claude"})


CLAUDE_HOOK_ENTRY_KEYS = frozenset({"matcher", "hooks"})
CLAUDE_HOOK_KEYS = frozenset({"type", "command", "shell", "timeout"})
CLAUDE_HOOK_SHELL = "bash"
CLAUDE_HOOK_MIN_TIMEOUT = 5


def _hook_setting_problem(entry: dict, hook: dict):
    """Why a hook that runs the rule hook script cannot be counted, going by
    its other settings, or None when they are the ones the shipped hooks use.

    An exact list, like the command's: the entry holds `matcher` and `hooks`
    and nothing else; the hook holds `type`, `command`, `shell` set to `bash`,
    and optionally a `timeout` of at least CLAUDE_HOOK_MIN_TIMEOUT seconds.
    Any other setting is refused without asking what it does, because several
    stop a hook blocking (`if` skips calls, `async` cannot block, another
    `shell` or `args` changes how the command runs) and a list of those is a
    list that can be incomplete, or outdated by a later Claude Code.
    """
    extra = sorted(str(key) for key in set(entry) - CLAUDE_HOOK_ENTRY_KEYS)
    if extra:
        return f"its entry carries {', '.join(extra)}, which this check does not read"
    extra = sorted(str(key) for key in set(hook) - CLAUDE_HOOK_KEYS)
    if extra:
        return f"it carries {', '.join(extra)}, which this check does not read"
    if hook.get("shell") != CLAUDE_HOOK_SHELL:
        return f"its shell is not set to {CLAUDE_HOOK_SHELL}"
    if "timeout" in hook:
        timeout = hook["timeout"]
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not timeout >= CLAUDE_HOOK_MIN_TIMEOUT):
            return (f"its timeout is not a number of at least "
                    f"{CLAUDE_HOOK_MIN_TIMEOUT} seconds")
    return None


def _claude_hook_entries(hooks: dict, event: str, problems: list) -> list:
    """The readable entries under one hook event, each as (matcher, runs),
    where runs holds the options of each command that runs the rule hook script
    in a recognised way. Anything of the wrong type (the event's value, an
    entry, its matcher, its `hooks`, a hook) and any command that names the script without
    being recognised is recorded as a problem rather than iterated or counted,
    so a mistaken settings edit is reported and never raises."""
    value = hooks.get(event)
    if value is None:
        return []
    if not isinstance(value, list):
        problems.append(f"hooks.{event} is not a list, so its hooks cannot be read")
        return []
    def note(problem):
        if problem not in problems:
            problems.append(problem)

    entries = []
    for entry in value:
        inner = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(inner, list):
            note(f"hooks.{event} holds an entry that is not a matcher with a "
                 "list of hooks, so it cannot be read")
            continue
        if not isinstance(entry.get("matcher"), (str, type(None))):
            note(f"hooks.{event} holds an entry whose matcher is not text, so "
                 "it cannot be read")
            continue
        options = []
        for hook in inner:
            if not isinstance(hook, dict) or (
                    hook.get("type") == "command"
                    and not isinstance(hook.get("command"), str)):
                note(f"hooks.{event} holds a hook that is not an object with a "
                     "command, so it cannot be read")
                continue
            if hook.get("type") != "command":
                continue
            found = _rule_hook_options(hook["command"])
            if found is not None and not isinstance(found, str):
                found = _hook_setting_problem(entry, hook) or found
            if isinstance(found, str):
                note(f"a hooks.{event} command names the rule hook script but "
                     f"{found}, so it is not counted: {hook['command']}")
            elif found is not None:
                options.append(found)
        entries.append((entry.get("matcher"), options))
    return entries


def _is_exact_matcher(matcher) -> bool:
    """True when Claude Code reads the matcher as a list of exact names: only
    letters, digits, `_`, `-`, spaces, `,` and `|`. Any other character puts
    it on the regular-expression path, which this check does not interpret."""
    return isinstance(matcher, str) and all(
        (char.isascii() and char.isalnum()) or char in "_- ,|" for char in matcher)


def _matcher_names(matcher):
    """What a matcher names: (names, names_everything). An absent or empty
    matcher and `*` name everything; an exact matcher names what it spells out
    between `|` or `,`, with surrounding spaces dropped, as Claude Code reads
    it; any other value names nothing."""
    if matcher in (None, "", "*"):
        return set(), True
    if _is_exact_matcher(matcher):
        names = (name.strip() for name in matcher.replace(",", "|").split("|"))
        return {name for name in names if name}, False
    return set(), False


def _pattern_problem(event, matcher):
    """A problem line for a rule hook matcher written as a regular expression,
    so an uninterpreted pattern is told apart from a tool nothing covers."""
    return (f"a {event} hook runs the rule hook with the matcher {matcher!r}, "
            "which Claude Code reads as a regular expression; this check reads "
            "only lists of exact names, so it is not counted")


def judge_claude_hooks(settings: dict, tools: set) -> dict:
    """Judge `.claude/settings.json` against the tools the adapter judges.

    Checked in both directions. Every tool the adapter judges must be named by
    a PreToolUse matcher that runs the rule hook, and every tool such a matcher
    names must be one the adapter judges: the adapter allows a tool it does not
    know, so a hook that fires for one applies no rule. The reminder must run
    on every SessionStart event in CLAUDE_SESSION_START_EVENTS.

    A matcher is read as Claude Code reads a list of exact names: joined by
    `|` or `,`, with optional spaces around each. A matcher holding any other
    character is a regular expression to Claude Code; it is not interpreted,
    it covers nothing, and it is reported as a pattern this check does not
    read, so it can fail a covered tool but never passes an uncovered one.

    `disableAllHooks` set to anything but false in the same file is a FAIL:
    Claude Code runs none of the hooks the file lists.

    An absent or empty matcher, or `*`, fires for every tool. On PreToolUse
    that is refused and covers nothing: it names no tool, so the tools it
    fires for cannot be compared with the tools the adapter judges, and it
    would go on passing after the adapter stopped judging one of them. On
    SessionStart it is accepted, since firing the reminder on every start
    event is the whole requirement and there is nothing to compare.
    """
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        hooks = {}
    problems = []
    disabled = settings.get("disableAllHooks", False) if isinstance(settings, dict) else False
    if disabled is not False:
        problems.append(f"disableAllHooks is set to {json.dumps(disabled)}, not false, "
                        "so Claude Code runs none of the hooks this file lists")
    covered = set()
    for matcher, runs in _claude_hook_entries(hooks, "PreToolUse", problems):
        if not any(_judges_as_claude(options) for options in runs):
            continue
        if matcher not in (None, "", "*") and not _is_exact_matcher(matcher):
            problem = _pattern_problem("PreToolUse", matcher)
            if problem not in problems:
                problems.append(problem)
            continue
        names, everything = _matcher_names(matcher)
        if everything:
            problem = ("a PreToolUse hook runs the rule hook with a matcher that "
                       "names no tool, so the tools it fires for cannot be compared "
                       "with the tools the Claude adapter judges; it is not counted")
            if problem not in problems:
                problems.append(problem)
            continue
        covered |= names
    uncovered = sorted(tools - covered)
    if uncovered:
        problems.append("no PreToolUse hook runs the rule hook for "
                        f"{', '.join(uncovered)}, so those calls reach no rule")
    unjudged = sorted(covered - tools)
    if unjudged:
        problems.append("a PreToolUse hook runs the rule hook for "
                        f"{', '.join(unjudged)}, which the Claude adapter does not "
                        "judge, so those calls are allowed with no rule applied")
    reminded, reminded_all, reminder = set(), False, False
    for matcher, runs in _claude_hook_entries(hooks, "SessionStart", problems):
        if not any(_reminds_claude(options) for options in runs):
            continue
        if matcher not in (None, "", "*") and not _is_exact_matcher(matcher):
            problem = _pattern_problem("SessionStart", matcher)
            if problem not in problems:
                problems.append(problem)
            continue
        reminder = True
        names, everything = _matcher_names(matcher)
        reminded_all = reminded_all or everything
        reminded |= names
    if not reminder:
        problems.append("no SessionStart hook runs the rule reminder (--reinject)")
    elif not reminded_all:
        unreminded = sorted(set(CLAUDE_SESSION_START_EVENTS) - reminded)
        if unreminded:
            problems.append("the rule reminder (--reinject) does not run on these "
                            f"SessionStart events: {', '.join(unreminded)}")
    if problems:
        return {"check": CLAUDE_HOOK_CHECK, "status": "FAIL", "surface": True,
                "detail": (f"{CLAUDE_SETTINGS}: {'; '.join(problems)}. Fix: restore the "
                           "hooks section from the committed file. This reads the "
                           "settings file; it cannot show what a running Claude session "
                           "has loaded, so confirm the block with a live tool call.")}
    return {"check": CLAUDE_HOOK_CHECK, "status": "PASS",
            "detail": (f"{CLAUDE_SETTINGS} runs the rule hook for all {len(tools)} tools "
                       "the Claude adapter judges and the reminder at session start. "
                       "This reads the settings file; it cannot show that a running "
                       "Claude session loaded it.")}


def check_claude_hooks() -> dict:
    """Confirm the Claude rule hooks are written for every tool the adapter
    judges. Run for every AI, like the Codex checks: the next session to start
    is the one that has to notice."""
    try:
        source = (PROJECT_ROOT / CLAUDE_ADAPTER).read_text(encoding="utf-8")
        tools = _claude_adapter_tools(source)
    except (OSError, SyntaxError, ValueError) as exc:
        return {"check": CLAUDE_HOOK_CHECK, "status": "WARN", "surface": True,
                "detail": f"Could not read the tools from {CLAUDE_ADAPTER}: {exc}"}
    try:
        settings = _load_json(PROJECT_ROOT / CLAUDE_SETTINGS)
    except (OSError, ValueError) as exc:
        return {"check": CLAUDE_HOOK_CHECK, "status": "WARN", "surface": True,
                "detail": f"Could not read {CLAUDE_SETTINGS}: {exc}"}
    return judge_claude_hooks(settings, tools)


def check_mcp_package() -> dict:
    """Check that the mcp Python package is installed."""
    spec = importlib.util.find_spec("mcp")
    if spec is not None:
        return {"check": "MCP package", "status": "PASS", "detail": "mcp package installed."}

    local_pythons = [
        PROJECT_ROOT / ".venv" / "Scripts" / "python.exe",
        PROJECT_ROOT / ".venv" / "bin" / "python",
    ]
    for python in local_pythons:
        if not python.exists():
            continue
        try:
            result = subprocess.run(
                [str(python), "-c", "import mcp"],
                capture_output=True,
                timeout=45,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            return {
                "check": "MCP package",
                "status": "PASS",
                "detail": "mcp package installed in project .venv.",
            }

    return {
        "check": "MCP package",
        "status": "WARN",
        "detail": (
            "mcp package not installed. Run: "
            "python workflows/biblio-tools/scripts/setup.py"
        ),
    }


def check_pdf_extraction() -> dict:
    """Check the shared Create Wiki PDF extraction capability."""
    script = PROJECT_ROOT / "workflows" / "create-wiki" / "scripts" / "extract_pdf.py"
    if not script.is_file():
        return {
            "check": "PDF extraction",
            "status": "FAIL",
            "detail": "workflows/create-wiki/scripts/extract_pdf.py not found.",
        }

    local_pythons = [
        PROJECT_ROOT / ".venv" / "Scripts" / "python.exe",
        PROJECT_ROOT / ".venv" / "bin" / "python",
    ]
    for python in local_pythons:
        if not python.exists():
            continue
        try:
            result = subprocess.run(
                [str(python), "-c", "import pypdf; print(pypdf.__version__)"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            version = result.stdout.strip() or "installed"
            return {
                "check": "PDF extraction",
                "status": "PASS",
                "detail": (
                    f"pypdf {version} installed in project .venv; "
                    "shared extractor available."
                ),
            }

    return {
        "check": "PDF extraction",
        "status": "FAIL",
        "detail": (
            "pypdf is not installed in the project .venv. Run: "
            "python workflows/biblio-tools/scripts/setup.py"
        ),
    }


REVIEW_SDK_CHECK = "Review-orchestration SDKs"
# Import names of the two SDKs in workflows/review-orchestration/requirements.txt.
REVIEW_SDKS = ("claude_agent_sdk", "openai_codex")
REVIEW_REQUIREMENTS = "workflows/review-orchestration/requirements.txt"
# Run by the project interpreter. find_spec on a top-level name locates the
# package without executing it, so a package that is installed but will not
# load is left to the workflow's own preflight, which loads it for real.
REVIEW_SDK_PROBE = (
    "import importlib.util, sys\n"
    "print(' '.join(n for n in sys.argv[1:] if importlib.util.find_spec(n) is None))\n"
)


def _missing_review_sdks(python: Path) -> list:
    """Return the names in REVIEW_SDKS the given interpreter cannot find.

    -I (isolated mode) ignores PYTHONPATH and the other PYTHON* variables and
    the user site folder, so only what the interpreter itself has installed
    can satisfy the check (cross-review R1-1)."""
    result = subprocess.run(
        [str(python), "-I", "-c", REVIEW_SDK_PROBE, *REVIEW_SDKS],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "package probe failed")
    return result.stdout.split()


def check_review_sdks() -> dict:
    """Check that the review-orchestration SDKs are installed in the .venv.

    Runs on every machine, since no test can tell where the optional workflow is
    used. A missing SDK is a WARN, never a FAIL: a machine that does not use the
    workflow loses nothing, and a round or run started without one is still
    refused at its own preflight."""
    python = _venv_python()
    install = f"python -m pip install -r {REVIEW_REQUIREMENTS}, using the project .venv's python"
    if python is None:
        return {"check": REVIEW_SDK_CHECK, "status": "WARN",
                "detail": f"No project .venv to check. Once it exists, install with: {install}"}
    try:
        missing = _missing_review_sdks(python)
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        return {"check": REVIEW_SDK_CHECK, "status": "WARN",
                "detail": f"Could not check the project .venv ({exc}). The SDKs are listed in {REVIEW_REQUIREMENTS}."}
    if missing:
        return {"check": REVIEW_SDK_CHECK, "status": "WARN",
                "detail": (f"Not installed in the project .venv: {', '.join(missing)}. "
                           f"The review-orchestration workflow needs them; install with: {install}")}
    return {"check": REVIEW_SDK_CHECK, "status": "PASS",
            "detail": f"{' and '.join(REVIEW_SDKS)} installed in the project .venv."}


def check_project_runtime() -> dict:
    """Check the canonical .venv and all packages in root requirements.txt."""
    setup_script = SCRIPT_DIR / "setup.py"
    try:
        result = subprocess.run(
            [sys.executable, str(setup_script), "--check"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "check": "Project Python runtime",
            "status": "FAIL",
            "detail": f"Could not check .venv: {exc}",
        }

    if result.returncode == 0:
        return {
            "check": "Project Python runtime",
            "status": "PASS",
            "detail": "Canonical .venv and all declared packages are available.",
        }

    detail = result.stdout.strip() or result.stderr.strip()
    return {
        "check": "Project Python runtime",
        "status": "FAIL",
        "detail": (
            f"{detail} Run: python workflows/biblio-tools/scripts/setup.py"
        ),
    }


def _venv_python() -> Path | None:
    """Return the project .venv interpreter, or None when there is no .venv."""
    candidates = [
        PROJECT_ROOT / ".venv" / "Scripts" / "python.exe",
        PROJECT_ROOT / ".venv" / "bin" / "python",
    ]
    for python in candidates:
        if python.exists():
            return python
    return None


def _venv_python_version(python: Path) -> tuple:
    """Return the (major, minor, micro) version of the given interpreter."""
    result = subprocess.run(
        [str(python), "-c", "import sys; print('.'.join(map(str, sys.version_info[:3])))"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=45,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "version probe failed")
    return tuple(int(part) for part in result.stdout.strip().split("."))


def check_runtime_python_version() -> dict:
    """Check the project .venv interpreter against the floor.

    This is the interpreter ensure_project_runtime() hands workflows to, so it
    is the one the floor has to hold for. It can differ from the Python running
    this script: the MCP server runs verify.py inside .venv, while the script
    fallback runs it under whatever `python` resolves to.
    """
    check = "Project runtime Python version"
    python = _venv_python()
    if python is None:
        return {"check": check, "status": "FAIL",
                "detail": "No project .venv to check. Run: python workflows/biblio-tools/scripts/setup.py"}
    try:
        version = _venv_python_version(python)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"check": check, "status": "FAIL",
                "detail": f"Could not read the .venv Python version: {exc}"}
    result = floor_result(check, version, subject=".venv Python")
    if result["status"] == "FAIL":
        result["detail"] += (" The .venv must be rebuilt: delete it and rerun "
                             "python workflows/biblio-tools/scripts/setup.py")
    return result


def _mcp_python() -> Path | None:
    """Return an interpreter capable of importing the MCP SDK."""
    python = _venv_python()
    if python is not None:
        return python
    if importlib.util.find_spec("mcp") is not None:
        return Path(sys.executable)
    return None


def check_mcp_handshake(command: str, args: list[str], cwd: Path) -> dict:
    """Prove the configured server starts, speaks MCP, and exposes all tools."""
    python = _mcp_python()
    if python is None:
        return {
            "check": "MCP handshake and tools",
            "status": "WARN",
            "detail": "MCP SDK unavailable, so the protocol smoke test was skipped.",
        }

    smoke_cmd = [
        str(python),
        str(SCRIPT_DIR / "mcp_smoke.py"),
        "--command",
        command,
        "--cwd",
        str(cwd),
    ]
    for arg in args:
        smoke_cmd.extend(["--arg", arg])

    try:
        result = subprocess.run(
            smoke_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=90,
            cwd=PROJECT_ROOT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "check": "MCP handshake and tools",
            "status": "FAIL",
            "detail": f"Could not run smoke test: {exc}",
        }

    output_lines = [line for line in result.stdout.splitlines() if line.strip()]
    try:
        payload = json.loads(output_lines[-1]) if output_lines else {}
    except json.JSONDecodeError:
        payload = {}

    if result.returncode == 0 and payload.get("success"):
        return {
            "check": "MCP handshake and tools",
            "status": "PASS",
            "detail": (
                f"Protocol {payload.get('protocol_version')}; "
                f"{len(payload.get('tools', []))} tools discovered; "
                "read-only call and rejection checks passed."
            ),
        }

    error = payload.get("error") or result.stderr.strip() or "Unknown MCP failure."
    return {
        "check": "MCP handshake and tools",
        "status": "FAIL",
        "detail": error,
    }


def check_env_file() -> dict:
    """Check that .env exists (optional but extends functionality)."""
    path = PROJECT_ROOT / ".env"
    if path.exists():
        return {"check": ".env file", "status": "PASS", "detail": ".env found."}
    return {
        "check": ".env file",
        "status": "WARN",
        "detail": ".env not found — web research will run in free-sources-only mode. See workflows/web-research/SETUP.md.",
    }


def check_soul_md() -> dict:
    """Check that SOUL.md exists."""
    path = PROJECT_ROOT / "SOUL.md"
    if path.exists():
        return {"check": "SOUL.md exists", "status": "PASS", "detail": "SOUL.md found."}
    return {"check": "SOUL.md exists", "status": "FAIL", "detail": "SOUL.md not found at project root."}


def check_user_md() -> dict:
    """Check that USER.md exists (may be absent on fresh clone — that triggers first-run init)."""
    path = PROJECT_ROOT / "USER.md"
    if path.exists():
        return {"check": "USER.md exists", "status": "PASS", "detail": "USER.md found."}
    return {
        "check": "USER.md exists",
        "status": "WARN",
        "detail": "USER.md not found — first-run initialisation will create it.",
    }


def check_git_precommit_hook() -> dict:
    """Check the universal git pre-commit hook (rule-hooks B3) is active.

    The hook lives at workflows/rule-hooks/git-hooks/pre-commit and is activated
    by pointing core.hooksPath at that directory. WARN (not FAIL) if inactive so
    a fresh clone is prompted to run the one-line activation without the whole
    verification failing.
    """
    expected = "workflows/rule-hooks/git-hooks"
    hook_file = PROJECT_ROOT / "workflows" / "rule-hooks" / "git-hooks" / "pre-commit"
    if not hook_file.exists():
        return {"check": "Git pre-commit hook", "status": "WARN",
                "detail": f"{expected}/pre-commit not found - personal-data commit gate inactive."}
    try:
        result = subprocess.run(
            ["git", "config", "--get", "core.hooksPath"],
            cwd=str(PROJECT_ROOT), capture_output=True, encoding="utf-8", timeout=10)
        configured = result.stdout.strip()
    except Exception as exc:
        return {"check": "Git pre-commit hook", "status": "WARN",
                "detail": f"Could not read core.hooksPath ({exc})."}
    if configured.replace("\\", "/").rstrip("/") == expected:
        return {"check": "Git pre-commit hook", "status": "PASS",
                "detail": f"core.hooksPath -> {expected} (personal-data commit gate active)."}
    return {"check": "Git pre-commit hook", "status": "WARN",
            "detail": (f"core.hooksPath is '{configured or 'unset'}'; expected "
                       f"'{expected}'. Activate with: git config core.hooksPath {expected}")}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def run_checks(ai_name: str, dry_run: bool = False) -> list:
    """Run all checks for the given AI and return a list of result dicts."""
    reqs = AI_REQUIREMENTS.get(ai_name)
    if reqs is None:
        return [{"check": "AI recognised", "status": "FAIL", "detail": f"Unknown AI: {ai_name!r}. Use --list to see supported AIs."}]
    if dry_run:
        checks = [
            "AGENTS.md exists",
            f"Python {PYTHON_FLOOR[0]}.{PYTHON_FLOOR[1]}+",
            f"Wrapper file ({reqs['wrapper'] or 'none needed'})",
            "SOUL.md exists",
            "USER.md exists",
            ".env file",
            "Project Python runtime",
            "Project runtime Python version",
            "PDF extraction",
            REVIEW_SDK_CHECK,
            "Git pre-commit hook",
            CODEX_HOOK_CHECK,
            CODEX_HOOK_OUTPUT_CHECK,
            CLAUDE_HOOK_CHECK,
        ]
        for cf in reqs["config_files"]:
            checks.append(f"Config: {cf}")
        if reqs["mcp_support"]:
            checks.append(f"MCP config ({reqs['mcp_config'][1]})")
            checks.append("MCP package")
            if ai_name in {"Codex CLI", "Codex Desktop"}:
                checks.append("Codex MCP registry")
            checks.append("MCP handshake and tools")
        return [{"check": c, "status": "DRY RUN", "detail": "Would check."} for c in checks]

    results = []
    results.append(check_agents_md())
    results.append(check_python_version())
    results.append(check_wrapper_file(ai_name, reqs["wrapper"]))
    results.append(check_soul_md())
    results.append(check_user_md())
    results.append(check_env_file())
    results.append(check_project_runtime())
    results.append(check_runtime_python_version())
    results.append(check_pdf_extraction())
    results.append(check_review_sdks())
    results.append(check_git_precommit_hook())
    # Every AI runs this, not only Codex: an unhooked Codex has to be noticed by
    # whichever session starts next, and that is rarely a Codex one.
    results.append(check_codex_hooks())
    results.append(check_codex_hook_output())
    results.append(check_claude_hooks())
    results.extend(check_config_files(reqs["config_files"]))

    if reqs.get("readiness_blocker"):
        results.append({
            "check": "MCP integration",
            "status": "WARN",
            "detail": reqs["readiness_blocker"],
        })
    elif reqs["mcp_support"]:
        results.append(check_mcp_package())
        config_result, command = check_mcp_config(*reqs["mcp_config"])
        results.append(config_result)
        if ai_name in {"Codex CLI", "Codex Desktop"}:
            results.append(check_codex_mcp_registry())
        if command is not None:
            results.append(check_mcp_handshake(*command))

    return results


def summarise(results: list) -> dict:
    """Count results by status. `surface` counts results that must be shown
    to the user even when nothing failed (see floor_result)."""
    return {
        "pass": sum(1 for r in results if r["status"] == "PASS"),
        "warn": sum(1 for r in results if r["status"] == "WARN"),
        "fail": sum(1 for r in results if r["status"] == "FAIL"),
        "surface": sum(1 for r in results if r.get("surface")),
    }


def format_results(results: list) -> str:
    """Format results as human-readable text."""
    lines = []
    counts = summarise(results)
    fail_count = counts["fail"]
    warn_count = counts["warn"]
    pass_count = counts["pass"]
    dry_run_count = sum(1 for r in results if r["status"] == "DRY RUN")

    for r in results:
        icon = {"PASS": "[PASS]", "FAIL": "[FAIL]", "WARN": "[WARN]", "DRY RUN": "[DRY RUN]"}.get(r["status"], "[????]")
        if r.get("surface"):
            icon += " [SURFACE]"
        lines.append(f"  {icon} {r['check']} — {r['detail']}")

    if dry_run_count:
        lines.append(f"\n{dry_run_count} check(s) would run.")
        return "\n".join(lines)

    summary = f"\n{pass_count} passed, {warn_count} warning(s), {fail_count} failure(s)."
    if fail_count == 0 and warn_count == 0:
        summary += " Environment fully configured."
    elif fail_count == 0:
        summary += " No failures — warnings are non-blocking."
    else:
        summary += " Fix failures before proceeding. See AGENT-SETUP.md for remediation."
    if counts["surface"]:
        summary += f" {counts['surface']} result(s) marked [SURFACE] must be shown to the user."

    lines.append(summary)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(
        description="Book Dragon setup verification",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--ai",
        metavar="NAME",
        help='AI to verify setup for (e.g. "Claude Code", "Codex CLI")',
    )
    parser.add_argument(
        "--list",
        action="store_true",
        dest="list_ais",
        help="List all supported AIs and exit",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output results as JSON (for MCP tool consumption)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be checked without running checks",
    )
    args = parser.parse_args()

    if args.list_ais:
        print("Known AI profiles:")
        for name, reqs in AI_REQUIREMENTS.items():
            wrapper = reqs["wrapper"] or "(reads AGENTS.md natively)"
            if reqs.get("readiness_blocker"):
                status = "MCP pending"
            else:
                status = "MCP" if reqs["mcp_support"] else "no MCP"
            print(f"  {name:<20} wrapper: {wrapper:<40} {status}")
        return

    if not args.ai:
        parser.error("--ai NAME is required (or use --list to see supported AIs)")

    results = run_checks(args.ai, dry_run=args.dry_run)

    if args.json_output:
        output = {
            "ai": args.ai,
            "checks": results,
            "summary": summarise(results),
        }
        print(json.dumps(output, indent=2))
    else:
        print(f"Book Dragon setup check for: {args.ai}\n")
        print(format_results(results))

    # Exit with non-zero if any failures
    if any(r["status"] == "FAIL" for r in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
