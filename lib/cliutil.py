"""CLI presentation helpers shared by command modules: error exits,
group-subcommand dispatch, simple flag parsing, help/usage tables."""

import sys

from lib import engine
from lib.runtime import NoSuchContainerError, RuntimeError_, no_such_container_msg


def _tables():
    """Lazy table lookup (lib.commands imports command modules that import
    this module, so tables are imported at call time)."""
    from lib.commands import COMMAND_HELP, COMMAND_USAGE, GROUP_SUBCOMMANDS
    return COMMAND_HELP, COMMAND_USAGE, GROUP_SUBCOMMANDS


def print_group_help(cmd):
    """Bare group command (podman network / volume / ...): show help, exit 0."""
    COMMAND_HELP, COMMAND_USAGE, GROUP_SUBCOMMANDS = _tables()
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
    _h, _u, GROUP_SUBCOMMANDS = _tables()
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
    _h, COMMAND_USAGE, _g = _tables()
    print(f"podwisp: {msg}", file=sys.stderr)
    print(f"Usage: podwisp {COMMAND_USAGE.get(cmd, cmd)}", file=sys.stderr)
    print(f"See 'podwisp {cmd} --help' for details.", file=sys.stderr)
    sys.exit(125)


def _parse_simple_flags(cmd, rest, value_opts=(), bool_opts=(), multi_opts=(), stop_at_first_pos=False, ignore_unknown=False, unknown_value_opts=(), order=None):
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
        if order is not None:
            order.append((name, val))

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
                if name in unknown_value_opts and not eq and i + 1 < len(rest):
                    i += 1  # skip the unknown option's value too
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


