#!/usr/bin/env python3
"""Unit tests for the latest-version registry resolvers."""
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import registries  # noqa: E402


class TestRegistries(unittest.TestCase):
    def test_unknown_source(self):
        version, error = registries.resolve_latest("bogus", "x")
        self.assertIsNone(version)
        self.assertIn("unknown source", error)

    def test_missing_identifier(self):
        version, error = registries.resolve_latest("npm", "")
        self.assertIsNone(version)
        self.assertIn("no package id", error)

    def test_resolver_success(self):
        with mock.patch.dict(registries.RESOLVERS, {"npm": lambda identifier: "9.9.9"}):
            version, error = registries.resolve_latest("npm", "@x/x")
        self.assertEqual(version, "9.9.9")
        self.assertIsNone(error)

    def test_resolver_network_error(self):
        def boom(identifier):
            raise urllib.error.URLError("offline")

        with mock.patch.dict(registries.RESOLVERS, {"npm": boom}):
            version, error = registries.resolve_latest("npm", "@x/x")
        self.assertIsNone(version)
        self.assertIn("network error", error)

    def test_resolver_http_error(self):
        def boom(identifier):
            raise urllib.error.HTTPError("url", 404, "Not Found", {}, None)

        with mock.patch.dict(registries.RESOLVERS, {"npm": boom}):
            version, error = registries.resolve_latest("npm", "@x/x")
        self.assertIsNone(version)
        self.assertIn("HTTP 404", error)


class TestEmptyVersion(unittest.TestCase):
    """Cross-review R13-2: a reply with no version is a failure, never an update."""

    def test_blank_or_missing_versions_fail(self):
        cases = [("github", {}), ("github", {"tag_name": ""}), ("github", {"tag_name": "v"}),
                 ("github", {"tag_name": None}), ("npm", {"version": ""}),
                 ("npm", {"version": "  "}), ("npm", {"version": 7}), ("npm", {"version": None})]
        for source, reply in cases:
            with self.subTest(source=source, reply=reply):
                version, error = registries.resolve_latest(
                    source, "x/y", get=lambda url, reply=reply: reply)
                self.assertIsNone(version)
                self.assertIn("bad response", error)
        # Positive control: a real version still resolves, trimmed.
        version, error = registries.resolve_latest(
            "npm", "x", get=lambda url: {"version": " 1.2.3 "})
        self.assertEqual((version, error), ("1.2.3", None))


class TestGithubTagRegex(unittest.TestCase):
    """Plan test 8."""

    def _get(self, tag):
        return lambda url: {"tag_name": tag}

    def test_git_for_windows_tag(self):
        version, error = registries.resolve_latest(
            "github", "git-for-windows/git", tag_regex=r"v?(\d+\.\d+\.\d+)",
            get=self._get("v2.56.1.windows.1"))
        self.assertIsNone(error)
        self.assertEqual(version, "2.56.1")
        # Positive control: without the regex the Windows suffix stays in.
        version, _ = registries.resolve_latest(
            "github", "git-for-windows/git", get=self._get("v2.56.1.windows.1"))
        self.assertEqual(version, "2.56.1.windows.1")

    def test_non_matching_tag_is_an_error(self):
        version, error = registries.resolve_latest(
            "github", "x/y", tag_regex=r"v?(\d+\.\d+\.\d+)", get=self._get("nightly"))
        self.assertIsNone(version)
        self.assertIn("bad response", error)


if __name__ == "__main__":
    unittest.main()
