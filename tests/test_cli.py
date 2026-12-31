"""Tests for CLI-level pure helpers: flag parsing and the authfile."""

import os
import tempfile
import unittest

import podwisp


class TestParseNetworkOpts(unittest.TestCase):
    def test_plain(self):
        self.assertEqual(podwisp._parse_network_opts("demo"), ("demo", []))

    def test_default_host(self):
        self.assertEqual(podwisp._parse_network_opts(""), ("host", []))

    def test_alias_capture(self):
        # podman option syntax: each comma part is a separate option
        net, aliases = podwisp._parse_network_opts("demo:alias=a,alias=b")
        self.assertEqual((net, aliases), ("demo", ["a", "b"]))


class TestParseRunArgs(unittest.TestCase):
    def test_detach_name_network(self):
        args = podwisp.parse_run_args(
            ["-d", "--name", "web", "--network", "demo",
             "alpine", "sleep", "5"])
        self.assertTrue(args["detach"])
        self.assertEqual(args["name"], "web")
        self.assertEqual(args["network"], "demo")
        self.assertEqual(args["image_ref"], "alpine")
        self.assertEqual(args["command"], ["sleep", "5"])

    def test_network_equals_form(self):
        args = podwisp.parse_run_args(["--network=host", "alpine"])
        self.assertEqual(args["network"], "host")

    def test_defaults(self):
        args = podwisp.parse_run_args(["alpine"])
        self.assertFalse(args["detach"])
        # The name is auto-generated (compose-style <image>-<suffix>)
        self.assertTrue(args["name"].startswith("alpine-"))
        self.assertEqual(args["command"], [])


class TestAuthfile(unittest.TestCase):
    def test_round_trip(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self.addCleanup(os.unlink, path)
        podwisp._write_authfile(path, {"auths": {"docker.io": {"auth": "abc"}}})
        data = podwisp._read_authfile(path)
        self.assertEqual(data["auths"]["docker.io"]["auth"], "abc")
        # The authfile must stay private
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_read_missing_returns_empty(self):
        self.assertEqual(podwisp._read_authfile("/nonexistent/auth.json"), {})

    def test_read_corrupt_returns_empty(self):
        fd, path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            f.write("not json {")
        self.addCleanup(os.unlink, path)
        self.assertEqual(podwisp._read_authfile(path), {})


if __name__ == "__main__":
    unittest.main()
