"""Command registry: the single table of commands (handler + help + usage +
group subcommands). Adding a command means adding one entry here.

COMMANDS excludes long-running `serve` (handled directly in podwisp.main).
"""

import json

from lib import __version__ as VERSION
from lib.cliutil import _opt, _parse_simple_flags, die_usage, no_such_container
from lib.commands.auth import cmd_login, cmd_logout, cmd_search
from lib.commands.container import (
    _tmpl_eval, cmd_container, cmd_cp, cmd_exec, cmd_inspect, cmd_kill,
    cmd_logs, cmd_port, cmd_ps, cmd_rename, cmd_restart, cmd_rm, cmd_run,
    cmd_start, cmd_stop, cmd_top, cmd_wait)
from lib.commands.image import (
    cmd_build, cmd_commit, cmd_export, cmd_image, cmd_images, cmd_import,
    cmd_load, cmd_pull, cmd_rmi, cmd_save, cmd_tag)
from lib.commands.network import (
    cmd_network, cmd_passthrough, cmd_system, cmd_volume)

CONTAINER_SUBCOMMANDS = ['exec', 'inspect', 'kill', 'logs', 'ls', 'prune', 'ps', 'restart', 'rm', 'run', 'start', 'stop']


def cmd_version(rt, store, args):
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


def _cmd_create(rt, store, args):
    return cmd_run(rt, store, args, create_only=True)


# (name, handler, help, usage, group subcommands)
_ENTRIES = [
    ('pull', cmd_pull, 'Pull an image into local storage',
     'pull <image-ref>...', None),
    ('run', cmd_run, 'Run a new container',
     'run [-d] [--rm] [--name N] [--network=host|pasta|none] [-v host:ctr[:ro]] [-e K=V] [-w dir] [-p host:ctr] [--label K=V] [--mount ...] [--entrypoint CMD] <image> [command...]', None),
    ('create', _cmd_create, 'Create a container without starting it (podman-compose)',
     'create [same options as run] <image>', None),
    ('start', cmd_start, 'Start a created container',
     'start [-a|--attach] <container>...', None),
    ('stop', cmd_stop, 'Stop a container',
     'stop [-t|--time SECONDS] <container>...', None),
    ('rm', cmd_rm, 'Remove containers',
     'rm [-f|--force] [-t|--time SECONDS] <container>...', None),
    ('kill', cmd_kill, 'Force kill a container',
     'kill [-s|--signal SIG] <container>...', None),
    ('exec', cmd_exec, 'Run a command inside a running container',
     'exec [-e K=V] [-w dir] [-it] <container> <command> [args...]', None),
    ('ps', cmd_ps, 'List containers',
     'ps [-a|--all] [-q|--quiet] [--filter label=K=V] [--format json|{{.Names}}]', None),
    ('inspect', cmd_inspect, 'Show container/image details',
     'inspect [--format={{.State.Status}}] <name>...', None),
    ('logs', cmd_logs, 'Fetch container logs (per-line RFC3339 stamps)',
     'logs [-f|--follow] [--tail N|-n N] [-t|--timestamps] [--since TS] [--until TS] [-l|--latest] <container>', None),
    ('wait', cmd_wait, 'Wait for a container to stop',
     'wait [-c|--condition COND] <container>...', None),
    ('images', cmd_images, 'List local images',
     'images [-q|--quiet] [--format json|{{.Repository}}]', None),
    ('rmi', cmd_rmi, 'Remove images (untag refs, delete when unused)',
     'rmi [-f|--force] [-a|--all] <image>...', None),
    ('image', cmd_image, 'Manage images (ls/rm)',
     'image [ls|rm] [--force] [--all] [image...]', ['ls', 'rm']),
    ('tag', cmd_tag, 'Add additional names to an image',
     'tag <image> <new-ref>...', None),
    ('restart', cmd_restart, 'Restart containers',
     'restart [-t|--time SECONDS] <container>...', None),
    ('port', cmd_port, 'List port mappings of a container',
     'port <container> [port[/proto]]', None),
    ('container', cmd_container, 'Manage containers (ls/run/exec/rm/prune/...)',
     'container [ls|ps|run|create|start|stop|rm|exec|inspect|logs|kill|restart|prune] ...', ['exec', 'inspect', 'kill', 'logs', 'ls', 'prune', 'ps', 'restart', 'rm', 'run', 'start', 'stop']),
    ('cp', cmd_cp, 'Copy files between containers and the host',
     'cp [-a] [container:]src [container:]dest', None),
    ('top', cmd_top, 'Display the running processes of a container',
     'top <container> [ps-flags...]', None),
    ('system', cmd_system, 'Manage podwisp (df/prune)',
     'system [df|prune] [--force] [--volumes]', ['df', 'prune']),
    ('build', cmd_build, 'Build an image from a Dockerfile (Python backend, cached)',
     'build [-t tag] [-f Dockerfile path] [--target stage] [--build-arg K=V] <context dir>', None),
    ('serve', None, 'Start the unix socket server (Docker Engine API subset)',
     'serve [socket path] (default /tmp/podwisp.sock)', None),
    ('version', cmd_version, 'Show the version',
     'version', None),
    ('pod', cmd_passthrough, 'Pod compat placeholder (accepted and ignored)',
     'pod [create|exists|inspect|kill|ps|rm|start|stop] (ignored)', ['create', 'exists', 'inspect', 'kill', 'ps', 'rm', 'start', 'stop']),
    ('network', cmd_network, 'Manage user-defined networks (create/ls/rm)',
     'network [create|exists|inspect|ls|rm] [name] [--subnet CIDR]', ['create', 'connect', 'disconnect', 'exists', 'inspect', 'ls', 'rm']),
    ('volume', cmd_volume, 'Manage named volumes (create/ls/rm/inspect)',
     'volume [create|exists|inspect|ls|rm] [name]', ['create', 'exists', 'inspect', 'ls', 'rm']),
    ('secret', cmd_passthrough, 'Secret compat placeholder (accepted and ignored)',
     'secret [create|inspect|ls|rm] (ignored)', ['create', 'inspect', 'ls', 'rm']),
    ('save', cmd_save, 'Save images to a docker-archive tarball',
     'save -o <file> <image>...', None),
    ('load', cmd_load, 'Load images from a docker-archive tarball',
     'load -i <file>', None),
    ('export', cmd_export, "Export a container's rootfs as a tarball",
     'export -o <file> <container>', None),
    ('import', cmd_import, 'Import a rootfs tarball as an image',
     'import <tarball> [<ref>]', None),
    ('commit', cmd_commit, "Create an image from a container's current state",
     'commit <container> [<ref>]', None),
    ('search', cmd_search, 'Search the docker.io registry for images',
     'search <term>', None),
    ('login', cmd_login, 'Log in to a registry (credentials stored in the authfile)',
     'login [-u user] [-p pass | --password-stdin] [-a authfile] [<registry>]', None),
    ('logout', cmd_logout, 'Remove registry credentials from the authfile',
     'logout [-a authfile] [<registry>]', None),
    ('rename', cmd_rename, 'Rename a container',
     'rename <container> <new-name>', None),
]

COMMANDS = {name: handler for name, handler, _h, _u, _g in _ENTRIES
            if handler is not None}
COMMAND_HELP = {name: help_ for name, _fn, help_, _u, _g in _ENTRIES}
COMMAND_USAGE = {name: usage for name, _fn, _h, usage, _g in _ENTRIES}
GROUP_SUBCOMMANDS = {name: list(group) for name, _fn, _h, _u, group in _ENTRIES
                     if group}
