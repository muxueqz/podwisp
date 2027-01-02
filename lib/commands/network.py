"""Network/volume/system commands and pod/secret passthrough."""

import json
import os
import sys

from lib import engine, net
from lib.cliutil import _opt, _parse_simple_flags, die, die_error, group_sub, no_such_container
from lib.runtime import ContainerRuntime
from lib.store import Store
from lib.util import dir_size, human_size


def cmd_passthrough(rt: ContainerRuntime, store: Store, args):
    sub = group_sub(args)  # bare -> help; unknown -> 125
    if sub in ("exists", "inspect"):
        # exists/inspect semantics: non-zero when the target is absent
        target = args.rest[1] if len(args.rest) > 1 else ""
        known = target in rt.list()
        return 0 if (known or args.command in ("network", "volume", "pod", "secret")) else 1
    return 0  # other pod subcommands: accepted and ignored


def _parse_labels(raw) -> dict:
    """--label K=V (possibly repeated) -> {K: V}."""
    if not raw:
        return {}
    items = raw if isinstance(raw, list) else [raw]
    labels = {}
    for item in items:
        k, _, v = str(item).partition("=")
        if k:
            labels[k] = v
    return labels


def _label_filters(filters) -> list:
    """Extract label=k=v filter requirements (other filter keys ignored)."""
    req = []
    for f in (filters or []):
        if isinstance(f, str) and f.startswith("label="):
            k, eq, v = f[6:].partition("=")
            req.append((k, v if eq else None))
    return req


def _labels_match(labels: dict, req: list) -> bool:
    labels = labels or {}
    return all(k in labels and (v is None or labels[k] == v)
               for k, v in req)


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
            _opts, pos = _parse_simple_flags(
                "network", rest[1:],
                value_opts=("label", "driver", "opt", "subnet",
                            "ipam-driver", "gateway", "ip-range"),
                multi_opts=("label", "opt"),
                bool_opts=("internal", "ipv6", "disable-dns"),
                ignore_unknown=True,
                unknown_value_opts=("dns", "dns-search", "dns-option",
                                    "route", "mac-address", "ip6",
                                    "interface-name", "network-driver"))
            if not pos:
                die("network create: name required")
            name = pos[-1]
            subnet = _opt(_opts, "subnet")
            cfg = net.create_network(rt.run_root, name, subnet,
                                     labels=_parse_labels(_opt(_opts, "label")))
            print(cfg["name"])
        elif sub in ("ls", "list"):
            nets = net.load_networks(rt.run_root)
            _opts, _pos = _parse_simple_flags(
                "network", rest[1:], value_opts=("format", "filter"),
                multi_opts=("filter",),
                bool_opts=("noheading", "no-trunc", "q"))
            fmt = _opt(_opts, "format")
            noheading = bool(_opt(_opts, "noheading", "no-trunc", "q"))
            filters = _label_filters(_opt(_opts, "filter"))
            nets = {n: c for n, c in nets.items()
                    if _labels_match(c.get("labels") or {}, filters)}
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
                die_error(f"unable to find network with name or ID {rest[1]}: network not found", code=1)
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
                print("[]")
                die_error(f"network {name}: network not found")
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
                die_error(f"unable to find network with name or ID {netname}: network not found")
            rt.set_network(cname, netname)
        elif sub == "disconnect":
            pos = [a for a in rest[1:] if not a.startswith("-")]
            if len(pos) < 2:
                die("network disconnect: <network> <container> required")
            meta = rt.get(pos[1])
            if not meta:
                no_such_container(pos[1])
            if pos[0] not in net.load_networks(rt.run_root) \
                    and pos[0] != meta.get("network"):
                die_error(f"unable to find network with name or ID {pos[0]}: network not found")
            if meta.get("network") == pos[0]:
                rt.set_network(pos[1], "host")
    except NetworkError as e:
        die(str(e))
    return 0


def cmd_volume(rt: ContainerRuntime, store: Store, args):
    """Real volume management: create/ls/rm/inspect (named volumes)."""
    import shutil
    sub = group_sub(args)
    rest = args.rest or []
    if sub == "create":
        # tolerate podman-style flags: volume create [--label K=V]... [--driver d] <name>
        _opts, names = _parse_simple_flags(
            "volume", rest[1:],
            value_opts=("label", "driver", "opt"),
            multi_opts=("label", "opt"),
            ignore_unknown=True,
            unknown_value_opts=("label-file",))
        if not names:
            die("volume create: name required")
        print(store.volume_create(names[-1],
                                  labels=_parse_labels(_opt(_opts, "label"))))
    elif sub in ("ls", "list"):
        _opts, _pos = _parse_simple_flags(
            "volume", rest[1:], value_opts=("format", "filter"),
            multi_opts=("filter",),
            bool_opts=("noheading", "no-trunc", "q"))
        fmt = _opt(_opts, "format")
        noheading = bool(_opt(_opts, "noheading", "no-trunc", "q"))
        filters = _label_filters(_opt(_opts, "filter"))
        vols = [v for v in store.volume_ls()
                if _labels_match(store.volume_labels(v), filters)]
        if fmt == "{{.Name}}":
            for v in vols:
                print(v)
            return 0
        if not noheading:
            print(f"{'DRIVER':<10}{'VOLUME NAME'}")
        for v in vols:
            print(f"{'local':<10}{v}")
    elif sub == "rm":
        _opts, _pos = _parse_simple_flags(
            "volume", rest[1:], bool_opts=("f", "force"))
        if not _pos:
            die("volume rm: name required")
        name = _pos[0]
        if not os.path.isdir(store.volume_path(name)):
            die_error(f'no volume with name "{name}" found: no such volume', code=1)
        in_use = {m.get("volume") for c in rt.list().values()
                  for m in c.get("mounts", []) if m.get("volume")}
        if name in in_use:
            die_error(f"volume {name} is in use by a container", code=1)
        store.volume_rm(name)
    elif sub == "inspect":
        _opts, _pos = _parse_simple_flags("volume", rest[1:])
        if not _pos:
            die("volume inspect: name required")
        name = _pos[0]
        if not os.path.isdir(store.volume_path(name)):
            print("[]")
            die_error(f'no such volume "{name}"')
        print(json.dumps({"Name": name,
                          "Mountpoint": store.volume_path(name),
                          "Driver": "local"}, indent=2))
    elif sub == "exists":
        name = rest[1] if len(rest) > 1 else ""
        return 0 if os.path.isdir(store.volume_path(name)) else 1
    return 0


def cmd_system(rt: ContainerRuntime, store: Store, args):
    sub = group_sub(args)
    rest = (args.rest or [])[1:]
    if sub == "df":
        def _du(path):
            return human_size(dir_size(path)) if os.path.isdir(path) else "0B"

        ctrs = rt.list()
        running_n = sum(1 for e in engine.list_containers(rt, ctrs)
                        if e["status"] == "running")
        img_ids = {meta.get("image") for meta in ctrs.values()}
        print(f"{'TYPE':<12}{'TOTAL':<8}{'ACTIVE':<8}{'SIZE'}")
        print(f"{'Images':<12}{len(os.listdir(store.images)) if os.path.isdir(store.images) else 0:<8}"
              f"{len({i for i in img_ids if i}):<8}{_du(store.images)}")
        print(f"{'Containers':<12}{len(ctrs):<8}"
              f"{running_n:<8}{_du(rt.bundles)}")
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
        used.discard(None)
        if os.path.isdir(store.refs):
            for _entry in store.list_refs_detailed():
                fn, img_id = _entry["filename"], _entry["image_id"]
                path = os.path.join(store.refs, fn)
                if img_id in used:
                    continue
                store.delete_ref_file(fn)
                img_dir = store.image_dir(img_id)
                if os.path.isdir(img_dir):
                    import shutil as _shutil
                    _shutil.rmtree(img_dir)
                print(f"Deleted image: {_entry['ref']}")
        if do_volumes:
            mounted = {m.get("volume") for meta in rt.list().values()
                       for m in meta.get("mounts", []) if m.get("volume")}
            for vname in store.volume_ls():
                if vname not in mounted:
                    store.volume_rm(vname)
                    print(f"Deleted volume: {vname}")
        return 0
    return 0


