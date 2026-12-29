#!/usr/bin/env python3
"""podwisp — a lightweight container engine, Podman/Docker CLI subset.

Daemonless; pluggable runtime layer (any OCI runtime, crun by default).
"""

import argparse
import json
import os
import socket
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib.net import NetworkError  # noqa: E402
from lib.runtime import ContainerRuntime, RuntimeError_  # noqa: E402
from lib.store import RegistryError, Store  # noqa: E402
VERSION = "0.1.0"

# Set when serving /podwisp/cli: runtime.exec captures child output for the client
CAPTURE = False

DEFAULT_CONFIG = {
    "runtime": "crun",
    "store_root": "~/.local/share/podwisp",
    "run_root": "",  # empty = auto-resolved (see resolve_run_root)
}


def resolve_run_root() -> str:
    """Pick the first usable run_root.

    Candidates, in order: PODWISP_RUN_ROOT, $XDG_RUNTIME_DIR/podwisp,
    /run/user/<uid>/podwisp, /tmp/podwisp-<uid>, ~/.local/share/podwisp/run.
    The overlay probe later decides whether the FS suits an upperdir, and
    falls back to a copied rootfs when it does not.
    """
    candidates = []
    env = os.environ.get("PODWISP_RUN_ROOT")
    if env:
        candidates.append(env)
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        candidates.append(os.path.join(xdg, "podwisp"))
    candidates.append(f"/run/user/{os.getuid()}/podwisp")
    candidates.append(f"/tmp/podwisp-{os.getuid()}")
    candidates.append(os.path.expanduser("~/.local/share/podwisp/run"))
    for cand in candidates:
        try:
            probe = os.path.join(cand, ".probe-write")
            os.makedirs(cand, exist_ok=True)
            with open(probe, "w") as f:
                f.write("ok")
            os.remove(probe)
            return cand
        except OSError:
            continue
    return os.path.expanduser("~/.local/share/podwisp/run")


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
    if not cfg.get("run_root"):
        cfg["run_root"] = resolve_run_root()
    return cfg


def parse_run_args(argv: list) -> dict:
    """Manually parse run/create flags (tolerant of podman/docker style)."""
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
            args["pod"] = argv[i]  # accepted and ignored (docs/contract.md)
        elif a in ("-it", "-ti", "-t", "-i", "--tty", "--interactive"):
            pass  # accepted and ignored
        elif a in ("--rm=",):
            pass
        elif a.startswith("-") and a != "--":
            # Unknown flag: skipped before the image (consuming its value if
            # any); after the image, short flags belong to the container
            # command (e.g. sh's -c)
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
            if "/" not in src and not src.startswith("."):
                # bare name = named volume (docker/podman semantics)
                return {"source": src, "destination": dst,
                        "rw": "ro" not in opts.split(","), "volume": src}
            src = os.path.abspath(src)  # compose semantics: relative to cwd
        src = os.path.expanduser(src)
        return {"source": src, "destination": dst, "rw": "ro" not in opts.split(",")}
    raise ValueError(f"bad mount: {mount_str}")


# ---------- Subcommand implementations ----------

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
    # named volumes: auto-create on first use, resolve to the host path
    for m in ra.get("mounts", []):
        if m.get("volume"):
            store.volume_create(m["volume"])
            m["source"] = store.volume_path(m["volume"])
    name = rt.create(ra["name"], img_id, image_cfg, ra)
    if create_only:
        print(name)
        return 0
    meta = rt.get(name)
    if ra["detach"]:
        rt.start(name)
        print(name)
    else:
        # Foreground: overlay mounted inside unshare, then crun run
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
    # Full JSON array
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


# pod/network/volume subcommands probed by podman-compose: accepted and ignored
def cmd_passthrough(rt: ContainerRuntime, store: Store, args):
    if args.rest and args.rest[0] in ("exists", "inspect"):
        # exists/inspect semantics: non-zero when the target is absent
        target = args.rest[1] if len(args.rest) > 1 else ""
        known = target in rt.list()
        return 0 if (known or args.command in ("network", "volume", "pod", "secret")) else 1
    return 0


def cmd_network(rt: ContainerRuntime, store: Store, args):
    """Real network management: create/ls/rm/inspect (user-defined networks)."""
    from lib import net
    from lib.net import NetworkError
    rest = args.rest or []
    sub = rest[0] if rest else "ls"
    try:
        if sub == "create":
            if len(rest) < 2:
                die("network create: name required")
            name = rest[1]
            subnet = None
            if "--subnet" in rest:
                subnet = rest[rest.index("--subnet") + 1]
            cfg = net.create_network(rt.run_root, name, subnet)
            print(cfg["name"])
        elif sub in ("ls", "list"):
            for n, c in net.load_networks(rt.run_root).items():
                print(f"{n:<20} {c['subnet']:<18} {c['driver']}")
        elif sub == "rm":
            if len(rest) < 2:
                die("network rm: name required")
            nets = net.load_networks(rt.run_root)
            if rest[1] not in nets:
                die(f"no such network: {rest[1]}")
            del nets[rest[1]]
            net.save_networks(rt.run_root, nets)
        elif sub == "inspect":
            name = rest[1] if len(rest) > 1 else die("network inspect: name required")
            nets = net.load_networks(rt.run_root)
            if name not in nets:
                return 1
            print(json.dumps(nets[name], indent=2))
        elif sub in ("exists",):
            name = rest[1] if len(rest) > 1 else ""
            return 0 if name in net.load_networks(rt.run_root) else 1
    except NetworkError as e:
        die(str(e))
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


def cmd_volume(rt: ContainerRuntime, store: Store, args):
    """Real volume management: create/ls/rm/inspect (named volumes)."""
    import shutil
    rest = args.rest or []
    sub = rest[0] if rest else "ls"
    if sub == "create":
        if len(rest) < 2:
            die("volume create: name required")
        print(store.volume_create(rest[1]))
    elif sub in ("ls", "list"):
        for v in store.volume_ls():
            print(f"{v:<20} {store.volume_path(v)}")
    elif sub == "rm":
        if len(rest) < 2:
            die("volume rm: name required")
        name = rest[1]
        if not os.path.isdir(store.volume_path(name)):
            die(f"no such volume: {name}")
        in_use = {m.get("volume") for c in rt.list().values()
                  for m in c.get("mounts", []) if m.get("volume")}
        if name in in_use:
            die(f"volume {name} is in use by a container")
        store.volume_rm(name)
    elif sub == "inspect":
        if len(rest) < 2:
            die("volume inspect: name required")
        name = rest[1]
        if not os.path.isdir(store.volume_path(name)):
            die(f"no such volume: {name}", code=1)
        print(json.dumps({"Name": name,
                          "Mountpoint": store.volume_path(name),
                          "Driver": "local"}, indent=2))
    elif sub == "exists":
        name = rest[1] if len(rest) > 1 else ""
        return 0 if os.path.isdir(store.volume_path(name)) else 1
    return 0


# Command table: unified signature (rt, store, args) -> int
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
    "network": cmd_network,
    "volume": cmd_volume,
    "secret": cmd_passthrough,
}

# Subcommand help: one-line description + usage template
COMMAND_HELP = {
    "pull": "Pull an image into local storage",
    "run": "Run a new container",
    "create": "Create a container without starting it (podman-compose)",
    "start": "Start a created container",
    "stop": "Stop a container",
    "rm": "Remove containers",
    "kill": "Force kill a container",
    "exec": "Run a command inside a running container",
    "ps": "List containers",
    "inspect": "Show container/image details",
    "wait": "Wait for a container to stop",
    "images": "List local images",
    "build": "Build an image from a Dockerfile (Python backend, cached)",
    "serve": "Start the unix socket server (Docker Engine API subset)",
    "version": "Show the version",
    "pod": "Pod compat placeholder (accepted and ignored)",
    "network": "Manage user-defined networks (create/ls/rm)",
    "volume": "Manage named volumes (create/ls/rm/inspect)",
    "secret": "Secret compat placeholder (accepted and ignored)",
}

# Usage templates for each command (the "rest" arguments)
COMMAND_USAGE = {
    "pull": "pull <image-ref>...",
    "run": "run [-d] [--rm] [--name N] [--network=host|pasta|none] [-v host:ctr[:ro]] "
           "[-e K=V] [-w dir] [-p host:ctr] <image> [command...]",
    "create": "create [same options as run] <image>",
    "start": "start <container>...",
    "stop": "stop <container>...",
    "rm": "rm <container>...",
    "kill": "kill <container>...",
    "exec": "exec <container> <command> [args...]",
    "ps": "ps",
    "inspect": "inspect [--format={{.State.Status}}] <name>...",
    "wait": "wait <container>...",
    "images": "images",
    "build": "build [-t tag] [-f Dockerfile path] <context dir>",
    "serve": "serve [socket path] (default /tmp/ai-tmp/podwisp-*/serve.sock)",
    "version": "version",
    "pod": "pod [create|exists ...] (ignored)",
    "network": "network [create|ls|rm|inspect] [name] [--subnet CIDR]",
    "volume": "volume [create|ls|rm|inspect] [name]",
    "secret": "secret ... (ignored)",
}
# serve is a long-running command, handled directly in main (not via the table)



def print_overview():
    """Grouped overview of all subcommands (shown when no command is given)."""
    groups = [
        ("Container lifecycle",
         ["run", "create", "start", "stop", "rm", "kill", "exec"]),
        ("Images", ["pull", "images", "build"]),
        ("Queries", ["ps", "inspect", "wait", "version"]),
        ("Service", ["serve"]),
        ("Compat placeholders", ["pod", "network", "volume", "secret"]),
    ]
    print("podwisp — lightweight daemonless container engine "
          "(Podman CLI subset, works with podman-compose)")
    print(f"\nUsage: podwisp <command> [args...]\n")
    for title, cmds in groups:
        print(f"{title}:")
        for c in cmds:
            print(f"  {c:<10} {COMMAND_HELP[c]}")
    print(f"\nExamples:\n"
          f"  podwisp run --rm alpine:latest echo hello\n"
          f"  podwisp run -d --name web --network=host -p 8080:80 alpine:latest sleep 60\n"
          f"  podwisp exec web node --version\n"
          f"  podwisp build -t myapp:latest ./ctx\n"
          f"  podwisp serve /tmp/podwisp.sock\n"
          f"\nPer-command details: podwisp <command> --help")


def print_command_help(cmd: str):
    print(f"Usage: podwisp {COMMAND_USAGE[cmd]}")
    print(f"\n{COMMAND_HELP[cmd]}")


def resolve_host(args) -> str:
    """Client socket resolution order: -H/--host > PODWISP_SOCKET > local."""
    if args.command in ("-H", "--host") and args.rest:
        return args.rest[0]
    if args.command.startswith("--host="):
        return args.command.split("=", 1)[1]
    return os.environ.get("PODWISP_SOCKET", "")


def remote_request(socket_path: str, argv: list):
    """Forward the command to serve's /podwisp/cli endpoint.

    Returns (rc, stdout, stderr)."""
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
    """Command dispatch entry (also reused by serve's /podwisp/cli remote exec)."""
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
        die(f"unknown command: {args.command} (see docs/contract.md)")
    try:
        return handler(rt, store, args)
    except (RuntimeError_, RegistryError, NetworkError) as e:
        die(str(e))


def default_socket() -> str:
    """Default socket path for serve and the remote client."""
    return "/tmp/podwisp.sock"


def resolve_host(argv: list):
    """Client socket resolution: -H/--host > PODWISP_SOCKET > local exec.

    Returns (host, remaining argv). Only supported as a global option before
    the subcommand.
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
                                     description="A lightweight daemonless "
                                                 "container engine, Podman "
                                                 "CLI subset")
    parser.add_argument("-h", "--help", action="store_true",
                        help="Show help and all commands")
    parser.add_argument("--version", action="store_true")
    parser.add_argument("command", nargs="?", metavar="command",
                        help="podman-style subcommand (no args shows the "
                             "overview; use -H/--host or PODWISP_SOCKET "
                             "for remote)")
    parser.add_argument("rest", nargs=argparse.REMAINDER, metavar="args...")
    args = parser.parse_args()

    if args.version:
        print(f"podwisp version {VERSION}")
        return 0
    if not args.command or args.help:
        parser.print_help()
        print_overview()
        return 0

    # Subcommand-level help: podwisp <command> --help
    if "--help" in args.rest or "-h" in args.rest:
        if args.command in COMMAND_USAGE:
            print_command_help(args.command)
            return 0

    # Client mode: explicit -H/--host, or the PODWISP_SOCKET environment
    # variable; the serve command itself always runs locally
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
