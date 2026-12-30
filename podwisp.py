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
        "labels": {},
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
            args["network"] = argv[i].split(":")[0]
        elif a == "--network=host" or a == "--net=host":
            args["network"] = "host"
        elif a.startswith("--network=") or a.startswith("--net="):
            args["network"] = a.split("=", 1)[1].split(":")[0]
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
    rest = args.rest
    fmt = None
    filters = {}
    all_ = False
    i = 0
    while i < len(rest):
        a = rest[i]
        if a.startswith("--format="):
            fmt = a.split("=", 1)[1]
        elif a in ("-f", "--format"):
            i += 1
            fmt = rest[i]
        elif a.startswith("--filter"):
            if "=" in a:
                val = a.split("=", 1)[1]
            else:
                i += 1
                val = rest[i]
            k, _, v = val.partition("=")
            if k == "label":
                filters[v.partition("=")[0]] = v.partition("=")[2]
        elif a in ("-a", "--all"):
            all_ = True
        elif a in ("-q", "--quiet"):
            fmt = "{{.ID}}" if fmt is None else fmt
        elif a.startswith("-") and a != "--":
            die_usage("ps", f"Unknown option: {a}")
        i += 1

    ctrs = rt.list()
    rows = []
    for name, meta in ctrs.items():
        status = rt.status(name) if meta["status"] == "running" else meta["status"]
        labels = meta.get("labels") or {}
        if any(labels.get(k) != v for k, v in filters.items()):
            continue
        if not all_ and status != "running":
            continue
        command = meta.get("command") or []
        created = rel_time(meta["created_at"]) if meta.get("created_at") else "-"
        ports = " ".join(meta.get("ports") or []) or "-"
        rows.append({
            "Id": name,
            "Names": [name],
            "Image": meta.get("image_ref") or meta["image"],
            "Command": (" ".join(command)[:40] or "-") if command else "-",
            "CreatedAt": created,
            "State": status,
            "Status": (f"Up {created}" if created != "-" else "Up")
                      if status == "running" else status,
            "Exited": status not in ("running", "created"),
            "Ports": ports,
            "Labels": labels,
        })
    if fmt == "json":
        print(json.dumps(rows))
        return
    if fmt:
        import re
        def field(m):
            key = m.group(1).lstrip(".")
            for r in rows:
                v = r.get(key if key != "ID" else "Id", "")
                return v if not isinstance(v, list) else v[0]
            return ""
        out = []
        for r in rows:
            out.append(re.sub(r"\{\{(.*?)\}\}", field, fmt))
        print("\n".join(out))
        return
    print(f"{'CONTAINER ID':<42}{'IMAGE':<24}{'COMMAND':<42}"
          f"{'CREATED':<20}{'STATUS':<24}{'PORTS':<20}{'NAMES'}")
    for r in rows:
        print(f"{r['Names'][0]:<42}{r['Image'][:23]:<24}{r['Command'][:41]:<42}"
              f"{r['CreatedAt']:<20}{r['Status']:<24}{r['Ports']:<20}{r['Names'][0]}")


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
        elif a.startswith("--type="):
            typ = a.split("=", 1)[1]
        elif a in ("-t", "--type"):
            # podman-compose 形式：inspect -t image -f {{.Id}} <name>
            i += 1
            typ = rest[i]
        elif a.startswith("-t"):
            typ = a[2:]
        elif a.startswith("-") and a != "--":
            die_usage("inspect", f"Unknown option: {a}")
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
    rest = args.rest
    force = False
    names = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-f", "--force"):
            force = True
        elif a in ("-t", "--time"):
            i += 1
        elif a.startswith("-") and a != "--":
            die_usage("rm", f"Unknown option: {a}")
        else:
            names.append(a)
        i += 1
    for name in names:
        if force:
            try:
                rt.stop(name)
            except Exception:
                pass
        rt.delete(name)
    return 0


def cmd_stop(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    names = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-t", "--time"):
            i += 1
        elif a.startswith("--time="):
            pass
        elif a.startswith("-") and a != "--":
            die_usage("stop", f"Unknown option: {a}")
        else:
            names.append(a)
        i += 1
    for name in names:
        rt.stop(name)
        print(name)


def cmd_wait(rt: ContainerRuntime, store: Store, args):
    import time
    rest = args.rest
    names = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-c", "--condition"):
            i += 1
        elif a.startswith("--condition="):
            pass
        elif a.startswith("-") and a != "--":
            die_usage("wait", f"Unknown option: {a}")
        else:
            names.append(a)
        i += 1
    for name in names:
        while rt.status(name) == "running":
            time.sleep(0.5)
        print(name)


def rel_time(ts: float) -> str:
    """podman-style relative time: '2 hours ago'."""
    import time
    delta = max(0, int(time.time() - ts))
    for unit, secs in (("second", 1), ("minute", 60), ("hour", 60 * 60),
                       ("day", 24 * 60 * 60), ("week", 7 * 24 * 60 * 60),
                       ("month", 30 * 24 * 60 * 60), ("year", 365 * 24 * 60 * 60)):
        if delta < secs * 2 or unit == "year":
            n = max(1, delta // secs)
            return f"{n} {unit}{'s' if n != 1 else ''} ago"


def cmd_images(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    fmt = None
    quiet = False
    i = 0
    while i < len(rest):
        a = rest[i]
        if a.startswith("--format="):
            fmt = a.split("=", 1)[1]
        elif a in ("--format",):
            i += 1
            fmt = rest[i]
        elif a in ("-q", "--quiet"):
            quiet = True
        elif a.startswith("-") and a != "--":
            die_usage("images", f"Unknown option: {a}")
        i += 1
    def parse_ref_display(fn):
        """ref 文件名 -> (repository, tag 显示)。

        文件名 = 原始引用.replace("/", "_")(斜杠信息已丢失):digest 引用先按
        "@" 分离;tag 按最后一个 ":" 切;"/" 的还原仅在首段呈 registry 形态
        (含 "." 或 ":")时进行,避免 speaking-app_api 这类本名含 "_" 的引用
        被误拆。digest 在 TAG 列截断显示。
        """
        body, at, digest = fn.partition("@")
        repo_file, sep, tag = body.rpartition(":")
        if not sep:
            repo_file, tag = body, ""
        first = repo_file.split("_", 1)[0]
        repo = repo_file.replace("_", "/") \
            if ("." in first or ":" in first) else repo_file
        if at:
            tag = "@" + digest[:19]
        return repo, tag

    rows = []
    for fn in sorted(os.listdir(store.refs)):
        with open(os.path.join(store.refs, fn)) as f:
            img_id = f.read().strip().replace("sha256:", "")
        repo, tag = parse_ref_display(fn)
        img_dir = os.path.join(store.images, ("sha256:" + img_id).replace(":", "_"))
        try:
            created = rel_time(os.stat(os.path.join(img_dir, "rootfs")).st_mtime)
        except OSError:
            created = "-"
        try:
            size = subprocess.run(["du", "-sh", img_dir], capture_output=True,
                                  text=True).stdout.split()[0]
        except (OSError, IndexError):
            size = "-"
        rows.append({"Repository": repo, "Tag": tag, "ID": img_id[:12],
                     "Created": created, "Size": size, "IDFull": img_id})
    if quiet:
        for r in rows:
            print(r["IDFull"])
        return 0
    if fmt == "json":
        print(json.dumps([{k: r[k] for k in
                           ("IDFull", "Repository", "Tag", "Created", "Size")}
                          for r in rows]))
        return 0
    if fmt:
        import re
        def field(m):
            key = m.group(1).lstrip(".")
            return next((r.get(key, "") for r in rows), "")
        print("\n".join(re.sub(r"\{\{(.*?)\}\}", field, fmt) for r in rows))
        return 0
    headers = ("REPOSITORY", "TAG", "IMAGE ID", "CREATED", "SIZE")
    keys = ("Repository", "Tag", "ID", "Created", "Size")
    widths = [max([len(h)] + [len(str(r[k])) for r in rows])
              for h, k in zip(headers, keys)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    for r in rows:
        print("  ".join(str(r[k]).ljust(w)
                        for k, w in zip(keys, widths)).rstrip())


def cmd_rmi(rt: ContainerRuntime, store: Store, args):
    """podman rmi subset: untag refs, delete image dir when last ref.

    -f 允许删除被非运行容器占用的镜像;running 容器的 overlay lowerdir
    直指镜像 rootfs,即使 -f 也拒绝(避免破坏在跑栈)。blobs/ 为共享层池,
    不随镜像删除。
    """
    import shutil as _shutil
    rest = args.rest
    force = False
    all_ = False
    refs = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-f", "--force"):
            force = True
        elif a in ("-a", "--all"):
            all_ = True
        elif a.startswith("-") and a != "--":
            die_usage("rmi", f"Unknown option: {a}")
        else:
            refs.append(a)
        i += 1

    used = {}
    for cname, meta in rt.list().items():
        used.setdefault(meta.get("image"), []).append(cname)
    # 防御:containers.json 可能与实际运行态脱节(如被外部清空),bundle
    # 目录的 meta.json 记录了每个容器的镜像,一并纳入占用表
    if os.path.isdir(rt.bundles):
        for fname in os.listdir(rt.bundles):
            mpath = os.path.join(rt.bundles, fname, "meta.json")
            if not os.path.isfile(mpath):
                continue
            try:
                with open(mpath) as f:
                    bmeta = json.load(f)
                used.setdefault(bmeta.get("image"), []).append(fname)
            except (OSError, ValueError):
                pass

    def ref_targets():
        out = {}
        if os.path.isdir(store.refs):
            for fname in os.listdir(store.refs):
                path = os.path.join(store.refs, fname)
                if os.path.isfile(path):
                    with open(path) as f:
                        out[fname] = f.read().strip()
        return out

    def check_not_in_use(img_id):
        """podman 语义:失败的 rmi 不改动任何状态,检查须在 untag 前。"""
        using = sorted(set(used.get(img_id) or []))
        running = [c for c in using if rt.status(c) == "running"]
        if running:
            die(f"image used by running container(s): {', '.join(running)}")
        if using and not force:
            die(f"image used by container(s): {', '.join(using)}")

    def remove_image(img_id):
        img_dir = os.path.join(store.images, img_id.replace(":", "_"))
        if os.path.isdir(img_dir):
            _shutil.rmtree(img_dir)
            print(f"Deleted: {img_id}")

    if all_ and not refs:
        refs = list(ref_targets().keys())
        if not refs:
            die("no images to remove")
    for ref in refs:
        ref_file = os.path.join(store.refs, ref.replace("/", "_"))
        if os.path.isfile(ref_file):
            with open(ref_file) as f:
                img_id = f.read().strip()
        else:
            hexpart = ref.removeprefix("sha256:").lower()
            if len(hexpart) != 64 or \
                    not all(c in "0123456789abcdef" for c in hexpart):
                die(f"no such image: {ref}")
            img_id = "sha256:" + hexpart
        check_not_in_use(img_id)
        # id 形式(rmi <id>)会连同其余 tag 一起 untag;tag 形式仅当无其他
        # ref 指向同一 id 时才删除镜像目录
        if os.path.isfile(ref_file):
            os.unlink(ref_file)
            print(f"Untagged: {ref}")
        for fn, iid in list(ref_targets().items()):
            if iid == img_id:
                os.unlink(os.path.join(store.refs, fn))
                print(f"Untagged: {fn}")
        remove_image(img_id)
    return 0


def cmd_image(rt: ContainerRuntime, store: Store, args):
    sub = group_sub(args)
    rest = (args.rest or [])[1:]
    if sub == "ls":
        cmd_images(rt, store, argparse.Namespace(command="images", rest=rest))
    elif sub == "rm":
        cmd_rmi(rt, store, argparse.Namespace(command="rmi", rest=rest))
    return 0


def die(msg, code=1):
    print(f"podwisp: {msg}", file=sys.stderr)
    sys.exit(code)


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


def die_usage(cmd, msg):
    """CLI errors mirror podman: usage to stderr, exit 125."""
    print(f"podwisp: {msg}", file=sys.stderr)
    print(f"Usage: podwisp {COMMAND_USAGE.get(cmd, cmd)}", file=sys.stderr)
    print(f"See 'podwisp {cmd} --help' for details.", file=sys.stderr)
    sys.exit(125)


def cmd_start(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    names = []
    for a in rest:
        if a in ("-a", "--attach"):
            continue
        if a.startswith("-") and a != "--":
            die_usage("start", f"Unknown option: {a}")
        names.append(a)
    for name in names:
        rt.start(name)
        print(name)
    return 0


def cmd_kill(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    names = []
    sig = "TERM"
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-s", "--signal"):
            i += 1
            sig = rest[i]
        elif a.startswith("--signal="):
            sig = a.split("=", 1)[1]
        elif a.startswith("-") and a != "--":
            die_usage("kill", f"Unknown option: {a}")
        else:
            names.append(a)
        i += 1
    for name in names:
        rt.stop(name, sig)
    return 0


def cmd_exec(rt: ContainerRuntime, store: Store, args):
    rest = args.rest
    env = []
    workdir = None
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-e", "--env"):
            i += 1
            env.append(rest[i])
        elif a.startswith("--env="):
            env.append(a.split("=", 1)[1])
        elif a in ("-w", "--workdir"):
            i += 1
            workdir = rest[i]
        elif a.startswith("--workdir="):
            workdir = a.split("=", 1)[1]
        elif a in ("-it", "-ti", "-i", "-t", "-d", "--interactive", "--tty"):
            pass
        elif a.startswith("-") and a != "--":
            die_usage("exec", f"Unknown option: {a}")
        else:
            break
        i += 1
    rest = rest[i:]
    if not rest:
        die_usage("exec", "container required")
    name, command = rest[0], rest[1:]
    return rt.exec(name, command, env=env or None, workdir=workdir)


def cmd_version(rt: ContainerRuntime, store: Store, args):
    print(f"podwisp version {VERSION}")
    return 0


# pod/network/volume subcommands probed by podman-compose: accepted and ignored
def cmd_passthrough(rt: ContainerRuntime, store: Store, args):
    sub = group_sub(args)  # bare -> help; unknown -> 125
    if sub in ("exists", "inspect"):
        # exists/inspect semantics: non-zero when the target is absent
        target = args.rest[1] if len(args.rest) > 1 else ""
        known = target in rt.list()
        return 0 if (known or args.command in ("network", "volume", "pod", "secret")) else 1
    return 0  # other pod subcommands: accepted and ignored


def cmd_network(rt: ContainerRuntime, store: Store, args):
    """Real network management: create/ls/rm/inspect (user-defined networks)."""
    from lib import net
    from lib.net import NetworkError
    sub = group_sub(args)
    rest = args.rest or []
    try:
        if sub == "create":
            # tolerate podman-style flags: network create [--label K=V]...
            # [--driver d] [--opt k=v] [--subnet CIDR] <name>
            pos, skip_next = [], False
            for a in rest[1:]:
                if skip_next:
                    skip_next = False
                    continue
                if a in ("--label", "--driver", "--opt"):
                    skip_next = True
                    continue
                if a.startswith(("--label=", "--driver=", "--opt=", "--internal",
                                 "--ipv6", "--disable-dns", "--ipam-driver=")):
                    continue
                if a == "--internal" or a.startswith("-"):
                    skip_next = a not in ("--internal",)
                    continue
                pos.append(a)
            if not pos:
                die("network create: name required")
            name = pos[-1]
            subnet = None
            if "--subnet" in rest:
                subnet = rest[rest.index("--subnet") + 1]
            cfg = net.create_network(rt.run_root, name, subnet)
            print(cfg["name"])
        elif sub in ("ls", "list"):
            nets = net.load_networks(rt.run_root)
            fmt, noheading = None, False
            j = 1
            while j < len(rest):
                a = rest[j]
                if a.startswith("--format="):
                    fmt = a.split("=", 1)[1]
                elif a == "--format" and j + 1 < len(rest):
                    j += 1
                    fmt = rest[j]
                elif a in ("--noheading", "--no-trunc", "-q"):
                    noheading = True
                j += 1
            if fmt == "{{.Name}}":
                for n in nets:
                    print(n)
                return 0
            if not noheading:
                print(f"{'NETWORK ID':<14}{'NAME':<32}{'DRIVER':<12}{'SUBNET'}")
            for n, c in nets.items():
                print(f"{abs(hash(n)) % 10**12:<14}{n:<32}{c['driver']:<12}"
                      f"{c['subnet']}")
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
    tag, dockerfile, context, target = None, None, None, None
    build_args = {}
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
        elif a == "--build-arg":
            i += 1
            kv = rest[i]
            if "=" in kv:
                k, _, v = kv.partition("=")
                build_args[k] = v
            else:
                build_args[kv] = os.environ.get(kv, "")
        elif a.startswith("--build-arg="):
            kv = a.split("=", 1)[1]
            if "=" in kv:
                k, _, v = kv.partition("=")
                build_args[k] = v
            else:
                build_args[kv] = os.environ.get(kv, "")
        elif a == "--target" or a.startswith("--target="):
            # multi-stage target: build only the requested stage
            if a == "--target":
                i += 1
                target = rest[i]
            else:
                target = a.split("=", 1)[1]
        elif context is None and not a.startswith("-"):
            context = a
        i += 1
    if not context:
        die("build: context directory required")
    dockerfile = dockerfile or os.path.join(context, "Dockerfile")
    builder = PythonBuilder(rt, store)
    try:
        img_id = builder.build(context, dockerfile, tag, target=target,
                               build_args=build_args)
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
    sub = group_sub(args)
    rest = args.rest or []
    if sub == "create":
        # tolerate podman-style flags: volume create [--label K=V]... [--driver d] <name>
        names = []
        skip_next = False
        for a in rest[1:]:
            if skip_next:
                skip_next = False
                continue
            if a in ("--label", "--driver", "--opt"):
                skip_next = True
                continue
            if a.startswith("--label=") or a.startswith("--driver=") or a.startswith("--opt="):
                continue
            if a.startswith("-"):
                continue
            names.append(a)
        if not names:
            die("volume create: name required")
        print(store.volume_create(names[-1]))
    elif sub in ("ls", "list"):
        print(f"{'DRIVER':<10}{'VOLUME NAME'}")
        for v in store.volume_ls():
            print(f"{'local':<10}{v}")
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


def cmd_logs(rt: ContainerRuntime, store: Store, args):
    """podman logs subset: line-stamped merged stdout+stderr."""
    import re
    import time
    from datetime import datetime
    rest = args.rest
    tail = None
    follow = False
    latest = False
    since = None
    until = None
    timestamps = False
    names = []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-f", "--follow"):
            follow = True
        elif a in ("--tail", "-n"):
            i += 1
            tail = rest[i]
        elif a.startswith("--tail="):
            tail = a.split("=", 1)[1]
        elif a in ("-l", "--latest"):
            latest = True
        elif a in ("-t", "--timestamps"):
            timestamps = True
        elif a == "--since":
            i += 1
            since = rest[i]
        elif a.startswith("--since="):
            since = a.split("=", 1)[1]
        elif a == "--until":
            i += 1
            until = rest[i]
        elif a.startswith("--until="):
            until = a.split("=", 1)[1]
        elif a in ("--names", "--color", "--details"):
            pass  # accepted: v1 输出为合并行流
        elif a.startswith("-") and a != "--":
            die_usage("logs", f"Unknown option: {a}")
        else:
            names.append(a)
        i += 1

    ts_re = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?"
                       r"(?:Z|[+-]\d{2}:\d{2})) (.*)$")

    def parse_ts(v):
        v = v.strip()
        try:
            return float(v)  # unix 时间戳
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
        die(f"no such container: {name}")
    log = rt.log_path(name)
    tail_n = None
    if tail is not None:
        try:
            tail_n = int(tail)
        except ValueError:
            die_usage("logs", f"invalid --tail value: {tail}")

    def prepare(raw_line):
        """过滤(since/until)并按 flags 变换一行;返回输出文本或 None。"""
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
        with open(log, "r", errors="replace") as f:
            lines = f.read().splitlines(keepends=True)
        out = [t for t in (prepare(l) for l in lines) if t is not None]
        if tail_n is not None:
            out = out[-tail_n:] if tail_n > 0 else []
        sys.stdout.write("".join(out))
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
    "logs": cmd_logs,
    "wait": cmd_wait,
    "images": cmd_images,
    "rmi": cmd_rmi,
    "image": cmd_image,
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
    "logs": "Fetch container logs (per-line RFC3339 stamps)",
    "wait": "Wait for a container to stop",
    "images": "List local images",
    "rmi": "Remove images (untag refs, delete when unused)",
    "image": "Manage images (ls/rm)",
    "build": "Build an image from a Dockerfile (Python backend, cached)",
    "serve": "Start the unix socket server (Docker Engine API subset)",
    "version": "Show the version",
    "pod": "Pod compat placeholder (accepted and ignored)",
    "network": "Manage user-defined networks (create/ls/rm)",
    "volume": "Manage named volumes (create/ls/rm/inspect)",
    "secret": "Secret compat placeholder (accepted and ignored)",
}

# Usage templates for each command (the "rest" arguments)
GROUP_SUBCOMMANDS = {
    "image": ["ls", "rm"],
    "network": ["create", "exists", "inspect", "ls", "rm"],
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
