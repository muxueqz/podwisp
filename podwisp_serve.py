#!/usr/bin/env python3
"""podwisp 服务层：unix socket 上的 Docker Engine API 兼容子集。

设计：
- 无常驻进程：配合 systemd socket activation（podwisp.socket）按需拉起，
  最后一个连接关闭、无容器运行时进程自然退出。
- 与 CLI 共用同一套 ContainerRuntime/Store 内核，避免两套逻辑漂移。
- 路径前缀 /v1.41（docker CLI 会带版本前缀），同时接受无前缀路径。
"""

import argparse
import json
import os
import re
import socket
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

class UnixHTTPServer(HTTPServer):
    """http.server 未内置的 AF_UNIX HTTP 服务器。"""
    address_family = socket.AF_UNIX

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.runtime import ContainerRuntime, RuntimeError_  # noqa: E402
from lib.store import RegistryError, Store  # noqa: E402

API_VERSION = "1.41"


def _strip_version(path: str) -> str:
    return re.sub(r"^/v[0-9.]+", "", path)


class ApiHandler(BaseHTTPRequestHandler):
    runtime = None   # 由 serve() 注入
    store = None

    # ---------- 基础 ----------

    def log_message(self, fmt, *a):  # 静默访问日志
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
        """通用 CLI 远程执行端点：{argv:[...]} -> {rc, stdout, stderr}。

        复用 podwisp.py 的命令表分发，重定向 stdout/stderr 并捕获
        SystemExit（die() 在线程中退出会杀死 serve 进程）。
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
            podwisp.CAPTURE = True  # runtime.exec 捕获子进程输出回传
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

    # 路由表：(HTTP 方法, 路径正则, 处理函数)；正则分组作为参数传入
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
    os.chmod(socket_path, 0o700)  # 仅本用户可访问（≈docker.sock 威胁模型）
    print(f"podwisp serve: listening on {socket_path}", flush=True)
    httpd.serve_forever()
