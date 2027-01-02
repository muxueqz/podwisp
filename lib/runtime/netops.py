"""Network setup helpers for runtime lifecycle (create/start/exec)."""

import json
import os
import shutil
import sys

from lib import net
from lib.util import overlay_opts, shq, wait_until

from .common import RuntimeError_, copy_host_resolv


def overlay_mount_cmd(lower: str, upper: str, work: str, merged: str) -> str:
    """Shell snippet mounting an overlay at merged (overlay options and
    target quoted once, shared by start/exec/keeper paths)."""
    return (f"mount -t overlay overlay -o "
            f"{shq(overlay_opts(lower, upper, work))} {shq(merged)}")


def dns_pid_file(run_root: str, network: str) -> str:
    return os.path.join(run_root, "netns", f"net-{network}", "aardvark.pid")


def restart_shared_peers(rt, network: str, exclude: str):
    """Restart other running shared-netns containers after the network's
    netns was recreated, so they rejoin it (best effort)."""
    for cname, m in rt._load_containers().items():
        if (cname != exclude
                and m.get("network") == network
                and m.get("net_driver") == "shared"
                and rt.status(cname) == "running"):
            try:
                rt.stop(cname)
                rt.start(cname)
            except Exception:
                pass


def _keeper_ovl(rt, image_id: str, bundle: str, merged: str) -> dict:
    return {"lower": rt.store.image_dir(image_id) + "/rootfs",
            "upper": os.path.join(bundle, "upper"),
            "work": os.path.join(bundle, "work"),
            "merged": merged}


def _write_resolv(bundle: str, lines) -> None:
    etc = os.path.join(bundle, "upper", "etc")
    os.makedirs(etc, exist_ok=True)
    with open(os.path.join(etc, "resolv.conf"), "w") as f:
        f.write("".join(lines))


def _setup_netavark(rt, name: str, image_id: str, net_cfg: dict,
                    bundle: str, merged: str, args: dict):
    """Try netavark-in-keeper; returns the keeper dict on success, else
    None (caller falls back to shared netns). Logs the failure reason."""
    state = os.path.join(rt.run_root, "netns", name)
    keeper = None
    try:
        # netavark must run inside the container's user ns (a host-side
        # setns into a foreign user ns is denied), so the setup command is
        # chained into the keeper itself
        nv_cmd = net.netavark_prepare(net_cfg, name, args.get("ports", []),
                                      state)
        keeper = net.start_keeper(rt.run_root, name,
                                  _keeper_ovl(rt, image_id, bundle, merged),
                                  netavark_cmd=nv_cmd)
        out = os.path.join(state, "netavark-out.json")

        def _nv_done():
            # Valid JSON output means netavark finished (the redirect creates
            # the file before it is written); also return when the keeper died
            if keeper["pid"] and not os.path.exists(f"/proc/{keeper['pid']}"):
                return True
            try:
                with open(out) as f:
                    json.load(f)
                return True
            except (OSError, ValueError):
                return False

        wait_until(_nv_done, 5, 0.1)
        if not os.path.exists(out):
            try:
                with open(os.path.join(state, "netavark.log")) as f:
                    err = f.read().strip()
            except OSError:
                err = "no output"
            raise RuntimeError_(f"netavark setup failed: {err or 'keeper exited'}")
        # aardvark: netavark setup already wrote the DNS config and started
        # aardvark (-a); resolv.conf points at its dns_server_ips
        with open(out) as f:
            result = json.load(f)
        if result.get("error"):
            raise RuntimeError_(f"netavark setup failed: {result['error']}")
        dns_ips = result.get("dns_server_ips") or []
        if not dns_ips:
            raise RuntimeError_("netavark output has no dns_server_ips")
        _write_resolv(bundle, (f"nameserver {ip}\n" for ip in dns_ips))
        return keeper
    except (RuntimeError_, OSError, ValueError) as e:
        # setns denied in nested sandboxes etc.: fall back to shared netns
        print(f"podwisp: netavark setup unavailable ({e}); "
              f"falling back to shared netns + aardvark-dns", file=sys.stderr)
        if keeper and keeper.get("pid"):
            net.stop_keeper(keeper["pid"])
        return None


def _setup_shared_netns(rt, name: str, network: str, bundle: str,
                        args: dict) -> None:
    """Shared-netns fallback: one netns per network with a network-scoped
    DNS server on 127.0.0.1:53. Containers do not declare the netns in
    config.json (crun's ns-file open gets EPERM in nested sandboxes); the
    start script setns's first, then crun. Degrades to host networking +
    hosts injection when aardvark cannot start."""
    force = not net.netns_joinable_from_nsd(
        rt.run_root, dns_pid_file(rt.run_root, network))
    try:
        net.refresh_aardvark(rt.run_root, network, [], force=force)
    except net.NetworkError as e:
        print(f"podwisp: {e}; falling back to host networking "
              f"+ hosts injection", file=sys.stderr)
        args["network"] = "host"
        return
    if force:
        # other containers joined the old netns which died with the old
        # server -> restart them to rejoin
        restart_shared_peers(rt, network, name)
    args["ns"] = None
    args["net_driver"] = "shared"
    _write_resolv(bundle, ["nameserver 127.0.0.1\n"])


def setup_create_network(rt, name: str, image_id: str, bundle: str,
                         args: dict):
    """Populate args["ns"]/args["net_driver"] for a new container and
    prepare overlay/netns state according to its network mode."""
    user_nets = net.load_networks(rt.run_root)
    if args.get("network") in user_nets and rt.overlay_ok:
        net_cfg = user_nets[args["network"]]
        merged = os.path.join(bundle, "rootfs")
        os.makedirs(merged, exist_ok=True)
        keeper = None
        if net_cfg["driver"] in ("netavark", "bridge") and \
                os.path.isfile(net._bin("netavark")):
            keeper = _setup_netavark(rt, name, image_id, net_cfg, bundle,
                                     merged, args)
        if keeper:
            args["ns"] = keeper
            args["net_driver"] = net_cfg["driver"]
        else:
            _setup_shared_netns(rt, name, args["network"], bundle, args)
    elif rt.overlay_ok and args.get("network", "host") == "host":
        # host network: the overlay is mounted at startup inside the
        # unshare user+mount ns
        os.makedirs(os.path.join(bundle, "rootfs"), exist_ok=True)
        args["ns"] = None
    elif rt.overlay_ok:
        # non-host network: a netns keeper holds user+mount+net ns with the
        # overlay mounted; the container joins via config.json ns paths
        merged = os.path.join(bundle, "rootfs")
        os.makedirs(merged, exist_ok=True)
        args["ns"] = net.start_keeper(rt.run_root, name,
                                      _keeper_ovl(rt, image_id, bundle, merged))
    else:
        # Overlay unsupported in this environment (upperdir FS limits):
        # fall back to copying the rootfs
        rootfs_src = rt.store.image_dir(image_id) + "/rootfs"
        shutil.copytree(rootfs_src, os.path.join(bundle, "rootfs"),
                        symlinks=True, dirs_exist_ok=True)
        copy_host_resolv(os.path.join(bundle, "rootfs"))
        args["ns"] = None
