"""CLI presentation helpers shared by command modules: error exits,
group-subcommand dispatch, simple flag parsing, help/usage tables."""

import sys

from lib import engine
from lib.runtime import NoSuchContainerError, RuntimeError_, no_such_container_msg


CONTAINER_SUBCOMMANDS = ["exec", "inspect", "kill", "logs", "ls", "prune",
                         "ps", "restart", "rm", "run", "start", "stop"]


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
    "logs": "Fetch container logs (per-line RFC3339 stamps)",
    "wait": "Wait for a container to stop",
    "images": "List local images",
    "rmi": "Remove images (untag refs, delete when unused)",
    "image": "Manage images (ls/rm)",
    "tag": "Add additional names to an image",
    "restart": "Restart containers",
    "port": "List port mappings of a container",
    "container": "Manage containers (ls/run/exec/rm/prune/...)",
    "cp": "Copy files between containers and the host",
    "top": "Display the running processes of a container",
    "system": "Manage podwisp (df/prune)",
    "build": "Build an image from a Dockerfile (Python backend, cached)",
    "serve": "Start the unix socket server (Docker Engine API subset)",
    "version": "Show the version",
    "pod": "Pod compat placeholder (accepted and ignored)",
    "network": "Manage user-defined networks (create/ls/rm)",
    "volume": "Manage named volumes (create/ls/rm/inspect)",
    "secret": "Secret compat placeholder (accepted and ignored)",
    "save": "Save images to a docker-archive tarball",
    "load": "Load images from a docker-archive tarball",
    "export": "Export a container's rootfs as a tarball",
    "import": "Import a rootfs tarball as an image",
    "commit": "Create an image from a container's current state",
    "search": "Search the docker.io registry for images",
    "login": "Log in to a registry (credentials stored in the authfile)",
    "logout": "Remove registry credentials from the authfile",
}


GROUP_SUBCOMMANDS = {
    "image": ["ls", "rm"],
    "container": CONTAINER_SUBCOMMANDS,
    "system": ["df", "prune"],
    "network": ["create", "connect", "disconnect", "exists", "inspect",
                "ls", "rm"],
    "volume": ["create", "exists", "inspect", "ls", "rm"],
    "pod": ["create", "exists", "inspect", "kill", "ps", "rm", "start", "stop"],
    "secret": ["create", "inspect", "ls", "rm"],
}


COMMAND_USAGE = {
    "pull": "pull <image-ref>...",
    "run": "run [-d] [--rm] [--name N] [--network=host|pasta|none] [-v host:ctr[:ro]] "
           "[-e K=V] [-w dir] [-p host:ctr] [--label K=V] [--mount ...] "
           "[--entrypoint CMD] <image> [command...]",
    "create": "create [same options as run] <image>",
    "start": "start [-a|--attach] <container>...",
    "stop": "stop [-t|--time SECONDS] <container>...",
    "rm": "rm [-f|--force] [-t|--time SECONDS] <container>...",
    "kill": "kill [-s|--signal SIG] <container>...",
    "exec": "exec [-e K=V] [-w dir] [-it] <container> <command> [args...]",
    "logs": "logs [-f|--follow] [--tail N|-n N] [-t|--timestamps] "
            "[--since TS] [--until TS] [-l|--latest] <container>",
    "rmi": "rmi [-f|--force] [-a|--all] <image>...",
    "image": "image [ls|rm] [--force] [--all] [image...]",
    "tag": "tag <image> <new-ref>...",
    "restart": "restart [-t|--time SECONDS] <container>...",
    "port": "port <container> [port[/proto]]",
    "rename": "rename <container> <new-name>",
    "container": "container [ls|ps|run|create|start|stop|rm|exec|inspect|logs|"
                 "kill|restart|prune] ...",
    "cp": "cp [-a] [container:]src [container:]dest",
    "top": "top <container> [ps-flags...]",
    "system": "system [df|prune] [--force] [--volumes]",
    "ps": "ps [-a|--all] [-q|--quiet] [--filter label=K=V] "
          "[--format json|{{.Names}}]",
    "inspect": "inspect [--format={{.State.Status}}] <name>...",
    "wait": "wait [-c|--condition COND] <container>...",
    "images": "images [-q|--quiet] [--format json|{{.Repository}}]",
    "build": "build [-t tag] [-f Dockerfile path] [--target stage] [--build-arg K=V] <context dir>",
    "serve": "serve [socket path] (default /tmp/podwisp.sock)",
    "version": "version",
    "pod": "pod [create|exists|inspect|kill|ps|rm|start|stop] (ignored)",
    "network": "network [create|exists|inspect|ls|rm] [name] [--subnet CIDR]",
    "volume": "volume [create|exists|inspect|ls|rm] [name]",
    "secret": "secret [create|inspect|ls|rm] (ignored)",
    "save": "save -o <file> <image>...",
    "load": "load -i <file>",
    "export": "export -o <file> <container>",
    "import": "import <tarball> [<ref>]",
    "commit": "commit <container> [<ref>]",
    "search": "search <term>",
    "login": "login [-u user] [-p pass | --password-stdin] [-a authfile] [<registry>]",
    "logout": "logout [-a authfile] [<registry>]",
}


def print_group_help(cmd):
    """Bare group command (podman network / volume / ...): show help, exit 0."""
    print(COMMAND_HELP[cmd])
    print(f"\nUsage: podwisp {COMMAND_USAGE[cmd]}")
    print("\nAvailable Commands:")
    for sub in GROUP_SUBCOMMANDS.get(cmd, []):
        print(f"  {sub}")
    print(f"\nRun 'podwisp {cmd} <command> --help' for per-command details.")


def group_sub(args) -> str:
    """Validate a group command's subcommand; bare -> help (exit 0),
    unknown -> usage error (exit 125), like podman."""
    rest = args.rest or []
    if not rest or rest[0] in ("-h", "--help"):
        print_group_help(args.command)
        sys.exit(0)
    sub = rest[0]
    if sub.startswith("-"):
        die_usage(args.command, f"Unknown option: {sub}")
    if sub not in GROUP_SUBCOMMANDS.get(args.command, []):
        die_usage(args.command, f"Unknown command: {sub}")
    return sub


def die(msg, code=1):
    print(f"podwisp: {msg}", file=sys.stderr)
    sys.exit(code)


def die_error(msg, code=125):
    """Podman-style runtime error: 'Error: <msg>' on stderr, exit code
    (125 for most engine errors; a few podman commands use 1, measured)."""
    print(f"Error: {msg}", file=sys.stderr)
    sys.exit(code)


def no_such_container(name: str):
    """Missing-container error, podman-style: stderr message, exit 125."""
    print(f"Error: {no_such_container_msg(name)}", file=sys.stderr)
    sys.exit(125)


def _for_each_name(names, fn):
    """Podman multi-object semantics: run fn(name) for every name; a
    missing container reports Error per name and does not stop the rest,
    but the command exits 125 if any name failed."""
    failed = False
    for name in names:
        try:
            fn(name)
        except NoSuchContainerError as e:
            print(f"Error: {e}", file=sys.stderr)
            failed = True
    if failed:
        sys.exit(125)
    return 0


def die_usage(cmd, msg):
    """CLI errors mirror podman: usage to stderr, exit 125."""
    print(f"podwisp: {msg}", file=sys.stderr)
    print(f"Usage: podwisp {COMMAND_USAGE.get(cmd, cmd)}", file=sys.stderr)
    print(f"See 'podwisp {cmd} --help' for details.", file=sys.stderr)
    sys.exit(125)


def _parse_simple_flags(cmd, rest, value_opts=(), bool_opts=(), multi_opts=(), stop_at_first_pos=False, ignore_unknown=False):
    """Shared tolerant flag parsing for simple podman-style commands.

    value_opts/bool_opts: option names without dashes ("t", "time").
    Supports --opt=v, --opt v, -o v and attached -ov for value opts;
    "--" ends option parsing. Returns (opts, positionals) where opts maps
    the used spelling (no dashes) to its value / True. Unknown options and
    missing values are usage errors (exit 125), never IndexError."""
    opts, pos = {}, []

    def _put(name, val):
        if name in multi_opts:
            opts.setdefault(name, []).append(val)
        else:
            opts[name] = val

    i = 0
    while i < len(rest):
        a = rest[i]
        if a == "--":
            pos.extend(rest[i + 1:])
            break
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            if name in value_opts:
                if not eq:
                    i += 1
                    if i >= len(rest):
                        die_usage(cmd, f"{a} requires a value")
                    val = rest[i]
                _put(name, val)
            elif name in bool_opts and not eq:
                opts[name] = True
            elif ignore_unknown:
                pass  # tolerant mode (build): skip token, value flows on
            else:
                die_usage(cmd, f"Unknown option: {a}")
        elif a.startswith("-") and a != "-":
            name = a[1:]
            if len(name) == 1 and name in value_opts:
                i += 1
                if i >= len(rest):
                    die_usage(cmd, f"{a} requires a value")
                _put(name, rest[i])
            elif len(name) > 1 and name[0] in value_opts:
                _put(name[0], name[1:])
            elif name in bool_opts:
                opts[name] = True
            elif ignore_unknown:
                pass
            else:
                die_usage(cmd, f"Unknown option: {a}")
        else:
            pos.append(a)
            if stop_at_first_pos:
                pos.extend(rest[i + 1:])
                break
        i += 1
    return opts, pos


def _opt(opts, *names):
    for n in names:
        if n in opts:
            return opts[n]
    return None


def _parse_timeout(cmd, value):
    try:
        t = int(value)
        if t < 0:
            raise ValueError
    except ValueError:
        die_usage(cmd, f"invalid timeout value: {value}")
    return t


def _normalize_signal(cmd, sig):
    """Accept TERM, SIGTERM or 15; return the canonical signal name."""
    import signal as _signal
    raw = str(sig).strip()
    name = raw.upper()
    if name.startswith("SIG"):
        name = name[3:]
    if name.isdigit():
        try:
            return _signal.Signals(int(name)).name.removeprefix("SIG")
        except ValueError:
            die_usage(cmd, f"unknown signal: {sig}")
    try:
        _signal.Signals["SIG" + name]
    except KeyError:
        die_usage(cmd, f"unknown signal: {sig}")
    return name


def rel_time(ts: float) -> str:
    return engine.rel_time(ts)


