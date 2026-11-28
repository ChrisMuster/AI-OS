"""Resolvers that fetch the latest published version of a tool from a registry.

Network calls use the standard library only and short timeouts. Every lookup
goes through get_json, which tests replace with a fake; failures are caught and
described by describe_error, never raised to the report.
"""
import json
import re
import urllib.error
import urllib.request

_TIMEOUT = 10
_HEADERS = {"User-Agent": "book-dragon-check-for-updates"}


def get_json(url):
    """GET *url* and parse the body as JSON."""
    request = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
        return json.load(response)


def describe_error(exc):
    """A short human-readable reason for a failed lookup."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return f"network error ({exc.reason})"
    if isinstance(exc, (KeyError, ValueError, TypeError, TimeoutError)):
        return f"bad response ({exc})"
    return f"{type(exc).__name__} ({exc})"


def latest_from_npm(package, get=None):
    """Return the latest published version of an npm package."""
    data = (get or get_json)(f"https://registry.npmjs.org/{package}/latest")
    return data["version"]


def latest_from_github(repo, tag_regex=None, get=None):
    r"""Return the latest release tag of a GitHub repo (owner/name).

    With *tag_regex*, matched from the start of the tag, the version is its first
    group (so ``v?(\d+\.\d+\.\d+)`` yields ``2.56.1`` from ``v2.56.1.windows.1``);
    without it, the tag with any leading ``v`` removed.
    """
    data = (get or get_json)(f"https://api.github.com/repos/{repo}/releases/latest")
    tag = data.get("tag_name")
    if not isinstance(tag, str):
        raise ValueError(f"no release tag: {tag!r}")
    if tag_regex:
        match = re.match(tag_regex, tag)
        if not match:
            raise ValueError(f"tag {tag!r} does not match {tag_regex!r}")
        return match.group(1)
    return tag.lstrip("v")


RESOLVERS = {
    "npm": latest_from_npm,
    "github": latest_from_github,
}


def resolve_latest(source, identifier, tag_regex=None, get=None):
    """Resolve the latest version for *identifier* from *source*.

    Returns (version, error). version is None on failure; error is a short
    human-readable string, or None on success. A reply whose version is not a
    non-blank string (a missing tag, an empty or numeric npm version) is a
    failure, so it can never be classified as an update.
    """
    resolver = RESOLVERS.get(source)
    if resolver is None:
        return None, f"unknown source '{source}'"
    if not identifier:
        return None, "no package id configured"
    kwargs = {}
    if get is not None:
        kwargs["get"] = get
    if tag_regex and source == "github":
        kwargs["tag_regex"] = tag_regex
    try:
        version = resolver(identifier, **kwargs)
    except Exception as exc:  # network boundary: degrade to a status
        return None, describe_error(exc)
    if not isinstance(version, str) or not version.strip():
        return None, f"bad response (no version: {version!r})"
    return version.strip(), None
