#!/usr/bin/env python3
"""Docker checks (plan test 6). No docker command or Docker Hub call is real."""
import ast
import sys
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent / "scripts"))
sys.path.insert(0, str(_HERE))

import docker_check  # noqa: E402
import report  # noqa: E402
from rowlog import record  # noqa: E402

HEX = "e48f59cd" * 8
OTHER = "7249d558" * 8
# Docker 29's message on Windows with Docker Desktop closed (captured live).
ENGINE_DOWN = ("failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine; "
               "check if the path is correct and if the daemon is running: open "
               "//./pipe/dockerDesktopLinuxEngine: The system cannot find the file specified.")


class FakeDocker:
    """Records every docker call and answers like a running engine."""

    def __init__(self, engine_up=True, local_digest=HEX, inspect=None, platform=None,
                 version=None):
        self.calls = []
        self.engine_up = engine_up
        self.version = version      # (code, output) to replace the engine version query
        self.local_digest = local_digest
        self.inspect = inspect      # (code, output) to replace a successful inspect
        self.platform = platform    # (code, output) to replace a successful platform query

    def run(self, argv, timeout=20):
        self.calls.append(argv)
        joined = " ".join(argv)
        if "Server.Version" in joined:
            if self.version:
                return self.version
            return (0, "29.0.1") if self.engine_up else (1, ENGINE_DOWN)
        if "Platform.Name" in joined:
            return self.platform or (0, "Docker Desktop 4.52.0 (210000)")
        if "image inspect" in joined:
            return self.inspect or (0, f"python@sha256:{self.local_digest}")
        if argv[1] == "images":
            return 0, ("46c7782db3ab\t2026-11-24 15:00:00 +0000 GMT\n"
                       "cd01f3fb2fb0\t2026-11-23 10:00:00 +0000 GMT\n"
                       "aaaaaaaaaaaa\t2026-11-01 09:00:00 +0000 GMT")
        raise AssertionError(joined)


class TestDocker(unittest.TestCase):
    def setUp(self):
        self.hub_calls = []

    def get(self, digest=HEX):
        def _get(url):
            self.hub_calls.append(url)
            return {"name": "3.14-slim", "digest": f"sha256:{digest}"}
        return _get

    def check(self, answer, docker, digest=HEX):
        rows, status = docker_check.check_docker(
            answer, run=docker.run, get=self.get(digest), which=lambda name: "docker")
        return record(rows), status

    def test_engine_down(self):
        rows, status = self.check("already current", FakeDocker(engine_up=False))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["change"], "not checked")
        self.assertEqual(rows[0]["note"], "Docker engine not running")
        self.assertEqual(status, "ok")

    def test_digest_match_and_mismatch(self):
        rows, _ = self.check("already current", FakeDocker(), digest=HEX)
        base = [r for r in rows if r["name"] == "python:3.14-slim"][0]
        self.assertEqual(base["change"], "up to date")
        rows, _ = self.check("already current", FakeDocker(), digest=OTHER)
        base = [r for r in rows if r["name"] == "python:3.14-slim"][0]
        self.assertEqual(base["change"], "rebuild")
        self.assertIn("docker pull python:3.14-slim", base["note"])

    def test_stale_checks_images_and_desktop_row(self):
        rows, status = self.check("updated to 4.52.0", FakeDocker())
        self.assertEqual(status, "ok")
        stale = [r for r in rows if r["change"] == "stale"]
        self.assertEqual(len(stale), 2)
        self.assertTrue(all("46c7782db3ab" not in r["name"] for r in stale))
        desktop = [r for r in rows if r["name"] == "Docker Desktop"][0]
        self.assertEqual(desktop["change"], "checked by hand")
        self.assertIn("updated to 4.52.0", desktop["note"])
        self.assertEqual(desktop["installed"], "4.52.0")
        self.assertEqual(report.count_updates(rows), 0)

    def test_skip_runs_nothing(self):
        for answer in ("skipped", " Skipped "):
            docker = FakeDocker()
            rows, status = self.check(answer, docker)
            self.assertEqual(docker.calls, [])
            self.assertEqual(self.hub_calls, [])
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["change"], "not checked")
            self.assertEqual(rows[0]["note"], "skipped by the user")
            self.assertEqual(report.failed_sources(rows, {"Docker": status}), [])
        # Positive control: any other answer with the same engine runs the checks.
        docker = FakeDocker()
        self.check("already current", docker)
        self.assertTrue(docker.calls)
        self.assertTrue(self.hub_calls)

    def test_hub_failure_is_failed_kind(self):
        def get(url):
            raise ValueError("bad json")
        rows, status = docker_check.check_docker(
            "already current", run=FakeDocker().run, get=get, which=lambda name: "docker")
        record(rows)
        self.assertNotEqual(status, "ok")
        self.assertTrue(report.failed_sources(rows, {"Docker": status}))

    def test_unusable_hub_digest_is_failed_kind(self):
        """Cross-review R10-2: a null or malformed digest is a row, not a crash."""
        replies = [{"digest": None}, {}, {"digest": 7}, {"digest": ""},
                   {"digest": "sha256:short"}, ["not", "a", "dict"], None]
        for reply in replies:
            with self.subTest(reply=reply):
                rows, status = docker_check.check_docker(
                    "already current", run=FakeDocker().run, get=lambda url: reply,
                    which=lambda name: "docker")
                record(rows)
                base = [r for r in rows if r["name"] == "python:3.14-slim"][0]
                self.assertEqual(base["change"], "lookup failed")
                self.assertIn("no usable digest", base["note"])
                self.assertTrue(report.failed_sources(rows, {"Docker": status}))


class TestDockerCommandFailures(unittest.TestCase):
    """Cross-review R9-2: only "No such image" is a harmless not-pulled row."""

    def check(self, docker):
        rows, status = docker_check.check_docker(
            "already current", run=docker.run,
            get=lambda url: {"digest": f"sha256:{HEX}"}, which=lambda name: "docker")
        return record(rows), status

    def base(self, rows):
        return [r for r in rows if r["name"] == "python:3.14-slim"][0]

    def test_image_not_pulled_stays_complete(self):
        docker = FakeDocker(inspect=(1, "Error response from daemon: No such image: "
                                        "python:3.14-slim"))
        rows, status = self.check(docker)
        self.assertEqual(self.base(rows)["change"], "not checked")
        self.assertEqual(self.base(rows)["note"], "not pulled on this machine")
        self.assertEqual(report.failed_sources(rows, {"Docker": status}), [])

    def test_inspect_failures_make_the_run_incomplete(self):
        cases = [(None, "Command '['docker']' timed out after 20 seconds"),
                 (1, "error during connect: the engine is starting"),
                 (0, "<no value>")]
        for inspect in cases:
            with self.subTest(inspect=inspect):
                rows, status = self.check(FakeDocker(inspect=inspect))
                self.assertEqual(self.base(rows)["change"], "lookup failed")
                failed = report.failed_sources(rows, {"Docker": status})
                self.assertTrue(failed)
                self.assertNotIn("Everything is up to date.",
                                 report.closing_line(rows, failed))

    def test_engine_query_failure_is_not_a_closed_engine(self):
        """Rejected round-2 attempt, finding 3: a timeout is not Docker being closed."""
        down = [(1, ENGINE_DOWN),
                (1, "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. "
                    "Is the docker daemon running?")]
        for version in down:
            with self.subTest(version=version):
                rows, status = self.check(FakeDocker(version=version))
                self.assertEqual([r["change"] for r in rows], ["not checked"])
                self.assertEqual(report.failed_sources(rows, {"Docker": status}), [])
        failing = [(None, "Command '['docker', 'version']' timed out after 10 seconds"),
                   (1, "permission denied while trying to connect"),
                   (0, "")]
        for version in failing:
            with self.subTest(version=version):
                rows, status = self.check(FakeDocker(version=version))
                self.assertEqual([r["change"] for r in rows], ["lookup failed"])
                failed = report.failed_sources(rows, {"Docker": status})
                self.assertTrue(failed)
                self.assertNotIn("Everything is up to date.",
                                 report.closing_line(rows, failed))

    def test_platform_query_failure_is_failed_kind(self):
        for platform in [(None, "timed out"), (1, "error during connect")]:
            with self.subTest(platform=platform):
                rows, status = self.check(FakeDocker(platform=platform))
                desktop = [r for r in rows if r["name"] == "Docker Desktop"][0]
                self.assertEqual(desktop["change"], "lookup failed")
                self.assertIn("already current", desktop["note"])
                self.assertTrue(report.failed_sources(rows, {"Docker": status}))
        # Positive control: a working platform query keeps the hand-checked row.
        rows, status = self.check(FakeDocker())
        desktop = [r for r in rows if r["name"] == "Docker Desktop"][0]
        self.assertEqual(desktop["change"], "checked by hand")
        self.assertEqual(report.failed_sources(rows, {"Docker": status}), [])


def _container_base_image(path):
    """``BASE_IMAGE`` in review-orchestration's container.py, read off its parse tree
    so the test does not import that workflow's code."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id == "BASE_IMAGE"):
            return ast.literal_eval(node.value)
    raise AssertionError(f"no BASE_IMAGE assignment in {path}")


class TestBaseImageAgrees(unittest.TestCase):
    """The Python 3.14 move: the base image is one fact held in three places, the
    image review-orchestration builds from, the image this workflow checks, and the
    default used when the config names none. A move that changes one without the
    others fails here."""

    def test_the_three_names_agree(self):
        import yaml
        root = _HERE.parents[2]
        config = yaml.safe_load((_HERE.parent / "config" / "sources.yaml").read_text(
            encoding="utf-8"))
        built = _container_base_image(
            root / "workflows" / "review-orchestration" / "scripts" / "container.py")
        self.assertEqual(config["docker"]["base_image"], built)
        self.assertEqual(docker_check.DEFAULT_BASE_IMAGE, built)

    def test_rejection_a_disagreeing_name_is_seen(self):
        # Positive control for the reader: a file naming another image gives that
        # name back, so the comparison above is not passing by reading nothing.
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "container.py"
            path.write_bytes(b'BASE_IMAGE = "python:9.99-slim"\n')
            self.assertEqual(_container_base_image(path), "python:9.99-slim")
            self.assertNotEqual(_container_base_image(path),
                                docker_check.DEFAULT_BASE_IMAGE)


if __name__ == "__main__":
    unittest.main()
