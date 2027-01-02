"""Container lifecycle commands: run/create/start/stop/rm/kill/restart/wait/rename."""

import argparse
import os

from lib import engine
from lib.cliutil import (
    _for_each_name, _normalize_signal, _opt, _parse_simple_flags,
    _parse_timeout, die_usage, group_sub)
from lib.runtime import ContainerRuntime
from lib.store import Store


def _parse_network_opts(spec: str):
    """'<net>:alias=a,b' -> (net, [a, b]); captures compose service aliases."""
    netname, sep, opts = spec.partition(":")
    aliases = []
    if sep:
        for opt in opts.split(","):
            k, _, v = opt.partition("=")
            if k.strip() == "alias" and v:
                aliases.extend(x for x in v.split(",") if x)
    return (netname or "host"), aliases


RUN_VALUE_OPTS = ("name", "network", "net", "entrypoint", "label",
                   "mount", "v", "volume", "p", "publish", "e", "env",
                   "w", "workdir", "hostname", "pod")


RUN_BOOL_OPTS = ("d", "detach", "rm", "it", "ti", "t", "i", "tty",
                 "interactive")


RUN_MULTI_OPTS = ("label", "mount", "v", "volume", "p", "publish",
                  "e", "env")


RUN_UNKNOWN_VALUE_OPTS = ("user", "memory", "cpus", "restart",
                          "stop-signal", "stop-timeout", "health-cmd",
                          "health-interval", "label-file")


def parse_run_args(argv: list) -> dict:
    """Parse run/create flags table-style. Options are parsed only up to
    the image name; everything after the image belongs to the container
    command (podman semantics), so container flags like `sh -e` work.
    Unknown flags before the image are tolerated (compose passes many)."""
    args = {
        "detach": False, "rm": False, "name": None, "network": "host",
        "env": [], "mounts": [], "command": [], "workdir": None,
        "image_ref": None, "hostname": None, "pod": None, "ports": [],
        "labels": {}, "aliases": [],
    }
    ordered = []
    opts, pos = _parse_simple_flags(
        "run", argv,
        value_opts=RUN_VALUE_OPTS, bool_opts=RUN_BOOL_OPTS,
        multi_opts=RUN_MULTI_OPTS,
        stop_at_first_pos=True, ignore_unknown=True,
        unknown_value_opts=RUN_UNKNOWN_VALUE_OPTS,
        order=ordered)
    args["detach"] = bool(_opt(opts, "d", "detach"))
    args["rm"] = bool(opts.get("rm"))
    args["name"] = _opt(opts, "name")
    net_spec = _opt(opts, "network", "net")
    if net_spec is not None:
        args["network"], args["aliases"] = _parse_network_opts(net_spec)
    entrypoint = _opt(opts, "entrypoint")
    if entrypoint is not None:
        args["entrypoint"] = entrypoint
    for name, val in ordered:
        if name == "label":
            k, _, v = val.partition("=")
            args["labels"][k] = v
        elif name in ("e", "env"):
            args["env"].append(val)
        elif name == "mount":
            args["mounts"].append(parse_mount_string(val))
        elif name in ("v", "volume"):
            args["mounts"].append(parse_mount(val))
        elif name in ("p", "publish"):
            args["ports"].append(val)
    args["workdir"] = _opt(opts, "w", "workdir")
    args["hostname"] = _opt(opts, "hostname")
    args["pod"] = _opt(opts, "pod")
    if pos:
        args["image_ref"] = pos[0]
        args["command"] = pos[1:]
    if args["name"] is None and args["image_ref"]:
        import re
        base = re.split("[/:]", args["image_ref"])[-1] or "podwisp"
        args["name"] = f"{base}-{os.getpid()}"
    return args


def parse_mount_string(mount_str: str) -> dict:
    """Parse --mount type=volume|bind,source=...,destination=...,readonly style."""
    fields = {}
    for part in mount_str.split(","):
        k, _, v = part.partition("=")
        fields[k.strip()] = v.strip()
    mtype = fields.get("type", "volume")
    dst = fields.get("destination") or fields.get("target") or fields.get("dst")
    if not dst:
        raise ValueError(f"bad mount: {mount_str} (missing destination)")
    if mtype == "volume":
        src = fields.get("source") or fields.get("src")
        return {"source": src, "destination": dst,
                "rw": "readonly" not in fields, "volume": src}
    src = fields.get("source") or fields.get("src") or ""
    return {"source": os.path.abspath(os.path.expanduser(src)), "destination": dst,
            "rw": "readonly" not in fields}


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


def cmd_run(rt: ContainerRuntime, store: Store, args, create_only=False):
    ra = parse_run_args(args.rest)
    if not ra["image_ref"]:
        die_usage("run", "image required")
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


def cmd_rm(rt: ContainerRuntime, store: Store, args):
    opts, names = _parse_simple_flags(
        "rm", args.rest or [], value_opts=("t", "time"), bool_opts=("f", "force"))
    force = bool(_opt(opts, "f", "force"))
    return _for_each_name(
        names, lambda n: engine.remove_container(rt, n, force=force))


def cmd_stop(rt: ContainerRuntime, store: Store, args):
    opts, names = _parse_simple_flags(
        "stop", args.rest or [], value_opts=("t", "time"))
    timeout = None
    if _opt(opts, "t", "time") is not None:
        timeout = _parse_timeout("stop", _opt(opts, "t", "time"))

    def _stop_one(name):
        print(engine.stop_container(rt, name, timeout=timeout))
    return _for_each_name(names, _stop_one)


def cmd_wait(rt: ContainerRuntime, store: Store, args):
    _opts, names = _parse_simple_flags(
        "wait", args.rest or [], value_opts=("c", "condition"))
    condition = _opt(_opts, "c", "condition")
    return _for_each_name(
        names, lambda n: print(engine.wait_container(rt, n, condition)))


def cmd_start(rt: ContainerRuntime, store: Store, args):
    _opts, names = _parse_simple_flags(
        "start", args.rest or [], bool_opts=("a", "attach"))
    return _for_each_name(
        names, lambda n: print(engine.start_container(rt, n)))


def cmd_kill(rt: ContainerRuntime, store: Store, args):
    opts, names = _parse_simple_flags(
        "kill", args.rest or [], value_opts=("s", "signal"))
    sig = _normalize_signal("kill", _opt(opts, "s", "signal") or "TERM")

    return _for_each_name(
        names, lambda n: engine.stop_container(rt, n, signal=sig))


def cmd_restart(rt: ContainerRuntime, store: Store, args):
    _opts, names = _parse_simple_flags(
        "restart", args.rest or [], value_opts=("t", "time"))
    return _for_each_name(
        names, lambda n: print(engine.restart_container(rt, n)))


def cmd_rename(rt: ContainerRuntime, store: Store, args):
    pos = [a for a in args.rest if not (a.startswith("-") and a != "--")]
    if len(pos) != 2:
        die_usage("rename", "rename <container> <new-name>")
    rt.rename(pos[0], pos[1])
    return 0


_CONTAINER_DELEGATE = {"ls": "ps", "ps": "ps"}


def cmd_container(rt: ContainerRuntime, store: Store, args):
    """podman container group: delegate to the same-named top-level command;
    prune cleans up non-running containers."""
    sub = group_sub(args)
    rest = (args.rest or [])[1:]
    if sub == "prune":
        for name in [n for n, m in rt.list().items()
                     if rt.status(n) != "running"]:
            rt.delete(name)
            print(name)
        return 0
    from lib.commands import COMMANDS
    target = _CONTAINER_DELEGATE.get(sub, sub)
    if target not in COMMANDS:
        die_usage("container", f"unsupported subcommand: {sub}")
    return COMMANDS[target](rt, store,
                            argparse.Namespace(command=target, rest=rest))

