"""CLI `exec` command (delegates execution to lib.runtime)."""

import argparse
import sys

from lib.cliutil import _opt, _parse_simple_flags, die_error
from lib.runtime import ContainerRuntime
from lib.store import Store


EXEC_VALUE_OPTS = ("e", "env", "w", "workdir")


EXEC_BOOL_OPTS = ("it", "ti", "i", "t", "d", "interactive", "tty")


def cmd_exec(rt: ContainerRuntime, store: Store, args):
    opts, pos = _parse_simple_flags(
        "exec", args.rest or [],
        value_opts=EXEC_VALUE_OPTS, multi_opts=("e", "env"),
        bool_opts=EXEC_BOOL_OPTS, stop_at_first_pos=True)
    if not pos:
        die_error("exec requires the name or ID of a container or the "
                  "--latest or --cidfile flag")
    env = opts.get("e") or opts.get("env")
    workdir = _opt(opts, "w", "workdir")
    name, command = pos[0], pos[1:]
    return rt.exec(name, command, env=env or None, workdir=workdir)

