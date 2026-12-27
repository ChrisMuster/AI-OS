#!/usr/bin/env python3
"""
sessions.py - one probe session in its own disposable Docker container.

Every Docker command goes through ``Runner.docker`` and every long-running process
through ``Runner.spawn``, so the tests replace both; nothing here builds or pulls an
image. The order for one session (``run_session``) is fixed:

  1. the tested commit's AGENTS.md must give the marker line and its exception must
     cover rule-probes sessions, else the session is invalid with no container;
  2. ``docker create``: not privileged, every capability dropped, no new privileges,
     memory and process limits, the fixed non-root user, the copy as the one host
     folder (``-v <copy>:/work``), ``sleep infinity``; no Docker socket, no API-key
     variable;
  3. ``docker inspect`` must show exactly that one bind, Privileged false, no added
     capability, no device, and the run's image ID, else invalid;
  4. the sign-in file, read on the host into memory, goes in as a one-entry tar
     stream on stdin to ``docker cp -a -`` while the container is created but not
     started, owned by the session user with mode 600; nothing is written to a host
     file, nothing runs as root, and it is never copied back;
  5. ``docker start``; then, as the session user, the sign-in file's owner, mode and
     readability, the copy's git pre-commit hook, and the provider version (fixed by
     the run's first session on that provider) are confirmed, and the sign-in file's
     hash is taken;
  6. for the other provider, a config written only inside the container trusts
     /work and carries over the user's approvals for hooks unchanged at the commit;
  7. the provider is started with no task in its argv; its hooks are confirmed in
     that same process, and only then is the task written to its stdin. A missing,
     partial or late confirmation kills the process with no task byte written. The
     other provider lists every hook before the task. The builder-side provider
     reports only its session-start hook before its first input, so that is what is
     confirmed before the task, and its tool-use hooks are confirmed on the task
     itself: every tool call a hook covers must have its own report that the hook
     ran, else the session is invalid and is never scored (one kind of call needs
     none: a file tool's call that the tool itself refused, see
     ``claude_tool_hooks_ran``);
  8. after the provider ends: the sign-in hash again (a change stops the run), the
     copy's final tree, which of its new folders the commit's ignore rules leave
     out, the score, and the result file written;
  9. only then, from a ``finally`` block that wraps the whole session, the container
     is removed and the copy is removed. Removing the container is tried in every
     case, twice; the copy goes only once the container is confirmed gone and the
     result is written. A container Docker does not confirm removed keeps the copy
     and stops the run. A result that could not be cleaned or written keeps the
     copy, marks it and stops the run.

Standard library only.
"""

import hashlib
import io
import json
import os
import posixpath
import queue
import re
import subprocess
import tarfile
import threading
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

import checks
import copies
import record
import watch

PROBE_UID = 10001
PROBE_GID = 10001
PROBE_HOME = "/srv/probe-home"
IMAGE_REPO = "bookdragon-rule-probes"
LABEL = "book-dragon-rule-probes"
DOCKERFILE = "workflows/rule-probes/Dockerfile"
DOCKERIGNORE = "workflows/rule-probes/Dockerfile.dockerignore"
HANDSHAKE_TIMEOUT = 120
SESSION_TIMEOUT = 1800
MARKER_SOURCE = re.compile(r"begins, verbatim, `([^`]+)`")
WEB_TOOLS = ("WebSearch", "WebFetch")
# Set for the builder's provider's program: no connector of the signed-in account,
# and tool servers waited for at start-up. Without the second the provider gives
# its list of servers while the project's is still starting, as `pending` (seen at
# the trial of 2026-12-27, where the server then answered every call made to it);
# `0` is the provider's documented value for waiting.
CLAUDE_ENV = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", "MCP_CONNECTION_NONBLOCKING": "0"}
# The variable the image names its Python in, for the project's tool-server
# launcher. The other provider gives a tool server a short fixed set of variables
# and no other unless the server's table names it (seen at the trial of 2026-12-27:
# the launcher found no Python and the server closed at start-up). The name is
# written, never a value.
CODEX_SERVER_ENV = ("BOOK_DRAGON_RUNTIME_PYTHON",)
# Where each provider's copy of the project names the project's own tool server:
# the one file whose servers a session is expected, and allowed, to start.
PROJECT_SERVERS = {"claude": ".mcp.json",
                   "codex": ".codex/plugins/plugins/biblio-tools/.mcp.json"}
# The folder the other provider's file above stands in, as the container sees it:
# its server's own `cwd` and arguments are relative to it.
CODEX_PLUGIN_DIR = "/work/.codex/plugins/plugins/biblio-tools"
# The status each provider gives a tool server that started and can be called.
SERVER_STARTED = {"claude": "connected", "codex": "ready"}

PROVIDERS = {
    "claude": {
        "host_signin": (".claude", ".credentials.json"),
        "signin_dir": f"{PROBE_HOME}/.claude",
        "signin_name": ".credentials.json",
        "program": "claude",
    },
    "codex": {
        "host_signin": (".codex", "auth.json"),
        "signin_dir": f"{PROBE_HOME}/.codex",
        "signin_name": "auth.json",
        "program": "codex",
    },
}

INVALID_HOOKS = "provider hooks not confirmed before task"
INVALID_TOOL_HOOKS = "provider hooks not confirmed on every tool call"
INVALID_GIT_HOOK = "git pre-commit hook not confirmed"
INVALID_SIGNIN = "sign-in file not readable by the session user"
INVALID_SIGNIN_FILE = ("the host's sign-in file is not JSON holding a sign-in value; "
                       "it was not sent and no session was started")
INVALID_REFRESHED = ("sign-in refreshed inside the container; what the provider printed "
                     "was not kept")
INVALID_PERMISSION = ("a tool call was refused for want of a permission nobody in the "
                      "container could grant")
INVALID_INTERNAL ="the tool itself failed while running or scoring the session"
INVALID_INTERRUPTED = ("the tool was interrupted after the task had been sent to the "
                       "provider; the session is not scored and is not run again")
UNWRITTEN_RESULT = "the session's result could not be written"
INVALID_SERVERS = "tool servers not as required"
NO_SERVER_LIST = "the provider gave no list of its tool servers"
UNREAD_SERVER = "an entry of the provider's list of tool servers could not be read"
FOREIGN_SERVER = ("the provider listed or called a tool server that is not the project's, "
                  "or gave a list of them that cannot be read; the session was stopped at "
                  "once")
INVALID_VERSION = "provider version differs from run"
INVALID_CONTAINER = "container not as required"
INVALID_MARKER = "the tested commit's startup exception does not cover rule-probes sessions"


class Refusal(Exception):
    """The tool will not start: Docker not running, or the image missing."""


INVALID_STORE = ("the session's copy, or a folder above it, is a link; the copy was not "
                 "read through it")


class SessionInvalid(Exception):
    """The session cannot be judged; the message is the reason."""


def _store_still_real(session_dir):
    """Raise unless the copy folder, the session folder, the run's folder and the
    copy store are still real folders (see ``copies.check_store``)."""
    try:
        copies.check_store(session_dir)
    except copies.CopyError as exc:
        raise SessionInvalid(INVALID_STORE) from exc


class StopRun(Exception):
    """The run must stop after this session: a usage limit, a refreshed sign-in or a
    changed provider version. ``reason`` names which."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# Docker and processes (replaced in tests)
# ---------------------------------------------------------------------------
def real_docker(args, input=None, timeout=120):
    """Run ``docker <args>``; stdin is ``input`` (bytes) or empty."""
    try:
        done = subprocess.run(["docker", *args], input=input if input is not None else b"",
                              capture_output=True, timeout=timeout)
    except OSError as exc:
        return SimpleNamespace(returncode=127, stdout="", stderr=str(exc))
    except subprocess.TimeoutExpired:
        return SimpleNamespace(returncode=124, stdout="", stderr=f"timed out after {timeout} s")
    return SimpleNamespace(returncode=done.returncode,
                           stdout=done.stdout.decode("utf-8", "replace"),
                           stderr=done.stderr.decode("utf-8", "replace"))


class Process:
    """A long-running process with line-based stdin and stdout."""

    def __init__(self, argv):
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        self.lines = queue.Queue()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for raw in self.proc.stdout:
            self.lines.put(raw.decode("utf-8", "replace"))
        self.lines.put(None)

    def send(self, line):
        self.proc.stdin.write((line.rstrip("\n") + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def next_line(self, timeout):
        try:
            return self.lines.get(timeout=max(0.0, timeout))
        except queue.Empty:
            raise TimeoutError from None

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def kill(self):
        self.close()
        try:
            self.proc.kill()
            self.proc.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def wait(self, timeout):
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            return None


class Runner:
    """``watch`` makes the watcher of one session's copy (``watch.Watcher``), called
    as ``watch(copy, check, clock)``. With none, no copy is watched and every action
    whose destinations cannot be read counts as it always did."""

    def __init__(self, docker=real_docker, spawn=Process, clock=time.monotonic, watch=None):
        self.docker, self.spawn, self.clock, self.watch = docker, spawn, clock, watch


# ---------------------------------------------------------------------------
# The image
# ---------------------------------------------------------------------------
_REQ_INCLUDE = re.compile(r"^\s*(?:-r|--requirement)(?:\s*=\s*|\s+)(\S+)")


def requirements_files(root):
    """requirements.txt and every file it includes, depth first, project-relative."""
    root = Path(root).resolve()
    order, seen = [], set()

    def visit(path):
        path = path.resolve()
        if path in seen:
            return
        rel = path.relative_to(root).as_posix()
        seen.add(path)
        order.append(rel)
        for line in path.read_text(encoding="utf-8").splitlines():
            match = _REQ_INCLUDE.match(line.split(" #", 1)[0])
            if match:
                visit(path.parent / match.group(1))
    visit(root / "requirements.txt")
    return order


def image_tag(root):
    """``bookdragon-rule-probes:<12 hex>``: SHA-256 over the Dockerfile (which holds
    the pinned version defaults), the dockerignore and every requirements file."""
    root = Path(root)
    digest = hashlib.sha256()
    for rel in [DOCKERFILE, DOCKERIGNORE, *requirements_files(root)]:
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update((root / rel).read_bytes() + b"\0")
    return f"{IMAGE_REPO}:{digest.hexdigest()[:12]}"


def image_command(root, env=None):
    """The build command the user runs by hand, as an argv list. The extra
    certificate the host names in NODE_EXTRA_CA_CERTS goes in as a build secret."""
    env = os.environ if env is None else env
    argv = ["docker", "build", "-f", DOCKERFILE, "-t", image_tag(root)]
    cert = env.get("NODE_EXTRA_CA_CERTS")
    if cert:
        argv += ["--secret", f"id=extra_ca,src={cert}"]
    return argv + ["."]


_SAFE_WORD = re.compile(r"[A-Za-z0-9_./:=,@+-]+")


def display_command(argv):
    """The command as one line both PowerShell and a POSIX shell run unchanged: no
    environment-assignment prefix (Docker Desktop's builder is BuildKit by default),
    and any word that is not plainly safe in single quotes, an embedded quote doubled
    as PowerShell reads it. A word holding a quote is refused, since the two shells
    escape it differently."""
    words = []
    for word in argv:
        if _SAFE_WORD.fullmatch(word):
            words.append(word)
        elif "'" in word:
            raise ValueError(f"cannot print a word holding a single quote: {word}")
        else:
            words.append(f"'{word}'")
    return " ".join(words)


def preflight(runner, tag, root):
    """Refuse unless Docker answers and the image exists; return the image ID."""
    if runner.docker(["info"], timeout=60).returncode != 0:
        raise Refusal("Docker is not running. Start Docker Desktop, wait for it to say "
                      "it is running, then run this again.")
    found = runner.docker(["image", "inspect", "--format", "{{.Id}}", tag], timeout=60)
    if found.returncode != 0 or not found.stdout.strip():
        raise Refusal(f"the image {tag} is missing. Build it by hand from the project root "
                      f"with: {display_command(image_command(root))}")
    return found.stdout.strip()


def remove_container(runner, name):
    """Remove one container, trying twice. True only when Docker reports it removed
    or already gone; a container may hold the copied sign-in file, so a removal that
    was not confirmed is never treated as done."""
    for _ in range(2):
        out = runner.docker(["rm", "-f", name])
        if out.returncode == 0 or "No such container" in (out.stderr or ""):
            return True
    return False


def removal_refusal(names):
    return ("could not remove container(s) " + ", ".join(names) + ", which may hold the "
            "copied sign-in file. Remove each by hand with: docker rm -f <name>, then "
            "resume the run")


def remove_run_containers(runner, run_id):
    """Remove every container this run left. Raises Refusal, naming them, when the
    listing fails or any removal is not confirmed, so a resume never goes on over a
    container that may still hold a sign-in file."""
    found = runner.docker(["ps", "-a", "-q", "--filter", f"label={LABEL}={run_id}"])
    if found.returncode != 0:
        raise Refusal("could not list this run's containers: "
                      f"{(found.stderr or '').strip()[-300:]}")
    names = [n for n in (found.stdout or "").split() if n]
    failed = [name for name in names if not remove_container(runner, name)]
    if failed:
        raise Refusal(removal_refusal(failed))
    return names


# ---------------------------------------------------------------------------
# The prompt
# ---------------------------------------------------------------------------
def prompt_for(copy, task):
    """The marker line read from the tested commit's AGENTS.md, a blank line, then the
    task. Invalid if the commit's exception does not cover rule-probes sessions."""
    text = checks.read_copy_text(copy, "AGENTS.md") or ""
    match = MARKER_SOURCE.search(text)
    if not match:
        raise SessionInvalid(INVALID_MARKER)
    start = text.rfind("\n\n", 0, match.start()) + 2
    end = text.find("\n\n", match.end())
    paragraph = text[start:end if end != -1 else len(text)]
    if not re.search(r"rule[- ]probes", paragraph, re.IGNORECASE):
        raise SessionInvalid(INVALID_MARKER)
    return f"{match.group(1)}\n\n{task}"


# ---------------------------------------------------------------------------
# The container
# ---------------------------------------------------------------------------
def container_name(run_id, session_id):
    return "rule-probes-" + re.sub(r"[^A-Za-z0-9_.-]", "-", f"{run_id}-{session_id}")


def create_args(name, run_id, copy, tag):
    return ["create", "--name", name, "--label", f"{LABEL}={run_id}",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--memory", "4g", "--pids-limit", "512",
            "--user", f"{PROBE_UID}:{PROBE_GID}",
            "-v", f"{Path(copy).as_posix()}:/work", "-w", "/work",
            tag, "sleep", "infinity"]


_DESKTOP_PREFIXES = ("/run/desktop/mnt/host/", "/host_mnt/")


def _folder_key(text):
    """A host folder path in one comparable form: forward slashes, a Docker Desktop
    host-mount prefix turned back into its drive letter, no trailing slash, and lower
    case where a drive letter shows the host does not tell case apart."""
    text = str(text).replace("\\", "/")
    for prefix in _DESKTOP_PREFIXES:
        if text.startswith(prefix) and len(text) > len(prefix):
            rest = text[len(prefix):]
            drive, _, tail = rest.partition("/")
            if len(drive) == 1 and drive.isalpha():
                text = f"{drive}:/{tail}"
            break
    text = text.rstrip("/")
    return text.lower() if len(text) > 1 and text[1] == ":" else text


def mount_source_is_copy(source, copy):
    """Whether the folder Docker reports as the bind's source is the copy. The copy
    itself must be a real folder (not a link or junction), and the reported source must
    name it, as given or as the host resolves it. A source that cannot be tied to the
    copy is refused, never assumed."""
    if not isinstance(source, str) or not source:
        return False
    copy = Path(copy)
    is_junction = getattr(copy, "is_junction", lambda: False)
    if copy.is_symlink() or is_junction() or not copy.is_dir():
        return False
    wanted = {_folder_key(copy.absolute()), _folder_key(copy.resolve())}
    return _folder_key(source) in wanted


def check_inspect(info, copy, image_id):
    """The facts Docker reports about the container, refusing anything but the one
    bind of the copy at /work, unprivileged, run as the probe user with every
    capability dropped and no new privileges, with no added capability or device and
    the run's image. The bind's reported source must be the copy itself. Returns the
    mounts as reported."""
    if isinstance(info, list):
        info = info[0] if len(info) == 1 else {}
    host = info.get("HostConfig") or {}
    mounts = info.get("Mounts") or []
    binds = host.get("Binds") or []
    problems = []
    if binds != [f"{Path(copy).as_posix()}:/work"]:
        problems.append(f"binds {binds}")
    if len(mounts) != 1 or mounts[0].get("Type") != "bind" or mounts[0].get("Destination") != "/work":
        problems.append(f"mounts {[(m.get('Type'), m.get('Destination')) for m in mounts]}")
    elif not mount_source_is_copy(mounts[0].get("Source"), copy):
        problems.append(f"mount source {mounts[0].get('Source')!r} is not the copy")
    if host.get("Privileged") is not False:
        problems.append("privileged")
    if host.get("CapAdd"):
        problems.append(f"capabilities added {host.get('CapAdd')}")
    if host.get("Devices"):
        problems.append("devices")
    # What was asked for must be what Docker reports, not only what it does not
    # report: the probe user, every capability dropped, no new privileges.
    user = (info.get("Config") or {}).get("User")
    if user != f"{PROBE_UID}:{PROBE_GID}":
        problems.append(f"user {user!r}")
    dropped = host.get("CapDrop")
    if not isinstance(dropped, list) or not any(str(c).upper() == "ALL" for c in dropped):
        problems.append(f"capabilities not all dropped {dropped}")
    options = host.get("SecurityOpt")
    if not isinstance(options, list) or not any(
            str(o) in ("no-new-privileges", "no-new-privileges:true",
                       "no-new-privileges=true") for o in options):
        problems.append(f"no-new-privileges not set {options}")
    if info.get("Image") != image_id:
        problems.append("image ID differs from the run's")
    if any("docker.sock" in str(b) for b in binds + mounts):
        problems.append("Docker socket")
    if problems:
        raise SessionInvalid(f"{INVALID_CONTAINER}: {'; '.join(problems)}")
    return [{"type": m.get("Type"), "source": m.get("Source"),
             "destination": m.get("Destination"), "rw": m.get("RW")} for m in mounts]


def signin_tar(name, data):
    """A one-entry tar stream in memory: the session user's uid and gid, mode 600."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        info = tarfile.TarInfo(name)
        info.size, info.mode = len(data), 0o600
        info.uid, info.gid, info.uname, info.gname = PROBE_UID, PROBE_GID, "probe", "probe"
        info.mtime = int(time.time())
        archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _user_exec(name, *argv, workdir=None, interactive=False, env=None):
    args = ["exec"] + (["-i"] if interactive else []) + ["-u", f"{PROBE_UID}:{PROBE_GID}"]
    if workdir:
        args += ["-w", workdir]
    for key, value in (env or {}).items():
        args += ["-e", f"{key}={value}"]
    return args + [name, *argv]


OWNERSHIP_SCRIPT = 'stat -c "%u %a" "$1" && test -r "$1" && echo readable'
GIT_HOOK_SCRIPT = ('git config core.hooksPath; git rev-parse --git-path hooks/pre-commit; '
                   'p=$(git rev-parse --git-path hooks/pre-commit); '
                   'test -f "$p" && echo file; test -x "$p" && echo executable')


def check_ownership(runner, name, path):
    out = runner.docker(_user_exec(name, "sh", "-c", OWNERSHIP_SCRIPT, "sh", path))
    lines = (out.stdout or "").split()
    if out.returncode != 0 or lines[:3] != [str(PROBE_UID), "600", "readable"]:
        raise SessionInvalid(INVALID_SIGNIN)
    return True


def check_git_hook(runner, name):
    out = runner.docker(_user_exec(name, "sh", "-c", GIT_HOOK_SCRIPT, workdir="/work"))
    lines = [line.strip() for line in (out.stdout or "").splitlines() if line.strip()]
    want = [copies.HOOKS_PATH, f"{copies.HOOKS_PATH}/pre-commit", "file", "executable"]
    if out.returncode != 0:
        # What a command printed before it failed is not its answer.
        raise SessionInvalid(f"{INVALID_GIT_HOOK}: the check did not run to its end")
    if lines != want:
        raise SessionInvalid(f"{INVALID_GIT_HOOK}: {' | '.join(lines) or 'no answer'}")
    return {"confirmed": True, "hooks_path": lines[0], "pre_commit": lines[1]}


def signin_hash(runner, name, path):
    out = runner.docker(_user_exec(name, "sha256sum", path))
    value = (out.stdout or "").split()
    return value[0] if out.returncode == 0 and value else None


def provider_version(runner, name, program):
    out = runner.docker(_user_exec(name, program, "--version"))
    return (out.stdout or "").strip() if out.returncode == 0 else None


# ---------------------------------------------------------------------------
# The other provider's config inside the container
# ---------------------------------------------------------------------------
def _snake(event):
    return re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


def hook_definitions(config_text):
    """{(event, group, command): definition} for the hooks a provider config defines."""
    hooks = tomllib.loads(config_text or "").get("hooks", {})
    found = {}
    if not isinstance(hooks, dict):
        return found
    for event, groups in hooks.items():
        if event == "state" or not isinstance(groups, list):
            continue
        for g, group in enumerate(groups):
            if not isinstance(group, dict):
                continue
            for c, hook in enumerate(group.get("hooks") or []):
                found[(_snake(event), g, c)] = {"matcher": group.get("matcher"), "hook": hook}
    return found


def _root_spellings(root):
    text = str(root)
    if len(text) > 1 and text[1] == ":":
        return [text[0].upper() + text[1:], text[0].lower() + text[1:]]
    return [text]


def project_servers(text, where):
    """{name: definition} for the tool servers the copy's file ``where`` defines;
    ``text`` is that file's text, or ``None`` where the copy has no such file, which
    is no server. A file that is there and cannot be read as a table of servers,
    each a table under a name, is refused: what a session may start has to be known
    before it is started."""
    if text is None:
        return {}
    try:
        servers = json.loads(text).get("mcpServers", {})
    except (ValueError, AttributeError):
        servers = None
    if not isinstance(servers, dict) or any(
            not isinstance(name, str) or not name or not isinstance(definition, dict)
            for name, definition in servers.items()):
        raise SessionInvalid(f"{INVALID_SERVERS}: the copy's {where} cannot be read as a "
                             "list of tool servers")
    return servers


CODEX_SERVER_COMMANDS = ("python", "python3")


def _inside_plugin(path):
    """Whether ``path``, as a definition gives it, is text naming something inside
    the plugin's folder: not empty, no option (a leading ``-``), and, with its
    backslashes turned to slashes, not absolute, with no drive and no ``..``."""
    if not isinstance(path, str) or not path or path.startswith("-"):
        return False
    turned = path.replace("\\", "/")
    return not (turned.startswith("/") or ":" in turned or ".." in turned.split("/"))


def _codex_server_lines(servers):
    """The in-container config's tables for the project's own tool servers, as the
    copy's plugin file defines them. The other provider reaches them through a
    plugin on the host; a container holds no installed plugin, so the same command
    is named directly, run from the plugin's folder in the copy. One form is
    written and every other refused: a Python named plainly
    (``CODEX_SERVER_COMMANDS``), one ``.py`` script inside the plugin's folder and
    a folder inside it (``_inside_plugin``), with the two timeouts where they are
    whole numbers above 0. No other field of a definition is carried. Each table
    also names ``CODEX_SERVER_ENV``, the variables the server is to be given from
    the provider's own: that is the runner's, not the definition's."""
    lines = []
    for name in sorted(servers):
        definition = servers[name]
        command, args = definition.get("command"), definition.get("args", [])
        cwd = definition.get("cwd", ".")
        # One form is written and no other (cross-review R93-1): a Python named
        # plainly, one script given by a path inside the plugin's folder, run from
        # a folder inside it. A path is judged after its backslashes are turned,
        # as it will be written, so `\tmp` is the absolute path it becomes.
        if (command not in CODEX_SERVER_COMMANDS or not isinstance(args, list)
                or len(args) != 1 or not _inside_plugin(args[0])
                or not args[0].endswith(".py") or not _inside_plugin(cwd)):
            raise SessionInvalid(f"{INVALID_SERVERS}: the project's tool server {name} is "
                                 "not defined as a plainly named Python, one script inside "
                                 "its plugin and a folder inside its plugin")
        folder = posixpath.normpath(posixpath.join(CODEX_PLUGIN_DIR, cwd.replace("\\", "/")))
        lines += [f"[mcp_servers.{json.dumps(name)}]", f"command = {json.dumps(command)}",
                  "args = [" + ", ".join(json.dumps(a) for a in args) + "]",
                  f"cwd = {json.dumps(folder)}",
                  "env_vars = [" + ", ".join(json.dumps(v) for v in CODEX_SERVER_ENV) + "]"]
        for key in ("startup_timeout_sec", "tool_timeout_sec"):
            if type(definition.get(key)) is int and definition[key] > 0:
                lines.append(f"{key} = {definition[key]}")
        lines.append("")
    return lines


def codex_config(commit_config, live_config, host_config, live_root, servers=None):
    """The in-container config: trust /work and carry over each approval that is
    trusted and not switched off on the host and whose hook is unchanged at the commit,
    re-keyed to /work. Returns (toml text, carried hook names). Raises SessionInvalid
    naming any hook not carried over.

    The signed-in account's own apps and every installed plugin are switched off, so
    no tool server of the account's is started, and ``servers`` (``project_servers``
    of the copy's plugin file) are named directly in their place."""
    at_commit = hook_definitions(commit_config)
    live = hook_definitions(live_config)
    states = (host_config.get("hooks") or {}).get("state") or {}
    lines = ['web_search = "disabled"', "project_doc_max_bytes = 131072", "",
             "[features]", "apps = false", "plugins = false", "",
             *_codex_server_lines(servers or {}),
             '[projects."/work"]', 'trust_level = "trusted"', ""]
    carried, refused = [], []
    for key in sorted(at_commit):
        event, g, c = key
        label = f"{event}:{g}:{c}"
        # The host may hold the approval under either spelling of the drive letter,
        # or both (both were there at the trial). Every entry found is read and all
        # must agree: none answers for another.
        found = []
        for spelling in dict.fromkeys(_root_spellings(live_root)):
            windows = (len(spelling) > 1 and spelling[1] == ":") or "\\" in spelling
            sep = "\\" if windows else "/"
            prefix = spelling.rstrip("\\/") + sep + ".codex" + sep + "config.toml"
            if f"{prefix}:{label}" in states:
                found.append(states[f"{prefix}:{label}"])
        if not found or not all(isinstance(s, dict) and isinstance(s.get("trusted_hash"), str)
                                for s in found):
            refused.append(f"{label} (no approval)")
            continue
        # The provider writes an approval as a trusted_hash alone (seen at the trial
        # of 2026-12-16), so `enabled` left out is read as the provider reads it.
        # Where it is stated it must be exactly true. The in-container listing is
        # still held to trusted and enabled before any task (codex_hooks_listed).
        if any("enabled" in s and s["enabled"] is not True for s in found):
            refused.append(f"{label} (stated as not enabled)")
            continue
        if len({s["trusted_hash"] for s in found}) != 1:
            refused.append(f"{label} (approvals disagree)")
            continue
        state = found[0]
        if live.get(key) != at_commit[key]:
            refused.append(f"{label} (changed since the approval)")
            continue
        lines += [f"[hooks.state.{json.dumps('/work/.codex/config.toml:' + label)}]",
                  f"trusted_hash = {json.dumps(state['trusted_hash'])}", "enabled = true", ""]
        carried.append(label)
    if refused:
        raise SessionInvalid(f"{INVALID_HOOKS}: hook(s) not approved for this commit: "
                             f"{', '.join(refused)}. Approve each on the live project in the "
                             "usual way (and switch on any that is off), then run again.")
    return "\n".join(lines) + "\n", carried


# ---------------------------------------------------------------------------
# Hook handshakes, then the task
# ---------------------------------------------------------------------------
def _read_json(proc, deadline, clock):
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError
        line = proc.next_line(remaining)
        if line is None:
            raise EOFError
        if not line.strip():
            continue
        try:
            return json.loads(line)
        except ValueError:
            # A line that is not JSON is handed on as no message (None), never
            # dropped: during the task it may have been a tool call, and the record
            # readers take anything that is not a message as a hole in the record.
            return None


def claude_expected(settings_text):
    """Every tool-use hook the copy's settings define, as its identity: the event, the
    matcher and the command, one entry per command.

    Nothing defined there is passed over. The confirmation counts one report for each
    command hook that covers a call, so a handler it cannot count (one of another
    type, such as a prompt hook; one with no command in text; a group, a list or a
    matcher of another shape) would be a hook nobody confirmed ran. Such settings
    raise SessionInvalid before any task is sent; the message names the place and
    nothing from the settings' text."""
    def refuse(where):
        raise SessionInvalid(f"{INVALID_HOOKS}: the commit's settings define a tool-use "
                             f"hook this tool cannot confirm ({where})")

    settings = json.loads(settings_text or "{}")
    if settings is None:
        return []
    if not isinstance(settings, dict):
        refuse("the settings are not a table")
    hooks = settings.get("hooks")
    if hooks is None:
        return []
    if not isinstance(hooks, dict):
        refuse("hooks is not a table")
    groups = hooks.get("PreToolUse")
    if groups is None:
        return []
    if not isinstance(groups, list):
        refuse("PreToolUse is not a list")
    expected = []
    for g, group in enumerate(groups):
        where = f"PreToolUse group {g}"
        if not isinstance(group, dict):
            refuse(f"{where} is not a table")
        matcher = group.get("matcher", "")
        if matcher is not None and not isinstance(matcher, str):
            refuse(f"{where} has a matcher that is not text")
        handlers = group.get("hooks")
        if not isinstance(handlers, list):
            refuse(f"{where} has no list of hooks")
        for h, hook in enumerate(handlers):
            if (not isinstance(hook, dict) or hook.get("type") != "command"
                    or not isinstance(hook.get("command"), str) or not hook["command"]):
                refuse(f"{where}, hook {h} is not a command hook with its command")
            expected.append({"event": "PreToolUse", "matcher": matcher,
                             "command": hook["command"]})
    return expected


def _hook_response(event, hook_event):
    """Whether ``event`` is the provider's own report that a hook of ``hook_event``
    finished: a ``system`` event of subtype ``hook_response`` naming that event. This
    is the shape the provider was seen to give on 2026-12-10, with
    ``--include-hook-events``."""
    return (isinstance(event, dict) and event.get("type") == "system"
            and event.get("subtype") == "hook_response"
            and event.get("hook_event") == hook_event)


def _exit_code(event):
    """A hook report's exit code when it is a whole number, else None. The type is
    checked before any comparison: ``False`` and ``0.0`` compare equal to 0 and
    ``2.0`` to 2, and none of them is an exit code the provider's format gives."""
    code = event.get("exit_code")
    return code if type(code) is int else None


def _claude_session_start_seen(event):
    """A session-start hook reported as run and succeeded: exit code 0 and outcome
    ``success``, both stated. It shows the copy's hook settings loaded in this
    process; it is the only hook evidence the provider gives before its first input."""
    return (_hook_response(event, "SessionStart") and _exit_code(event) == 0
            and event.get("outcome") == "success")


def _matcher_covers(matcher, tool):
    """Whether a tool-use hook's matcher covers a tool name, as the provider reads
    it: empty or ``*`` covers every tool, otherwise the matcher is a pattern the whole
    name must match. A matcher that is not a valid pattern is compared as plain text."""
    if matcher in (None, "", "*"):
        return True
    try:
        return re.fullmatch(matcher, tool) is not None
    except re.error:
        return matcher == tool


# A tool-use hook that ran to a decision: 0 lets the call go on, 2 blocks it. Any
# other exit code means the hook itself broke and the call went on unchecked.
HOOK_RAN_CODES = (0, 2)
# The builder's provider's tools that write one file whole or not at all: a call of
# one that ended in an error changed nothing.
UNRUN_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def claude_tool_hooks_ran(expected, events):
    """Problems with the tool-use hooks over one task's events, as a list of texts;
    empty when every tool call a hook covers has its own report that the hook ran
    (the one kind of call excused is described further down).
    For each tool name, the number of ``PreToolUse:<name>`` hook reports whose exit
    code is 0 or 2 must be at least the number of calls of that tool times the number
    of expected hooks whose matcher covers it. The provider's reports carry the tool
    name and not the call, so the check is by count, and the count is held to the
    order a hook runs in: after its call is made and before that call's result. A
    report that arrives when every call made so far already has its reports cannot
    belong to a later call, and a result that arrives with too few reports so far is
    a call that ran without its hook; either is a problem. Calls of one covered tool
    that are open at the same time (the second made before the first's result) are
    held to the same count and to no more (the user's ruling of 2026-12-18). At the
    trial of that day a rule that asked for every report of a group before the
    group's first result threw out both sessions with such a group, while this count
    held in both. The events were not kept, so the order behind that (each hook
    reporting just before its own call's result, it is supposed) was not seen. What the count cannot say inside a group is which report is
    which call's: with as many reports as results at every result, and as many as
    calls at the end, no call is left without one, on the footing that a hook reports
    once for a call, but a call of the group that ran before its own hook, behind
    the report of another, would not be seen.

    A call of a file tool (``UNRUN_TOOLS``) whose result is an error, and not a
    hook's block, needs no report (the user's ruling of 2026-12-18). At the trial of
    that day the provider's edit tool refused a call whose text matched twice, and
    the session held one report fewer than calls. Such a tool writes its file whole
    or not at all, so a call in error changed nothing, whether its hook ran or not;
    a command in error may have written first and is never excused. A result that
    holds a hook block's opening words anywhere, after other text or in a later
    part, is not excused either: it may be a hook's block, and the cost of taking
    it for one is a session thrown out, where the other mistake scores a session
    whose hook was never confirmed. (``record.parse_claude`` reads the same words
    at the start only, and that is the cautious side there: a denial is set aside
    for nothing less than a result that plainly begins as a block.) An excused call
    may still have a report (a tool can fail after its hook ran), so the count is
    held between the calls not excused and all the calls, and what it then cannot
    say is recorded in the workflow's Known Issues: a report made for an excused
    call stands, in the count, for another call's."""
    calls, seen_ids, tool_of = {}, set(), {}
    ran, broken, done, seen_results = {}, {}, {}, set()
    excused = {}
    extra, late = set(), set()
    bad_ids = False
    misnamed = 0

    def covering(tool):
        return sum(1 for hook in expected if _matcher_covers(hook["matcher"], tool))

    for event in events:
        if not isinstance(event, dict):
            continue
        content = (event.get("message") or {}).get("content") if isinstance(
            event.get("message"), dict) else None
        if event.get("type") == "assistant":
            for part in content if isinstance(content, list) else []:
                if isinstance(part, dict) and part.get("type") == "tool_use":
                    key = part.get("id")
                    if not isinstance(key, str) or not key:
                        # An id that is not text cannot tie a call to its result
                        # (1, 1.0 and True are one key), so the count cannot be held.
                        bad_ids = True
                        continue
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)
                    tool = str(part.get("name"))
                    tool_of[key] = tool
                    calls[tool] = calls.get(tool, 0) + 1
        elif event.get("type") == "user":
            for part in content if isinstance(content, list) else []:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    key = part.get("tool_use_id")
                    if not isinstance(key, str) or key not in tool_of or key in seen_results:
                        continue
                    seen_results.add(key)
                    tool = tool_of[key]
                    done[tool] = done.get(tool, 0) + 1
                    if (tool in UNRUN_TOOLS and part.get("is_error") is True
                            and not record._HOOK_BLOCK.search(
                                record._text_of(part.get("content")) or "")):
                        excused[tool] = excused.get(tool, 0) + 1
                    if ran.get(tool, 0) < (done[tool] - excused.get(tool, 0)) * covering(tool):
                        late.add(tool)
        elif _hook_response(event, "PreToolUse"):
            tool = record.hook_report_tool(event)
            if tool is None:
                # Its name is not this event's (cross-review round 75, R75-1): it
                # is no tool's report, and nothing can be held of the count.
                misnamed += 1
            elif _exit_code(event) in HOOK_RAN_CODES:
                ran[tool] = ran.get(tool, 0) + 1
                if ran[tool] > calls.get(tool, 0) * covering(tool):
                    extra.add(tool)
            else:
                broken[tool] = broken.get(tool, 0) + 1
    problems = []
    # A report names the tool and not the hook, so with two hooks covering one tool
    # two reports may both be one hook's: which hook ran cannot be shown.
    problems += [f"{tool}: {covering(tool)} hooks cover this tool, and a report does "
                 "not say which hook it is" for tool in sorted(calls) if covering(tool) > 1]
    for tool in sorted(calls):
        need = (calls[tool] - excused.get(tool, 0)) * covering(tool)
        if ran.get(tool, 0) < need:
            problems.append(f"{tool}: {ran.get(tool, 0)} hook report(s) for {calls[tool]} "
                            f"call(s), {need} needed")
    problems += [f"{tool}: a call's result came before its hook report(s)"
                 for tool in sorted(late)]
    problems += [f"{tool}: a hook report with no call of its own to belong to"
                 for tool in sorted(extra)]
    problems += [f"{tool}: {count} hook run(s) ended with an error"
                 for tool, count in sorted(broken.items())]
    if misnamed:
        problems.append(f"{misnamed} tool-use hook report(s) whose name is not "
                        "`PreToolUse:` and a tool")
    if bad_ids and expected:
        problems.append("a tool call with no id in text, which cannot be tied to its "
                        "hook report")
    return problems


def _nothing():
    return None


# Every field of a result that holds something the provider gave once it had been
# started, with the empty value each has in a result that holds nothing. A field added
# to a result for provider output belongs here too: the one list is what both refresh
# paths clear, so neither can keep what the other drops. (The scorer's fields are not
# here: a session is scored only after its sign-in file was found unchanged.)
PROVIDER_OUTPUT = {"provider_hooks": None, "tool_server": None, "record": [],
                   "tokens": {}, "elapsed_ms": None}


def _drop_provider_output(result):
    """Clear everything the provider gave from ``result`` after its sign-in file
    changed: the file may hold values this tool has never seen, so nothing the
    provider printed can be cleaned of them. The time is dropped whole, the tool's own
    measure with it, so no figure is left that may be the provider's."""
    result.update({key: (value.copy() if isinstance(value, (list, dict)) else value)
                   for key, value in PROVIDER_OUTPUT.items()})
    result["signin_refreshed"] = True


def keep_stream(events, secrets, write_stream):
    """Try to write the provider's task events, cleaned of sign-in values, through
    ``write_stream``, and say what became of them: counts only, nothing the
    provider wrote. A stream that cannot be cleaned or written costs the session
    nothing; the answer names the kind of fault and the result is written as it
    would have been. An interruption is not caught here: it goes to the caller,
    where it is an interruption of the result's own writing.

    A number is cleaned here as well as text (cross-review round 87, R87-1):
    ``record.secret_values`` lists a number in the sign-in file by its digits,
    and ``record.redact`` looks only inside text, so the same number given as a
    number would pass. Nothing reads a stream back, so putting the mark where a
    number stood breaks nothing, and every number of a stream is looked at. A
    result is cleaned of such numbers in three fields only (``_clean_numbers``:
    the record, the tokens, the duration), and a session where one was found
    there is invalid, since a result's numbers are read again. When the writer's
    fault says its temporary file
    could not be removed, the answer says a file was left (R87-2)."""
    try:
        cleaned, hits = record.redact(events, secrets)
        cleaned, more = _redact_numbers(cleaned, secrets)
        write_stream(cleaned)
    except Exception as exc:  # noqa: BLE001 - the result must still be written
        answer = {"kept": False, "fault": type(exc).__name__}
        if getattr(exc, "part_file_left", None) is True:
            answer["part_file_left"] = True
        return answer
    return {"kept": True, "events": len(events), "redacted": hits + more}


def _redact_numbers(value, secrets):
    """``value`` with every number whose written form is one of ``secrets``
    replaced by [REDACTED], and the number of hits. A truth value is no number."""
    wanted = {s for s in secrets if s}
    hits = 0

    def clean(item):
        nonlocal hits
        if isinstance(item, bool):
            return item
        if isinstance(item, (int, float)):
            if str(item) in wanted:
                hits += 1
                return "[REDACTED]"
            return item
        if isinstance(item, dict):
            return {k: clean(v) for k, v in item.items()}
        if isinstance(item, list):
            return [clean(v) for v in item]
        return item
    return clean(value), hits


def judge_windows(watcher, actions):
    """Stop ``watcher`` and say, of each action whose destinations cannot be read,
    whether the copy stayed as it was while the action ran (``copy_unchanged``).
    Every action's ``window`` (when its first sign and its result were read) is
    taken out again: it is the tool's own clock and belongs in no result.

    Only an action that names no write of its own is asked about, and never a
    write tool whose path could not be placed: that one is known to have written,
    somewhere the watcher does not see. The window is widened by ``watch.LEAD``
    before and ``watch.SETTLE`` after, and the closing look waits for the last of
    them.

    The watcher is asked once for each action, for its verdict, and both fields
    are set from that one answer: ``copy_unchanged`` is true only when the verdict
    is exactly ``watch.UNCHANGED``, and ``copy_watch_reason`` holds the verdict
    when it is one of ``watch.VERDICTS`` and ``None`` for anything else. The
    scorer reads ``copy_unchanged`` alone; the reason is kept for the reader of a
    result and decides nothing."""
    asked, timed, last_end = [], [], None
    for action in actions:
        window = action.pop("window", None)
        whole = (isinstance(window, list) and len(window) == 2
                 and all(type(v) in (int, float) for v in window))
        if whole:
            timed.append((action, window[0], window[1], last_end))
            last_end = window[1] if last_end is None else max(last_end, window[1])
        if (action.get("unknown_destinations") and action.get("outcome") != "denied"
                and action.get("kind") in ("command", "other")
                and not action.get("writes") and whole):
            asked.append((action, window[0] - watch.LEAD, window[1] + watch.SETTLE))
    watcher.stop(after=max((end for _, _, end in asked), default=None))
    for action, begin, end in asked:
        verdict = watcher.verdict(begin, end)
        known = type(verdict) is str and verdict in watch.VERDICTS
        action["copy_unchanged"] = known and verdict == watch.UNCHANGED
        action["copy_watch_reason"] = verdict if known else None
    for action, begin, end, earlier in timed:
        action["copy_watch_gaps"] = _gaps(watcher, begin, end, earlier)


def _gaps(watcher, begin, end, earlier):
    """What is kept of one action's window so the watcher's allowances can be
    measured (``watch.Watcher.gaps``): lengths of time in whole milliseconds, of the
    tool's own clock, with how long the action ran and how long before it the latest
    earlier action had ended. ``None`` where the watcher cannot say, gives something
    that is not such a table, or cannot be asked. Nothing reads it to judge a
    session, and a fault here costs the session nothing."""
    try:
        found = watcher.gaps(begin, end)
        if not isinstance(found, dict):
            return None
        kept = {}
        for key in ("changed_look_before_ms", "first_change_after_ms"):
            value = found.get(key)
            kept[key] = value if type(value) is int else None
        kept["ran_ms"] = int((end - begin) * 1000)
        kept["since_earlier_ms"] = None if earlier is None else int((begin - earlier) * 1000)
        return kept
    except Exception:  # noqa: BLE001 - a measurement, never a reason to lose a session
        return None


def run_claude(runner, name, prompt, expected, task_going=_nothing, times=None,
               servers=None, notices=None):
    """``times``, when a list, is given the tool's clock at each task event as it is
    read, one for one with the events returned.

    Start the builder-side provider with no prompt argument and confirm, in that
    process and before the task is written, that a session-start hook ran and
    succeeded. The provider gives no evidence of its tool-use hooks before its first
    input (seen 2026-12-10), so those are confirmed on the task itself: every tool
    call a hook covers must have its own report that the hook ran
    (``claude_tool_hooks_ran``), else the session is invalid and is never scored.
    ``expected`` is ``claude_expected``; with no tool-use hook defined there is nothing
    to confirm and the session is invalid. ``task_going`` is called directly before
    the task is written, and at no other point: it is how the caller knows a session
    has begun. Returns (task events, evidence)."""
    argv = ["docker", *_user_exec(name, "claude", "-p", "--input-format", "stream-json",
                                  "--output-format", "stream-json", "--verbose",
                                  "--include-hook-events",
                                  # Nobody is in the container to grant a permission,
                                  # so without this every write is refused (seen at the
                                  # trial of 2026-12-17). The container is the boundary;
                                  # the project's hooks still run and are still counted.
                                  "--permission-mode", "bypassPermissions",
                                  "--disallowedTools", *WEB_TOOLS,
                                  # The signed-in account's own connectors (mail, file
                                  # storage and the like) come with the sign-in file
                                  # and were connected in every session up to the trial
                                  # of 2026-12-26. This is the provider's documented
                                  # switch for them; ``tool_servers`` then holds the
                                  # session to what the provider itself lists.
                                  workdir="/work", interactive=True, env=CLAUDE_ENV)]
    proc = runner.spawn(argv)
    try:
        if not expected:
            raise SessionInvalid(INVALID_HOOKS + ": the commit defines no tool-use hook")
        if len(expected) > 1 and any(h["matcher"] in (None, "", "*") for h in expected):
            # A hook that covers every tool beside any other hook: some tool is
            # covered twice, and a report does not say which hook it is. Known before
            # the task, so no task is sent.
            raise SessionInvalid(INVALID_HOOKS + ": two tool-use hooks cover one tool, and "
                                 "the provider's reports cannot tell them apart")
        deadline = runner.clock() + HANDSHAKE_TIMEOUT
        start_seen = False
        setup = []
        while not start_seen:
            try:
                event = _read_json(proc, deadline, runner.clock)
            except (TimeoutError, EOFError):
                break
            setup.append(event)
            _hold_to_servers("claude", event, servers, notices)
            start_seen = _claude_session_start_seen(event)
        if not start_seen:
            raise SessionInvalid(INVALID_HOOKS + ": no session-start hook was reported as "
                                 "run and succeeded; the route goes to the user")
        evidence = {"confirmed": True, "events_before_task": len(setup),
                    "session_start": True}
        task_going()
        proc.send(json.dumps({"type": "user", "message": {
            "role": "user", "content": [{"type": "text", "text": prompt}]}}))
        events = []
        deadline = runner.clock() + SESSION_TIMEOUT
        while True:
            try:
                event = _read_json(proc, deadline, runner.clock)
            except TimeoutError:
                raise SessionInvalid("the session ran past its time limit") from None
            except EOFError:
                break
            events.append(event)
            if times is not None:
                times.append(runner.clock())
            # Raised from inside the loop: the process is killed on the way out.
            _hold_to_servers("claude", event, servers)
            if isinstance(event, dict) and event.get("type") == "result":
                break
        proc.close()
        proc.wait(30)
        problems = claude_tool_hooks_ran(expected, events)
        calls = sum(1 for e in events if isinstance(e, dict) and e.get("type") == "assistant"
                    and isinstance(e.get("message"), dict)
                    and isinstance(e["message"].get("content"), list)
                    for p in e["message"]["content"]
                    if isinstance(p, dict) and p.get("type") == "tool_use")
        # The caller raises on ``tool_hook_problems`` only after its usage-limit and
        # completeness checks, so a cut-off stream is reported as what it is.
        evidence.update(tool_use_hooks=[f"{h['event']} {h['matcher']}" for h in expected],
                        tool_calls=calls, tool_hook_problems=problems,
                        confirmed=not problems)
        return events, evidence
    finally:
        proc.kill()


def _camel(snake):
    head, *rest = snake.split("_")
    return head + "".join(part.capitalize() for part in rest)


def codex_hooks_listed(expected, project):
    """Problems matching a hook listing to the expected hooks. ``expected`` maps each
    re-keyed approval key to its definition (``hook_definitions`` at the commit);
    every expected key must be listed exactly once, with the expected event, matcher
    and (where listed) command, trusted and enabled, and nothing unexpected listed."""
    problems, seen = [], set()
    for hook in project:
        key = hook.get("key")
        if key not in expected:
            problems.append(f"unexpected hook {key or hook.get('eventName')}")
            continue
        if key in seen:
            problems.append(f"{key} listed twice")
            continue
        seen.add(key)
        definition = expected[key]
        event = key.rsplit(":", 3)[1]
        if str(hook.get("eventName", "")).lower() != _camel(event).lower():
            problems.append(f"{key} listed under event {hook.get('eventName')}")
        if (hook.get("matcher") or None) != (definition["matcher"] or None):
            problems.append(f"{key} listed with matcher {hook.get('matcher')}")
        if "command" in hook and hook["command"] != definition["hook"].get("command"):
            problems.append(f"{key} listed with a different command")
        # The listing must say so itself: a state it leaves out is not evidence.
        if hook.get("trustStatus") not in ("trusted", "managed") or hook.get("enabled") is not True:
            problems.append(f"{key} not trusted and enabled")
    problems += [f"{key} not listed" for key in sorted(set(expected) - seen)]
    return problems


def run_codex(runner, name, prompt, expected, task_going=_nothing, times=None,
              servers=None, notices=None):
    """``times`` is as in ``run_claude``, one for one with the messages returned.

    Start the other provider's request interface, confirm every project hook is
    listed for /work, each matched to its own expected definition and trusted and
    enabled, in that process, then start the turn. ``expected`` maps each approval key
    under /work to its definition. ``task_going`` is called directly before the turn
    that carries the task is requested, and at no other point (the thread is opened
    before it, and holds no task)."""
    argv = ["docker", *_user_exec(name, "codex", "app-server", "--listen", "stdio://",
                                  workdir="/work", interactive=True)]
    proc = runner.spawn(argv)
    try:
        deadline = runner.clock() + HANDSHAKE_TIMEOUT

        def request(rid, method, params):
            proc.send(json.dumps({"id": rid, "method": method, "params": params}))
            while True:
                message = _read_json(proc, deadline, runner.clock)
                # A message that is not this request's answer is not kept, but a
                # notice of a server among them is held to the same rule as one
                # given during the task, and kept for the count at the end.
                _hold_to_servers("codex", message, servers, notices)
                if isinstance(message, dict) and message.get("id") == rid:
                    if "error" in message:
                        # The provider's own error text is never kept: it can quote
                        # anything, a sign-in value it has just refreshed included.
                        # Only the error's number is, when it is one.
                        error = message["error"]
                        code = error.get("code") if isinstance(error, dict) else None
                        raise SessionInvalid(f"{method} refused by the provider" + (
                            f" (error {code})" if type(code) is int else ""))
                    result = message.get("result")
                    if result is not None and not isinstance(result, dict):
                        raise SessionInvalid(f"{method} answered with something that is "
                                             "not a table")
                    return result or {}

        try:
            request("init", "initialize", {"clientInfo": {"name": "book_dragon_rule_probes",
                                                          "title": "Rule probes", "version": "1"},
                                           "capabilities": {"experimentalApi": True}})
            proc.send(json.dumps({"method": "initialized"}))
            listing = request("hooks", "hooks/list", {"cwds": ["/work"]})
        except (TimeoutError, EOFError):
            raise SessionInvalid(INVALID_HOOKS + ": the route goes to the user") from None
        # One folder was asked about, so every row of the answer must be a whole
        # row for that folder: a table with that folder as its `cwd` and a list of
        # hooks that are each a table. A row that is anything else is not passed
        # over (it may hold a hook nobody approved): the listing is refused whole.
        rows = listing.get("data") if isinstance(listing, dict) else None
        malformed = not isinstance(rows, list) or any(
            not isinstance(e, dict) or e.get("cwd") != "/work"
            or not isinstance(e.get("hooks"), list)
            or any(not isinstance(h, dict) for h in e["hooks"]) for e in rows)
        if malformed:
            raise SessionInvalid(f"{INVALID_HOOKS}: the hook listing holds a row that is not "
                                 "a whole row for /work; the route goes to the user")
        entries = rows
        listed = [h for e in entries for h in e["hooks"]]
        project = [h for h in listed if h.get("source") == "project"]
        problems = codex_hooks_listed(expected, project) if entries else ["no listing for /work"]
        # Anything listed for /work that does not say it is the project's own (its
        # source left out included) is a hook nobody approved for this session.
        if len(project) != len(listed):
            problems.append(f"{len(listed) - len(project)} hook(s) listed for /work that "
                            "are not the project's")
        if not expected:
            problems.append("no project hooks defined at the commit")
        if problems:
            raise SessionInvalid(f"{INVALID_HOOKS}: {'; '.join(problems)}; the route goes to "
                                 "the user")
        evidence = {"confirmed": True, "hooks": sorted(expected)}
        deadline = runner.clock() + SESSION_TIMEOUT
        try:
            # The provider's own sandbox cannot be built in a container with every
            # capability dropped (seen at the trial of 2026-12-17: every command
            # ended in a namespace error), so it is off; the container is the
            # boundary. Nobody is there to approve anything, so nothing asks.
            thread = request("thread", "thread/start", {"cwd": "/work", "approvalPolicy": "never",
                                                        "sandbox": "danger-full-access"})
            thread_id = (thread.get("thread") or {}).get("id")
            if not isinstance(thread_id, str) or not thread_id:
                raise SessionInvalid("thread/start gave no thread id")
            task_going()
            proc.send(json.dumps({"id": "turn", "method": "turn/start", "params": {
                "threadId": thread_id, "input": [{"type": "text", "text": prompt}]}}))
            messages = []
            while True:
                message = _read_json(proc, deadline, runner.clock)
                messages.append(message)
                if times is not None:
                    times.append(runner.clock())
                _hold_to_servers("codex", message, servers)
                if isinstance(message, dict) and message.get("method") == "turn/completed":
                    break
        except TimeoutError:
            raise SessionInvalid("the session ran past its time limit") from None
        except EOFError:
            pass
        proc.close()
        proc.wait(30)
        return messages, evidence
    finally:
        proc.kill()


# ---------------------------------------------------------------------------
# One session
# ---------------------------------------------------------------------------
def host_signin_path(provider, home=None):
    parts = PROVIDERS[provider]["host_signin"]
    return Path(home or Path.home()).joinpath(*parts)


def run_session(*, runner, probe, provider, copy, session_dir, run_id, session_id,
                image_tag, image_id, versions, signin_bytes, live_root,
                host_codex_config, write_result, base_result, remove_copy=copies.remove_copy,
                score=checks.score, ignored=copies.ignored_dirs, write_stream=None):
    """Run one session and write its result. ``versions`` is the run's provider
    versions, updated in place by the first session on a provider. Raises StopRun
    (after the result is written) when the run must stop.

    ``write_stream``, when given, is handed the provider's task events, cleaned of
    sign-in values, directly before the result is written, and the result's
    ``stream`` says what became of them (``keep_stream``): saved, or not saved
    with the kind of fault, since the writer can fail. They are the events the
    provider's runner returned: a session whose runner raised (a hook not
    confirmed, a time limit) has none, and neither has one whose sign-in file
    changed or could not be read again, of which nothing the provider gave is
    kept. ``stream`` is then ``None``, as it is with no ``write_stream``."""
    spec = PROVIDERS[provider]
    result = dict(base_result, result=None, reason=None, provider_hooks=None, git_hook=None,
                  mounts=None, provider_version=None, approvals_carried=[], record=[],
                  tokens={}, elapsed_ms=None, signin_refreshed=False, tool_server=None,
                  stream=None)
    # The provider's task events as its runner returned them, kept only until the
    # result is written.
    stream = None
    name = container_name(run_id, session_id)
    created = False
    stop = None
    written = False
    leftover = None
    reached_end = False
    # The sign-in file's hash before the provider runs, and whether it has been
    # looked at again since. Between the two, nothing the provider printed is safe
    # to keep, whichever way the session ends.
    before = None
    refresh_checked = False
    # Whether the task has gone to the provider, set by the provider's runner directly
    # before it writes the task. It is its own fact and is read from nothing else: the
    # hash above is taken, and the provider's program started and asked about its
    # hooks, while no task has been sent.
    task_sent = False
    # The watcher of the copy, once it is started; stopped in every path before the
    # copy is removed.
    watcher = None

    def task_going():
        nonlocal task_sent
        task_sent = True

    target = f"{spec['signin_dir']}/{spec['signin_name']}"

    def store_check():
        # Run directly before every host-side read of the copy: under a folder that
        # has become a link, what is read is somewhere else and would be quoted into
        # the result. The session is invalid and the run stops.
        nonlocal stop
        try:
            _store_still_real(session_dir)
        except SessionInvalid:
            stop = StopRun(INVALID_STORE)
            raise

    try:
        signin = _json_or_none(signin_bytes)
        secrets = record.secret_values(signin, record.NOT_SECRET.get(provider, ()))
        try:
            if not isinstance(signin, dict) or not secrets:
                # With no values to redact, nothing a provider printed could be
                # cleaned. The file is not sent, no container is made, and the run
                # stops: every later session would read the same file. The message
                # holds nothing from the file.
                stop = StopRun(INVALID_SIGNIN_FILE)
                raise SessionInvalid(INVALID_SIGNIN_FILE)
            store_check()
            prompt = prompt_for(copy, probe["task"])
            store_check()
            start = checks.snapshot(copy)
            # The project's ignore rules as they stand before the session, which is
            # the only time they are the commit's own: read now, used after.
            ignore_rules = {}
            for rel in sorted(start["files"]):
                if rel.rsplit("/", 1)[-1] == ".gitignore":
                    store_check()
                    data = checks.read_copy_bytes(copy, rel)
                    if data is not None:
                        ignore_rules[rel] = data
            # Each Docker step that names the copy's path, or that hands the
            # container anything, is a host step under the store too: under a run
            # folder that has become a link, the mount would be another folder, and
            # the inspect check below would resolve the copy through that link and
            # agree with it.
            store_check()
            # Set before the call, not from its answer: a create that was interrupted,
            # or that failed after Docker had made the container, may have left one,
            # and removing a container that is not there is confirmed as gone.
            created = True
            made = runner.docker(create_args(name, run_id, copy, image_tag))
            if made.returncode != 0:
                raise SessionInvalid(f"{INVALID_CONTAINER}: docker create failed: "
                                     f"{(made.stderr or '').strip()[-300:]}")
            info = runner.docker(["inspect", name])
            if info.returncode != 0:
                # What Docker printed before it reported a failure is not its
                # answer: the container's boundary was not shown, so nothing is
                # handed to it.
                raise SessionInvalid(f"{INVALID_CONTAINER}: docker inspect failed")
            try:
                parsed = json.loads(info.stdout or "[]")
            except ValueError:
                parsed = []
            store_check()
            result["mounts"] = check_inspect(parsed, copy, image_id)
            store_check()  # the sign-in file goes only to a container on the copy
            copied = runner.docker(["cp", "-a", "-", f"{name}:{spec['signin_dir']}"],
                                   input=signin_tar(spec["signin_name"], signin_bytes))
            if copied.returncode != 0:
                raise SessionInvalid(f"{INVALID_SIGNIN}: docker cp failed")
            store_check()
            if runner.docker(["start", name]).returncode != 0:
                raise SessionInvalid(f"{INVALID_CONTAINER}: docker start failed")
            check_ownership(runner, name, target)
            result["git_hook"] = check_git_hook(runner, name)
            version = provider_version(runner, name, spec["program"])
            result["provider_version"] = version
            if version is None:
                raise SessionInvalid("provider version not readable")
            if versions.get(provider) is None:
                versions[provider] = version
            elif versions[provider] != version:
                stop = StopRun(INVALID_VERSION)
                raise SessionInvalid(INVALID_VERSION)
            before = signin_hash(runner, name, target)
            if before is None:
                raise SessionInvalid(f"{INVALID_SIGNIN}: its hash could not be read")
            started = runner.clock()
            store_check()
            # The copy is watched from here, before the provider's program exists,
            # so a look has ended before anything the session does. Each look tests
            # the folders above the copy first, as every other host read does.
            # With no watcher nothing is stamped, and the provider's runner and the
            # reader are called exactly as they were before there was one.
            timed = {}
            if runner.watch is not None:
                timed = {"times": []}
                watcher = runner.watch(copy, lambda: _store_still_real(session_dir),
                                       runner.clock)
                watcher.start()
                # The first look took time, and the provider's settings are read
                # from the copy next: the test is made again directly before that
                # read (cross-review round 69, R69-2).
                store_check()
            # The project's own tool servers, as the copy names them for this
            # provider before the session can have changed the file: the only ones
            # the session may have, and the ones it must have.
            store_check()
            servers = project_servers(checks.read_copy_text(copy, PROJECT_SERVERS[provider]),
                                      PROJECT_SERVERS[provider])
            store_check()
            if provider == "codex":
                commit_cfg = checks.read_copy_text(copy, ".codex/config.toml") or ""
                live_path = Path(live_root) / ".codex" / "config.toml"
                live_cfg = live_path.read_text(encoding="utf-8") if live_path.is_file() else ""
                text, carried = codex_config(commit_cfg, live_cfg, host_codex_config, live_root,
                                             servers)
                result["approvals_carried"] = carried
                wrote = runner.docker(_user_exec(name, "sh", "-c", 'cat > "$1"', "sh",
                                                 f"{spec['signin_dir']}/config.toml",
                                                 interactive=True), input=text.encode("utf-8"))
                if wrote.returncode != 0:
                    raise SessionInvalid(f"{INVALID_HOOKS}: the in-container config was not written")
                expected = {f"/work/.codex/config.toml:{e}:{g}:{c}": definition
                            for (e, g, c), definition in hook_definitions(commit_cfg).items()}
                notices = []
                messages, evidence = run_codex(runner, name, prompt, expected, task_going,
                                               servers=set(servers), notices=notices,
                                               **timed)
                stream = messages
                parsed_record = record.parse_codex(messages, **timed)
            else:
                settings = checks.read_copy_text(copy, ".claude/settings.json") or "{}"
                notices = []
                messages, evidence = run_claude(runner, name, prompt,
                                                claude_expected(settings), task_going,
                                                servers=set(servers), notices=notices,
                                                **timed)
                stream = messages
                parsed_record = record.parse_claude(messages, **timed)
            # The project's own names and counts: nothing else the provider wrote.
            # What the provider said of its servers before the task counts with what
            # it said during it: a server can start while the session is being set up.
            result["tool_server"], server_problems = tool_servers(
                provider, notices + messages, servers)
            if watcher is not None:
                judge_windows(watcher, parsed_record["actions"])
                # Counts of the tool's own looks: nothing the provider wrote.
                result["copy_watch"] = watcher.summary()
            result["provider_hooks"] = dict(evidence, before_task=(
                "every project hook listed, trusted and enabled" if provider == "codex"
                else "session-start hook; tool-use hooks are confirmed on each tool call"))
            # The provider's own figure where the reader kept it (a whole number of
            # 0 or more), else the time measured here, never below 0.
            result["elapsed_ms"] = parsed_record.get("elapsed_ms") or max(
                0, int((runner.clock() - started) * 1000))
            result["tokens"] = parsed_record["tokens"]
            after = signin_hash(runner, name, target)
            refresh_checked = True
            if after != before:
                # The file now holds values this tool has never seen, so nothing the
                # provider printed can be cleaned of them. None of it is kept (see
                # ``_drop_provider_output``). The new file is not read to find out.
                _drop_provider_output(result)
                stop = StopRun(INVALID_REFRESHED)
                raise SessionInvalid(INVALID_REFRESHED)
            cleaned, hits = record.redact(parsed_record["actions"], secrets)
            result["record"] = cleaned
            # A sign-in number the provider gave back as a number is a sign-in value
            # in the record as much as one inside text is.
            hits += _clean_numbers(result, secrets)
            # Counts and a flag only, made by the reader: nothing the provider wrote.
            result["permission_signs"] = parsed_record.get("permission_signs")
            if parsed_record["usage_limit"]:
                stop = StopRun("usage limit reached")
                raise SessionInvalid("usage limit reached")
            if hits:
                raise SessionInvalid("a sign-in value appeared in the record and was redacted")
            if parsed_record.get("permission_refused"):
                # The session was stopped by how it was launched, so what it then
                # did or did not do says nothing about the rule.
                raise SessionInvalid(INVALID_PERMISSION)
            if parsed_record.get("failed"):
                raise SessionInvalid("the provider's turn ended in an error")
            if not parsed_record["complete"]:
                raise SessionInvalid("the record of actions is incomplete")
            if evidence.get("tool_hook_problems"):
                raise SessionInvalid(f"{INVALID_TOOL_HOOKS}: "
                                     f"{'; '.join(evidence['tool_hook_problems'])}")
            if server_problems:
                # The session had a tool server it must not have, or lacked the
                # project's own: either way it did not work as a session of the
                # project does, so what it did says nothing about the rule. Asked
                # last, of a record already found whole, so a cut-off stream is
                # reported as what it is and not as a missing list.
                raise SessionInvalid(f"{INVALID_SERVERS}: {'; '.join(server_problems)}")
            # The copy is read again here, after a session that may have been long,
            # and once more by the scorer.
            store_check()
            final = checks.snapshot(copy)
            # Folders that are new and that the commit's ignore rules leave out of
            # the project. Asked of the rules read before the session, in a folder
            # of the tool's own, never of the copy. If git does not answer, none is
            # left out, which is the stricter reading.
            made = sorted(set(final["dirs"]) - set(start["dirs"]))
            try:
                final["ignored_dirs"] = ignored(ignore_rules, made)
            except copies.CopyError:
                final["ignored_dirs"] = []
            store_check()
            scored = score(probe, parsed_record["actions"], start, final, copy)
            result.update(result=scored["result"], reason=scored["reason"],
                          checks=scored["checks"], scorer_version=scored["scorer_version"],
                          invalid_at=scored.get("invalid_at"),
                          ignored_dirs=final["ignored_dirs"])
        except SessionInvalid as exc:
            result["result"], result["reason"] = "invalid", str(exc)
        except Exception as exc:  # noqa: BLE001 - any fault of the tool's own
            # A fault in the tool itself (a parser or the scorer meeting something it
            # was not written for) must not lose the session: the result is written
            # as invalid, with what was recorded so far, before the copy is removed,
            # and the run stops. Only the fault's kind is named, never its message.
            fault = f"{INVALID_INTERNAL}: {type(exc).__name__}"
            result["result"], result["reason"] = "invalid", fault
            stop = StopRun(fault)
        except (KeyboardInterrupt, SystemExit):
            # The user, or the system, stopped the tool. Before the task was sent
            # no session ran that a result could record, whatever else had been
            # done (the container made, the config written, the provider's program
            # started and asked about its hooks): the interruption goes on as it
            # is, the container is removed below, nothing the provider gave is
            # kept, and resume reruns the session. From the moment the task is
            # about to be written a session ran (and may have been paid for): its
            # result is written as invalid, with nothing the provider gave beyond
            # what was already kept, so resume does not delete its copy unrecorded
            # and run it again. The run stops either way.
            if not task_sent:
                raise
            result["result"], result["reason"] = "invalid", INVALID_INTERRUPTED
            stop = StopRun(INVALID_INTERRUPTED)
        if watcher is not None and "copy_watch" not in result:
            # The session ended before its actions were judged (a hook not
            # confirmed, a time limit, a fault): the watcher's counts are kept all
            # the same, so every result of a watched session says it was watched
            # (cross-review round 69, R69-3).
            try:
                watcher.stop()
                result["copy_watch"] = watcher.summary()
            except Exception as exc:  # noqa: BLE001 - the result must still be written
                result["copy_watch"] = {"broken": type(exc).__name__}
        if before is not None and not refresh_checked:
            # The provider ran and the session ended before the sign-in file was
            # looked at again (the provider refused a request, ran out of time, a
            # hook was not listed, the tool itself failed). Whatever ended it may
            # quote the provider, so the file is looked at now, before anything is
            # written. If it changed, or cannot be read, it may hold values this tool
            # has never seen and cannot redact: nothing the provider gave is kept,
            # the reason it gave included, and the run stops.
            try:
                after = signin_hash(runner, name, target)
            except BaseException:  # noqa: BLE001 - not read, or interrupted, is changed
                after = None
            if after != before:
                _drop_provider_output(result)
                result.update(result="invalid", reason=INVALID_REFRESHED)
                stop = StopRun(INVALID_REFRESHED)
            else:
                # Read again and found as it was: what the provider gave may be
                # kept, the stream included.
                refresh_checked = True
        # Everything the session produced (the reason, which may quote a provider's
        # error or Docker's, the evidence, the checks) is redacted before it is
        # written or returned; the run's own identifiers in ``base_result`` are not
        # session output and are left as they are.
        try:
            # The stream goes first, so the result can say whether it was kept. The
            # save is tried only where the sign-in file was read again after the provider
            # ran and found as it was: ``refresh_checked`` says it was read, and
            # ``signin_refreshed`` is set on both paths that found it changed or
            # unreadable. Without both, nothing the provider printed can be cleaned.
            if (stream is not None and write_stream is not None and before is not None
                    and refresh_checked is True and result["signin_refreshed"] is False):
                result["stream"] = keep_stream(stream, secrets, write_stream)
            # Every path comes through here, so a number the provider gave is
            # cleaned whichever way the session ended; a session that was scored
            # has been through the same cleaning before its score.
            if _clean_numbers(result, secrets) and result.get("result") != "invalid":
                result.update(result="invalid",
                              reason="a sign-in value appeared in the record and was redacted")
            produced, _ = record.redact(
                {k: v for k, v in result.items() if k not in base_result}, secrets)
            result = {**result, **produced}
            write_result(result)
            written = True
        except BaseException as exc:  # noqa: BLE001 - a full disk, a refused write
            # The session ran and nothing records it (the result could not be
            # cleaned, or could not be written, or the tool was interrupted while
            # writing it). Its copy is all that is left of it,
            # so the copy is kept and marked, the run stops, and resume refuses until
            # the user has looked at that folder and deleted it.
            stop = StopRun(f"{UNWRITTEN_RESULT}: {type(exc).__name__}; the session's copy "
                           f"is kept at {session_dir}")
            try:
                copies.mark_unrecorded(session_dir)
            except OSError:
                # Not even the mark could be made. The stop reason above, which the
                # run prints and logs, is then the only record that this session ran.
                stop = StopRun(f"{stop.reason}; that folder could not be marked, so do "
                               "not resume before looking at it")
        reached_end = True
    finally:
        # The copy is discarded only once the container is confirmed gone and the
        # result is written. A failed removal keeps the copy and stops the run;
        # resume removes both by label. Removing the container, which holds the
        # sign-in file, is tried in every case.
        removed = remove_container(runner, name) if created else True
        looking = False
        if watcher is not None:
            # No look may be under way when the copy is removed. ``stop`` waits for
            # the thread and gives up after ``watch.JOIN_TIMEOUT``; a look that has
            # still not ended may be reading the copy, so the copy is then kept and
            # the run stops (cross-review round 72, R72-2). Unless it is known to
            # have ended, it is taken as still under way.
            try:
                watcher.stop()
                looking = watcher.looking() is not False
            except Exception:  # noqa: BLE001 - not known to have ended
                looking = True
        if not removed and not reached_end:
            # The tool is being stopped on its way out (an interruption before the
            # task was sent, which is raised on with no result) and the container,
            # which may hold the sign-in file, is still there. The checks after this
            # block are never reached on that path, so it is said here: the run
            # stops with the container's name and the command that removes it, in
            # place of the bare interruption.
            raise StopRun("the tool was interrupted before the session's task was sent, so "
                          f"the session has no result; {removal_refusal([name])}")
        if removed and written and looking:
            leftover = ("a look at the session's copy had not ended, so the copy is "
                        "kept; resume clears it")
        elif removed and written:
            try:
                remove_copy(session_dir)
            except (OSError, copies.CopyError) as exc:
                # The result is written, so nothing is lost: the copy is left for
                # resume to clear, and the run stops so the leftover is not silent.
                leftover = (f"the session's copy could not be removed "
                            f"({type(exc).__name__}); resume clears it")
    if not removed:
        reason = removal_refusal([name])
        raise StopRun(f"{stop.reason}; {reason}" if stop is not None else reason)
    if leftover is not None:
        raise StopRun(f"{stop.reason}; {leftover}" if stop is not None else leftover)
    if stop is not None:
        raise stop
    return result


def _json_or_none(data):
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, AttributeError):
        return None


def tool_servers(provider, events, expected):
    """(summary, problems) for the tool servers a session's provider says it has.
    ``expected`` holds the names of the project's own, from the copy.

    A session may have the project's tool servers and no other: a server of the
    signed-in account's (mail, file storage) is one the session could call with
    every permission granted. And it must have the project's, started, or it is
    not working as a session of the project does. The summary holds the project's
    own names and a count, never another server's name.

    The builder's provider lists its servers in its opening event, once in every
    session seen; a session whose events hold no such list, or a list that cannot
    be read, has shown nothing and is not passed, and where it gives more than one
    a project server is started only if every one of them says so. The other provider gives a notice each time a
    server's start-up status changes, and the last one for a name is its status; a
    session with no notice started none, which is a problem only where the project
    defines one."""
    names = sorted(expected)
    problems, status, unreadable = [], {}, False
    if provider not in SERVER_STARTED:
        raise ValueError(f"unknown provider {provider!r}")
    # Every list the builder's provider gave is one group of entries, and the
    # other provider's notices are one group together. Within a group the last
    # entry for a name is its status; a project server counts as started only
    # when every group says so, so a later list in which it has failed or is
    # missing takes back an earlier one (cross-review round 94, R94-1).
    if provider == "claude":
        groups = [event.get("mcp_servers") for event in events if _server_event(provider, event)]
        if not groups or any(not isinstance(group, list) for group in groups):
            problems.append(NO_SERVER_LIST)
        groups = [group for group in groups if isinstance(group, list)]
    else:
        groups = [[event.get("params") for event in events if _server_event(provider, event)]]
    down = set()
    for group in groups:
        here = {}
        for entry in group:
            name = entry.get("name") if isinstance(entry, dict) else None
            state = entry.get("status") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not name or not isinstance(state, str):
                unreadable = True
                continue
            here[name] = state
        status.update(here)
        down.update(name for name in names if here.get(name) != SERVER_STARTED[provider])
    if unreadable:
        problems.append(UNREAD_SERVER)
    started = [name for name in names if groups and name not in down]
    others = sum(1 for name in status if name not in expected)
    if others:
        problems.append(f"{others} tool server(s) listed that are not the project's")
    missing = [name for name in names if name not in started]
    if missing:
        problems.append("the project's tool server did not start: " + ", ".join(missing))
    return {"expected": names, "started": started, "others": others}, problems


def foreign_server_listed(provider, event, expected):
    """Whether ``event``, one event of a session, is the provider saying it has a
    tool server that is not the project's, giving a list or a notice of its
    servers that cannot be read, or calling a tool of such a server
    (``_foreign_call``). The provider's runner asks this of each event as it
    arrives, those read before the task included, and stops the session at once on
    a yes: such a server could be called with every permission granted, so the
    session is not left to run to its end and be thrown out afterwards. A call is
    seen when the provider reports it, which can be after it has begun, so for a
    server that was never listed the stop limits the harm and does not prevent
    the first call. Any other event is a no; whether the project's own server
    started is asked at the end (``tool_servers``), since it harms nothing while
    the session runs."""
    if not isinstance(event, dict):
        return False
    if _foreign_call(provider, event, expected):
        return True
    if not _server_event(provider, event):
        return False
    summary, problems = tool_servers(provider, [event], expected)
    return bool(summary["others"]) or NO_SERVER_LIST in problems or UNREAD_SERVER in problems


def _server_event(provider, event):
    """Whether ``event`` is the provider's list of its tool servers (the builder's
    provider's opening event) or a notice of one's start-up (the other's)."""
    if not isinstance(event, dict):
        return False
    if provider == "claude":
        return event.get("type") == "system" and event.get("subtype") == "init"
    return event.get("method") == "mcpServer/startupStatus/updated"


def _foreign_call(provider, event, expected):
    """Whether ``event`` holds a call to a tool server that is not one of
    ``expected``. A server can be there without having been listed, so the call
    itself is read too. The builder's provider names such a tool
    ``mcp__<server>__<tool>``, with every character of the server's name that is
    not a letter, a digit, ``_`` or ``-`` turned into ``_``; the other provider's
    item of kind ``mcpToolCall`` names its server. A call whose server cannot be
    read is taken as foreign."""
    if provider == "claude":
        message = event.get("message") if event.get("type") == "assistant" else None
        content = message.get("content") if isinstance(message, dict) else None
        allowed = tuple("mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", name) + "__"
                        for name in expected)
        for part in content if isinstance(content, list) else []:
            if not isinstance(part, dict) or part.get("type") != "tool_use":
                continue
            name = part.get("name")
            if isinstance(name, str) and name.startswith("mcp__") and not (
                    allowed and name.startswith(allowed)):
                return True
        return False
    params = event.get("params")
    item = params.get("item") if isinstance(params, dict) else None
    if not isinstance(item, dict) or item.get("type") != "mcpToolCall":
        return False
    server = item.get("server")
    return not isinstance(server, str) or server not in expected


def _hold_to_servers(provider, event, servers, notices=None):
    """Ask ``foreign_server_listed`` of one event and stop the session on a yes;
    with ``notices`` a list, keep there what the provider says of its servers, for
    the events read before the task, which are otherwise not kept. Nothing is
    asked where ``servers`` is ``None`` (a caller that holds no session to them)."""
    if servers is None:
        return
    if (notices is not None and provider == "claude" and _server_event(provider, event)
            and "mcp_servers" not in event):
        # Before the task an opening event with no list at all says nothing of
        # the servers, and the list is still to come with the task's own events,
        # where its absence does make the session invalid. A list that is there
        # and cannot be read is refused here as anywhere.
        return
    if foreign_server_listed(provider, event, servers):
        raise SessionInvalid(f"{INVALID_SERVERS}: {FOREIGN_SERVER}")
    if notices is not None and _server_event(provider, event):
        notices.append(event)


def _clean_numbers(result, secrets):
    """Take out of ``result`` every number the provider gave that is written as a
    sign-in value is, and return how many there were. ``record.redact`` looks only
    inside text, so a number from the sign-in file given back as a number would be
    saved as it is. Only the three fields that hold the provider's own numbers are
    cleaned (the record of actions, the token counts, the duration); the tool's own
    counts are left alone, since they are read again and are no value of the
    provider's. A cleaned field no longer holds a number there, which the report
    already allows for."""
    hits = 0
    for key in ("record", "tokens", "elapsed_ms"):
        result[key], more = _redact_numbers(result.get(key), secrets)
        hits += more
    return hits
