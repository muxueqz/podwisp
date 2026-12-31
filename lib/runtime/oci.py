"""Pure OCI runtime spec construction for containers."""

import json
import os
import shlex


def parse_entrypoint_arg(val: str) -> list:
    """Explicit entrypoint override: accepts both "sh -c" strings and the
    JSON-ish list form podman-compose passes ("[sh, -c]")."""
    val = val.strip()
    if val.startswith("[") and val.endswith("]"):
        try:
            return json.loads(val)
        except json.JSONDecodeError:
            return [p.strip().strip("'\"") for p in val[1:-1].split(",") if p.strip()]
    return shlex.split(val)


DEFAULT_CAPS = [
    "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_FSETID",
    "CAP_KILL", "CAP_SETGID", "CAP_SETUID", "CAP_SETPCAP",
    "CAP_NET_BIND_SERVICE", "CAP_NET_RAW", "CAP_SYS_CHROOT",
    "CAP_MKNOD", "CAP_AUDIT_WRITE", "CAP_SETFCAP",
]


def prepare_mount_targets(upper: str, mounts) -> None:
    """Pre-create bind mount destinations in the overlay upper so paths
    missing from the image rootfs resolve at runtime."""
    for m in mounts or []:
        dest = m["destination"].lstrip("/")
        target = os.path.join(upper, dest)
        src_is_dir = os.path.isdir(m["source"])
        try:
            if src_is_dir:
                os.makedirs(target, exist_ok=True)
            else:
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if not os.path.exists(target):
                    open(target, "w").close()
        except OSError:
            pass


def build_spec(image_cfg: dict, args: dict) -> dict:
    """Merge the image config with run flags to produce an OCI spec dict."""
    cfg = image_cfg.get("config", {}) or {}
    env = list(cfg.get("Env") or [])
    env.extend(args.get("env") or [])
    entrypoint = list(cfg.get("Entrypoint") or [])
    if args.get("entrypoint"):
        entrypoint = parse_entrypoint_arg(args["entrypoint"])
    cmd = list(cfg.get("Cmd") or [])
    if args.get("command"):
        # Override: replace Cmd entirely; entrypoint semantics are kept
        cmd = args["command"]

    mounts = []
    for m in args.get("mounts") or []:
        mounts.append({
            "destination": m["destination"],
            "type": "bind",
            "source": m["source"],
            "options": ["rbind", "rw"] if m.get("rw") else ["rbind", "ro"],
        })

    cap_lists = {k: DEFAULT_CAPS for k in
                 ("bounding", "effective", "permitted", "ambient")}
    spec = {
        "ociVersion": "1.0.2",
        "process": {
            "terminal": False,
            "user": {"uid": 0, "gid": 0},
            "args": (entrypoint + cmd) or ["/bin/sh"],
            "env": env,
            "cwd": args.get("workdir") or cfg.get("WorkingDir") or "/",
            "capabilities": cap_lists,
        },
        "root": {"path": "rootfs", "readonly": False},
        "hostname": (args.get("hostname") or args["name"])[:64],
        "mounts": [
            # rootless (inside a user-ns) cannot mount proc/sysfs; bind the
            # host view instead
            {"destination": "/proc", "type": "bind", "source": "/proc",
             "options": ["rbind", "nosuid", "noexec"]},
            {"destination": "/dev", "type": "tmpfs", "source": "tmpfs",
             "options": ["nosuid", "strictatime", "mode=755", "size=65536k"]},
            *mounts,
        ],
        "linux": {
            # pid/mount ns come from the outer unshare; nesting a proc
            # mount inside a user-ns is not feasible
            "namespaces": [{"type": "uts"}],
        },
    }
    # host network = no network namespace (inherit from the host);
    # pasta/none mode: the netns is created at startup by the pasta/unshare
    # wrapper and only declared in the config when a netns keeper
    # (ns path) exists
    if args.get("network") != "host":
        ns = args.get("ns") or {}
        if ns.get("netns"):
            # userns path is omitted: the container starts inside nsd,
            # which already IS the target user ns (setns to it = EINVAL)
            spec["linux"]["namespaces"] += [
                {"type": "network", "path": ns["netns"]},
            ]
            if ns.get("mntns"):
                # keeper path: the keeper mounts the overlay — join its
                # mount ns explicitly; the shared-netns path has no
                # keeper, inheriting the nsd context is enough
                spec["linux"]["namespaces"] += [
                    {"type": "mount", "path": ns["mntns"]},
                ]
    return spec


def write_config(bundle: str, image_cfg: dict, args: dict) -> None:
    """Build and persist bundles/<name>/config.json."""
    prepare_mount_targets(os.path.join(bundle, "upper"), args.get("mounts") or [])
    spec = build_spec(image_cfg, args)
    with open(os.path.join(bundle, "config.json"), "w") as f:
        json.dump(spec, f, indent=2)
