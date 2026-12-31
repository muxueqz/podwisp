#!/usr/bin/env python3
"""podwisp service layer: Docker Engine API compatible subset over a unix socket.

Design:
- No resident process: started on demand via systemd socket activation
  (podwisp.socket); exits naturally once the last connection closes and no
  container runtime processes remain.
- Shares the same ContainerRuntime/Store core as the CLI, keeping a single
  source of truth.
- Path prefix /v1.41 (docker CLI sends a version prefix); unprefixed paths
  are also accepted.
"""

import json
import os
import re
import socket
import subprocess
import sys
import platform
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class UnixHTTPServer(ThreadingHTTPServer):
    """AF_UNIX HTTP server, not shipped with http.server.

    Carries its own runtime/store/lock so several servers (or tests) can
    coexist in one process without class-level shared state."""
    address_family = socket.AF_UNIX
    daemon_threads = True

    def __init__(self, address, runtime, store):
        self.runtime = runtime
        self.store = store
        self.lock = threading.Lock()  # serializes mutating routes + /podwisp/cli
        super().__init__(address, ApiHandler)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import engine  # noqa: E402
from podwisp import VERSION  # noqa: E402
from lib.runtime import ContainerRuntime, NoSuchContainerError, RuntimeError_  # noqa: E402
from lib.store import RegistryError, Store  # noqa: E402

API_VERSION = "1.41"


def _strip_version(path: str) -> str:
    return re.sub(r"^/v[0-9.]+", "", path)


def _cli_entry() -> str:
    """Path to run the podwisp CLI as a child process (works for source
    checkouts, pip installs and the zipapp)."""
    import podwisp
    f = getattr(podwisp, "__file__", None)
    if f and os.path.isfile(f):
        return f
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and os.path.isfile(argv0):
        return os.path.abspath(argv0)
    return f or "podwisp"


def run_cli_argv(argv: list) -> dict:
    """Execute one CLI command in a child process and return
    {rc, stdout, stderr}. Child-process isolation replaces the old
    in-process sys.stdout redirect + process-wide lock: output capture is
    per request (no global state), read-only remote commands run
    concurrently, and subprocess-spawned output inside commands is
    captured correctly too."""
    try:
        ret = subprocess.run(
            [sys.executable, _cli_entry(), *argv],
            capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return {"rc": ret.returncode, "stdout": ret.stdout, "stderr": ret.stderr}
    except Exception as e:  # pragma: no cover - entry missing etc.
        return {"rc": 1, "stdout": "", "stderr": f"internal error: {e}"}


class ApiHandler(BaseHTTPRequestHandler):
    @property
    def runtime(self):
        return self.server.runtime

    @property
    def store(self):
        return self.server.store

    def runtime_lock(self):
        return self.server.lock

    # ---------- Basics ----------

    def log_message(self, fmt, *a):  # silence access log
        pass

    def _json(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _no_content(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _ping_route(self):
        self._json(200, {"OK": "OK"})

    def _version_route(self):
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(
            platform.machine(), platform.machine())
        self._json(200, {
            "Version": VERSION,
            "ApiVersion": API_VERSION,
            "Os": "linux", "Arch": arch,
        })

    def _cli_route(self):
        """Generic CLI remote-exec endpoint: {argv:[...]} -> {rc, stdout, stderr}.

        Each request runs in its own child process (see run_cli_argv), so
        no process-wide lock is needed: concurrent requests (including a
        long `logs -f`) do not block each other; state writes are already
        serialized by ContainerState's flock.
        """
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        argv = body.get("argv", [])
        if not argv or argv[0] == "serve":
            self._json(400, {"message": "serve cannot run remotely"})
            return
        self._json(200, run_cli_argv(argv))

    def _route(self):
        path = _strip_version(self.path.split("?")[0])
        for method, rx, handler in self.ROUTES:
            m = rx.match(path)
            if m and method == self.command:
                getattr(self, handler)(*m.groups())
                return
        self._json(404, {"message": f"not implemented: {method} {path}"})

    # Route table: (HTTP method, path regex, handler); regex groups are passed
    # as arguments
    ROUTES = [
        ("GET", re.compile(r"^/_ping$"), "_ping_route"),
        ("GET", re.compile(r"^/version$"), "_version_route"),
        ("GET", re.compile(r"^/containers/json$"), "_containers_list"),
        ("GET", re.compile(r"^/containers/([^/]+)/json$"), "_container_inspect"),
        ("POST", re.compile(r"^/containers/([^/]+)/(start|stop|kill)$"),
         "_container_lifecycle"),
        ("DELETE", re.compile(r"^/containers/([^/]+)$"), "_container_rm"),
        ("GET", re.compile(r"^/images/json$"), "_images_list"),
        ("POST", re.compile(r"^/podwisp/cli$"), "_cli_route"),
    ]

    do_GET = _route
    do_POST = _route
    do_DELETE = _route

    # ---------- handlers ----------

    def _containers_list(self):
        out = []
        for e in engine.list_containers(self.runtime):
            meta = e["meta"]
            out.append({
                "Id": e["id"], "Names": [f"/{e['name']}"],
                "Image": meta.get("image_ref") or meta.get("image"),
                "State": e["status"], "Status": e["status"],
                "Created": int(meta.get("created_at") or 0),
                "Labels": meta.get("labels") or {},
            })
        self._json(200, out)

    def _container_inspect(self, name):
        obj = engine.inspect_container(self.runtime, self.store, name)
        if obj is None:
            self._json(404, {"message": f"no such container: {name}"})
            return
        self._json(200, obj)

    def _container_lifecycle(self, name, action):
        with self.runtime_lock():
            try:
                if action == "start":
                    engine.start_container(self.runtime, name)
                elif action == "stop":
                    engine.stop_container(self.runtime, name)
                elif action == "kill":
                    engine.stop_container(self.runtime, name, signal="KILL")
                self._no_content()
            except NoSuchContainerError as e:
                self._json(404, {"message": str(e)})
            except RuntimeError_ as e:
                self._json(500, {"message": str(e)})

    def _container_rm(self, name):
        with self.runtime_lock():
            try:
                engine.remove_container(self.runtime, name, force=True)
                self._no_content()
            except NoSuchContainerError as e:
                self._json(404, {"message": str(e)})
            except RuntimeError_ as e:
                self._json(500, {"message": str(e)})

    def _images_list(self):
        out = [{"RepoTags": [e["ref"]], "Id": e["image_id"]}
               for e in self.store.list_refs_detailed()]
        self._json(200, out)


def serve(socket_path: str, cfg: dict):
    store = Store(cfg["store_root"])
    runtime = ContainerRuntime(cfg["runtime"], cfg["run_root"], store)
    if os.path.exists(socket_path):
        os.remove(socket_path)
    httpd = UnixHTTPServer(socket_path, runtime, store)
    try:
        os.chmod(socket_path, 0o700)  # owner-only access (≈docker.sock threat model)
        print(f"podwisp serve: listening on {socket_path}", flush=True)
        httpd.serve_forever()
    finally:
        httpd.server_close()
        try:
            os.unlink(socket_path)
        except OSError:
            pass
