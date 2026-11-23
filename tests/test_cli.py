import contextlib
import io
import json
import sys
import unittest
from unittest.mock import patch

from private_desktop.cli import client_config, main


class LauncherTests(unittest.TestCase):
    def test_archive_config_uses_absolute_archive(self):
        with patch.object(sys, "argv", ["private-desktop.pyz"]):
            config = client_config()["mcpServers"]["private-desktop"]
        self.assertEqual(config["command"], sys.executable)
        self.assertTrue(config["args"][0].endswith("private-desktop.pyz"))
        self.assertEqual(config["args"][-1], "mcp")

    def test_installed_config_uses_module(self):
        with patch.object(sys, "argv", ["private-desktop"]):
            config = client_config()["mcpServers"]["private-desktop"]
        self.assertEqual(config["args"], ["-m", "private_desktop", "mcp"])

    def test_agent_count_defaults_to_one_and_is_passed_to_the_server(self):
        with patch.object(sys, "argv", ["private-desktop"]):
            self.assertEqual(client_config(1), client_config())
            self.assertEqual(client_config(3)["mcpServers"]["private-desktop"]["args"],
                             ["-m", "private_desktop", "mcp", "--agents", "3"])

    def test_agent_count_outside_the_limit_is_refused_before_docker(self):
        for count in ("0", "9", "-1", "two"):
            with self.subTest(count=count), patch("private_desktop.cli.Sandbox") as sandbox, \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["start", "--agents", count])
            sandbox.assert_not_called()

    def test_start_checks_memory_and_starts_one_desktop_per_agent(self):
        started = []

        class Fake:
            def __init__(self, directory=None, index=1):
                self.directory, self.index = "state", index

            def check_engine(self):
                pass

            def check_capacity(self, count):
                started.append(("capacity", count))

            def start(self):
                started.append(self.index)
                return {"running": True}

        output = io.StringIO()
        with patch("private_desktop.cli.Sandbox", Fake), contextlib.redirect_stdout(output):
            self.assertEqual(main(["start", "--agents", "3"]), 0)
            self.assertEqual(main(["start"]), 0)
        self.assertEqual(started, [("capacity", 3), 1, 2, 3, 1])
        first, second = (json.loads(line) for line in output.getvalue().splitlines())
        self.assertEqual(first, {"ok": True, "running": True, "desktops": 3})
        self.assertEqual(second, {"ok": True, "running": True})

    def test_config_does_not_require_docker(self):
        output = io.StringIO()
        with patch("private_desktop.cli.Sandbox") as sandbox, contextlib.redirect_stdout(output):
            self.assertEqual(main(["client-config"]), 0)
        sandbox.assert_not_called()
        self.assertIn("mcpServers", json.loads(output.getvalue()))


if __name__ == "__main__":
    unittest.main()
