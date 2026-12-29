#!/usr/bin/env python3
"""podwisp — 轻量级容器引擎，Podman/Docker CLI 子集。

无守护进程；运行时层可插拔（任意 OCI runtime，默认 crun）。
"""

import argparse
import json
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.runtime import ContainerRuntime, RuntimeError_  # noqa: E402
from lib.store import RegistryError, Store  # noqa: E402

VERSION = "0.1.0"

# serve 的 /podwisp/cli 远程执行时置位：runtime.exec 捕获子进程输出回传
CAPTURE = False

DEFAULT_CONFIG = {
    "runtime": "crun",
    "store_root": "~/.local/share/podwisp",
    "run_root": "/tmp/ai-tmp/podwisp-20261229",  # tmpfs：overlay upperdir 可用
}


def load_config():
    path = os.path.expanduser("~/.config/podwisp/config.toml")
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(path):
        try:
            import tomllib
            with open(path, "rb") as f:
                cfg.update(tomllib.load(f))
        except (OSError, ValueError):
            pass
    return cfg


def parse_run_args(argv: list) -> dict:
    """手工解析 run/create 参数（保持对 podman/docker 风格的宽容）。"""
    args = {
        "detach": False, "rm": False, "name": None, "network": "host",
        "env": [], "mounts": [], "command": [], "workdir": None,
        "image_ref": None, "hostname": None, "pod": None, "ports": [],
    }
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-d", "--detach"):
            args["detach"] = True
        elif a == "--rm":
            args["rm"] = True
        elif a in ("--name",):
            i += 1
            args["name"] = argv[i]
        elif a in ("--network", "--net"):
            i += 1
            args["network"] = argv[i]
        elif a == "--network=host" or a == "--net=host":
            args["network"] = "host"
        elif a.startswith("--network=") or a.startswith("--net="):
            args["network"] = a.split("=", 1)[1]
        elif a in ("-e", "--env"):
            i += 1
            args["env"].append(argv[i])
        elif a.startswith("--env="):
            args["env"].append(a.split("=", 1)[1])
        elif a in ("-v", "--volume"):
            i += 1
            args["mounts"].append(parse_mount(argv[i]))
        elif a.startswith("--volume="):
            args["mounts"].append(parse_mount(a.split("=", 1)[1]))
        elif a in ("-p", "--publish") and args["image_ref"] is None:
            i += 1
            args.setdefault("ports", []).append(argv[i])
        elif a.startswith("--publish=") and args["image_ref"] is None:
            args.setdefault("ports", []).append(a.split("=", 1)[1])
        elif a in ("-w", "--workdir"):
            i += 1
            args["workdir"] = argv[i]
        elif a.startswith("--workdir="):
            args["workdir"] = a.split("=", 1)[1]
        elif a == "--hostname":
            i += 1
            args["hostname"] = argv[i]
        elif a == "--pod":
            i += 1
            args["pod"] = argv[i]  # 接受并忽略（见 docs/contract.md）
        elif a in ("-it", "-ti", "-t", "-i", "--tty", "--interactive"):
            pass  # 接受并忽略
        elif a in ("--rm=",):
            pass
        elif a.startswith("-") and a != "--":
            # 未识别的开关：image 之前宽容跳过（可带值则跳过下一个）；
            # image 之后出现的短开关属于容器命令（如 sh 的 -c）
            if args["image_ref"] is None:
                if a in ("--entrypoint", "--user", "--memory", "--cpus"):
                    i += 1
            else:
                args["command"].append(a)
        elif a == "--":
            args["command"].extend(argv[i + 1:])
            break
        else:
            if args["image_ref"] is None:
                args["image_ref"] = a
            else:
                args["command"].append(a)
        i += 1
    if args["name"] is None and args["image_ref"]:
        import re
        base = re.split("[/:]", args["image_ref"])[-1] or "podwisp"
        args["name"] = f"{base}-{os.getpid()}"
    return args


def parse_mount(mount_str: str) -> dict:
    parts = mount_str.split(":")
    if len(parts) >= 2:
        src, dst = parts[0], parts[1]
        opts = parts[2] if len(parts) > 2 else ""
        if not src.startswith("/") and not src.startswith("~"):
            src = os.path.abspath(src)  # 相对路径按 compose 语义基于 cwd
        src = os.path.expanduser(src)
        return {"source": src, "destination": dst, "rw": "ro" not in opts.split(",")}
    raise ValueError(f"bad mount: {mount_str}")


# ---------- 子命令实现 ----------

def cmd_pull(rt: ContainerRuntime, store: Store, args):
    for img in args.rest:
        img_id = store.resolve(img)
        print(f"Resolved {img} -> {img_id[:12]}")


def cmd_run(rt: ContainerRuntime, store: Store, args, create_only=False):
    ra = parse_run_args(args.rest)
    if not ra["image_ref"]:
        die("run: image required")
    img_id = store.resolve(ra["image_ref"])
    image_cfg = store.image_config(img_id)
    ra["image_ref"] = ra["image_ref"]
    name = rt.create(ra["name"], img_id, image_cfg, ra)
    if create_only:
        print(name)
        return 0
    meta = rt.get(name)
    if ra["detach"]:
        rt.start(name)
        print(name)
    else:
        # 前台：unshare 内挂 overlay 后 crun run
        import subprocess
        ret = subprocess.run(rt.foreground_cmd(name))
        if ra["rm"]:
            rt.delete(name)
        return ret.returncode
    return 0


def cmd_ps(rt: ContainerRuntime, store: Store, args):
    ctrs = rt.list()
    print(f"{'NAME':<40}{'IMAGE':<20}{'STATUS':<12}")
    for name, meta in ctrs.items():
        status = rt.status(name) if meta["status"] == "running" else meta["status"]
        print(f"{name:<40}{(meta.get('image_ref') or meta['image'])[:19]:<20}{status:<12}")


def cmd_inspect(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    fmt = None
    typ = None
    names = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a.startswith("--format="):
            fmt = a.split("=", 1)[1]
        elif a in ("-f", "--format"):
            i += 1
            fmt = rest[i]
        elif a.startswith("-t"):
            typ = a[3:] if a.startswith("-t") else None
            if typ is None:
                i += 1
                typ = rest[i]
        elif a.startswith("--type="):
            typ = a.split("=", 1)[1]
        else:
            names.append(a)
        i += 1

    if typ == "image" and fmt == "{{.Id}}":
        for img in names:
            img_id = store.resolve(img)
            print(img_id)
        return 0

    ctrs = rt.list()
    if fmt == "{{.State.Status}}":
        for name in names:
            meta = ctrs.get(name)
            status = rt.status(name) if meta else "unknown"
            print(status)
        return 0
    # 完整 JSON 数组
    out = []
    for name in names:
        meta = ctrs.get(name)
        if not meta:
            die(f"no such container: {name}")
        status = rt.status(name)
        out.append({
            "Name": name,
            "Id": name,
            "State": {"Status": status, "Running": status == "running"},
            "Image": meta.get("image_ref"),
            "ImageID": meta["image"],
        })
    print(json.dumps(out, indent=2))
    return 0


def cmd_rm(rt: ContainerRuntime, store: Store, args):
    for name in args.rest:
        if getattr(args, "force", False):
            rt.stop(name)
        rt.delete(name)
    return 0


def cmd_stop(rt: ContainerRuntime, store: Store, args):
    for name in args.rest:
        rt.stop(name)
        print(name)


def cmd_wait(rt: ContainerRuntime, store: Store, args):
    import time
    names = [a for a in args.rest if not a.startswith("--")]
    for name in names:
        while rt.status(name) == "running":
            time.sleep(0.5)
        print(name)


def cmd_images(rt: ContainerRuntime, store: Store, args):
    refs_dir = store.refs
    print(f"{'REPOSITORY:TAG':<50}{'IMAGE ID':<20}")
    for fn in sorted(os.listdir(refs_dir)):
        with open(os.path.join(refs_dir, fn)) as f:
            img_id = f.read().strip()
        print(f"{fn.replace('_', '/'):<50}{img_id.replace('sha256:', '')[:19]:<20}")


def die(msg, code=1):
    print(f"podwisp: {msg}", file=sys.stderr)
    sys.exit(code)


def cmd_start(rt: ContainerRuntime, store: Store, args):
    for name in args.rest:
        rt.start(name)
        print(name)
    return 0


def cmd_kill(rt: ContainerRuntime, store: Store, args):
    for name in args.rest:
        rt.stop(name)
    return 0


def cmd_exec(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    if not rest:
        die("exec: container required")
    name, command = rest[0], rest[1:]
    return rt.exec(name, command)


def cmd_version(rt: ContainerRuntime, store: Store, args):
    print(f"podwisp version {VERSION}")
    return 0


# podman-compose 会探测的 pod/network/volume 子命令：接受并忽略
def cmd_passthrough(rt: ContainerRuntime, store: Store, args):
    if args.rest and args.rest[0] in ("exists", "inspect"):
        # exists/inspect 语义：不存在时返回非 0
        target = args.rest[1] if len(args.rest) > 1 else ""
        known = target in rt.list()
        return 0 if (known or args.command in ("network", "volume", "pod", "secret")) else 1
    return 0


def cmd_build(rt: ContainerRuntime, store: Store, args):
    from lib.build import PythonBuilder, BuildError
    rest = args.rest
    tag, dockerfile, context = None, None, None
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-t", "--tag"):
            i += 1
            tag = rest[i]
        elif a.startswith("--tag="):
            tag = a.split("=", 1)[1]
        elif a in ("-f", "--file"):
            i += 1
            dockerfile = rest[i]
        elif a.startswith("--file="):
            dockerfile = a.split("=", 1)[1]
        elif context is None and not a.startswith("-"):
            context = a
        i += 1
    if not context:
        die("build: context directory required")
    dockerfile = dockerfile or os.path.join(context, "Dockerfile")
    builder = PythonBuilder(rt, store)
    try:
        img_id = builder.build(context, dockerfile, tag)
        print(img_id)
        if tag:
            print(f"Successfully tagged {tag}")
    except BuildError as e:
        die(str(e))
    return 0


def cmd_serve(rt: ContainerRuntime, store: Store, args):
    from podwisp_serve import serve
    socket_path = args.rest[0] if args.rest else "/tmp/ai-tmp/podwisp-20261229/serve.sock"
    serve(socket_path, load_config())
    return 0


# 命令表：统一签名 (rt, store, args) -> int
COMMANDS = {
    "pull": cmd_pull,
    "run": cmd_run,
    "create": lambda rt, store, args: cmd_run(rt, store, args, create_only=True),
    "start": cmd_start,
    "stop": cmd_stop,
    "rm": cmd_rm,
    "kill": cmd_kill,
    "exec": cmd_exec,
    "ps": cmd_ps,
    "inspect": cmd_inspect,
    "wait": cmd_wait,
    "images": cmd_images,
    "version": cmd_version,
    "build": cmd_build,
    "serve": cmd_serve,
    "pod": cmd_passthrough,
    "network": cmd_passthrough,
    "volume": cmd_passthrough,
    "secret": cmd_passthrough,
}

# 子命令帮助：一句话说明 + 用法模板
COMMAND_HELP = {
    "pull": "拉取镜像到本地存储",
    "run": "运行一个新容器",
    "create": "创建容器但不启动（podman-compose 使用）",
    "start": "启动已创建的容器",
    "stop": "停止容器",
    "rm": "删除容器",
    "kill": "强制终止容器",
    "exec": "在运行中的容器内执行命令",
    "ps": "列出容器",
    "inspect": "查看容器/镜像详情",
    "wait": "等待容器停止",
    "images": "列出本地镜像",
    "build": "从 Dockerfile 构建镜像（Python 后端，支持缓存）",
    "serve": "启动 unix socket 服务（Docker Engine API 子集）",
    "version": "显示版本",
    "pod": "pod 兼容占位（podman-compose 探测用，接受并忽略）",
    "network": "网络兼容占位（接受并忽略）",
    "volume": "卷兼容占位（接受并忽略）",
    "secret": "secret 兼容占位（接受并忽略）",
}

# 各命令的用法模板（rest 部分的参数说明）
COMMAND_USAGE = {
    "pull": "pull <镜像引用>...",
    "run": "run [-d] [--rm] [--name N] [--network=host|pasta|none] [-v 主机:容器[:ro]] "
           "[-e K=V] [-w 目录] [-p 宿主:容器] <镜像> [命令...]",
    "create": "create [同 run 参数] <镜像>",
    "start": "start <容器名>...",
    "stop": "stop <容器名>...",
    "rm": "rm <容器名>...",
    "kill": "kill <容器名>...",
    "exec": "exec <容器名> <命令> [参数...]",
    "ps": "ps",
    "inspect": "inspect [--format={{.State.Status}}] <名称>...",
    "wait": "wait <容器名>...",
    "images": "images",
    "build": "build [-t 标签] [-f Dockerfile 路径] <上下文目录>",
    "serve": "serve [socket 路径]（默认 /tmp/ai-tmp/podwisp-*/serve.sock）",
    "version": "version",
    "pod": "pod [create|exists ...]（忽略）",
    "network": "network [create|exists ...]（忽略）",
    "volume": "volume [create|inspect ...]（忽略）",
    "secret": "secret ...（忽略）",
}
# serve 是长驻命令，独立于命令表（在 main 中直接处理）


def print_overview():
    """无命令时的自定义概览：分组列出全部子命令。"""
    groups = [
        ("容器生命周期", ["run", "create", "start", "stop", "rm", "kill", "exec"]),
        ("镜像", ["pull", "images", "build"]),
        ("查询", ["ps", "inspect", "wait", "version"]),
        ("服务", ["serve"]),
        ("兼容占位", ["pod", "network", "volume", "secret"]),
    ]
    print("podwisp —— 轻量无守护进程容器引擎（兼容 Podman CLI 子集，"
          "可配合 podman-compose 使用）")
    print(f"\n用法: podwisp <命令> [参数...]\n")
    for title, cmds in groups:
        print(f"{title}:")
        for c in cmds:
            print(f"  {c:<10} {COMMAND_HELP[c]}")
    print(f"\n示例:\n"
          f"  podwisp run --rm alpine:latest echo hello\n"
          f"  podwisp run -d --name web --network=host -p 8080:80 alpine:latest sleep 60\n"
          f"  podwisp exec web node --version\n"
          f"  podwisp build -t myapp:latest ./ctx\n"
          f"  podwisp serve /tmp/podwisp.sock\n"
          f"\n各命令详细参数: podwisp <命令> --help")


def print_command_help(cmd: str):
    print(f"用法: podwisp {COMMAND_USAGE[cmd]}")
    print(f"\n{COMMAND_HELP[cmd]}")


def resolve_host(args) -> str:
    """客户端 socket 解析优先级：-H/--host > PODWISP_SOCKET > 本地执行。"""
    if args.command in ("-H", "--host") and args.rest:
        return args.rest[0]
    if args.command.startswith("--host="):
        return args.command.split("=", 1)[1]
    return os.environ.get("PODWISP_SOCKET", "")


def remote_request(socket_path: str, argv: list):
    """把命令转发给 serve 的 /podwisp/cli 端点，返回 (rc, stdout, stderr)。"""
    import http.client
    import json as _json

    class _UnixConn(http.client.HTTPConnection):
        def __init__(self, path):
            super().__init__("localhost")
            self.unix_path = path

        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.connect(self.unix_path)

    conn = _UnixConn(socket_path)
    try:
        body = _json.dumps({"argv": argv})
        conn.request("POST", "/podwisp/cli", body=body,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        data = _json.loads(resp.read())
        return data.get("rc", 1), data.get("stdout", ""), data.get("stderr", "")
    finally:
        conn.close()


def run_handler(args) -> int:
    """命令分发入口（serve 的 /podwisp/cli 远程执行也复用此函数）。"""
    cfg = load_config()
    store = Store(cfg["store_root"])
    rt = ContainerRuntime(cfg["runtime"], cfg["run_root"], store)
    rt.capture_output = CAPTURE

    if args.command == "serve":
        from podwisp_serve import serve
        socket_path = args.rest[0] if args.rest else default_socket()
        serve(socket_path, cfg)
        return 0

    handler = COMMANDS.get(args.command)
    if handler is None:
        die(f"unknown command: {args.command}（见 docs/contract.md 支持范围）")
    try:
        return handler(rt, store, args)
    except (RuntimeError_, RegistryError) as e:
        die(str(e))


def default_socket() -> str:
    """serve 监听 / 客户端连接的默认 socket 路径。"""
    return "/tmp/ai-tmp/podwisp-20261229/serve.sock"


def resolve_host(argv: list):
    """客户端 socket 解析：-H/--host 显式指定 > PODWISP_SOCKET > 本地执行。

    返回 (host, 剩余 argv)。仅支持作为全局选项置于子命令之前。
    """
    if len(argv) >= 2 and argv[0] in ("-H", "--host"):
        return argv[1], argv[2:]
    if argv and argv[0].startswith("--host="):
        return argv[0].split("=", 1)[1], argv[1:]
    return os.environ.get("PODWISP_SOCKET", ""), argv


def main():
    # 客户端模式：-H/--host 需在 argparse 之前拦截（argparse 会拒绝未知选项）
    remote_host, argv = resolve_host(sys.argv[1:])
    sys.argv = [sys.argv[0], *argv]

    parser = argparse.ArgumentParser(prog="podwisp", add_help=False,
                                     description="轻量无守护进程容器引擎，"
                                                 "兼容 Podman CLI 子集")
    parser.add_argument("-h", "--help", action="store_true",
                        help="显示帮助与全部命令")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("command", nargs="?", metavar="命令",
                        help="podman 风格子命令（无参数时显示概览；"
                             "可用 -H/--host 或 PODWISP_SOCKET 走远程）")
    parser.add_argument("rest", nargs=argparse.REMAINDER, metavar="参数...")
    args = parser.parse_args()

    if args.version:
        print(f"podwisp version {VERSION}")
        return 0
    if not args.command or args.help:
        parser.print_help()
        print_overview()
        return 0

    # 子命令级帮助：podwisp <命令> --help
    if "--help" in args.rest or "-h" in args.rest:
        if args.command in COMMAND_USAGE:
            print_command_help(args.command)
            return 0

    # 客户端模式：-H/--host 显式指定，或 PODWISP_SOCKET 环境变量；
    # serve 命令本身始终本地执行
    if remote_host and args.command != "serve":
        rc, out, err = remote_request(remote_host,
                                      [args.command, *args.rest])
        sys.stdout.write(out)
        if err:
            sys.stderr.write(err)
        return rc

    return run_handler(args)


if __name__ == "__main__":
    sys.exit(main())
