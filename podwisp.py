#!/usr/bin/env python3
"""podwisp — a lightweight container engine, Podman/Docker CLI subset.

Daemonless; pluggable runtime layer (any OCI runtime, crun by default).
"""

import argparse
import json
import os
import socket
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from lib import engine  # noqa: E402
from lib.cliutil import COMMAND_HELP, COMMAND_USAGE, GROUP_SUBCOMMANDS, \
    _for_each_name, _normalize_signal, _opt, _parse_simple_flags, \
    _parse_timeout, die, die_error, die_usage, group_sub, no_such_container, \
    print_group_help, rel_time  # noqa: E402
from lib.config import DEFAULT_CONFIG, load_config, resolve_run_root  # noqa: E402
from lib.commands.auth import _authfile_path, _read_authfile, _write_authfile, \
    cmd_login, cmd_logout, cmd_search  # noqa: E402,F401
from lib.commands.network import cmd_network, cmd_passthrough, cmd_system, \
    cmd_volume  # noqa: E402,F401
from lib.commands.image import _docker_config, _overlay_tar, _tar_rootfs, \
    cmd_build, cmd_commit, cmd_export, cmd_image, cmd_images, cmd_import, \
    cmd_load, cmd_pull, cmd_rmi, cmd_save, cmd_tag  # noqa: E402,F401
from lib.commands.container import _container_id, _port_bindings, _ps_status, \
    _resolve_container_path, _rfc3339, _tmpl_eval, cmd_container, cmd_cp, \
    cmd_exec, cmd_inspect, cmd_kill, cmd_logs, cmd_port, cmd_ps, cmd_rename, \
    cmd_restart, cmd_rm, cmd_run, cmd_start, cmd_stop, cmd_top, cmd_wait, \
    _parse_network_opts, parse_mount, parse_mount_string, parse_run_args  # noqa: E402,F401
from lib.net import NetworkError  # noqa: E402
from lib.util import dir_size, human_size, read_tail_lines, shq, wait_until
from lib.runtime import ContainerRuntime, NoSuchContainerError, \
    RuntimeError_, no_such_container_msg  # noqa: E402
from lib.store import RegistryError, Store  # noqa: E402
from lib import __version__ as VERSION









# ---------- Subcommand implementations ----------





























































def cmd_version(rt: ContainerRuntime, store: Store, args):
    """podman version subset: plain text plus a small --format subset."""
    opts, _pos = _parse_simple_flags(
        "version", args.rest or [], value_opts=("f", "format"))
    fmt = _opt(opts, "f", "format")
    if fmt == "json":
        info = {"Client": {"Version": VERSION, "APIVersion": "1.40.0"},
                "Server": {"Version": VERSION, "APIVersion": "1.40.0"}}
        print(json.dumps(info, indent=2))
        return 0
    if fmt and "{{" in fmt:
        print(_tmpl_eval(fmt, {"Client": {"Version": VERSION},
                               "Server": {"Version": VERSION}}))
        return 0
    print(f"podwisp version {VERSION}")
    return 0


# pod/network/volume subcommands probed by podman-compose: accepted and ignored
































# Command table: unified signature (rt, store, args) -> int
# ---------- Image save/load/export/import/commit + registry auth ----------






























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
    "logs": cmd_logs,
    "wait": cmd_wait,
    "images": cmd_images,
    "rmi": cmd_rmi,
    "image": cmd_image,
    "tag": cmd_tag,
    "restart": cmd_restart,
    "port": cmd_port,
    "container": cmd_container,
    "rename": cmd_rename,
    "cp": cmd_cp,
    "top": cmd_top,
    "system": cmd_system,
    "version": cmd_version,
    "build": cmd_build,
    "pod": cmd_passthrough,
    "network": cmd_network,
    "volume": cmd_volume,
    "secret": cmd_passthrough,
    "save": cmd_save,
    "load": cmd_load,
    "export": cmd_export,
    "import": cmd_import,
    "commit": cmd_commit,
    "search": cmd_search,
    "login": cmd_login,
    "logout": cmd_logout,
}

# Subcommand help: one-line description + usage template

# Usage templates for each command (the "rest" arguments)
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


class _Lazy:
    """Construct the real object on first attribute access. Commands that
    never touch the runtime (version/pull/images/help) then skip the
    overlay probe subprocess entirely. Attributes set before realization
    are replayed onto the real object."""

    def __init__(self, factory):
        object.__setattr__(self, "_factory", factory)
        object.__setattr__(self, "_real", None)
        object.__setattr__(self, "_pending", {})

    def _obj(self):
        if self._real is None:
            real = self._factory()
            for k, v in self._pending.items():
                setattr(real, k, v)
            object.__setattr__(self, "_real", real)
        return self._real

    def __getattr__(self, name):
        return getattr(self._obj(), name)

    def __setattr__(self, name, value):
        if name in ("_factory", "_real", "_pending"):
            object.__setattr__(self, name, value)
        elif self._real is None:
            self._pending[name] = value
        else:
            setattr(self._real, name, value)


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


def run_handler(args, runtime=None, store=None, capture=False) -> int:
    """Command dispatch entry (also reused by serve's /podwisp/cli remote
    exec; serve passes its already-constructed runtime/store so remote
    calls skip config reload + object construction)."""
    cfg = load_config()
    if store is None:
        store = _Lazy(lambda: Store(cfg["store_root"]))
    if runtime is None:
        runtime = _Lazy(lambda: ContainerRuntime(cfg["runtime"], cfg["run_root"],
                                                 store._obj()))
    rt = runtime
    rt.capture_output = capture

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
    except NoSuchContainerError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 125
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
    # Client mode: -H/--host must be intercepted before argparse (argparse
    # rejects unknown options)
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
