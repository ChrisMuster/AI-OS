"""Regression tests for the MCP server watchdog's process lifetime."""

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import server


class StopWatchdog(Exception):
    """End the watchdog loop after the state under test has been checked."""


class ServerLifecycleTests(unittest.TestCase):
    def test_idle_server_stays_up_while_launcher_is_alive(self):
        # A long-idle server must remain available to a still-running MCP client.
        start = time.monotonic()
        wall_start = time.time()
        with mock.patch.object(server.time, "monotonic", return_value=start + 30 * 86400), \
                mock.patch.object(server.time, "time", return_value=wall_start + 30 * 86400), \
                mock.patch.object(server.time, "sleep", side_effect=[None, StopWatchdog]), \
                mock.patch.object(server, "process_is_alive", return_value=True), \
                mock.patch.object(server.os, "_exit") as exit_process:
            with self.assertRaises(StopWatchdog):
                server._lifecycle_watchdog(12345)

        exit_process.assert_not_called()

    def test_server_exits_when_launcher_dies(self):
        with mock.patch.object(server.time, "sleep", return_value=None), \
                mock.patch.object(server, "process_is_alive", return_value=False), \
                mock.patch.object(server.os, "_exit", side_effect=StopWatchdog) as exit_process:
            with self.assertRaises(StopWatchdog):
                server._lifecycle_watchdog(12345)

        exit_process.assert_called_once_with(0)


if __name__ == "__main__":
    unittest.main()
