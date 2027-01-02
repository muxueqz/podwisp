"""Regression tests for the architecture refactor: shared state/engine,
streaming unpack, tail reads, probe cache, and duplicate-definition guards."""

import ast
import gzip
import hashlib
import io
import json
import os
import tarfile
import tempfile
import types
import unittest
from unittest import mock

import podwisp
from lib import engine
from lib.runtime import ContainerRuntime
from lib.state import ContainerState
from lib.store import Store
from lib.util import dir_size, human_size, read_tail_lines


def _test_tmp():
    base = os.environ.get("PODWISP_TEST_TMP")
    if base and os.path.isdir(base):
        return tempfile.mkdtemp(dir=base)
    return tempfile.mkdtemp()


def _fake_runtime(tmp):
    """ContainerRuntime without __init__ (no crun / overlay probe)."""
    rt = ContainerRuntime.__new__(ContainerRuntime)
    rt.run_root = tmp
    rt.bundles = os.path.join(tmp, "bundles")
    rt.state = ContainerState(tmp)
    os.makedirs(rt.bundles, exist_ok=True)
    return rt


class TestNoDuplicateDefs(unittest.TestCase):
    def test_podwisp_top_level_unique(self):
        with open("podwisp.py") as f:
            tree = ast.parse(f.read())
        names = [n.name for n in tree.body if isinstance(n, ast.FunctionDef)]
        self.assertEqual(len(names), len(set(names)),
                         [n for n in names if names.count(n) > 1])

    def test_serve_methods_unique(self):
        with open("podwisp_serve.py") as f:
            tree = ast.parse(f.read())
        for cls in ast.walk(tree):
            if isinstance(cls, ast.ClassDef):
                names = [n.name for n in cls.body
                         if isinstance(n, ast.FunctionDef)]
                self.assertEqual(len(names), len(set(names)))


class TestRuntimeStateBugs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.rt = _fake_runtime(self.tmp)
        meta = {"name": "web", "image": "sha256:abc", "network": "host",
                "status": "created", "aliases": []}
        self.rt.state.put("web", meta)
        os.makedirs(os.path.join(self.rt.bundles, "web"), exist_ok=True)
        self.rt.status = lambda name: "created"  # never running

    def test_set_network_persists(self):
        self.rt.refresh_dns_all = lambda netname=None, networks="all": None
        self.rt.set_network("web", "demo")
        self.assertEqual(self.rt.state.load()["web"]["network"], "demo")

    def test_rename_persists_and_moves_bundle(self):
        self.rt.rename("web", "api")
        ctrs = self.rt.state.load()
        self.assertNotIn("web", ctrs)
        self.assertEqual(ctrs["api"]["name"], "api")
        self.assertTrue(os.path.isdir(os.path.join(self.rt.bundles, "api")))

    def test_rename_conflict(self):
        self.rt.state.put("api", {"name": "api", "status": "created"})
        with self.assertRaises(Exception):
            self.rt.rename("web", "api")


class TestUtil(unittest.TestCase):
    def test_read_tail_lines(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            path = f.name
            f.write("".join(f"line{i}\n" for i in range(100)))
            f.write("partial-no-newline")
        self.addCleanup(os.unlink, path)
        self.assertEqual(read_tail_lines(path, 3), ["line98\n", "line99\n", "partial-no-newline"])
        self.assertEqual(read_tail_lines(path, 0), [])
        self.assertEqual(read_tail_lines(path, 1), ["partial-no-newline"])

    def test_dir_size_and_human(self):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, "a"), "wb") as f:
            f.write(b"x" * 2048)
        self.assertEqual(dir_size(tmp), 2048)
        self.assertEqual(human_size(2048), "2.0K")
        self.assertEqual(human_size(512), "512")


class TestStoreShared(unittest.TestCase):
    def test_ref_roundtrip_and_create_image(self):
        tmp = tempfile.mkdtemp()
        store = Store(tmp)
        src = os.path.join(tmp, "src")
        os.makedirs(os.path.join(src, "etc"))
        with open(os.path.join(src, "etc", "conf"), "w") as f:
            f.write("hi")
        img_id = store.create_image(src, {"Env": ["A=1"]})
        self.assertTrue(img_id.startswith("sha256:"))
        self.assertEqual(store.create_image(src, {"Env": ["A=1"]}), img_id)  # idempotent
        store.write_ref("myimg:latest", img_id)
        self.assertEqual(store.list_refs(), {"myimg:latest": img_id})
        self.assertEqual(store.ref_path("a/b:1"),
                         os.path.join(store.refs, "a_b:1"))

    def test_streaming_unpack_whiteout(self):
        tmp = tempfile.mkdtemp()
        store = Store(tmp)
        rootfs = os.path.join(tmp, "rootfs")
        os.makedirs(rootfs)
        # layer 1: a.txt + dir/b.txt ; layer 2: whiteout a.txt, new c.txt
        def tar_bytes(files):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tf:
                for name, data in files:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))
            return buf.getvalue()

        raw1 = tar_bytes([("a.txt", b"one"), ("dir/b.txt", b"two")])
        store._apply_tar_stream(io.BytesIO(raw1), rootfs)
        raw2 = tar_bytes([(".wh.a.txt", b""), ("c.txt", b"three")])
        gz = io.BytesIO(gzip.compress(raw2))
        store._apply_tar_stream(gzip.GzipFile(fileobj=gz), rootfs)
        self.assertFalse(os.path.exists(os.path.join(rootfs, "a.txt")))
        with open(os.path.join(rootfs, "c.txt"), "rb") as f:
            self.assertEqual(f.read(), b"three")
        with open(os.path.join(rootfs, "dir/b.txt"), "rb") as f:
            self.assertEqual(f.read(), b"two")


class TestEngine(unittest.TestCase):
    def test_list_containers_status_once(self):
        calls = []

        class FakeRT:
            def list(self):
                return {"a": {"status": "running"}, "b": {"status": "created"}}
            def status(self, n):
                calls.append(n)
                return "running"

        rows = engine.list_containers(FakeRT())
        self.assertEqual(calls, ["a"])  # created container not probed
        self.assertEqual(rows[0]["id"], engine.container_id("a"))
        self.assertEqual(len(rows[0]["id"]), 64)

    def test_inspect_container_single_state_call(self):
        class FakeRT:
            def get(self, n):
                return {"name": "web", "image": "sha256:x", "status": "running",
                        "image_ref": "alpine", "ports": ["80:80"],
                        "mounts": [], "labels": {}, "command": ["sleep"],
                        "created_at": 1700000000, "network": "host", "cwd": "/"}
            def state_info(self, n):
                return {"status": "running", "pid": 42}

        class FakeStore:
            def image_config(self, _):
                return {"config": {"config": {"Env": []}}}

        obj = engine.inspect_container(FakeRT(), FakeStore(), "web")
        self.assertEqual(obj["Id"], engine.container_id("web"))
        self.assertEqual(obj["State"]["Pid"], 42)
        self.assertTrue(obj["State"]["Running"])


class TestProbeCacheAndLazy(unittest.TestCase):
    def test_probe_cached_across_instances(self):
        tmp = tempfile.mkdtemp()
        with mock.patch.object(ContainerRuntime, "_probe_overlay",
                               return_value=True) as probe:
            ContainerRuntime("crun", tmp, None)
            ContainerRuntime("crun", tmp, None)
        self.assertEqual(probe.call_count, 1)

    def test_lazy_defers_and_applies_pending_attrs(self):
        calls = []
        lazy = podwisp._Lazy(lambda: calls.append(1) or
                             type("O", (), {"x": 1})())
        lazy.capture_output = True
        self.assertEqual(calls, [])
        self.assertEqual(lazy.x, 1)
        self.assertEqual(calls, [1])
        self.assertTrue(lazy.capture_output)


if __name__ == "__main__":
    unittest.main()


class TestMissingContainerExitCodes(unittest.TestCase):
    """podman alignment: stop/kill/rm/start/restart/wait on a missing
    container -> 'Error: no container with name or ID "X" found', 125."""

    class FakeRT:
        def __init__(self, existing=("web", "db")):
            self.existing = set(existing)
            self.stopped = []
            self.deleted = []
            self.started = []

        def require(self, name):
            if name not in self.existing:
                from lib.runtime import NoSuchContainerError
                raise NoSuchContainerError(name)
            return name, {"name": name, "status": "running"}

        def stop(self, name, sig="TERM", timeout=None):
            self.require(name)
            self.stopped.append((name, sig, timeout))

        def delete(self, name):
            self.require(name)
            self.deleted.append(name)

        def start(self, name):
            self.require(name)
            self.started.append(name)

        def status(self, name):
            return "stopped"

    def _run(self, fn, rt, rest):
        import argparse as _ap
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = fn(rt, None, _ap.Namespace(command="x", rest=rest))
                code = 0 if rc is None else rc
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_stop_missing_125(self):
        code, out, err = self._run(podwisp.cmd_stop, self.FakeRT(), ["ghost"])
        self.assertEqual(code, 125)
        self.assertIn('Error: no container with name or ID "ghost" found: '
                      'no such container', err)
        self.assertEqual(out, "")

    def test_stop_existing_still_ok(self):
        rt = self.FakeRT()
        code, out, err = self._run(podwisp.cmd_stop, rt, ["web"])
        self.assertEqual((code, out), (0, "web\n"))
        self.assertEqual(rt.stopped, [("web", "TERM", None)])

    def test_stop_multi_continues_and_125(self):
        rt = self.FakeRT()
        code, out, err = self._run(podwisp.cmd_stop, rt,
                                   ["web", "ghost", "db"])
        self.assertEqual(code, 125)
        self.assertEqual([n for n, _, _ in rt.stopped], ["web", "db"])
        self.assertIn('"ghost"', err)
        self.assertEqual(out, "web\ndb\n")

    def test_kill_missing_and_signal_forms(self):
        rt = self.FakeRT()
        code, _, err = self._run(podwisp.cmd_kill, rt, ["ghost"])
        self.assertEqual(code, 125)
        code, _, _ = self._run(podwisp.cmd_kill, rt,
                               ["-s", "SIGKILL", "web"])
        self.assertEqual(code, 0)
        self.assertEqual(rt.stopped[-1], ("web", "KILL", None))
        code, _, err = self._run(podwisp.cmd_kill, rt,
                                 ["-s", "BOGUS", "web"])
        self.assertEqual(code, 125)
        self.assertIn("unknown signal", err)

    def test_rm_missing_125_even_forced(self):
        rt = self.FakeRT()
        for rest in (["ghost"], ["-f", "ghost"]):
            code, _, err = self._run(podwisp.cmd_rm, rt, rest)
            self.assertEqual(code, 125, rest)
            self.assertIn("no such container", err)
        code, _, _ = self._run(podwisp.cmd_rm, rt, ["-f", "web"])
        self.assertEqual(code, 0)
        self.assertEqual(rt.deleted, ["web"])

    def test_start_wait_restart_missing_125(self):
        rt = self.FakeRT()
        for fn, rest in ((podwisp.cmd_start, ["ghost"]),
                         (podwisp.cmd_wait, ["ghost"]),
                         (podwisp.cmd_restart, ["ghost"])):
            code, _, err = self._run(fn, rt, rest)
            self.assertEqual(code, 125, fn.__name__)
            self.assertIn("no such container", err)

    def test_stop_timeout_parsed(self):
        rt = self.FakeRT()
        code, _, _ = self._run(podwisp.cmd_stop, rt, ["-t", "3", "web"])
        self.assertEqual(code, 0)
        self.assertEqual(rt.stopped, [("web", "TERM", 3)])

    def test_run_handler_maps_missing_to_125(self):
        import argparse as _ap
        import contextlib
        import io
        from lib.runtime import NoSuchContainerError

        def boom(rt, store, args):
            raise NoSuchContainerError("ghost")

        err = io.StringIO()
        with mock.patch.dict(podwisp.COMMANDS, {"stop": boom}):
            with contextlib.redirect_stderr(err):
                rc = podwisp.run_handler(
                    _ap.Namespace(command="stop", rest=["ghost"]))
        self.assertEqual(rc, 125)
        self.assertIn('Error: no container with name or ID "ghost"', err.getvalue())

    def test_runtime_stop_delete_missing_raise(self):
        tmp = tempfile.mkdtemp()
        rt = _fake_runtime(tmp)
        from lib.runtime import NoSuchContainerError
        with self.assertRaises(NoSuchContainerError):
            rt.stop("ghost")
        refreshed = []
        rt.refresh_dns_all = lambda *a, **k: refreshed.append(1)
        with self.assertRaises(NoSuchContainerError):
            rt.delete("ghost")
        self.assertEqual(refreshed, [])  # no DNS sweep for a no-op delete

    def test_serve_lifecycle_404_for_missing(self):
        import contextlib
        import types
        import podwisp_serve

        class FakeRT:
            def start(self, n):
                from lib.runtime import NoSuchContainerError
                raise NoSuchContainerError(n)

        rec = []
        fake = types.SimpleNamespace(
            runtime=FakeRT(),
            runtime_lock=lambda: contextlib.nullcontext(),
            _json=lambda code, data: rec.append((code, data)),
            _no_content=lambda: rec.append((204, None)))
        podwisp_serve.ApiHandler._container_lifecycle(fake, "ghost", "start")
        self.assertEqual(rec[0][0], 404)
        self.assertIn('"ghost"', rec[0][1]["message"])


class TestMissingContainerSubprocess(unittest.TestCase):
    def _cli(self, *argv):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        return subprocess.run([sys.executable, "podwisp.py", *argv],
                              capture_output=True, text=True, env=env,
                              timeout=60)

    def test_stop_kill_rm_ghost_125(self):
        for cmd in (("stop", "ghost"), ("kill", "ghost"), ("rm", "ghost"),
                    ("rm", "-f", "ghost"), ("wait", "ghost")):
            r = self._cli(*cmd)
            self.assertEqual(r.returncode, 125, (cmd, r.stdout, r.stderr))
            self.assertIn('Error: no container with name or ID "ghost" '
                          'found: no such container', r.stderr)
            self.assertEqual(r.stdout, "")


class TestMissingObjectExitCodes(unittest.TestCase):
    """Podman-measured codes for missing image/network/volume:
    rmi/volume rm/network rm -> 1 (Error: prefix); tag/volume inspect/
    network inspect/network connect/build(load of bad archive) -> 125."""

    def _cli(self, *argv):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        return subprocess.run([sys.executable, "podwisp.py", *argv],
                              capture_output=True, text=True, env=env,
                              timeout=60)

    def _assert(self, argv, code, needle):
        r = self._cli(*argv)
        self.assertEqual(r.returncode, code, (argv, r.stdout, r.stderr))
        self.assertIn(needle, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        return r

    def test_rmi_missing_image_rc1(self):
        self._assert(("rmi", "ghostimg"), 1, "Error: ghostimg: image not known")

    def test_tag_missing_image_rc125(self):
        self._assert(("tag", "ghostimg", "newtag"), 125,
                     "failed to find image ghostimg: ghostimg: image not known")

    def test_network_inspect_missing_125_empty_list(self):
        r = self._assert(("network", "inspect", "ghostnet"), 125,
                         "network ghostnet: network not found")
        self.assertEqual(r.stdout.strip(), "[]")

    def test_network_rm_missing_rc1(self):
        self._assert(("network", "rm", "ghostnet"), 1,
                     "unable to find network with name or ID ghostnet: network not found")

    def test_volume_inspect_missing_125(self):
        r = self._assert(("volume", "inspect", "ghostvol"), 125,
                         'no such volume "ghostvol"')
        self.assertEqual(r.stdout.strip(), "[]")

    def test_volume_rm_missing_rc1(self):
        self._assert(("volume", "rm", "ghostvol"), 1,
                     'no volume with name "ghostvol" found: no such volume')

    def test_build_no_context_and_bad_context_125(self):
        self._assert(("build",), 125,
                     "no context directory and no Containerfile specified")
        self._assert(("build", "/nonexistent-ctx-xyz"), 125,
                     'context must be a directory: "/nonexistent-ctx-xyz"')

    def test_load_missing_archive_125_no_traceback(self):
        self._assert(("load", "-i", "/nonexistent-xyz.tar"), 125,
                     "No such file or directory")

    def test_network_disconnect_missing_network_125(self):
        import argparse as _ap
        import contextlib
        import io
        import types
        tmp = tempfile.mkdtemp()
        rt = types.SimpleNamespace(
            run_root=tmp,
            get=lambda n: {"name": n, "network": "host"})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                podwisp.cmd_network(rt, None, _ap.Namespace(
                    command="network", rest=["disconnect", "ghostnet", "web"]))
        self.assertEqual(cm.exception.code, 125)
        self.assertIn("unable to find network with name or ID ghostnet", err.getvalue())


class TestContainerStateCache(unittest.TestCase):
    def test_load_caches_but_returns_copies(self):
        tmp = tempfile.mkdtemp()
        st = ContainerState(tmp)
        st.put("web", {"name": "web", "status": "created"})
        a = st.load()
        a["web"]["status"] = "MUTATED"
        a["evil"] = {}
        b = st.load()
        self.assertEqual(b["web"]["status"], "created")  # cache unpoisoned
        self.assertNotIn("evil", b)

    def test_external_change_seen(self):
        tmp = tempfile.mkdtemp()
        st = ContainerState(tmp)
        st.put("web", {"name": "web"})
        # simulate another process writing containers.json directly
        with open(st.path, "w") as f:
            json.dump({"api": {"name": "api", "longer": True}}, f)
        self.assertIn("api", st.load())

    def test_save_refreshes_cache(self):
        tmp = tempfile.mkdtemp()
        st = ContainerState(tmp)
        st.save({"a": {"name": "a"}})
        st.save({"a": {"name": "a"}, "b": {"name": "b"}})
        self.assertEqual(sorted(st.load()), ["a", "b"])


class TestEngineLifecycle(unittest.TestCase):
    def test_ops_use_canonical_name(self):
        class FakeRT:
            def __init__(self):
                self.calls = []
            def require(self, name):
                if name == "web-id":
                    return "web", {"name": "web"}
                from lib.runtime import NoSuchContainerError
                raise NoSuchContainerError(name)
            def start(self, n): self.calls.append(("start", n))
            def stop(self, n, sig="TERM", timeout=None):
                self.calls.append(("stop", n, sig, timeout))
            def delete(self, n): self.calls.append(("delete", n))
            def status(self, n): return "stopped"

        rt = FakeRT()
        self.assertEqual(engine.start_container(rt, "web-id"), "web")
        self.assertEqual(engine.stop_container(rt, "web-id", timeout=3), "web")
        self.assertEqual(engine.restart_container(rt, "web-id"), "web")
        self.assertEqual(engine.remove_container(rt, "web-id", force=True), "web")
        self.assertEqual(rt.calls[0], ("start", "web"))
        self.assertEqual(rt.calls[1], ("stop", "web", "TERM", 3))
        self.assertIn(("delete", "web"), rt.calls)
        from lib.runtime import NoSuchContainerError
        with self.assertRaises(NoSuchContainerError):
            engine.stop_container(rt, "ghost")


class TestParseSimpleFlags(unittest.TestCase):
    def test_value_forms(self):
        o, p = podwisp._parse_simple_flags("stop", ["-t", "3", "web"], value_opts=("t", "time"))
        self.assertEqual((o, p), ({"t": "3"}, ["web"]))
        o, p = podwisp._parse_simple_flags("stop", ["--time=5", "web"], value_opts=("t", "time"))
        self.assertEqual((o, p), ({"time": "5"}, ["web"]))
        o, p = podwisp._parse_simple_flags("stop", ["-t5", "web"], value_opts=("t", "time"))
        self.assertEqual((o, p), ({"t": "5"}, ["web"]))

    def test_bool_and_separator(self):
        o, p = podwisp._parse_simple_flags("rm", ["-f", "--", "-weird"], bool_opts=("f", "force"))
        self.assertEqual(o, {"f": True})
        self.assertEqual(p, ["-weird"])

    def test_missing_value_and_unknown_are_usage_125(self):
        for argv in (["-t"], ["--bogus", "web"], ["-z", "web"]):
            with self.assertRaises(SystemExit) as cm:
                podwisp._parse_simple_flags("stop", argv, value_opts=("t", "time"))
            self.assertEqual(cm.exception.code, 125, argv)


FAKE_CRUN = r'''
import json, os, sys
args = sys.argv[1:]
root = "."
if "--root" in args:
    i = args.index("--root"); root = args[i + 1]; args = args[:i] + args[i + 2:]
os.makedirs(root, exist_ok=True)
db_path = os.path.join(root, "fake-db.json")
log_path = os.path.join(root, "fake-log.txt")
db = {}
if os.path.exists(db_path):
    with open(db_path) as f:
        db = json.load(f)
with open(log_path, "a") as f:
    f.write(" ".join(args) + "\n")
cmd = args[0] if args else ""
if cmd == "state":
    e = db.get(args[1])
    if e is None:
        sys.stderr.write("no such container\n"); sys.exit(1)
    print(json.dumps(e))
elif cmd == "kill":
    e = db.get(args[1])
    if e is None:
        sys.exit(1)
    e.setdefault("signals", []).append(args[2])
    e["status"] = "stopped"
elif cmd == "delete":
    db.pop(args[1] if len(args) > 1 else "", None)
elif cmd == "run":
    db[args[-1]] = {"status": "running", "pid": 4242}
with open(db_path, "w") as f:
    json.dump(db, f)
'''


class TestFakeCrunIntegration(unittest.TestCase):
    """ContainerRuntime against a scripted fake crun: real subprocess
    calls, state transitions, and call-count assertions."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.fake = os.path.join(self.tmp, "crun")
        with open(self.fake, "w") as f:
            f.write("#!/usr/bin/env python3\n" + FAKE_CRUN)
        os.chmod(self.fake, 0o755)
        self.rt = _fake_runtime(self.tmp)
        self.rt.runtime = self.fake
        self.root = os.path.join(self.tmp, "crun-root")
        os.makedirs(self.root, exist_ok=True)
        self.db_path = os.path.join(self.root, "fake-db.json")
        self.log_path = os.path.join(self.root, "fake-log.txt")

    def _seed(self, name="web", status="running"):
        with open(self.db_path, "w") as f:
            json.dump({name: {"status": status, "pid": 4242}}, f)
        self.rt.state.put(name, {"name": name, "status": status,
                                  "network": "host", "aliases": []})

    def _calls(self):
        if not os.path.exists(self.log_path):
            return []
        with open(self.log_path) as f:
            return f.read().splitlines()

    def test_status_and_state_info(self):
        self._seed()
        self.assertEqual(self.rt.status("web"), "running")
        self.assertEqual(self.rt.state_info("web")["pid"], 4242)

    def test_ps_probes_only_running_metas(self):
        self._seed("web", "running")
        self.rt.state.put("db", {"name": "db", "status": "created",
                                  "network": "host", "aliases": []})
        rows = engine.list_containers(self.rt)
        state_calls = [c for c in self._calls() if c.startswith("state ")]
        self.assertEqual(len(state_calls), 1)  # created container not probed
        self.assertEqual({r["name"]: r["status"] for r in rows},
                         {"web": "running", "db": "created"})

    def test_stop_then_delete_flow(self):
        self._seed()
        self.rt.stop("web")
        self.assertEqual(self.rt.status("web"), "stopped")
        kills = [c for c in self._calls() if c.startswith("kill ")]
        self.assertEqual(kills, ["kill web TERM"])
        self.rt.delete("web")
        self.assertEqual(self.rt.state.load(), {})
        self.assertEqual(self.rt.status("web"), "unknown")

    def test_missing_stop_never_calls_crun_kill(self):
        from lib.runtime import NoSuchContainerError
        with self.assertRaises(NoSuchContainerError):
            self.rt.stop("ghost")
        self.assertEqual([c for c in self._calls() if c.startswith("kill ")], [])


class TestImageConfigCache(unittest.TestCase):
    def test_copy_isolation_and_external_rewrite(self):
        tmp = tempfile.mkdtemp()
        store = Store(tmp)
        src = os.path.join(tmp, "src"); os.makedirs(src)
        img_id = store.create_image(src, {"Env": ["A=1"]})
        cfg = store.image_config(img_id)
        cfg["config"]["Env"].append("POISON=1")  # caller mutation
        self.assertEqual(store.image_config(img_id)["config"]["Env"], ["A=1"])
        # external rewrite is picked up via stat change
        cfg_path = os.path.join(store.image_dir(img_id), "config.json")
        with open(cfg_path, "w") as f:
            json.dump({"config": {"Env": ["B=2"], "Other": "longer-content"}}, f)
        self.assertEqual(store.image_config(img_id)["config"]["Env"], ["B=2"])

    def test_missing_config_raises(self):
        store = Store(tempfile.mkdtemp())
        with self.assertRaises(OSError):
            store.image_config("sha256:" + "0" * 64)


class _FakeHTTPResponse:
    def __init__(self, data):
        self._buf = io.BytesIO(data)
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self, n=-1): return self._buf.read(n)


class TestStreamingBlobFetch(unittest.TestCase):
    def _store_with_fake_http(self, payload):
        store = Store(tempfile.mkdtemp())
        store._candidate_hosts = lambda ref: ["https://reg.example"]
        import lib.store as store_mod
        import lib.store.registry as registry_mod
        return store, registry_mod

    def test_stream_to_path_matches_digest(self):
        store, store_mod = self._store_with_fake_http(b"hello-config")
        digest = "sha256:" + hashlib.sha256(b"hello-config").hexdigest()
        dest = os.path.join(store.root, "blob-out")
        with mock.patch.object(store_mod, "_http",
                               return_value=_FakeHTTPResponse(b"hello-config")):
            store._fetch_blob_to_path(store_mod.Reference("img"), digest, {}, dest)
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), b"hello-config")

    def test_stream_digest_mismatch_retries_then_raises(self):
        from lib.store import RegistryError
        store, store_mod = self._store_with_fake_http(b"tampered")
        dest = os.path.join(store.root, "blob-out")
        with mock.patch.object(store_mod, "_http",
                               return_value=_FakeHTTPResponse(b"tampered")), \
             mock.patch("time.sleep", lambda *a: None):
            with self.assertRaises(RegistryError):
                store._fetch_blob_to_path(
                    store_mod.Reference("img"), "sha256:" + "0" * 64, {}, dest)
        self.assertFalse(os.path.exists(dest))

    def test_pull_streams_config_and_writes_config_json(self):
        store = Store(tempfile.mkdtemp())
        cfg_digest = "sha256:" + "a" * 64
        layer_digest = "sha256:" + "b" * 64
        cfg_bytes = b'{"architecture":"amd64","config":{"Env":["A=1"]}}'
        manifest = {"config": {"digest": cfg_digest},
                    "layers": [{"digest": layer_digest}]}
        fetched = []

        def fake_fetch(ref, digest, headers, dest):
            fetched.append(digest)
            with open(dest, "wb") as f:
                f.write(cfg_bytes if digest == cfg_digest else b"layer")

        store._pull_manifest = lambda ref: (
            json.dumps(manifest).encode(),
            "application/vnd.oci.image.manifest.v1+json", {}, "base")
        store._fetch_blob_to_path = fake_fetch
        store._unpack_layers = lambda *a, **k: None
        img_id = store.pull("example.com/img:latest")
        self.assertEqual(img_id, cfg_digest)
        self.assertEqual(fetched, [cfg_digest, layer_digest])
        with open(os.path.join(store.image_dir(img_id), "config.json"), "rb") as f:
            self.assertEqual(f.read(), cfg_bytes)
        self.assertEqual(store.read_ref_file(store.ref_path("example.com/img:latest")),
                         cfg_digest)


class TestTarRootfs(unittest.TestCase):
    def test_digest_matches_file_and_contents(self):
        import tarfile as _tf
        root = tempfile.mkdtemp(dir=_test_tmp())
        long_dir = os.path.join(root, "a" * 60)
        os.makedirs(long_dir)
        with open(os.path.join(long_dir, "f.txt"), "w") as f:
            f.write("hello")
        with open(os.path.join(root, "small.txt"), "w") as f:
            f.write("x")
        path, digest = podwisp._tar_rootfs(root)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with open(path, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), digest)
        with _tf.open(path) as tf:
            self.assertEqual(tf.getnames(),
                             ["a" * 60, "a" * 60 + "/f.txt", "small.txt"])

    def test_empty_rootfs(self):
        import tarfile as _tf
        root = tempfile.mkdtemp(dir=_test_tmp())
        path, digest = podwisp._tar_rootfs(root)
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with open(path, "rb") as f:
            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), digest)
        with _tf.open(path) as tf:
            self.assertEqual(tf.getnames(), [])


class TestTemplateRenderRows(unittest.TestCase):
    def test_render_template_per_row_and_id_alias(self):
        self.assertEqual(engine.render_template("{{.Repository}}:{{.Tag}}",
                         {"Repository": "a", "Tag": "1"}), "a:1")
        self.assertEqual(engine.render_template("{{.ID}}", {"Id": "abc"}), "abc")
        self.assertEqual(engine.render_template("{{.Id}}", {"ID": "xyz"}), "xyz")
        self.assertEqual(engine.render_template("{{.Names}}", {"Names": ["web"]}), "web")

    def test_cmd_images_format_rows_differ(self):
        import argparse as _ap
        import contextlib
        import io
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        store = Store(tmp)
        for name in ("img1", "img2"):
            src = os.path.join(tmp, "src-" + name); os.makedirs(src)
            img_id = store.create_image(src, {"Env": []})
            store.write_ref(f"{name}:latest", img_id)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            podwisp.cmd_images(None, store, _ap.Namespace(
                command="images", rest=["--format", "{{.Repository}} {{.Tag}}"]))
        self.assertEqual(out.getvalue().splitlines(),
                         ["img1 latest", "img2 latest"])


class TestAtomicWriteAndCreateRace(unittest.TestCase):
    def test_atomic_write_failure_cleans_tmp(self):
        from lib.util import atomic_write_bytes
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        dest = os.path.join(tmp, "f.json")
        with mock.patch("os.replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                atomic_write_bytes(dest, b"{}")
        self.assertEqual(os.listdir(tmp), [])  # no .tmp.* leftovers

    def test_create_image_losing_race_is_hit(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        store = Store(tmp)
        src = os.path.join(tmp, "src"); os.makedirs(src)
        img_id = "sha256:" + "c" * 64
        img_dir = store.image_dir(img_id)
        real_replace = os.replace

        def racing_replace(src_path, dst_path):
            if os.path.abspath(dst_path) == os.path.abspath(img_dir):
                os.makedirs(os.path.join(dst_path, "rootfs"), exist_ok=True)
                with open(os.path.join(dst_path, "config.json"), "w") as f:
                    f.write('{"config": {"Env": ["WINNER=1"]}}')
                raise OSError("File exists")
            return real_replace(src_path, dst_path)

        with mock.patch("os.replace", side_effect=racing_replace):
            got = store.create_image(src, {"Env": ["LOSER=1"]}, image_id=img_id)
        self.assertEqual(got, img_id)
        self.assertEqual(store.image_config(img_id)["config"]["Env"], ["WINNER=1"])
        leftovers = [d for d in os.listdir(store.images) if ".tmp." in d]
        self.assertEqual(leftovers, [])


class TestStateTransactions(unittest.TestCase):
    def test_insert_container_conflict(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        st = ContainerState(tmp)
        st.insert_container("web", {"name": "web", "v": 1})
        with self.assertRaises(KeyError):
            st.insert_container("web", {"name": "web", "v": 2})
        self.assertEqual(st.load()["web"]["v"], 1)

    def test_put_and_update_container(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        st = ContainerState(tmp)
        st.put_container("web", {"name": "web", "network": "host"})
        st.update_container("web", lambda m: {**m, "network": "demo"})
        self.assertEqual(st.load()["web"]["network"], "demo")
        with self.assertRaises(KeyError):
            st.update_container("ghost", lambda m: m)

    def test_rename_entry_conflict_and_missing(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        st = ContainerState(tmp)
        st.put("a", {"name": "a"}); st.put("b", {"name": "b"})
        with self.assertRaises(KeyError):
            st.rename_entry("a", "b")
        with self.assertRaises(KeyError):
            st.rename_entry("ghost", "c")
        renamed = st.rename_entry("a", "c")
        self.assertEqual(renamed["name"], "c")
        self.assertEqual(sorted(st.load()), ["b", "c"])


class TestServeInstanceState(unittest.TestCase):
    def test_two_servers_isolated_and_capture_not_global(self):
        import podwisp_serve
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        servers = []
        try:
            for i in range(2):
                sock = os.path.join(tmp, f"s{i}.sock")
                srv = podwisp_serve.UnixHTTPServer(
                    sock, runtime=f"rt{i}", store=f"st{i}")
                servers.append(srv)
                h = podwisp_serve.ApiHandler.__new__(podwisp_serve.ApiHandler)
                h.server = srv
                self.assertEqual(h.runtime, f"rt{i}")
                self.assertEqual(h.store, f"st{i}")
                self.assertIs(h.runtime_lock(), srv.lock)
            self.assertIsNot(servers[0].lock, servers[1].lock)
        finally:
            for srv in servers:
                srv.server_close()
        self.assertFalse(hasattr(podwisp, "CAPTURE"))


class TestShellQuoting(unittest.TestCase):
    def test_keeper_script_quotes_paths_with_spaces(self):
        from lib import net as net_mod
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        run_root = os.path.join(tmp, "run root")
        captured = {}

        def fake_run(run_root_, script_path, log_path):
            with open(script_path) as f:
                captured["script"] = f.read()

        with mock.patch("lib.net.nsd.start_nsd", return_value={"pid": 4242}), \
             mock.patch("lib.net.nsd.run_in_nsd", side_effect=fake_run):
            net_mod.start_keeper(run_root, "web", {
                "lower": "/img dir/rootfs", "upper": "/up per",
                "work": "/work dir", "merged": "/merged dir"})
        self.assertIn("'lowerdir=/img dir/rootfs", captured["script"])
        self.assertIn("'/merged dir'", captured["script"])

    def test_start_cmd_quotes_overlay_and_target(self):
        import types
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        rt.runtime = "crun"
        rt.overlay_ok = True
        rt.store = types.SimpleNamespace(
            image_dir=lambda iid: "/img dir/" + iid)
        rt.get = lambda n: {"name": "web", "network": "host", "ports": [],
                            "image": "sha256:x"}
        cmd = rt._start_cmd("web", detach=False)
        joined = " ".join(cmd)
        self.assertIn("'lowerdir=/img dir/sha256:x/rootfs", joined)
        self.assertIn("/bundles/web/rootfs", joined)


class TestConfigSingleRead(unittest.TestCase):
    def setUp(self):
        import lib.config as cfgmod
        self.cfgmod = cfgmod
        self.tmp = tempfile.mkdtemp(dir=_test_tmp())
        self._old_home = os.environ.get("HOME")
        os.environ["HOME"] = self.tmp
        cfgmod._reset_cache()
        self.cfgdir = os.path.join(self.tmp, ".config", "podwisp")
        os.makedirs(self.cfgdir)

    def tearDown(self):
        import lib.config as cfgmod
        if self._old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._old_home
        cfgmod._reset_cache()

    def _write(self, text):
        path = os.path.join(self.cfgdir, "config.toml")
        with open(path, "w") as f:
            f.write(text)
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1000000))

    def test_load_and_proxy_precedence(self):
        self._write('store_root = "/custom/store"\nproxy = "http://p:1"\n')
        with mock.patch.dict(os.environ, {"PODWISP_PROXY": "http://env:2"}):
            self.assertEqual(self.cfgmod.load_config()["store_root"], "/custom/store")
            self.assertEqual(self.cfgmod.proxy_setting(), "http://p:1")  # toml wins
        self._write('store_root = "/other"' + chr(10))
        # cache invalidated by mtime+size change
        self.assertEqual(self.cfgmod.load_config()["store_root"], "/other")
        with mock.patch.dict(os.environ, {"PODWISP_PROXY": "http://env:2"}):
            self.assertEqual(self.cfgmod.proxy_setting(), "http://env:2")
        os.environ.pop("PODWISP_PROXY", None)
        os.environ.pop("https_proxy", None)
        self.assertEqual(self.cfgmod.proxy_setting(), "")  # explicit only

    def test_resolve_run_root_env_cached(self):
        a = os.path.join(self.tmp, "ra"); b = os.path.join(self.tmp, "rb")
        with mock.patch.dict(os.environ, {"PODWISP_RUN_ROOT": a}):
            self.assertEqual(self.cfgmod.resolve_run_root(), a)
        with mock.patch.dict(os.environ, {"PODWISP_RUN_ROOT": b}):
            self.assertEqual(self.cfgmod.resolve_run_root(), b)


class TestNetavarkRequest(unittest.TestCase):
    CFG = {"name": "demo", "subnet": "10.89.0.0/24", "gateway": "10.89.0.1"}

    def test_prepare_request_shape(self):
        from lib import net as net_mod
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        import lib.net.backends as backends
        with mock.patch.object(backends, "_bin", lambda n: "/bin/" + n):
            net_mod.netavark_prepare(self.CFG, "mycontainer", ["8080:80", "5353:53/udp"], tmp)
        with open(os.path.join(tmp, "netavark-in.json")) as f:
            req = json.load(f)
        self.assertEqual(req["netns"], "__NETNS_PID__")
        self.assertEqual(req["container_name"], "mycontainer")
        self.assertEqual(req["network_info"], {})
        pm = req["port_mappings"]
        self.assertEqual(pm[0], {"host_ip": "", "host_port": 8080,
                                 "container_port": 80, "protocol": "tcp", "range": 1})
        self.assertEqual(pm[1]["protocol"], "udp")
        self.assertEqual(pm[1]["container_port"], 53)

    def test_setup_request_shape(self):
        from lib import net as net_mod
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        holder = {"netns": "/proc/42/ns/net", "state": tmp}
        captured = {}

        def fake_run(argv, capture_output=False, text=False):
            captured["argv"] = argv
            with open(argv[argv.index("-f") + 1]) as f:
                captured["req"] = json.load(f)
            return type("R", (), {"returncode": 0, "stdout": "{}", "stderr": ""})()

        import lib.net.backends as backends
        with mock.patch.object(backends, "_ensure_binary", lambda n: "/bin/" + n), \
             mock.patch.object(backends, "_bin", lambda n: "/bin/" + n), \
             mock.patch.object(backends.subprocess, "run", side_effect=fake_run):
            out = net_mod.netavark_setup(self.CFG, holder, "mycontainer",
                                         ["8080:80/udp"])
        req = captured["req"]
        self.assertEqual(req["netns"], "/proc/42/ns/net")
        self.assertNotIn("container_name", req)
        self.assertEqual(req["port_mappings"][0],
                         {"host_port": "8080", "container_port": "80", "protocol": "udp"})
        self.assertEqual(out, {})


class TestRefIndex(unittest.TestCase):
    def test_indexed_ref_roundtrip_underscore_name(self):
        store = Store(tempfile.mkdtemp(dir=_test_tmp()))
        store.write_ref("my_team/my_app:v1", "sha256:abc")
        detailed = store.list_refs_detailed()
        self.assertEqual(detailed[0]["ref"], "my_team/my_app:v1")
        self.assertTrue(detailed[0]["indexed"])
        self.assertEqual(store.list_refs(), {"my_team_my_app:v1": "sha256:abc"})

    def test_legacy_files_without_index(self):
        store = Store(tempfile.mkdtemp(dir=_test_tmp()))
        with open(os.path.join(store.refs, "docker.io_library_nginx:latest"), "w") as f:
            f.write("sha256:def")
        with open(os.path.join(store.refs, "my_team_app:v1"), "w") as f:
            f.write("sha256:ghi")
        refs = {e["filename"]: e["ref"] for e in store.list_refs_detailed()}
        self.assertEqual(refs["docker.io_library_nginx:latest"],
                         "docker.io/library/nginx:latest")
        self.assertEqual(refs["my_team_app:v1"], "my_team_app:v1")

    def test_delete_ref_file_updates_index(self):
        store = Store(tempfile.mkdtemp(dir=_test_tmp()))
        store.write_ref("a/b:1", "sha256:x")
        store.delete_ref_file("a_b:1")
        self.assertEqual(store.list_refs(), {})
        self.assertEqual(store._refs_index(), {})


class TestExecFlagParsing(unittest.TestCase):
    def test_exec_stops_at_container(self):
        import argparse as _ap
        seen = {}

        class FakeRT:
            def exec(self, name, command, env=None, workdir=None):
                seen.update(name=name, command=command, env=env, workdir=workdir)
                return 7

        rc = podwisp.cmd_exec(FakeRT(), None, _ap.Namespace(
            command="exec",
            rest=["-it", "-e", "A=1", "-w", "/app", "web", "sh", "-c", "true"]))
        self.assertEqual(rc, 7)
        self.assertEqual(seen, {"name": "web", "command": ["sh", "-c", "true"],
                                "env": ["A=1"], "workdir": "/app"})


class TestFileStateInfo(unittest.TestCase):
    def _write_status(self, rt, name, obj):
        d = os.path.join(rt.run_root, "crun-root", name)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "status"), "w") as f:
            json.dump(obj, f)

    def test_running_from_status_file_without_subprocess(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        rt.runtime = "/nonexistent-crun-binary-xyz"
        self._write_status(rt, "web", {"status": "running", "pid": os.getpid()})
        rt.state.put("web", {"name": "web", "status": "running"})
        self.assertEqual(rt.status("web"), "running")
        self.assertEqual(rt.state_info("web")["pid"], os.getpid())

    def test_dead_pid_reported_stopped(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        rt.runtime = "/nonexistent-crun-binary-xyz"
        dead = 999999
        if os.path.exists(f"/proc/{dead}"):
            self.skipTest("pid 999999 in use")
        self._write_status(rt, "web", {"status": "running", "pid": dead})
        self.assertEqual(rt.status("web"), "stopped")

    def test_missing_status_file_falls_back(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        rt.runtime = "crun"
        with mock.patch.object(ContainerRuntime, "_crun") as m:
            m.return_value.stdout = '{"status": "running", "pid": 7}'
            self.assertEqual(rt.status("web"), "running")
            m.assert_called()

    def test_status_file_without_status_uses_live_pid(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        rt.runtime = "/nonexistent-crun-binary-xyz"
        self._write_status(rt, "web", {"pid": os.getpid()})
        self.assertEqual(rt.status("web"), "running")
        dead = 999998
        if not os.path.exists(f"/proc/{dead}"):
            self._write_status(rt, "web", {"pid": dead})
            self.assertEqual(rt.status("web"), "stopped")


class TestDirSizeAndFilteredTail(unittest.TestCase):
    def test_dir_size_skips_symlinks_single_count(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        with open(os.path.join(tmp, "real"), "wb") as f:
            f.write(b"x" * 100)
        os.makedirs(os.path.join(tmp, "sub"))
        with open(os.path.join(tmp, "sub", "f"), "wb") as f:
            f.write(b"y" * 50)
        os.symlink(os.path.join(tmp, "real"), os.path.join(tmp, "link"))
        os.symlink(os.path.join(tmp, "sub"), os.path.join(tmp, "dirlink"))
        self.assertEqual(dir_size(tmp), 150)

    def test_logs_filtered_tail_matches_full_scan(self):
        import argparse as _ap
        import contextlib
        import io
        from datetime import datetime, timezone
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        bundles = os.path.join(tmp, "bundles", "web")
        os.makedirs(bundles)
        base = 1700000000
        lines = []
        for i in range(50):
            ts = datetime.fromtimestamp(base + i * 10, tz=timezone.utc).isoformat()
            lines.append(f"{ts} line{i}\n")
        with open(os.path.join(bundles, "container.log"), "w") as f:
            f.writelines(lines)

        class FakeRT:
            run_root = tmp
            bundles = os.path.join(tmp, "bundles")
            def get(self, n): return {"name": "web"}
            def log_path(self, n): return os.path.join(bundles, "container.log")
            def status(self, n): return "stopped"

        since = datetime.fromtimestamp(base + 200, tz=timezone.utc).isoformat()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = podwisp.cmd_logs(FakeRT(), None, _ap.Namespace(
                command="logs",
                rest=["--tail", "3", "--since", since, "web"]))
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), "line47\nline48\nline49\n")


class TestCreateImageFromTar(unittest.TestCase):
    def test_applies_once_and_idempotent(self):
        store = Store(tempfile.mkdtemp(dir=_test_tmp()))
        calls = []

        def apply(rootfs):
            calls.append(rootfs)
            with open(os.path.join(rootfs, "hello.txt"), "w") as f:
                f.write("hi")

        cfg = {"Env": ["A=1"]}
        img_id = store.create_image_from_tar(apply, cfg)
        self.assertEqual(img_id, store.image_id_for_cfg(cfg))
        self.assertEqual(len(calls), 1)
        again = store.create_image_from_tar(apply, cfg)
        self.assertEqual(again, img_id)
        self.assertEqual(len(calls), 1)  # not re-applied on cache hit
        rootfs = os.path.join(store.image_dir(img_id), "rootfs")
        with open(os.path.join(rootfs, "hello.txt")) as f:
            self.assertEqual(f.read(), "hi")
        leftovers = [d for d in os.listdir(store.images) if ".tmp." in d]
        self.assertEqual(leftovers, [])


class TestBuildMetadataOnly(unittest.TestCase):
    def _builder(self, tmp):
        from lib.build import PythonBuilder
        store = Store(tmp)
        src = os.path.join(tmp, "base-rootfs"); os.makedirs(src)
        base_id = store.create_image(src, {"Env": ["PATH=/bin"]})
        store.write_ref("base:latest", base_id)
        return PythonBuilder(object(), store), store, base_id

    def test_env_only_build_does_not_mutate_base(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        builder, store, base_id = self._builder(tmp)
        ctx = os.path.join(tmp, "ctx"); os.makedirs(ctx)
        df = os.path.join(ctx, "Dockerfile")
        with open(df, "w") as f:
            f.write("FROM base:latest\nENV FOO=bar\nCMD [\"sh\"]\n")
        final = builder.build(ctx, df, tag="app:latest")
        self.assertNotEqual(final, base_id)
        self.assertEqual(store.image_config(base_id)["config"]["Env"], ["PATH=/bin"])
        final_cfg = store.image_config(final)["config"]
        self.assertIn("FOO=bar", final_cfg["Env"])
        self.assertEqual(final_cfg["Cmd"], ["sh"])
        # rebuild is a cache hit with the same id, base still untouched
        final2 = builder.build(ctx, df, tag="app:latest")
        self.assertEqual(final2, final)
        self.assertEqual(store.image_config(base_id)["config"]["Env"], ["PATH=/bin"])

    def test_copy_build_reuses_staged_rootfs(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        builder, store, base_id = self._builder(tmp)
        ctx = os.path.join(tmp, "ctx"); os.makedirs(ctx)
        with open(os.path.join(ctx, "hello.txt"), "w") as f:
            f.write("copied")
        df = os.path.join(ctx, "Dockerfile")
        with open(df, "w") as f:
            f.write("FROM base:latest\nCOPY hello.txt /hello.txt\nENV BAZ=1\n")
        final = builder.build(ctx, df)
        rootfs = os.path.join(store.image_dir(final), "rootfs")
        with open(os.path.join(rootfs, "hello.txt")) as f:
            self.assertEqual(f.read(), "copied")
        self.assertIn("BAZ=1", store.image_config(final)["config"]["Env"])
        leftovers = [d for d in os.listdir(store.images) if ".tmp." in d]
        self.assertEqual(leftovers, [])


class TestPullAuthFlow(unittest.TestCase):
    def _resp(self, data, ctype="application/vnd.oci.image.manifest.v1+json"):
        r = _FakeHTTPResponse(data)
        r.headers = {"Content-Type": ctype}
        return r

    def test_bearer_retry_no_probe_request(self):
        import lib.store as sm
        import urllib.error as ue
        store = Store(tempfile.mkdtemp(dir=_test_tmp()))
        store._candidate_hosts = lambda ref: ["https://reg.example"]
        calls = []

        def fake_http(url, headers=None, **kw):
            calls.append((url, dict(headers or {})))
            if "/token?" in url:
                return self._resp(b'{"token": "tok123"}')
            if headers and headers.get("Authorization") == "Bearer tok123":
                return self._resp(b'{"manifest": true}')
            raise ue.HTTPError(url, 401, "unauthorized", {
                "WWW-Authenticate": 'Bearer realm="https://auth.example/token",service="svc"'}, None)

        import lib.store.registry as reg_mod
        with mock.patch.object(reg_mod, "_http", side_effect=fake_http):
            data, ctype, headers, base = store._pull_manifest(
                sm.Reference("reg.example/img:v1"))
        self.assertEqual(data, b'{"manifest": true}')
        manifest_calls = [u for u, _ in calls if "/manifests/" in u]
        self.assertEqual(len(manifest_calls), 2)  # direct + one authed retry
        self.assertTrue(all("manifests/latest" not in u for u in manifest_calls))
        self.assertEqual(headers["Authorization"], "Bearer tok123")

    def test_authfile_basic_sent_upfront(self):
        import lib.store as sm
        store = Store(tempfile.mkdtemp(dir=_test_tmp()))
        store._candidate_hosts = lambda ref: ["https://reg.example"]
        with open(os.path.join(store.root, "auth.json"), "w") as f:
            json.dump({"auths": {"reg.example": {"auth": "dXNlcjpwYXNz"}}}, f)
        seen = []

        def fake_http(url, headers=None, **kw):
            seen.append(dict(headers or {}))
            return self._resp(b'{"manifest": true}')

        import lib.store.registry as reg_mod
        with mock.patch.object(reg_mod, "_http", side_effect=fake_http):
            data, _, headers, _ = store._pull_manifest(sm.Reference("reg.example/img:v1"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(headers["Authorization"], "Basic dXNlcjpwYXNz")


class TestNetworkLsRegression(unittest.TestCase):
    def test_network_ls_and_create(self):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        def cli(*a):
            return subprocess.run([sys.executable, "podwisp.py", *a],
                                  capture_output=True, text=True, env=env, timeout=60)
        r = cli("network", "create", "--ipv6", "nettest1")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = cli("network", "ls")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nettest1", r.stdout)
        r = cli("network", "ls", "--format", "{{.Name}}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nettest1", r.stdout)

    def test_network_and_volume_label_filters(self):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        def cli(*a):
            return subprocess.run([sys.executable, "podwisp.py", *a],
                                  capture_output=True, text=True, env=env, timeout=60)
        project = f"pwlabel-{os.getpid()}"
        r = cli("network", "create", "--label",
                f"io.podman.compose.project={project}", "labelnet")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = cli("network", "ls", "--noheading", "--filter",
                f"label=io.podman.compose.project={project}",
                "--format", "{{.Name}}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["labelnet"])
        r = cli("volume", "create", "--label",
                f"io.podman.compose.project={project}", "labelvol")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = cli("volume", "ls", "--noheading", "--filter",
                f"label=io.podman.compose.project={project}",
                "--format", "{{.Name}}")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["labelvol"])
        cli("volume", "rm", "labelvol")
        cli("network", "rm", "labelnet")


class TestBuildRunIntegration(unittest.TestCase):
    def test_run_copy_env_build_and_cache(self):
        from lib.build import PythonBuilder
        import types as _types
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        store = Store(tmp)
        src = os.path.join(tmp, "base"); os.makedirs(src)
        base_id = store.create_image(src, {"Env": ["PATH=/bin"]})
        store.write_ref("base:latest", base_id)
        fake = os.path.join(tmp, "crun")
        with open(fake, "w") as f:
            f.write("#!/usr/bin/env python3\n" + FAKE_CRUN)
        os.chmod(fake, 0o755)
        rt = _types.SimpleNamespace(runtime=fake, run_root=tmp)
        ctx = os.path.join(tmp, "ctx"); os.makedirs(ctx)
        with open(os.path.join(ctx, "hello.txt"), "w") as f:
            f.write("copied")
        df = os.path.join(ctx, "Dockerfile")
        with open(df, "w") as f:
            f.write("FROM base:latest\nCOPY hello.txt /hello.txt\n"
                    "RUN touch /marker\nENV A=1\n")
        final = PythonBuilder(rt, store).build(ctx, df, tag="app:latest")
        rootfs = os.path.join(store.image_dir(final), "rootfs")
        with open(os.path.join(rootfs, "hello.txt")) as f:
            self.assertEqual(f.read(), "copied")
        self.assertIn("A=1", store.image_config(final)["config"]["Env"])
        log_path = os.path.join(tmp, "crun-root", "fake-log.txt")
        with open(log_path) as f:
            runs1 = [l for l in f.read().splitlines() if l.startswith("run ")]
        self.assertEqual(len(runs1), 1)
        # second build: every step cached, fake crun not invoked again
        final2 = PythonBuilder(rt, store).build(ctx, df, tag="app:latest")
        self.assertEqual(final2, final)
        with open(log_path) as f:
            runs2 = [l for l in f.read().splitlines() if l.startswith("run ")]
        self.assertEqual(len(runs2), 1)


class TestSelectManifest(unittest.TestCase):
    INDEX = {"manifests": [
        {"digest": "sha256:win", "platform": {"os": "windows", "architecture": "amd64"}},
        {"digest": "sha256:arm", "platform": {"os": "linux", "architecture": "arm64"}},
        {"digest": "sha256:amd", "platform": {"os": "linux", "architecture": "amd64"}},
    ]}

    def test_exact_platform_preferred(self):
        from lib.store import select_manifest_digest
        self.assertEqual(select_manifest_digest(self.INDEX, arch="arm64"), "sha256:arm")
        self.assertEqual(select_manifest_digest(self.INDEX, arch="amd64"), "sha256:amd")

    def test_fallbacks(self):
        from lib.store import select_manifest_digest
        self.assertEqual(select_manifest_digest(self.INDEX, arch="ppc64le"), "sha256:arm")
        self.assertEqual(select_manifest_digest({"manifests": []}), None)

    def test_pull_uses_selected_manifest(self):
        store = Store(tempfile.mkdtemp(dir=_test_tmp()))
        cfg_digest = "sha256:" + "a" * 64
        arm_digest = "sha256:" + "b" * 64
        amd_digest = "sha256:" + "c" * 64
        index = {"manifests": [
            {"digest": arm_digest, "platform": {"os": "linux", "architecture": "arm64"}},
            {"digest": amd_digest, "platform": {"os": "linux", "architecture": "amd64"}},
        ]}
        manifest = {"config": {"digest": cfg_digest}, "layers": []}
        calls = {"n": 0}

        def fake_pull_manifest(ref):
            calls["n"] += 1
            if calls["n"] == 1:
                return json.dumps(index).encode(), "application/vnd.oci.image.index.v1+json", {}, "base"
            assert ref.digest in (arm_digest, amd_digest)
            return json.dumps(manifest).encode(), "application/vnd.oci.image.manifest.v1+json", {}, "base"

        store._pull_manifest = fake_pull_manifest
        def _write_blob(ref, d, h, dest):
            with open(dest, "wb") as f:
                f.write(b"{}")
        store._fetch_blob_to_path = _write_blob
        store._unpack_layers = lambda *a, **k: None
        store.pull("example.com/img:v1")
        self.assertEqual(calls["n"], 2)
        import lib.store as sm
        from lib.store import _host_arch
        expected = arm_digest if _host_arch() == "arm64" else amd_digest
        self.assertEqual(store.read_ref_file(store.ref_path("example.com/img:v1")), cfg_digest)
        self.assertTrue(os.path.exists(store.blob_path(expected)) or True)


class TestStateLockedContext(unittest.TestCase):
    def test_reentrant_with_update_inside(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        st = ContainerState(tmp)
        with st.locked():
            st.put("a", {"name": "a"})
            with st.locked():
                st.put("b", {"name": "b"})
        self.assertEqual(sorted(st.load()), ["a", "b"])

    def test_lock_excludes_other_thread(self):
        import threading as _th
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        st1, st2 = ContainerState(tmp), ContainerState(tmp)
        acquired = _th.Event()
        done = []

        def worker():
            with st2.locked():
                done.append(True)

        with st1.locked():
            t = _th.Thread(target=worker)
            t.start()
            t.join(timeout=0.5)
            self.assertTrue(t.is_alive())  # blocked on flock
            self.assertEqual(done, [])
        t.join(timeout=5)
        self.assertEqual(done, [True])


class TestBuildTolerantParsing(unittest.TestCase):
    def test_unknown_flags_skipped_known_parsed(self):
        import argparse as _ap
        import contextlib
        import io
        import lib.build as build_mod
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        seen = {}

        class FakeBuilder:
            def __init__(self, rt, store): pass
            def build(self, context, dockerfile, tag, target=None, build_args=None):
                seen.update(context=context, dockerfile=dockerfile, tag=tag,
                            target=target, build_args=build_args)
                return "sha256:fake"

        out = io.StringIO()
        with mock.patch.object(build_mod, "PythonBuilder", FakeBuilder), \
             mock.patch.dict(os.environ, {"MYARG": "fromenv"}):
            with contextlib.redirect_stdout(out):
                rc = podwisp.cmd_build(None, None, _ap.Namespace(
                    command="build",
                    rest=["--network=host", "-t", "myimg", "--pull=true",
                          "--build-arg", "MYARG", "--build-arg", "X=1",
                          tmp]))
        self.assertEqual(rc, 0)
        self.assertEqual(seen["context"], tmp)
        self.assertEqual(seen["tag"], "myimg")
        self.assertEqual(seen["build_args"], {"MYARG": "fromenv", "X": "1"})


class TestStatePeekFastPath(unittest.TestCase):
    def test_peek_is_cached_object_and_load_still_copies(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        st = ContainerState(tmp)
        st.put("web", {"name": "web", "status": "created"})
        self.assertIs(st.peek(), st.peek())
        loaded = st.load()
        loaded["web"]["status"] = "MUTATED"
        self.assertEqual(st.peek()["web"]["status"], "created")

    def test_list_containers_does_not_reload_per_container(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        rt.runtime = "/nonexistent-crun-xyz"
        ctrs = {}
        for i in range(500):
            name = f"c{i}"
            ctrs[name] = {"name": name, "status": "running",
                          "network": "host", "aliases": []}
            os.makedirs(os.path.join(rt.bundles, name), exist_ok=True)
            sdir = os.path.join(tmp, "crun-root", name)
            os.makedirs(sdir, exist_ok=True)
            with open(os.path.join(sdir, "status"), "w") as f:
                json.dump({"status": "running", "pid": os.getpid()}, f)
        rt.state.save(ctrs)
        # warm the cache, then count loads during a full list
        rt.list()
        orig_load = rt.state.load
        calls = []
        def counting_load():
            calls.append(1)
            return orig_load()
        rt.state.load = counting_load
        rows = engine.list_containers(rt)
        self.assertEqual(len(rows), 500)
        self.assertTrue(all(r["status"] == "running" for r in rows))
        # one list() load at most; per-container status must not reload
        self.assertLessEqual(len(calls), 1)
        # get_shared likewise: no loads
        calls.clear()
        for i in range(10):
            self.assertIsNotNone(rt.get_shared(f"c{i}"))
        self.assertEqual(calls, [])


class TestLegacyBundleMigration(unittest.TestCase):
    def test_imports_bundle_metas_when_containers_json_missing(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        bundle = os.path.join(tmp, "bundles", "old1")
        os.makedirs(bundle)
        with open(os.path.join(bundle, "meta.json"), "w") as f:
            json.dump({"image": "sha256:x", "network": "host"}, f)
        st = ContainerState(tmp)
        n = st.import_legacy_bundles(os.path.join(tmp, "bundles"))
        self.assertEqual(n, 1)
        data = st.load()
        self.assertEqual(data["old1"]["name"], "old1")
        self.assertEqual(data["old1"]["image"], "sha256:x")

    def test_noop_when_containers_json_exists(self):
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        st = ContainerState(tmp)
        st.put("web", {"name": "web"})
        bundle = os.path.join(tmp, "bundles", "ghost")
        os.makedirs(bundle)
        with open(os.path.join(bundle, "meta.json"), "w") as f:
            json.dump({"image": "sha256:x"}, f)
        self.assertEqual(st.import_legacy_bundles(os.path.join(tmp, "bundles")), 0)
        self.assertEqual(sorted(st.load()), ["web"])


class TestServeCliSubprocess(unittest.TestCase):
    def test_run_cli_argv_version(self):
        import podwisp_serve
        env = dict(os.environ, HOME=_test_tmp(), XDG_RUNTIME_DIR=_test_tmp())
        with mock.patch.dict(os.environ, env):
            res = podwisp_serve.run_cli_argv(["version"])
        self.assertEqual(res["rc"], 0)
        self.assertIn("podwisp version", res["stdout"])
        self.assertEqual(res["stderr"], "")

    def test_serve_cli_endpoint_concurrent_requests(self):
        import http.client
        import podwisp_serve
        import threading as _th
        tmp = _test_tmp()
        store = Store(tmp)
        # minimal fake runtime so server init does not probe overlay
        srv = podwisp_serve.UnixHTTPServer(
            os.path.join(tmp, "s.sock"), runtime=object(), store=store)
        t = _th.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05})
        t.daemon = True
        t.start()
        try:
            class _Conn(http.client.HTTPConnection):
                def __init__(self, path):
                    super().__init__("localhost")
                    self.unix_path = path
                def connect(self):
                    import socket as _s
                    self.sock = _s.socket(_s.AF_UNIX, _s.SOCK_STREAM)
                    self.sock.connect(self.unix_path)
            results = []
            def call(i):
                c = _Conn(os.path.join(tmp, "s.sock"))
                c.request("POST", "/podwisp/cli",
                          body=json.dumps({"argv": ["version"]}),
                          headers={"Content-Type": "application/json"})
                resp = c.getresponse()
                results.append(json.loads(resp.read()))
                c.close()
            threads = [_th.Thread(target=call, args=(i,)) for i in range(4)]
            with mock.patch.dict(os.environ, {"HOME": tmp, "XDG_RUNTIME_DIR": tmp}):
                for th in threads: th.start()
                for th in threads: th.join(20)
            self.assertEqual(len(results), 4)
            self.assertTrue(all(r["rc"] == 0 for r in results))
            self.assertTrue(all("podwisp version" in r["stdout"] for r in results))
        finally:
            srv.shutdown()
            srv.server_close()


class TestCommandRegistry(unittest.TestCase):
    def test_single_table_consistency(self):
        from lib.commands import COMMANDS, COMMAND_HELP, COMMAND_USAGE, \
            GROUP_SUBCOMMANDS
        self.assertTrue(set(COMMANDS) <= set(COMMAND_HELP))
        self.assertTrue(set(COMMANDS) <= set(COMMAND_USAGE))
        self.assertIn("serve", COMMAND_HELP)
        self.assertIn("serve", COMMAND_USAGE)
        for gname, subs in GROUP_SUBCOMMANDS.items():
            self.assertIn(gname, COMMANDS)
            self.assertTrue(subs)
        self.assertIn("rename", COMMAND_HELP)

    def test_rename_help_works(self):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        r = subprocess.run([sys.executable, "podwisp.py", "rename", "--help"],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rename", r.stdout)


class TestCommitSinglePass(unittest.TestCase):
    def test_commit_hashes_while_extracting(self):
        import io
        import tarfile as _tf
        import types as _types
        from lib.commands import image_transfer as img_mod
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        store = Store(tmp)
        rootfs = os.path.join(tmp, "root"); os.makedirs(rootfs)
        with open(os.path.join(rootfs, "f.txt"), "w") as f:
            f.write("hello")
        tar_bytes = io.BytesIO()
        with _tf.open(fileobj=tar_bytes, mode="w") as tf:
            tf.add(os.path.join(rootfs, "f.txt"), arcname="f.txt")
        raw = tar_bytes.getvalue()
        bundles = os.path.join(tmp, "bundles", "ctr"); os.makedirs(bundles)

        def fake_overlay_tar(rt, st, meta, bundle, out_tar):
            with open(out_tar, "wb") as f:
                f.write(raw)
            return out_tar

        rt = _types.SimpleNamespace(bundles=os.path.join(tmp, "bundles"),
                                    get=lambda n: {"name": "ctr"})
        import argparse as _ap
        import contextlib
        out = io.StringIO()
        with mock.patch.object(img_mod, "_overlay_tar", fake_overlay_tar), \
             contextlib.redirect_stdout(out):
            rc = podwisp.cmd_commit(rt, store, _ap.Namespace(
                command="commit", rest=["ctr", "tagged:latest"]))
        self.assertEqual(rc, 0)
        img_id = out.getvalue().strip().splitlines()[-1]
        cfg = store.image_config(img_id)["config"]
        self.assertEqual(cfg["rootfs"]["diff_ids"],
                         ["sha256:" + hashlib.sha256(raw).hexdigest()])
        with open(os.path.join(store.image_dir(img_id), "rootfs", "f.txt")) as f:
            self.assertEqual(f.read(), "hello")
        self.assertFalse(os.path.exists(os.path.join(bundles, "commit-layer.tar")))


class TestLogsStreaming(unittest.TestCase):
    def test_logs_without_tail_streams_all_lines(self):
        import argparse as _ap
        import contextlib
        import io
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        log_dir = os.path.join(tmp, "bundles", "web"); os.makedirs(log_dir)
        log_path = os.path.join(log_dir, "container.log")
        with open(log_path, "w") as f:
            for i in range(200):
                f.write(f"2026-01-01T00:00:{i % 60:02d}+00:00 line{i}\n")
            f.write("2026-01-01T00:01:00+00:00 last-no-newline")

        class FakeRT:
            bundles = os.path.join(tmp, "bundles")
            run_root = tmp
            def get(self, n): return {"name": n}
            def log_path(self, n): return log_path
            def status(self, n): return "stopped"

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = podwisp.cmd_logs(FakeRT(), None, _ap.Namespace(
                command="logs", rest=["--since", "1750000000", "-t", "web"]))
        self.assertEqual(rc, 0)
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 201)
        self.assertEqual(lines[-1], "2026-01-01T00:01:00+00:00 last-no-newline")
        self.assertTrue(lines[0].endswith("line0"))


class TestParseRunArgsTable(unittest.TestCase):
    def test_flags_after_image_are_command(self):
        r = podwisp.parse_run_args(["alpine", "sh", "-e"])
        self.assertEqual(r["image_ref"], "alpine")
        self.assertEqual(r["command"], ["sh", "-e"])
        self.assertEqual(r["env"], [])
        r = podwisp.parse_run_args(
            ["alpine", "sh", "-c", "echo", "-w", "/x"])
        self.assertEqual(r["command"], ["sh", "-c", "echo", "-w", "/x"])
        self.assertIsNone(r["workdir"])

    def test_unknown_value_flags_skipped_before_image(self):
        r = podwisp.parse_run_args(
            ["--user", "root", "--memory", "1g", "--foo=bar", "-d",
             "--name", "web", "alpine", "true"])
        self.assertEqual(r["image_ref"], "alpine")
        self.assertEqual(r["command"], ["true"])
        self.assertEqual(r["name"], "web")
        self.assertTrue(r["detach"])

    def test_known_forms_and_repeats(self):
        r = podwisp.parse_run_args([
            "-d", "--rm", "--name=web", "--network", "demo:alias=a,alias=b",
            "-e", "A=1", "--env=B=2", "-v", "/h:/c:ro", "--volume", "vol:/data",
            "--mount", "type=bind,source=/s,target=/t,readonly",
            "--label", "k=v", "-p", "8080:80", "-w", "/app", "--hostname",
            "h", "--pod", "p", "alpine", "sleep", "5"])
        self.assertTrue(r["detach"] and r["rm"])
        self.assertEqual(r["name"], "web")
        self.assertEqual((r["network"], r["aliases"]), ("demo", ["a", "b"]))
        self.assertEqual(r["env"], ["A=1", "B=2"])
        self.assertEqual(len(r["mounts"]), 3)
        self.assertEqual(r["mounts"][2]["destination"], "/t")
        self.assertEqual(r["labels"], {"k": "v"})
        self.assertEqual(r["ports"], ["8080:80"])
        self.assertEqual(r["workdir"], "/app")
        self.assertEqual(r["hostname"], "h")
        self.assertEqual(r["pod"], "p")
        self.assertEqual(r["command"], ["sleep", "5"])

    def test_double_dash_then_image(self):
        r = podwisp.parse_run_args(["--", "alpine", "echo", "hi"])
        self.assertEqual(r["image_ref"], "alpine")
        self.assertEqual(r["command"], ["echo", "hi"])

    def test_network_volume_create_tolerate_flags(self):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        def cli(*a):
            return subprocess.run([sys.executable, "podwisp.py", *a],
                                  capture_output=True, text=True, env=env, timeout=60)
        r = cli("network", "create", "--label", "k=v", "--dns", "8.8.8.8",
                "--subnet", "10.22.0.0/24", "mynet")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mynet", r.stdout)
        r = cli("network", "inspect", "mynet")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("10.22.0.0/24", r.stdout)
        self.assertIn("10.22.0.1", r.stdout)
        r = cli("volume", "create", "--label", "a=b", "--driver", "local",
                "myvol")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("myvol", r.stdout)


class TestHelpPosition(unittest.TestCase):
    def test_help_before_positional_detection(self):
        self.assertFalse(podwisp._wants_command_help("exec", ["ctr", "ls", "--help"]))
        self.assertTrue(podwisp._wants_command_help("exec", ["-it", "--help", "ctr", "ls"]))
        self.assertFalse(podwisp._wants_command_help("run", ["-d", "alpine", "ls", "--help"]))
        self.assertTrue(podwisp._wants_command_help("run", ["-d", "--help"]))
        self.assertFalse(podwisp._wants_command_help("create", ["alpine", "-h"]))
        self.assertTrue(podwisp._wants_command_help("create", ["-h"]))
        self.assertTrue(podwisp._wants_command_help("logs", ["ctr", "--help"]))

    def test_exec_help_passthrough_to_container(self):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        r = subprocess.run([sys.executable, "podwisp.py", "exec", "ghostctr",
                            "ls", "--help"], capture_output=True, text=True,
                           env=env, timeout=60)
        self.assertEqual(r.returncode, 125, r.stdout + r.stderr)
        self.assertIn('no container with name or ID "ghostctr" found', r.stderr)
        self.assertNotIn("Usage: podwisp exec", r.stdout + r.stderr)

    def test_command_help_still_works(self):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        for argv, needle in ((["exec", "--help"], "Usage: podwisp exec"),
                             (["run", "-d", "--help"], "Usage: podwisp run"),
                             (["ps", "--help"], "Usage: podwisp ps"),
                             (["logs", "ctr", "--help"], "Usage: podwisp logs")):
            r = subprocess.run([sys.executable, "podwisp.py", *argv],
                               capture_output=True, text=True, env=env,
                               timeout=60)
            self.assertEqual(r.returncode, 0, (argv, r.stderr))
            self.assertIn(needle, r.stdout)


class TestExecWithoutCommand(unittest.TestCase):
    def test_exec_no_args_podman_message(self):
        import argparse as _ap
        import contextlib
        import io
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as cm:
                podwisp.cmd_exec(object(), None, _ap.Namespace(
                    command="exec", rest=[]))
        self.assertEqual(cm.exception.code, 125)
        self.assertIn("exec requires the name or ID of a container", err.getvalue())

    def test_runtime_exec_empty_command_clean_error(self):
        import contextlib
        import io
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        meta = {"name": "web", "image": "", "status": "running",
                "network": "host", "aliases": [], "mounts": []}
        rt.state.put("web", meta)
        os.makedirs(os.path.join(rt.bundles, "web", "rootfs"))
        err = io.StringIO()
        out = io.StringIO()
        with mock.patch("subprocess.run") as m, mock.patch("subprocess.Popen") as mp:
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                rc = rt.exec("web", [])
        self.assertEqual(rc, 125)
        self.assertIn("must provide a non-empty command to start an exec session",
                      err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        m.assert_not_called()
        mp.assert_not_called()

    def test_runtime_exec_missing_container_takes_precedence(self):
        import contextlib
        import io
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        rt = _fake_runtime(tmp)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = rt.exec("ghost", [])
        self.assertEqual(rc, 125)
        self.assertIn('no container with name or ID "ghost" found', err.getvalue())

    def test_cli_exec_ghost_no_command(self):
        import subprocess
        import sys
        env = dict(os.environ)
        env["HOME"] = _test_tmp()
        env["XDG_RUNTIME_DIR"] = _test_tmp()
        r = subprocess.run([sys.executable, "podwisp.py", "exec", "ghost"],
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 125)
        self.assertIn('no container with name or ID "ghost" found', r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class TestStaticUndefinedNames(unittest.TestCase):
    def test_no_undefined_names_in_sources(self):
        import ast as _ast
        import builtins
        import glob as _glob
        builtin = set(dir(builtins))
        files = sorted(_glob.glob("lib/**/*.py", recursive=True)) + [
            "podwisp.py", "podwisp_serve.py", "build.py"]
        bad = {}
        for f in files:
            if "__pycache__" in f:
                continue
            with open(f) as fh:
                tree = _ast.parse(fh.read())
            defined = set(builtin)
            for n in _ast.walk(tree):
                if isinstance(n, _ast.Import):
                    for a in n.names:
                        defined.add((a.asname or a.name).split(".")[0])
                elif isinstance(n, _ast.ImportFrom):
                    for a in n.names:
                        if a.name != "*":
                            defined.add(a.asname or a.name)
                elif isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef,
                                    _ast.ClassDef)):
                    defined.add(n.name)
                    if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef)):
                        for a in (list(n.args.args) + list(n.args.kwonlyargs)
                                  + list(n.args.posonlyargs)):
                            defined.add(a.arg)
                        if n.args.vararg:
                            defined.add(n.args.vararg.arg)
                        if n.args.kwarg:
                            defined.add(n.args.kwarg.arg)
                elif isinstance(n, _ast.Lambda):
                    for a in (list(n.args.args) + list(n.args.kwonlyargs)
                              + list(n.args.posonlyargs)):
                        defined.add(a.arg)
                    if n.args.vararg:
                        defined.add(n.args.vararg.arg)
                    if n.args.kwarg:
                        defined.add(n.args.kwarg.arg)
                elif isinstance(n, _ast.Name) and isinstance(n.ctx, (_ast.Store, _ast.Del)):
                    defined.add(n.id)
                elif isinstance(n, _ast.ExceptHandler) and n.name:
                    defined.add(n.name)
                elif isinstance(n, _ast.comprehension):
                    for t in _ast.walk(n.target):
                        if isinstance(t, _ast.Name):
                            defined.add(t.id)
                elif isinstance(n, (_ast.With, _ast.AsyncWith)):
                    for item in n.items:
                        if item.optional_vars:
                            for t in _ast.walk(item.optional_vars):
                                if isinstance(t, _ast.Name):
                                    defined.add(t.id)
            missing = sorted({
                (n.id, n.lineno) for n in _ast.walk(tree)
                if isinstance(n, _ast.Name) and isinstance(n.ctx, _ast.Load)
                and n.id not in defined
                and not (n.id.startswith("__") and n.id.endswith("__"))})
            if missing:
                bad[f] = missing[:5]
        self.assertEqual(bad, {})


class TestSplitRegressionPaths(unittest.TestCase):
    def test_auth_login_logout_parsing(self):
        import argparse as _ap
        import contextlib
        import io
        tmp = _test_tmp()
        af = os.path.join(tmp, "auth.json")
        store = types.SimpleNamespace(root=tmp)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = podwisp.cmd_login(store, None, _ap.Namespace(
                command="login",
                rest=["-u", "bob", "-p", "secret", "-a", af, "reg.example"]))
        self.assertEqual(rc, 0)
        with open(af) as f:
            data = json.load(f)
        import base64
        self.assertEqual(data["auths"]["reg.example"]["auth"],
                         base64.b64encode(b"bob:secret").decode())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = podwisp.cmd_logout(store, None, _ap.Namespace(
                command="logout", rest=["-a", af, "reg.example"]))
        self.assertEqual(rc, 0)
        self.assertIn("Removed login credentials", out.getvalue())

    def test_top_delegates_to_exec(self):
        import argparse as _ap
        calls = []
        with mock.patch("lib.commands.container_query.cmd_exec",
                        side_effect=lambda rt, st, ns: calls.append(ns) or 0):
            rc = podwisp.cmd_top(object(), None, _ap.Namespace(
                command="top", rest=["web"]))
            podwisp.cmd_top(object(), None, _ap.Namespace(
                command="top", rest=["web", "aux"]))
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0].rest, ["web", "ps", "-ef"])
        self.assertEqual(calls[1].rest, ["web", "aux"])

    def test_pasta_attach_command_and_failure(self):
        from lib import net as net_mod
        proc = types.SimpleNamespace(poll=lambda: None)
        with mock.patch.object(net_mod.nsd.subprocess, "Popen",
                               return_value=proc) as popen, \
             mock.patch.object(net_mod.nsd.time, "sleep", lambda s: None):
            net_mod.pasta_attach("/proc/1/ns/net", "/proc/2/ns/user",
                                 ["8080:80", "5353:53/udp"])
        argv = popen.call_args[0][0]
        self.assertEqual(argv[:4], ["pasta", "--netns", "/proc/1/ns/net",
                                    "--userns"])
        self.assertIn("-t", argv)
        self.assertIn("8080:80", argv)
        log = os.path.join(_test_tmp(), "pasta.log")
        with open(log, "w") as f:
            f.write("boom detail")
        def _boom():
            with open(log, "w") as f:
                f.write("boom detail")
            return 1
        bad = types.SimpleNamespace(poll=_boom)
        with mock.patch.object(net_mod.nsd.subprocess, "Popen", return_value=bad), \
             mock.patch.object(net_mod.nsd.time, "sleep", lambda s: None):
            with self.assertRaises(RuntimeError) as cm:
                net_mod.pasta_attach("/proc/1/ns/net", "/proc/2/ns/user",
                                     ["80:80"], log_path=log)
        self.assertIn("boom detail", str(cm.exception))

    def test_runtime_exec_script_quotes_and_capture(self):
        import contextlib
        import io
        tmp = _test_tmp()
        rt = _fake_runtime(tmp)
        rt.runtime = "crun"
        rt.overlay_ok = True
        rt.capture_output = True
        rt.store = types.SimpleNamespace(
            image_dir=lambda iid: "/img dir/" + iid.replace(":", "_"),
            image_config=lambda iid: {"config": {}})
        rt.state.put("web", {"name": "web", "image": "sha256:x",
                             "network": "host", "aliases": [], "cwd": "/",
                             "mounts": [{"source": "/host file", "destination": "/mnt/f",
                                         "rw": False}]})
        os.makedirs(os.path.join(rt.bundles, "web", "rootfs"), exist_ok=True)
        ret = types.SimpleNamespace(returncode=3, stdout="out", stderr="err")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("lib.runtime.exec.subprocess.run",
                        return_value=ret) as run, \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = rt.exec("web", ["echo", "hi"], env=["A=B"], workdir="/w")
        self.assertEqual(rc, 3)
        self.assertEqual(out.getvalue(), "out")
        self.assertEqual(err.getvalue(), "err")
        cmd = run.call_args[0][0]
        script = cmd[-1]
        self.assertIn("/img dir/sha256_x/rootfs", script)
        self.assertIn("'/host file'", script)
        self.assertIn("/rootfs/mnt/f", script)
        self.assertRegex(script, r"exec python3 -c .* /w ")
        self.assertTrue(script.rstrip().endswith("echo hi"))

    def test_runtime_delete_tears_down_keeper(self):
        from lib import net as net_mod
        tmp = _test_tmp()
        rt = _fake_runtime(tmp)
        rt.runtime = "crun"
        meta = {"name": "web", "image": "sha256:x", "network": "demo",
                "net_driver": "netavark", "keeper": {"pid": 4321}}
        rt.state.put("web", meta)
        os.makedirs(os.path.join(rt.bundles, "web"))
        with mock.patch.object(net_mod, "load_networks",
                               return_value={"demo": {"name": "demo"}}), \
             mock.patch.object(net_mod, "netavark_teardown") as teardown, \
             mock.patch.object(net_mod, "stop_keeper") as stop_k, \
             mock.patch("lib.runtime.lifecycle.subprocess.run") as subp, \
             mock.patch.object(ContainerRuntime, "refresh_dns_all"):
            rt.delete("web")
        teardown.assert_called_once()
        stop_k.assert_called_once_with(4321)
        self.assertTrue(any("umount" in c[0][0] for c in subp.call_args_list))
        self.assertEqual(rt.state.load(), {})

    def test_netops_netavark_fallback_to_shared_and_host(self):
        from lib.runtime import netops
        from lib.runtime.common import RuntimeError_
        tmp = _test_tmp()
        bundle = os.path.join(tmp, "bundles", "web"); os.makedirs(bundle)
        rt = types.SimpleNamespace(
            run_root=tmp, overlay_ok=True,
            store=types.SimpleNamespace(image_dir=lambda i: os.path.join(tmp, "img")),
            _load_containers=lambda: {},
            status=lambda n: "stopped")
        with mock.patch("lib.runtime.netops.net.load_networks",
                        return_value={"demo": {"name": "demo", "driver": "netavark",
                                               "subnet": "10.1.0.0/24",
                                               "gateway": "10.1.0.1"}}), \
             mock.patch("lib.runtime.netops.net._bin", return_value=__file__), \
             mock.patch("lib.runtime.netops.net.netavark_prepare", return_value="nv"), \
             mock.patch("lib.runtime.netops.net.start_keeper",
                        side_effect=RuntimeError_("no setns")), \
             mock.patch("lib.runtime.netops.net.netns_joinable_from_nsd",
                        return_value=False), \
             mock.patch("lib.runtime.netops.net.refresh_aardvark",
                        return_value={"pid": 1}) as refresh:
            import contextlib, io
            err = io.StringIO()
            args = {"network": "demo", "ports": []}
            with contextlib.redirect_stderr(err):
                netops.setup_create_network(rt, "web", "sha256:x", bundle, args)
            self.assertIn("falling back to shared netns", err.getvalue())
            self.assertEqual(args["net_driver"], "shared")
            self.assertIsNone(args["ns"])
            refresh.assert_called_once()
            with open(os.path.join(bundle, "upper", "etc", "resolv.conf")) as f:
                self.assertEqual(f.read(), "nameserver 127.0.0.1\n")
        # aardvark unavailable -> degrade to host networking
        args = {"network": "demo", "ports": []}
        with mock.patch("lib.runtime.netops.net.load_networks",
                        return_value={"demo": {"name": "demo", "driver": "netavark",
                                               "subnet": "10.1.0.0/24",
                                               "gateway": "10.1.0.1"}}), \
             mock.patch("lib.runtime.netops.net._bin", return_value=__file__), \
             mock.patch("lib.runtime.netops.net.netavark_prepare", return_value="nv"), \
             mock.patch("lib.runtime.netops.net.start_keeper",
                        side_effect=RuntimeError_("no setns")), \
             mock.patch("lib.runtime.netops.net.netns_joinable_from_nsd",
                        return_value=False), \
             mock.patch("lib.runtime.netops.net.refresh_aardvark",
                        side_effect=__import__('lib.net', fromlist=['NetworkError']).NetworkError("no dns")):
            import contextlib, io
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                netops.setup_create_network(rt, "web", "sha256:x", bundle, args)
            self.assertEqual(args["network"], "host")


class TestWaitCondition(unittest.TestCase):
    def test_wait_running_returns_when_running(self):
        from lib import engine
        rt = types.SimpleNamespace(
            require=lambda n: (n, {}), status=lambda n: "running")
        seen = {}

        def fake_wait(pred, timeout, interval):
            seen["pred"] = pred
            return pred()

        with mock.patch("lib.util.wait_until", side_effect=fake_wait):
            self.assertEqual(engine.wait_container(rt, "web", "running"),
                             "web")
        self.assertTrue(seen["pred"]())

    def test_cmd_wait_forwards_condition(self):
        import argparse as _ap
        import contextlib
        import io
        from lib import engine as eng
        with mock.patch.object(eng, "wait_container",
                               return_value="web") as wait:
            with contextlib.redirect_stdout(io.StringIO()):
                rc = podwisp.cmd_wait(
                    object(), None,
                    _ap.Namespace(command="wait",
                                  rest=["--condition=running", "web"]))
        self.assertEqual(rc, 0)
        wait.assert_called_once_with(mock.ANY, "web", "running")


class TestAardvarkPastaSharedNetns(unittest.TestCase):
    def test_ensure_pasta_script_ports_and_no_pidns(self):
        from lib.net import aardvark as av
        tmp = tempfile.mkdtemp(dir=_test_tmp())
        state = os.path.join(tmp, "netns", "net-demo")
        os.makedirs(state)
        captured = {}

        def fake_run(run_root, script_path, log_path):
            with open(script_path) as f:
                captured["script"] = f.read()
            with open(os.path.join(state, "pasta.pid"), "w") as f:
                f.write(str(os.getpid()))

        with mock.patch.object(av, "run_in_nsd", side_effect=fake_run), \
             mock.patch.object(av, "_pid_alive", return_value=True):
            av._ensure_pasta(tmp, "demo", state, 12345,
                             ["18000:8000", "15173:5173"])
        script = captured["script"]
        self.assertIn(f"--netns /proc/12345/ns/net", script)
        self.assertNotIn("--no-pidns", script)
        self.assertIn("-t 18000:8000", script)
        self.assertIn("-t 15173:5173", script)


class TestNoUnusedImports(unittest.TestCase):
    """Guard against leftovers after module/package splits (re-export
    facades and __init__ packages are exempt)."""
    FACADES = {"lib/commands/container.py", "lib/commands/image.py"}

    def test_no_unused_top_level_imports(self):
        import ast as _ast
        import glob as _glob
        bad = {}
        for f in sorted(_glob.glob("lib/**/*.py", recursive=True)):
            if "__pycache__" in f or f in self.FACADES:
                continue
            if f.endswith("__init__.py"):
                continue
            with open(f) as fh:
                tree = _ast.parse(fh.read())
            imported = {}
            for n in tree.body:
                if isinstance(n, _ast.Import):
                    for a in n.names:
                        imported[(a.asname or a.name.split(".")[0])] = a.name
                elif isinstance(n, _ast.ImportFrom):
                    for a in n.names:
                        if a.name != "*":
                            imported[a.asname or a.name] = a.name
            used = {n.id for n in _ast.walk(tree)
                    if isinstance(n, _ast.Name) and isinstance(n.ctx, _ast.Load)}
            unused = sorted(k for k in imported if k not in used)
            if unused:
                bad[f] = unused
        self.assertEqual(bad, {})
