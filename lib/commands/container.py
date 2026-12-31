"""Container lifecycle/query commands (run/ps/inspect/exec/logs/cp/...)."""

import argparse
import json
import os
import shutil
import subprocess
import sys

from lib import engine
from lib.cliutil import _for_each_name, _normalize_signal, _opt, \
    _parse_simple_flags, _parse_timeout, die, die_usage, group_sub, \
    no_such_container, rel_time
from lib.runtime import ContainerRuntime, RuntimeError_
from lib.store import Store
from lib.util import read_tail_lines, wait_until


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


def parse_run_args(argv: list) -> dict:
    """Manually parse run/create flags (tolerant of podman/docker style)."""
    args = {
        "detach": False, "rm": False, "name": None, "network": "host",
        "env": [], "mounts": [], "command": [], "workdir": None,
        "image_ref": None, "hostname": None, "pod": None, "ports": [],
        "labels": {}, "aliases": [],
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
        elif a.startswith("--name="):
            args["name"] = a.split("=", 1)[1]
        elif a in ("--network", "--net"):
            i += 1
            # podman network mode may carry options: "<net>:alias=x" → net
            args["network"], args["aliases"] = _parse_network_opts(argv[i])
        elif a == "--network=host" or a == "--net=host":
            args["network"] = "host"
        elif a.startswith("--network=") or a.startswith("--net="):
            args["network"], args["aliases"] = _parse_network_opts(
                a.split("=", 1)[1])
        elif a in ("--entrypoint",) and args["image_ref"] is None:
            i += 1
            args["entrypoint"] = argv[i]
        elif a.startswith("--entrypoint=") and args["image_ref"] is None:
            args["entrypoint"] = a.split("=", 1)[1]
        elif a in ("--label",) and args["image_ref"] is None:
            i += 1
            k, _, v = argv[i].partition("=")
            args["labels"][k] = v
        elif a.startswith("--label=") and args["image_ref"] is None:
            k, _, v = a.split("=", 1)[1].partition("=")
            args["labels"][k] = v
        elif a in ("-e", "--env"):
            i += 1
            args["env"].append(argv[i])
        elif a.startswith("--env="):
            args["env"].append(a.split("=", 1)[1])
        elif a == "--mount" and args["image_ref"] is None:
            i += 1
            args["mounts"].append(parse_mount_string(argv[i]))
        elif a.startswith("--mount=") and args["image_ref"] is None:
            args["mounts"].append(parse_mount_string(a.split("=", 1)[1]))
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
                if a in ("--entrypoint", "--user", "--memory", "--cpus",
                         "--restart", "--stop-signal", "--stop-timeout",
                         "--health-cmd", "--health-interval", "--label-file"):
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


def _container_id(name: str) -> str:
    return engine.container_id(name)


def _ps_status(status: str, created: str) -> str:
    """podman-style STATUS column: 'Up 1 day' / 'Exited 1 day ago'.

    The exit code is not tracked, so the Exited form omits it."""
    up = created[:-4] if created.endswith(" ago") else created
    if status == "running":
        return f"Up {up}" if created != "-" else "Up"
    if status in ("stopped", "exited"):
        return f"Exited {created}" if created != "-" else "Exited"
    return status


def cmd_ps(rt: ContainerRuntime, store: Store, args):
    opts, _pos = _parse_simple_flags(
        "ps", args.rest or [], value_opts=("f", "format", "filter"),
        bool_opts=("a", "all", "q", "quiet"), multi_opts=("filter",))
    fmt = _opt(opts, "f", "format")
    if fmt is None and _opt(opts, "q", "quiet"):
        fmt = "{{.ID}}"
    all_ = bool(_opt(opts, "a", "all"))
    filters = {}
    for val in opts.get("filter", []):
        k, _, v = val.partition("=")
        if k == "label":
            filters[v.partition("=")[0]] = v.partition("=")[2]

    rows = []
    for entry in engine.list_containers(rt):
        name, meta, status = entry["name"], entry["meta"], entry["status"]
        labels = meta.get("labels") or {}
        if any(labels.get(k) != v for k, v in filters.items()):
            continue
        if not all_ and status != "running":
            continue
        command = meta.get("command") or []
        created = rel_time(meta["created_at"]) if meta.get("created_at") else "-"
        ports = " ".join(meta.get("ports") or []) or "-"
        rows.append({
            "Id": _container_id(name),
            "Names": [name],
            "Image": meta.get("image_ref") or meta["image"],
            "Command": (" ".join(command)[:40] or "-") if command else "-",
            "CreatedAt": created,
            "State": status,
            "Status": _ps_status(status, created),
            "Exited": status not in ("running", "created"),
            "Ports": ports,
            "Labels": labels,
        })
    if fmt == "json":
        print(json.dumps(rows))
        return
    if fmt:
        print("\n".join(engine.render_template(fmt, r) for r in rows))
        return
    print(f"{'CONTAINER ID':<16}{'IMAGE':<24}{'COMMAND':<42}"
          f"{'CREATED':<20}{'STATUS':<24}{'PORTS':<20}{'NAMES'}")
    for r in rows:
        print(f"{r['Id'][:12]:<16}{r['Image'][:23]:<24}{r['Command'][:41]:<42}"
              f"{r['CreatedAt']:<20}{r['Status']:<24}{r['Ports']:<20}{r['Names'][0]}")


def _tmpl_eval(fmt: str, obj) -> str:
    """Evaluate a small {{.Field.Sub}} Go-template subset against an inspect
    object; 'json'/empty/unknown templates fall back to the full JSON dump."""
    import re
    if not fmt or fmt == "json":
        return json.dumps(obj, indent=2)
    m = re.fullmatch(r"\{\{\.([A-Za-z_][A-Za-z0-9_.]*)\}\}", fmt.strip())
    if not m:
        return json.dumps(obj, indent=2)
    cur = obj
    for part in m.group(1).split("."):
        cur = cur.get(part) if isinstance(cur, dict) else None
    if isinstance(cur, (dict, list)):
        return json.dumps(cur, indent=2)
    return "" if cur is None else str(cur)


def _port_bindings(ports):
    return engine.port_bindings(ports)


def _rfc3339(ts):
    return engine.rfc3339(ts)


def cmd_inspect(rt: ContainerRuntime, store: Store, args):
    opts, names = _parse_simple_flags(
        "inspect", args.rest or [],
        value_opts=("f", "format", "t", "type"),
        bool_opts=("a", "all", "s", "size", "l", "latest"))
    fmt = _opt(opts, "f", "format")
    typ = _opt(opts, "t", "type")

    if not names:
        die_usage("inspect", "at least one name is required")

    # ---------- image inspect (podman-shaped) ----------
    if typ == "image":
        if fmt == "{{.Id}}":
            for img in names:
                print(store.resolve(img))
            return 0
        out = []
        for img in names:
            img_id = store.resolve(img)
            try:
                oci = (store.image_config(img_id) or {}).get("config") or {}
            except OSError:
                oci = {}
            out.append({
                "Id": img_id,
                "RepoTags": [] if re.fullmatch(r"(sha256:)?[0-9a-f]{64}", img)
                             else [img],
                "Created": oci.get("created") or "",
                "Architecture": oci.get("architecture") or "amd64",
                "Os": oci.get("os") or "linux",
                "Config": oci.get("config") or {},
                "Rootfs": {"Type": "layers",
                           "Layers": (oci.get("rootfs") or {})
                           .get("diff_ids", [])},
            })
        if fmt and fmt != "json" and "{{" in fmt:
            for obj in out:
                print(_tmpl_eval(fmt, obj))
        else:
            print(json.dumps(out, indent=2))
        return 0

    # ---------- container inspect (podman-shaped, via shared engine) ----------
    if fmt == "{{.State.Status}}":
        for name in names:
            obj = engine.inspect_container(rt, store, name)
            print(obj["State"]["Status"] if obj else no_such_container(name))
        return 0
    out = []
    for name in names:
        obj = engine.inspect_container(rt, store, name)
        if obj is None:
            no_such_container(name)
        out.append(obj)
    if fmt and fmt != "json" and "{{" in fmt:
        for obj in out:
            print(_tmpl_eval(fmt, obj))
    else:
        print(json.dumps(out, indent=2))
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
    return _for_each_name(names, lambda n: print(engine.wait_container(rt, n)))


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


def cmd_exec(rt: ContainerRuntime, store: Store, args):
    opts, pos = _parse_simple_flags(
        "exec", args.rest or [],
        value_opts=("e", "env", "w", "workdir"), multi_opts=("e", "env"),
        bool_opts=("it", "ti", "i", "t", "d", "interactive", "tty"),
        stop_at_first_pos=True)
    if not pos:
        die_usage("exec", "container required")
    env = opts.get("e") or opts.get("env")
    workdir = _opt(opts, "w", "workdir")
    name, command = pos[0], pos[1:]
    return rt.exec(name, command, env=env or None, workdir=workdir)


def cmd_restart(rt: ContainerRuntime, store: Store, args):
    _opts, names = _parse_simple_flags(
        "restart", args.rest or [], value_opts=("t", "time"))
    return _for_each_name(
        names, lambda n: print(engine.restart_container(rt, n)))


def cmd_port(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    pos = [a for a in rest if not (a.startswith("-") and a != "--")]
    if not pos:
        die_usage("port", "port <container> [port[/proto]]")
    name = pos[0]
    meta = rt.get(name)
    if not meta:
        no_such_container(name)
    want = pos[1] if len(pos) > 1 else None
    for p in meta.get("ports", []):
        parts = p.split(":")
        host, ctr = parts[-2], parts[-1]
        proto = "tcp"
        if "/" in ctr:
            ctr, proto = ctr.split("/", 1)
        if want and want not in (ctr, f"{ctr}/{proto}"):
            continue
        print(f"{ctr}/{proto} -> 0.0.0.0:{host}")
    return 0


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


def _resolve_container_path(rt: ContainerRuntime, store: Store, name: str,
                            cpath: str, create: bool = False):
    """cp-specific: container path -> host path.

    Priority: bind-mount destination prefix (lands directly in the host
    source dir) > the upper writable layer (a running container's live
    changes) > the image rootfs (unmodified lower files). With create=True
    this is a cp-IN destination: prefer the mount, else create inside upper.
    """
    meta = rt.get(name)
    if not meta:
        no_such_container(name)
    rel = os.path.normpath(cpath.lstrip("/"))
    if rel in (".", "/"):
        rel = ""
    for m in meta.get("mounts", []):
        dest = m["destination"].strip("/")
        if rel == dest or (dest and rel.startswith(dest + "/")):
            sub = rel[len(dest):].lstrip("/")
            return os.path.join(m["source"], sub) if sub else m["source"]
    upper = os.path.join(rt.bundles, name, "upper")
    image_rootfs = store.image_dir(meta["image"]) + "/rootfs"
    if create:
        return os.path.join(upper, rel) if rel else upper
    for base in (upper, image_rootfs):
        host = os.path.join(base, rel) if rel else base
        if os.path.exists(host):
            return host
    return os.path.join(upper, rel) if rel else upper


def _copy_tree(src: str, dst: str):
    """podman cp semantics: when dst exists and is a directory, copy into
    dst/<basename>."""
    import shutil as _shutil
    target = dst
    if os.path.isdir(dst):
        target = os.path.join(dst, os.path.basename(src.rstrip("/")))
    if os.path.isdir(src):
        _shutil.copytree(src, target, symlinks=True, dirs_exist_ok=True)
    else:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        _shutil.copy2(src, target)


def cmd_cp(rt: ContainerRuntime, store: Store, args):
    rest = [a for a in args.rest if not (a.startswith("-") and a != "--")]
    if len(rest) != 2:
        die_usage("cp", "cp [container:]src [container:]dest")
    src, dest = rest

    def split(spec):
        name, sep, p = spec.partition(":")
        return (name, p) if sep else (None, spec)

    src_ctr, src_path = split(src)
    dst_ctr, dst_path = split(dest)
    if bool(src_ctr) == bool(dst_ctr):
        die_usage("cp", "exactly one of src/dest must be a container path "
                        "(format container:path)")
    if src_ctr:
        host_src = _resolve_container_path(rt, store, src_ctr, src_path)
        if not os.path.exists(host_src):
            die(f"no such file or directory: {src_path} (in {src_ctr})")
        _copy_tree(host_src, dst_path)
    else:
        if not os.path.exists(src_path):
            die(f"no such file or directory: {src_path}")
        _copy_tree(src_path, _resolve_container_path(rt, store, dst_ctr,
                                                     dst_path, create=True))
    return 0


def cmd_top(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    pos = [a for a in rest if not (a.startswith("-") and a != "--")]
    if not pos:
        die_usage("top", "top <container> [ps-flags...]")
    name = pos[0]
    ps_args = pos[1:] or ["ps", "-ef"]
    return cmd_exec(rt, store, argparse.Namespace(command="exec",
                                                  rest=[name] + ps_args))


def cmd_logs(rt: ContainerRuntime, store: Store, args):
    """podman logs subset: line-stamped merged stdout+stderr."""
    import re
    import time
    from datetime import datetime
    opts, names = _parse_simple_flags(
        "logs", args.rest or [],
        value_opts=("tail", "n", "since", "until"),
        bool_opts=("f", "follow", "l", "latest", "t", "timestamps",
                   "names", "color", "details"))
    tail = _opt(opts, "tail", "n")
    follow = bool(_opt(opts, "f", "follow"))
    latest = bool(_opt(opts, "l", "latest"))
    timestamps = bool(_opt(opts, "t", "timestamps"))
    since = _opt(opts, "since")
    until = _opt(opts, "until")

    ts_re = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?"
                       r"(?:Z|[+-]\d{2}:\d{2})) (.*)$")

    def parse_ts(v):
        v = v.strip()
        try:
            return float(v)  # unix timestamp
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
        parts = re.findall(r"(\d+)(ms|[smhd])", v)
        if parts and "".join(n + u for n, u in parts) == v:
            secs = 0.0
            for n, u in parts:
                secs += int(n) * {"ms": 0.001, "s": 1, "m": 60,
                                  "h": 3600, "d": 86400}[u]
            return time.time() - secs
        die_usage("logs", f"invalid time: {v}")

    since_ts = parse_ts(since) if since else None
    until_ts = parse_ts(until) if until else None

    if latest and not names:
        ctrs = rt.list()
        if not ctrs:
            die("no containers")
        names = [max(ctrs, key=lambda n: ctrs[n].get("created_at") or 0)]
    if len(names) != 1:
        die_usage("logs", "exactly one container name is required")
    name = names[0]
    if not rt.get(name):
        no_such_container(name)
    log = rt.log_path(name)
    tail_n = None
    if tail is not None:
        try:
            tail_n = int(tail)
        except ValueError:
            die_usage("logs", f"invalid --tail value: {tail}")

    def prepare(raw_line):
        """Filter (since/until) and transform a line per the flags; returns
        the output text or None."""
        nl = "\n" if raw_line.endswith("\n") else ""
        body = raw_line[:-1] if nl else raw_line
        m = ts_re.match(body)
        ts = None
        if m:
            try:
                ts = datetime.fromisoformat(
                    m.group(1).replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = None
        if since_ts is not None and (ts is None or ts < since_ts):
            return None
        if until_ts is not None and (ts is not None and ts > until_ts):
            return None
        if timestamps or not m:
            return body + nl
        return m.group(2) + nl

    pos = 0
    if os.path.exists(log):
        if tail_n is not None and tail_n <= 0:
            pass  # --tail 0: no historical lines
        elif tail_n is not None and since_ts is None and until_ts is None:
            # bounded read: last N raw lines from EOF, not the whole log
            lines = read_tail_lines(log, tail_n)
            out = [t for t in (prepare(l) for l in lines) if t is not None]
            sys.stdout.write("".join(out))
        elif tail_n is not None:
            # filtered tail: read backwards in doubling windows until N
            # prepared lines are collected or the whole file was scanned
            want = max(tail_n, 1)
            prepared = []
            while True:
                raw_lines = read_tail_lines(log, want)
                prepared = [t for t in (prepare(l) for l in raw_lines)
                            if t is not None]
                if len(prepared) >= tail_n or len(raw_lines) < want:
                    break
                want *= 2
            sys.stdout.write("".join(prepared[-tail_n:]))
        else:
            # stream line by line: no full-file read (constant memory)
            with open(log, "r", errors="replace") as f:
                for line in f:
                    t = prepare(line)
                    if t is not None:
                        sys.stdout.write(t)
        sys.stdout.flush()
        pos = os.path.getsize(log)
    if not follow:
        return 0
    pending = b""
    while True:
        if os.path.exists(log):
            size = os.path.getsize(log)
            if size < pos:  # log re-created (container removed and restarted)
                pos = 0
                pending = b""
            if size > pos:
                with open(log, "rb") as f:
                    f.seek(pos)
                    pending += f.read()
                pos = size
                *done, pending = pending.split(b"\n")
                for b_line in done:
                    t = prepare(b_line.decode("utf-8", "replace"))
                    if t is not None:
                        sys.stdout.write(t)
                sys.stdout.flush()
        if rt.status(name) not in ("running", "created"):
            # final partial line, then exit like podman when the ctr stops
            if pending:
                t = prepare(pending.decode("utf-8", "replace"))
                if t is not None:
                    sys.stdout.write(t)
            break
        time.sleep(0.3)
    return 0


