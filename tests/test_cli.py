"""Tests for CLI-level pure helpers: flag parsing and the authfile."""

import json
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


class TestInspectHelpers(unittest.TestCase):
    def test_tmpl_eval(self):
        obj = {"Id": "c1", "State": {"Status": "running", "Pid": 7}}
        self.assertEqual(podwisp._tmpl_eval("{{.Id}}", obj), "c1")
        self.assertEqual(podwisp._tmpl_eval("{{.State.Status}}", obj),
                         "running")
        self.assertEqual(podwisp._tmpl_eval("{{.State.Pid}}", obj), "7")
        self.assertEqual(podwisp._tmpl_eval("{{.State}}", obj),
                         json.dumps(obj["State"], indent=2))
        self.assertEqual(podwisp._tmpl_eval("{{.Missing}}", obj), "")

    def test_tmpl_eval_fallbacks(self):
        obj = {"Id": "c1"}
        # json and unknown templates fall back to the full dump
        self.assertEqual(json.loads(podwisp._tmpl_eval("json", obj)), obj)
        self.assertEqual(json.loads(podwisp._tmpl_eval(None, obj)), obj)
        self.assertEqual(json.loads(podwisp._tmpl_eval("{{.Bad", obj)), obj)

    def test_port_bindings(self):
        self.assertEqual(
            podwisp._port_bindings(["8000:8000"]),
            {"8000/tcp": [{"HostIp": "", "HostPort": "8000"}]})
        self.assertEqual(
            podwisp._port_bindings(["127.0.0.1:5353:5353/udp"]),
            {"5353/udp": [{"HostIp": "127.0.0.1", "HostPort": "5353"}]})
        self.assertEqual(podwisp._port_bindings([]), {})

    def test_rfc3339(self):
        self.assertEqual(podwisp._rfc3339(0), "")
        self.assertEqual(podwisp._rfc3339(None), "")
        self.assertIn("+00:00", podwisp._rfc3339(1700000000))

    def test_no_such_container_exit_code(self):
        with self.assertRaises(SystemExit) as cm:
            podwisp.no_such_container("web")
        self.assertEqual(cm.exception.code, 125)


class TestPsHelpers(unittest.TestCase):
    def test_container_id_stable(self):
        a = podwisp._container_id("web-1")
        self.assertEqual(a, podwisp._container_id("web-1"))
        self.assertNotEqual(a, podwisp._container_id("web-2"))
        self.assertRegex(a, r"^[0-9a-f]{64}$")

    def test_ps_status(self):
        self.assertEqual(podwisp._ps_status("running", "1 day ago"), "Up 1 day")
        self.assertEqual(podwisp._ps_status("running", "-"), "Up")
        self.assertEqual(podwisp._ps_status("stopped", "1 day ago"),
                         "Exited 1 day ago")
        self.assertEqual(podwisp._ps_status("stopped", "-"), "Exited")
        self.assertEqual(podwisp._ps_status("created", "-"), "created")


if __name__ == "__main__":
    unittest.main()
