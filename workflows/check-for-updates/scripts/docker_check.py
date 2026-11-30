"""Docker: the base image's digest, the checks images, and Docker Desktop's answer.

The script never starts or stops Docker Desktop. The user opens it by hand
before the run and gives an answer through ``--docker-desktop``; the word
``skipped`` bypasses Docker entirely, so no docker command or Docker Hub lookup
runs at all.
"""
import re
import shutil

import checkers
import registries

CATEGORY = "Docker"
# Used when sources.yaml names no base image. It is the same fact as
# sources.yaml's docker.base_image and review-orchestration's
# container.BASE_IMAGE; tests/test_docker.py fails if the three disagree.
DEFAULT_BASE_IMAGE = "python:3.14-slim"
_HUB_TAG = "https://hub.docker.com/v2/repositories/library/{repo}/tags/{tag}"
_DESKTOP_RE = re.compile(r"Docker Desktop (\d+\.\d+\.\d+)")
_NO_SUCH_IMAGE = "No such image"
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
# What the docker client prints when no engine answers on its socket or pipe:
# current clients on Windows (checked live), the Linux daemon message, and older
# Windows clients.
_ENGINE_DOWN = ("failed to connect to the docker API", "Cannot connect to the Docker daemon",
                "error during connect")


def _first_line(text):
    lines = (text or "").strip().splitlines()
    return lines[0] if lines else "no output"


def is_skip(answer):
    """True when the --docker-desktop answer is the skip keyword."""
    return (answer or "").strip().lower() == "skipped"


def _row(name, installed, latest, change, note=""):
    return {"category": CATEGORY, "name": name, "installed": installed,
            "latest": latest, "change": change, "note": note}


def _base_image(image, docker, run, get):
    """The base-image row: local digest against Docker Hub's.

    Only Docker's own "No such image" answer means the image is not pulled; a
    timeout, any other error, or an answer with no registry digest is a failed
    lookup, so a slow or failing engine cannot pass for a clean check.
    """
    code, local = run([docker, "image", "inspect", image,
                       "--format", "{{index .RepoDigests 0}}"])
    local = local or ""
    if code is not None and code != 0 and _NO_SUCH_IMAGE in local:
        return _row(image, None, None, "not checked", "not pulled on this machine")
    if code != 0:
        reason = "timed out or could not run" if code is None else f"exit {code}"
        return _row(image, None, None, "lookup failed",
                    f"docker image inspect failed ({reason}): {_first_line(local)}")
    if "@" not in local:
        return _row(image, None, None, "lookup failed",
                    f"docker image inspect gave no registry digest: {_first_line(local)}")
    local_digest = local.strip().split("@", 1)[1]
    repo, _, tag = image.partition(":")
    try:
        reply = get(_HUB_TAG.format(repo=repo, tag=tag or "latest"))
    except Exception as exc:  # network boundary
        return _row(image, local_digest[:19], None, "lookup failed",
                    registries.describe_error(exc))
    # Anything but a sha256 digest (a null, a number, a missing key) is a failed
    # lookup row, never an exception that stops the run.
    remote = reply.get("digest") if isinstance(reply, dict) else None
    if not isinstance(remote, str) or not _DIGEST_RE.fullmatch(remote):
        return _row(image, local_digest[:19], None, "lookup failed",
                    f"Docker Hub gave no usable digest: {remote!r}")
    if remote == local_digest:
        return _row(image, local_digest[:19], remote[:19], "up to date")
    return _row(image, local_digest[:19], remote[:19], "rebuild",
                f"refresh: docker pull {image}, then remove the current checks image "
                "so the next review round builds a fresh one")


def _checks_images(repository, docker, run):
    """One row per checks image: the newest kept, the rest marked stale."""
    code, output = run([docker, "images", repository,
                        "--format", "{{.Tag}}\t{{.CreatedAt}}"])
    if code != 0:
        return [_row(repository, None, None, "lookup failed",
                     f"docker images failed: {output}")]
    images = []
    for line in (output or "").splitlines():
        tag, _, created = line.partition("\t")
        if tag.strip():
            images.append((created.strip()[:19], tag.strip()))
    images.sort(reverse=True)
    rows = []
    for index, (created, tag) in enumerate(images):
        name = f"{repository}:{tag}"
        if index == 0:
            rows.append(_row(name, created, None, "up to date", "newest checks image"))
        else:
            rows.append(_row(name, created, None, "stale", "probably safe to remove"))
    return rows


def check_docker(answer, config=None, run=checkers.run_command, get=None,
                 which=shutil.which):
    """Return (rows, status) for the Docker section."""
    if is_skip(answer):
        return [_row("Docker", None, None, "not checked", "skipped by the user")], "ok"
    config = config or {}
    docker = which("docker")
    if docker is None:
        return [_row("Docker", None, None, "not checked", "Docker engine not running")], "ok"
    code, server = run([docker, "version", "--format", "{{.Server.Version}}"], timeout=10)
    server = server or ""
    if code != 0 or not server.strip():
        # Only the client's own "cannot reach the engine" answer means Docker is
        # closed; a timeout or any other failure is a check that did not run.
        if code is not None and code != 0 and any(m in server for m in _ENGINE_DOWN):
            return [_row("Docker", None, None, "not checked", "Docker engine not running")], "ok"
        reason = "timed out or could not run" if code is None else f"exit {code}"
        row = _row("Docker", None, None, "lookup failed",
                   f"docker version failed ({reason}): {_first_line(server)}")
        return [row], "1 lookup(s) failed"
    get = get or registries.get_json

    code, platform = run([docker, "version", "--format", "{{.Server.Platform.Name}}"],
                         timeout=10)
    match = _DESKTOP_RE.search(platform or "")
    hand_note = f"checked by hand in Docker Desktop's update menu: {answer.strip()}"
    if code != 0:
        reason = "timed out or could not run" if code is None else f"exit {code}"
        rows = [_row("Docker Desktop", None, None, "lookup failed",
                     f"docker version (platform) failed ({reason}): "
                     f"{_first_line(platform)}; {hand_note}")]
    else:
        rows = [_row("Docker Desktop", match.group(1) if match else None, None,
                     "checked by hand", hand_note)]
    rows.append(_base_image(config.get("base_image", DEFAULT_BASE_IMAGE), docker, run, get))
    rows.extend(_checks_images(config.get("checks_repository", "bookdragon-checks"),
                               docker, run))
    failed = [r for r in rows if r["change"] == "lookup failed"]
    return rows, ("ok" if not failed else f"{len(failed)} lookup(s) failed")
