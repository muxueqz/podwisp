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
from lib.runtime import ContainerRuntime, RuntimeError_, \
    no_such_container_msg  # noqa: E402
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


def _container_id(name: str) -> str:
    """Stable podman-like container id: sha256 of the name (64 hex)."""
    import hashlib
    return hashlib.sha256(name.encode()).hexdigest()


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
        import re
        out = []
        for r in rows:
            def field(m, _r=r):
                # bound per row: the closure must see THIS row's values
                key = m.group(1).lstrip(".")
                v = _r.get(key if key != "ID" else "Id", "")
                return v if not isinstance(v, list) else v[0]
            out.append(re.sub(r"\{\{(.*?)\}\}", field, fmt))
        print("\n".join(out))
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
    """'host:container' / 'ip:host:container' publish specs -> the podman
    PortBindings/Ports map."""
    out = {}
    for p in ports or []:
        parts = p.split(":")
        if len(parts) == 2:
            hip, hport, cport = "", parts[0], parts[1]
        elif len(parts) == 3:
            hip, hport, cport = parts
        else:
            continue
        proto = "tcp"
        if "/" in cport:
            cport, _, proto = cport.partition("/")
        out.setdefault(f"{cport}/{proto}", []).append(
            {"HostIp": hip, "HostPort": hport})
    return out


def _rfc3339(ts):
    """Unix timestamp -> RFC3339 string ('' when unset)."""
    if not ts:
        return ""
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def cmd_inspect(rt: ContainerRuntime, store: Store, args):
    import re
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
            # podman-compose form: inspect -t image -f {{.Id}} <name>
            i += 1
            typ = rest[i]
        elif a.startswith("-t"):
            typ = a[2:]
        elif a in ("-a", "--all", "-s", "--size", "-l", "--latest"):
            pass  # accepted: inspect needs explicit names anyway
        elif a.startswith("-") and a != "--":
            die_usage("inspect", f"Unknown option: {a}")
        else:
            names.append(a)
        i += 1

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

    # ---------- container inspect (podman-shaped) ----------
    ctrs = rt.list()
    if fmt == "{{.State.Status}}":
        for name in names:
            meta = rt.get(name)
            status = rt.status(meta.get("name") or name) if meta else "unknown"
            print(status)
        return 0
    out = []
    for name in names:
        meta = rt.get(name)
        if not meta:
            no_such_container(name)
        # ps-shown hex id prefixes resolve through rt.get; the crun state and
        # bundle paths are keyed by the real container name
        cname = meta.get("name") or name
        status = rt.status(cname)
        pid = 0
        try:
            st = json.loads(rt._crun("state", cname, check=False).stdout
                            or "{}")
            pid = int(st.get("pid") or 0)
        except (ValueError, AttributeError, RuntimeError_):
            pid = 0
        try:
            oci = (store.image_config(meta.get("image") or "")
                   or {}).get("config") or {}
        except OSError:
            oci = {}
        inner = oci.get("config") or {}
        port_bindings = _port_bindings(meta.get("ports"))
        image_ref = meta.get("image_ref") or meta.get("image")
        out.append({
            # Same id as the ps CONTAINER ID column (sha256 of the name)
            "Id": _container_id(cname),
            "Created": _rfc3339(meta.get("created_at")),
            "Path": (meta.get("command") or [""])[0],
            "Args": (meta.get("command") or [""])[1:],
            "State": {
                "Status": status,
                "Running": status == "running",
                "Paused": False,
                "Restarting": False,
                "OOMKilled": False,
                "Dead": False,
                "Pid": pid,
                "ExitCode": 0,
                "StartedAt": _rfc3339(meta.get("created_at"))
                             if status == "running" else "",
                "FinishedAt": "",
            },
            "Image": image_ref,
            "ImageName": image_ref,
            "ImageID": meta.get("image"),
            "Name": "/" + cname,
            "Platform": {"architecture": oci.get("architecture") or "amd64",
                         "os": oci.get("os") or "linux"},
            "HostConfig": {
                "NetworkMode": meta.get("network") or "host",
                "Binds": [f"{m['source']}:{m['destination']}"
                          for m in meta.get("mounts", [])],
                "PortBindings": port_bindings,
            },
            "Mounts": [{"Type": "bind", "Source": m["source"],
                        "Destination": m["destination"],
                        "RW": bool(m.get("rw", True))}
                       for m in meta.get("mounts", [])],
            "NetworkSettings": {
                "Ports": port_bindings,
                "Networks": {(meta.get("network") or "host"): {}},
            },
            "Config": {
                "Env": inner.get("Env") or [],
                "Cmd": inner.get("Cmd"),
                "Image": image_ref,
                "WorkingDir": meta.get("cwd") or "/",
                "Labels": {**(inner.get("Labels") or {}),
                           **(meta.get("labels") or {})},
            },
        })
    if fmt and fmt != "json" and "{{" in fmt:
        for obj in out:
            print(_tmpl_eval(fmt, obj))
    else:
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
        """ref filename -> (repository, tag display).

        The filename = the original ref with "/" replaced by "_" (the slash
        info is lost): digest refs split at "@" first; the tag splits at the
        last ":"; "/" is restored only when the first segment looks like a
        registry (contains "." or ":") so refs like speaking-app_api whose
        name contains "_" are not mis-split. Digests are truncated in the
        TAG column.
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

    -f allows removing an image occupied by non-running containers; running
    containers' overlay lowerdir points straight into the image rootfs, so
    removal is refused even with -f (protects the running stack). blobs/ is
    the shared layer pool and is kept on image deletion.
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
    # Defense: containers.json can drift from the real running state (e.g.
    # wiped externally); each bundle's meta.json records the container's
    # image — include it in the in-use table too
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
        """podman semantics: a failed rmi changes no state; validate before
        any untag."""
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
        # The id form (rmi <id>) untags all remaining refs together; the tag
        # form deletes the image dir only when no other ref points at the id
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


def no_such_container(name: str):
    """Missing-container error, podman-style: stderr message, exit 125."""
    print(f"Error: {no_such_container_msg(name)}", file=sys.stderr)
    sys.exit(125)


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
    """podman version subset: plain text plus a small --format subset."""
    fmt = None
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a.startswith("--format="):
            fmt = a.split("=", 1)[1]
        elif a in ("-f", "--format"):
            i += 1
            fmt = rest[i]
        i += 1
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
            # Shared-netns fallback: stop the network's aardvark keeper on
            # network deletion (releases the netns)
            import signal as _signal
            pid_file = os.path.join(rt.run_root, "netns",
                                    f"net-{rest[1]}", "aardvark.pid")
            try:
                with open(pid_file) as f:
                    os.kill(int(f.read().strip()), _signal.SIGTERM)
                os.unlink(pid_file)
            except (OSError, ValueError):
                pass
        elif sub == "inspect":
            name = rest[1] if len(rest) > 1 else die("network inspect: name required")
            nets = net.load_networks(rt.run_root)
            if name not in nets:
                return 1
            print(json.dumps(nets[name], indent=2))
        elif sub in ("exists",):
            name = rest[1] if len(rest) > 1 else ""
            return 0 if name in net.load_networks(rt.run_root) else 1
        elif sub == "connect":
            # network connect <network> <container> [--alias a]
            pos = [a for a in rest[1:] if not a.startswith("-")]
            if len(pos) < 2:
                die("network connect: <network> <container> required")
            netname, cname = pos[0], pos[1]
            if netname not in net.load_networks(rt.run_root):
                die(f"no such network: {netname}")
            rt.set_network(cname, netname)
        elif sub == "disconnect":
            pos = [a for a in rest[1:] if not a.startswith("-")]
            if len(pos) < 2:
                die("network disconnect: <network> <container> required")
            meta = rt.get(pos[1])
            if not meta:
                no_such_container(pos[1])
            if meta.get("network") == pos[0]:
                rt.set_network(pos[1], "host")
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


def cmd_tag(rt: ContainerRuntime, store: Store, args):
    """podman tag: add references to an existing image."""
    refs = [a for a in args.rest if not (a.startswith("-") and a != "--")]
    if len(refs) < 2:
        die_usage("tag", "tag <image> <new-ref>...")
    src = refs[0]
    ref_file = os.path.join(store.refs, src.replace("/", "_"))
    if os.path.isfile(ref_file):
        with open(ref_file) as f:
            img_id = f.read().strip()
    else:
        hexpart = src.removeprefix("sha256:").lower()
        img_dir = os.path.join(store.images,
                               ("sha256:" + hexpart).replace(":", "_"))
        if len(hexpart) == 64 and \
                all(c in "0123456789abcdef" for c in hexpart) and \
                os.path.isdir(img_dir):
            img_id = "sha256:" + hexpart
        else:
            die(f"no such image: {src}")
    for new in refs[1:]:
        with open(os.path.join(store.refs, new.replace("/", "_")), "w") as f:
            f.write(img_id)
    return 0


def cmd_restart(rt: ContainerRuntime, store: Store, args):
    import time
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
            die_usage("restart", f"Unknown option: {a}")
        else:
            names.append(a)
        i += 1
    for name in names:
        rt.stop(name)
        deadline = time.time() + 15
        while rt.status(name) == "running" and time.time() < deadline:
            time.sleep(0.2)
        rt.start(name)
        print(name)
    return 0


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


CONTAINER_SUBCOMMANDS = ["exec", "inspect", "kill", "logs", "ls", "prune",
                         "ps", "restart", "rm", "run", "start", "stop"]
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


def cmd_system(rt: ContainerRuntime, store: Store, args):
    sub = group_sub(args)
    rest = (args.rest or [])[1:]
    if sub == "df":
        def _du(path):
            if not os.path.isdir(path):
                return "0B"
            out = subprocess.run(["du", "-sh", path], capture_output=True,
                                 text=True).stdout.split()
            return out[0] if out else "0B"

        ctrs = rt.list()
        img_ids = {meta.get("image") for meta in ctrs.values()}
        print(f"{'TYPE':<12}{'TOTAL':<8}{'ACTIVE':<8}{'SIZE'}")
        print(f"{'Images':<12}{len(os.listdir(store.images)) if os.path.isdir(store.images) else 0:<8}"
              f"{len({i for i in img_ids if i}):<8}{_du(store.images)}")
        print(f"{'Containers':<12}{len(ctrs):<8}"
              f"{sum(1 for n in ctrs if rt.status(n) == 'running'):<8}{_du(rt.bundles)}")
        print(f"{'Volumes':<12}{len(store.volume_ls()):<8}"
              f"{len(store.volume_ls()):<8}{_du(os.path.join(store.root, 'volumes'))}")
        return 0
    if sub == "prune":
        force = "--force" in rest or "-f" in rest
        do_volumes = "--volumes" in rest
        if not force:
            if sys.stdin.isatty():
                answer = input("This removes stopped containers and unused "
                               "images. Continue? [y/N] ")
                if answer.strip().lower() not in ("y", "yes"):
                    return 0
            else:
                die("system prune requires --force in non-interactive mode")
        for name in [n for n, m in rt.list().items()
                     if rt.status(n) != "running"]:
            rt.delete(name)
            print(f"Deleted container: {name}")
        used = {meta.get("image") for meta in rt.list().values()}
        # Defense: the bundle meta is the second source of truth
        # (containers.json may be wiped externally)
        if os.path.isdir(rt.bundles):
            for fname in os.listdir(rt.bundles):
                mpath = os.path.join(rt.bundles, fname, "meta.json")
                if os.path.isfile(mpath):
                    try:
                        with open(mpath) as f:
                            used.add(json.load(f).get("image"))
                    except (OSError, ValueError):
                        pass
        used.discard(None)
        if os.path.isdir(store.refs):
            for fn in sorted(os.listdir(store.refs)):
                path = os.path.join(store.refs, fn)
                if not os.path.isfile(path):
                    continue
                with open(path) as f:
                    img_id = f.read().strip()
                if img_id in used:
                    continue
                os.unlink(path)
                img_dir = os.path.join(store.images, img_id.replace(":", "_"))
                if os.path.isdir(img_dir):
                    import shutil as _shutil
                    _shutil.rmtree(img_dir)
                print(f"Deleted image: {fn}")
        if do_volumes:
            mounted = {m.get("volume") for meta in rt.list().values()
                       for m in meta.get("mounts", []) if m.get("volume")}
            for vname in store.volume_ls():
                if vname not in mounted:
                    store.volume_rm(vname)
                    print(f"Deleted volume: {vname}")
        return 0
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
            pass  # accepted: v1 output is a merged line stream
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
# ---------- Image save/load/export/import/commit + registry auth ----------


def _tar_rootfs(rootfs: str):
    """Tar a directory tree into a temp layer.tar.

    Returns (path, sha256_hex); the digest doubles as the OCI diff_id so
    docker-archive output stays verifiable on `podman load`."""
    import hashlib
    import tarfile
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix="podwisp-layer-", suffix=".tar")
    os.close(fd)
    with tarfile.open(tmp, "w") as tf:
        for entry in sorted(os.listdir(rootfs)):
            tf.add(os.path.join(rootfs, entry), arcname=entry)
    h = hashlib.sha256()
    with open(tmp, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return tmp, h.hexdigest()


def _overlay_tar(rt: ContainerRuntime, store: Store, meta: dict,
                 bundle: str, out_tar: str):
    """Mount the container's overlay inside nsd and tar the merged rootfs to
    out_tar. The tar must run inside nsd's mount namespace — mounts created
    there are invisible to host-side processes. A done-marker file signals
    completion (the fifo runner is fire-and-forget)."""
    from lib import net
    script = os.path.join(bundle, "export-rootfs.sh")
    ovl = (f"lowerdir={store.image_dir(meta['image'])}/rootfs,"
           f"upperdir={bundle}/upper,workdir={bundle}/work,userxattr")
    merged = os.path.join(bundle, "rootfs")
    with open(script, "w") as f:
        f.write(f"mkdir -p {merged} {bundle}/upper {bundle}/work\n"
                f"mount -t overlay overlay -o {ovl} {merged}\n"
                f"tar -cf {out_tar} -C {merged} .\n"
                f"touch {out_tar}.done\n")
    try:
        os.unlink(out_tar + ".done")
    except OSError:
        pass
    net.run_in_nsd(rt.run_root, script, script + ".log")
    import time as _t
    deadline = _t.time() + 60
    while _t.time() < deadline:
        if os.path.exists(out_tar + ".done"):
            return out_tar
        _t.sleep(0.2)
    die(f"export: overlay tar timed out (see {script}.log)")


def cmd_export(rt: ContainerRuntime, store: Store, args):
    """podman export: write a container's rootfs as a tarball."""
    out, ctr = None, None
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-o", "--output"):
            i += 1
            out = rest[i]
        elif a.startswith("--output="):
            out = a.split("=", 1)[1]
        elif not a.startswith("-") and ctr is None:
            ctr = a
        i += 1
    if not out or not ctr:
        die_usage("export", "export -o <file> <container>")
    meta = rt.get(ctr)
    if not meta:
        no_such_container(ctr)
    _overlay_tar(rt, store, meta, os.path.join(rt.bundles, ctr), out)
    return 0


def _docker_config(inner: dict, diff_ids: list) -> dict:
    """Build an OCI image config with a flattened single-layer rootfs."""
    cfg = dict(inner)
    cfg["rootfs"] = {"type": "layers", "diff_ids": diff_ids}
    cfg["history"] = [{"created": cfg.get("created")
                       or "1970-01-01T00:00:00Z",
                       "created_by": "podwisp save/commit"}]
    return cfg


def _new_image(store: Store, rootfs_src: str, cfg: dict) -> str:
    """Create an internal image from a rootfs tree + OCI config.

    Mirrors lib/build.py's _commit layout (wrapped config.json, marker
    manifest); the image id is the sha256 of the config JSON, matching what
    podman/docker derive on load."""
    import hashlib
    import shutil
    body = json.dumps(cfg, sort_keys=True).encode()
    img_id = "sha256:" + hashlib.sha256(body).hexdigest()
    img_dir = store.image_dir(img_id)
    if os.path.isdir(os.path.join(img_dir, "rootfs")):
        return img_id
    tmp = img_dir + ".tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp, exist_ok=True)
    shutil.copytree(rootfs_src, os.path.join(tmp, "rootfs"),
                    symlinks=True, dirs_exist_ok=True)
    with open(os.path.join(tmp, "config.json"), "w") as f:
        json.dump({"config": cfg}, f)
    with open(os.path.join(tmp, "manifest.json"), "w") as f:
        json.dump({"podwispBuilt": True}, f)
    os.replace(tmp, img_dir)
    return img_id


def cmd_save(rt: ContainerRuntime, store: Store, args):
    """podman save: write images to a docker-archive tarball."""
    import hashlib
    import io
    import re
    import tarfile
    out, images = None, []
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-o", "--output"):
            i += 1
            out = rest[i]
        elif a.startswith("--output="):
            out = a.split("=", 1)[1]
        elif a in ("-f", "--format"):
            i += 1  # docker-archive is the only supported format
        elif not a.startswith("-"):
            images.append(a)
        i += 1
    if not out or not images:
        die_usage("save", "save -o <file> <image>...")
    entries = []
    with tarfile.open(out, "w") as tf:
        def add_bytes(name: str, data: bytes):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

        for img in images:
            img_id = store.resolve(img)
            inner = store.image_config(img_id).get("config") or {}
            rootfs = os.path.join(store.image_dir(img_id), "rootfs")
            layer_path, layer_hex = _tar_rootfs(rootfs)
            cfg = _docker_config(inner, ["sha256:" + layer_hex])
            cfg_bytes = json.dumps(cfg, sort_keys=True).encode()
            conf_hex = hashlib.sha256(cfg_bytes).hexdigest()
            add_bytes(f"{conf_hex}.json", cfg_bytes)
            tf.add(layer_path, arcname=f"{conf_hex}/layer.tar")
            os.unlink(layer_path)
            tag = None if re.fullmatch(r"(sha256:)?[0-9a-f]{64}", img) else img
            entries.append({"Config": f"{conf_hex}.json",
                            "RepoTags": [tag] if tag else [],
                            "Layers": [f"{conf_hex}/layer.tar"]})
        add_bytes("manifest.json", json.dumps(entries).encode())
    return 0


def cmd_load(rt: ContainerRuntime, store: Store, args):
    """podman load: import images from a docker-archive tarball."""
    import shutil
    import tarfile
    import tempfile
    path = None
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-i", "--input"):
            i += 1
            path = rest[i]
        elif a.startswith("--input="):
            path = a.split("=", 1)[1]
        elif not a.startswith("-"):
            path = a
        i += 1
    if not path:
        die_usage("load", "load -i <file>")
    loaded = []
    with tarfile.open(path) as tf:
        try:
            manifest = json.load(tf.extractfile("manifest.json"))
        except KeyError:
            die("load: not a docker-archive (manifest.json missing)")
        for entry in manifest:
            cfg_inner = json.load(tf.extractfile(entry["Config"]))
            rootfs = tempfile.mkdtemp(prefix="podwisp-load-")
            for layer in entry.get("Layers") or []:
                lf = tf.extractfile(layer)
                if lf is None:
                    die(f"load: layer {layer} missing in archive")
                store._apply_tar(lf.read(), rootfs)
            img_id = _new_image(store, rootfs, cfg_inner)
            shutil.rmtree(rootfs, ignore_errors=True)
            tags = entry.get("RepoTags") or []
            for tag in tags:
                with open(os.path.join(store.refs,
                                       tag.replace("/", "_")), "w") as f:
                    f.write(img_id)
            loaded.extend(tags or [img_id])
    print("Loaded image(s): " + ", ".join(loaded))
    return 0


def cmd_export(rt: ContainerRuntime, store: Store, args):
    """podman export: write a container's rootfs as a tarball."""
    import tarfile
    out, ctr = None, None
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-o", "--output"):
            i += 1
            out = rest[i]
        elif a.startswith("--output="):
            out = a.split("=", 1)[1]
        elif not a.startswith("-") and ctr is None:
            ctr = a
        i += 1
    if not out or not ctr:
        die_usage("export", "export -o <file> <container>")
    meta = rt.get(ctr)
    if not meta:
        no_such_container(ctr)
    _overlay_tar(rt, store, meta, os.path.join(rt.bundles, ctr), out)
    return 0


def cmd_import(rt: ContainerRuntime, store: Store, args):
    """podman import: turn a rootfs tarball into an image."""
    import hashlib
    import shutil
    import tempfile
    src, ref = None, None
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-m", "--message"):
            i += 1  # message is accepted and ignored
        elif not a.startswith("-"):
            if src is None:
                src = a
            elif ref is None:
                ref = a
        i += 1
    if not src:
        die_usage("import", "import <tarball> [<ref>]")
    with open(src, "rb") as f:
        raw = f.read()
    layer_hex = hashlib.sha256(raw).hexdigest()
    # Flat OCI config: Env lives at the top level (the store wraps it in
    # {"config": ...} at write time)
    cfg = {"architecture": "amd64", "os": "linux",
           "Env": ["PATH=/usr/local/sbin:/usr/local/bin:"
                   "/usr/sbin:/usr/bin:/sbin:/bin"],
           "rootfs": {"type": "layers", "diff_ids": ["sha256:" + layer_hex]},
           "history": [{"created": "1970-01-01T00:00:00Z",
                        "created_by": "podwisp import"}]}
    rootfs = tempfile.mkdtemp(prefix="podwisp-import-")
    store._apply_tar(raw, rootfs)
    img_id = _new_image(store, rootfs, cfg)
    shutil.rmtree(rootfs, ignore_errors=True)
    if ref:
        with open(os.path.join(store.refs, ref.replace("/", "_")), "w") as f:
            f.write(img_id)
    print(img_id)
    return 0


def cmd_commit(rt: ContainerRuntime, store: Store, args):
    """podman commit: snapshot a container's current state as an image."""
    import hashlib
    import shutil
    import tempfile
    ctr, ref = None, None
    rest = args.rest or []
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("-m", "--message"):
            i += 1  # message is accepted and ignored
        elif not a.startswith("-"):
            if ctr is None:
                ctr = a
            elif ref is None:
                ref = a
        i += 1
    if not ctr:
        die_usage("commit", "commit <container> [<ref>]")
    meta = rt.get(ctr)
    if not meta:
        no_such_container(ctr)
    # Tar the merged rootfs inside nsd (host-side processes cannot see the
    # mount), then apply it into a temp rootfs for the new image.
    bundle = os.path.join(rt.bundles, ctr)
    tmp_tar = os.path.join(bundle, "commit-layer.tar")
    _overlay_tar(rt, store, meta, bundle, tmp_tar)
    with open(tmp_tar, "rb") as f:
        raw = f.read()
    os.unlink(tmp_tar)
    os.unlink(tmp_tar + ".done")
    layer_hex = hashlib.sha256(raw).hexdigest()
    inner = {}
    if meta.get("image"):
        try:
            inner = store.image_config(meta["image"]).get("config") or {}
        except OSError:
            inner = {}
    cfg = _docker_config(inner, ["sha256:" + layer_hex])
    import shutil
    import tempfile
    rootfs = tempfile.mkdtemp(prefix="podwisp-commit-")
    store._apply_tar(raw, rootfs)
    img_id = _new_image(store, rootfs, cfg)
    shutil.rmtree(rootfs, ignore_errors=True)
    if ref:
        with open(os.path.join(store.refs, ref.replace("/", "_")), "w") as f:
            f.write(img_id)
        print(f"Successfully tagged {ref}")
    print(img_id)
    return 0


def cmd_search(rt: ContainerRuntime, store: Store, args):
    """podman search: query the docker.io registry search API."""
    from lib.store import _http
    from urllib.parse import urlencode
    term = next((a for a in (args.rest or []) if not a.startswith("-")), None)
    if not term:
        die_usage("search", "search <term>")
    limit = 25
    rest = args.rest or []
    if "--limit" in rest:
        try:
            limit = int(rest[rest.index("--limit") + 1])
        except (IndexError, ValueError):
            pass
    url = "https://index.docker.io/v1/search?" + urlencode(
        {"q": term, "n": limit})
    try:
        with _http(url) as r:
            data = json.load(r)
    except OSError as e:
        die(f"search: registry unreachable ({e})")
    print(f"{'NAME':<40}{'DESCRIPTION':<48}{'STARS':>7} OFFICIAL")
    for it in data.get("results", []):
        desc = (it.get("description") or "").replace("\n", " ")[:46]
        print(f"{it.get('name', ''):<40}{desc:<48}"
              f"{it.get('star_count', 0):>7} "
              f"{'[OK]' if it.get('is_official') else ''}")
    return 0


def _authfile_path(store: Store, override: str = None) -> str:
    """Resolve the authfile: --authfile > PODWISP_AUTHFILE > <store>/auth.json."""
    return (override or os.environ.get("PODWISP_AUTHFILE")
            or os.path.join(store.root, "auth.json"))


def _read_authfile(path: str) -> dict:
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _write_authfile(path: str, data: dict):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)
    os.chmod(path, 0o600)


def cmd_login(rt: ContainerRuntime, store: Store, args):
    """podman login: store registry credentials in the podwisp authfile."""
    import base64
    import getpass
    rest = args.rest or []
    i = 0
    user = pwd = registry = authfile = None
    stdin = False
    while i < len(rest):
        a = rest[i]
        if a in ("-u", "--username"):
            i += 1
            user = rest[i]
        elif a.startswith("--username="):
            user = a.split("=", 1)[1]
        elif a in ("-p", "--password"):
            i += 1
            pwd = rest[i]
        elif a.startswith("--password="):
            pwd = a.split("=", 1)[1]
        elif a == "--password-stdin":
            stdin = True
        elif a in ("-a", "--authfile"):
            i += 1
            authfile = rest[i]
        elif not a.startswith("-") and registry is None:
            registry = a
        i += 1
    registry = registry or "docker.io"
    if stdin:
        pwd = sys.stdin.readline().rstrip("\n")
    if not user:
        user = (input("Username: ") if sys.stdin.isatty()
                else os.environ.get("PODWISP_USER", ""))
    if pwd is None:
        pwd = (getpass.getpass("Password: ") if sys.stdin.isatty()
               else os.environ.get("PODWISP_PASS", ""))
    if not user or pwd is None:
        die("login: username and password required")
    path = _authfile_path(store, authfile)
    data = _read_authfile(path)
    data.setdefault("auths", {})[registry] = {
        "auth": base64.b64encode(f"{user}:{pwd}".encode()).decode()}
    _write_authfile(path, data)
    print("Login Succeeded!")
    return 0


def cmd_logout(rt: ContainerRuntime, store: Store, args):
    """podman logout: remove registry credentials from the authfile."""
    rest = args.rest or []
    i = 0
    registry = authfile = None
    while i < len(rest):
        a = rest[i]
        if a in ("-a", "--authfile"):
            i += 1
            authfile = rest[i]
        elif not a.startswith("-") and registry is None:
            registry = a
        i += 1
    registry = registry or "docker.io"
    path = _authfile_path(store, authfile)
    data = _read_authfile(path)
    if registry in (data.get("auths") or {}):
        del data["auths"][registry]
        _write_authfile(path, data)
        print(f"Removed login credentials for {registry}")
    else:
        print(f"Not logged in to {registry}")
    return 0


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
    "serve": cmd_serve,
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

# Usage templates for each command (the "rest" arguments)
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
