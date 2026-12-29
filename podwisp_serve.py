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

import argparse
import json
import os
import re
import socket
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class UnixHTTPServer(HTTPServer):
    """AF_UNIX HTTP server, not shipped with http.server."""
    address_family = socket.AF_UNIX

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.runtime import ContainerRuntime, RuntimeError_  # noqa: E402
from lib.store import RegistryError, Store  # noqa: E402

API_VERSION = "1.41"


def _strip_version(path: str) -> str:
    return re.sub(r"^/v[0-9.]+", "", path)


class ApiHandler(BaseHTTPRequestHandler):
    runtime = None   # injected by serve()
    store = None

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
        self._json(200, {
            "Version": "0.1.0",
            "ApiVersion": API_VERSION,
            "Os": "linux", "Arch": "amd64",
        })

    def _container_lifecycle(self, name, action):
        try:
            if action == "start":
                self.runtime.start(name)
            elif action == "stop":
                self.runtime.stop(name, "TERM")
            elif action == "kill":
                self.runtime.stop(name, "KILL")
            self._no_content()
        except RuntimeError_ as e:
            self._json(500, {"message": str(e)})

    def _cli_route(self):
        """Generic CLI remote-exec endpoint: {argv:[...]} -> {rc, stdout, stderr}.

        Reuses podwisp.py's command dispatch, redirecting stdout/stderr and
        catching SystemExit (die() exiting in a thread would kill the serve
        process).
        """
        import io
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        argv = body.get("argv", [])
        if not argv or argv[0] == "serve":
            self._json(400, {"message": "serve cannot run remotely"})
            return
        out, err = io.StringIO(), io.StringIO()
        old = sys.stdout, sys.stderr
        sys.stdout, sys.stderr = out, err
        err_out = ""
        rc = 1
        try:
            import podwisp
            podwisp.CAPTURE = True  # runtime.exec captures child output
            ns = argparse.Namespace(version=False,
                                    command=argv[0], rest=argv[1:])
            rc = podwisp.run_handler(ns)
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else 0
        except Exception as e:
            rc, err_out = 1, f"internal error: {e}"
        finally:
            sys.stdout, sys.stderr = old
        self._json(200, {"rc": rc, "stdout": out.getvalue(),
                         "stderr": err_out or err.getvalue()})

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
        for name, meta in self.runtime.list().items():
            status = self.runtime.status(name) if meta["status"] == "running" \
                else meta["status"]
            out.append({
                "Id": name, "Names": [f"/{name}"],
                "Image": meta.get("image_ref") or meta["image"],
                "State": status, "Status": status,
            })
        self._json(200, out)

    def _container_inspect(self, name):
        meta = self.runtime.get(name)
        if not meta:
            self._json(404, {"message": f"no such container: {name}"})
            return
        status = self.runtime.status(name)
        self._json(200, {
            "Id": name, "Name": f"/{name}",
            "State": {"Status": status, "Running": status == "running"},
            "Image": meta.get("image_ref"),
            "Config": {"Image": meta.get("image_ref")},
        })

    def _container_lifecycle(self, name, action):
        try:
            if action == "start":
                self.runtime.start(name)
            elif action == "stop":
                self.runtime.stop(name, "TERM")
            elif action == "kill":
                self.runtime.stop(name, "KILL")
            self._no_content()
        except RuntimeError_ as e:
            self._json(500, {"message": str(e)})

    def _container_rm(self, name):
        try:
            self.runtime.stop(name, "TERM")
            self.runtime.delete(name)
            self._no_content()
        except RuntimeError_ as e:
            self._json(500, {"message": str(e)})

    def _images_list(self):
        out = []
        refs_dir = self.store.refs
        for fn in sorted(os.listdir(refs_dir)):
            with open(os.path.join(refs_dir, fn)) as f:
                img_id = f.read().strip()
            out.append({"RepoTags": [fn.replace("_", "/")], "Id": img_id})
        self._json(200, out)


def serve(socket_path: str, cfg: dict):
    store = Store(cfg["store_root"])
    ApiHandler.runtime = ContainerRuntime(cfg["runtime"], cfg["run_root"], store)
    ApiHandler.store = store

    if os.path.exists(socket_path):
        os.remove(socket_path)
    httpd = UnixHTTPServer(socket_path, ApiHandler)
    os.chmod(socket_path, 0o700)  # owner-only access (≈docker.sock threat model)
    print(f"podwisp serve: listening on {socket_path}", flush=True)
    httpd.serve_forever()
