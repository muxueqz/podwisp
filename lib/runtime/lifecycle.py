"""Container lifecycle operations (create/start/stop/delete/rename/network)."""

import os
import shutil
import subprocess
import sys
import time
from shlex import join as shlex_join

from lib import net
from lib.util import shq, wait_until

from .common import NoSuchContainerError, RuntimeError_, copy_host_resolv
from . import netops


class LifecycleMixin:
    def _start_cmd(self, name: str, detach: bool) -> list:
        """Full start command: unshare(user+mount) → overlay → [netns wrap] → crun."""
        bundle = os.path.join(self.bundles, name)
        meta = self.get(name)
        network = meta.get("network", "host") if meta else "host"
        ports = meta.get("ports", []) if meta else []
        crun_args = ["run", "--bundle", bundle, name]
        if detach:
            # --detach is a subcommand option of run; it must come after "run"
            crun_args.insert(1, "--detach")
        base_cmd = self._crun_cmd(*crun_args)
        wrapped = net.wrap_network_cmd(network, base_cmd, ports)
        if self.overlay_ok:
            inner = (netops.overlay_mount_cmd(
                f"{self.store.image_dir(meta['image'])}/rootfs",
                f"{bundle}/upper", f"{bundle}/work",
                f"{bundle}/rootfs") + f" && exec {shlex_join(wrapped)}")
            return ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c", inner]
        inner = f"exec {shlex_join(wrapped)}"
        return ["sh", "-c", inner]


    def create(self, name: str, image_id: str, image_cfg: dict, args: dict) -> str:
        """Create a container (without starting it). Returns the container name."""
        ctrs = self._load_containers()
        if name in ctrs:
            raise RuntimeError_(f"container {name} already exists")
        bundle = os.path.join(self.bundles, name)
        os.makedirs(os.path.join(bundle, "upper"), exist_ok=True)
        os.makedirs(os.path.join(bundle, "work"), exist_ok=True)
        # DNS: in overlay mode upper/etc shadows the image layer — pre-inject
        # the host config here
        copy_host_resolv(os.path.join(bundle, "upper"))

        netops.setup_create_network(self, name, image_id, bundle, args)

        self._write_config_json(bundle, image_cfg, {**args, "name": name})

        meta = {
            "name": name,
            "image": image_id,
            "image_ref": args.get("image_ref"),
            "status": "created",
            "detach": args.get("detach", False),
            "rm": args.get("rm", False),
            "network": args.get("network", "host"),
            "net_driver": args.get("net_driver"),
            "ports": args.get("ports", []),
            "mounts": args.get("mounts", []),
            "labels": args.get("labels", {}),
            "created_at": time.time(),
            "command": args.get("command", []),
            "keeper": args.get("ns"),
            # Same priority as _build_spec's cwd: CLI -w > image WorkingDir > /
            "cwd": args.get("workdir")
                   or (image_cfg.get("config") or {}).get("WorkingDir") or "/",
            "aliases": args.get("aliases") or [],
        }
        os.makedirs(bundle, exist_ok=True)
        # Container DNS: host network uses the /etc/hosts managed block (the
        # group's running container names/aliases)
        try:
            self.state.insert_container(name, meta)
        except KeyError:
            shutil.rmtree(bundle, ignore_errors=True)
            raise RuntimeError_(f"container {name} already exists")
        self.refresh_dns_all(networks=meta["network"]
                              if meta.get("net_driver") == "shared" else None)
        return name


    def start(self, name: str):
        """Start the container. Everything runs inside nsd (the shared user
        ns): joining keeper netns from the host is denied, and the full uid
        map lets images chown to non-root users (redis uid 999)."""
        import shlex as _shlex
        meta = self.get(name)
        if not meta:
            raise NoSuchContainerError(name)
        # The bundle/netns/crun paths are keyed by the real container name
        name = meta.get("name") or name
        bundle = os.path.join(self.bundles, name)
        state = os.path.join(self.run_root, "netns", name)
        os.makedirs(state, exist_ok=True)
        if meta.get("net_driver") == "shared":
            # Pre-check: the DNS server may have died with nsd/churn -> if
            # un-joinable, force-restart it (host-side open is unrestricted)
            dns_pid_file = netops.dns_pid_file(self.run_root, meta["network"])
            if not net.netns_joinable_from_nsd(self.run_root, dns_pid_file):
                net.refresh_aardvark(self.run_root, meta["network"],
                                     [(name, [name] + list(meta.get("aliases")
                                                           or []))],
                                     force=True)
                # other containers joined the old netns which died with the
                # old server -> restart them to rejoin (this one starts below)
                netops.restart_shared_peers(self, meta["network"], name)
        script_lines = []
        keeper = meta.get("keeper")
        if keeper and meta["network"] != "host":
            if meta.get("net_driver") == "pasta":
                # the keeper's overlay is already mounted; join its netns
                script_lines.append(_shlex.join(
                    ["pasta", "--netns", keeper["netns"], "--no-pidns",
                     "--config-net", *net.parse_ports(meta.get("ports", []))]))
            elif meta.get("net_driver") == "shared":
                # Shared netns: the overlay is mounted in the nsd context;
                # the netns entry happens via nsenter on the crun line below
                # (config.json declares no network ns — this avoids crun's
                # EPERM on ns-file open in nested sandboxes)
                script_lines.append(netops.overlay_mount_cmd(
                    f"{self.store.image_dir(meta['image'])}/rootfs",
                    f"{bundle}/upper", f"{bundle}/work",
                    f"{bundle}/rootfs") + " || exit 1")
        else:
            # host network: mount the overlay inside nsd before crun
            script_lines.append(netops.overlay_mount_cmd(
                f"{self.store.image_dir(meta['image'])}/rootfs",
                f"{bundle}/upper", f"{bundle}/work",
                f"{bundle}/rootfs") + " || exit 1")
        # stop-then-start flow: leftover crun state (stopped/created) makes
        # run fail with "already exists" — clear the state before run (the
        # config.json stays in the bundle)
        st = self.status(name)
        if st in ("stopped", "created"):
            self._crun("delete", name, check=False)
        crun_cmd = self._crun_cmd("run", "--detach", "--bundle", bundle, name)
        # Container stdout/stderr persistence (podman logs): stamped line by
        # line with RFC3339 timestamps and appended to container.log
        # (accumulating across restarts). The pipe's write end is held by the
        # container init; the stamper stays alive until the container exits,
        # then ends naturally on pipe EOF.
        stamper = os.path.join(self.run_root, "log-stamp.py")
        if not os.path.exists(stamper):
            with open(stamper, "w") as f:
                f.write("import sys, datetime\n"
                        "for line in sys.stdin.buffer:\n"
                        "    ts = datetime.datetime.now().astimezone()"
                        ".isoformat(timespec='seconds')\n"
                        "    sys.stdout.buffer.write(ts.encode() + b' ' + line)\n"
                        "    sys.stdout.buffer.flush()\n")
        crun_pipe = (_shlex.join(crun_cmd) + " 2>&1 | python3 "
                     + _shlex.quote(stamper) + " >> "
                     + _shlex.quote(self.log_path(name)))
        if meta.get("net_driver") == "shared":
            # python setns only affects the python subprocess itself — sh/crun
            # do not inherit it → use nsenter: it setns's its own process then
            # execs crun (the overlay is mounted in nsd's mount ns; nsenter
            # --net only changes the net ns, the mount stays visible)
            pid_file = netops.dns_pid_file(self.run_root, meta["network"])
            script_lines.append(
                "NS_PID=$(cat " + shq(pid_file) + "); "
                "nsenter --net=/proc/$NS_PID/ns/net -- sh -c "
                + _shlex.quote(crun_pipe))
        else:
            script_lines.append(crun_pipe)
        script_path = os.path.join(state, "start.sh")
        with open(script_path, "w") as f:
            f.write("\n".join(script_lines) + "\n")
        log = os.path.join(self.run_root, f"start-{name}.log")
        net.run_in_nsd(self.run_root, script_path, log)
        wait_until(lambda: self.status(name) in ("running", "stopped"), 8, 0.2)
        st = self.status(name)
        if st not in ("running", "stopped"):
            raise RuntimeError_(f"start {name}: not running, see {log}")
        meta["status"] = "running"
        self.state.put_container(name, meta)
        # Refresh DNS once the new container is in place (a late-started
        # container becomes resolvable immediately)
        self.refresh_dns_all(networks=meta["network"]
                              if meta.get("net_driver") == "shared" else None)


    def foreground_cmd(self, name: str) -> list:
        """Foreground run: returns the start command (host uses the unshare
        wrapper; non-host uses a plain crun)."""
        meta = self.get(name)
        if meta and meta.get("keeper") and meta["network"] != "host":
            bundle = os.path.join(self.bundles, name)
            return self._crun_cmd("run", "--bundle", bundle, name)
        return self._start_cmd(name, detach=False)


    def stop(self, name: str, signal_: str = "TERM", timeout=None):
        """Send signal_ to a container (must exist, else
        NoSuchContainerError). Leniency for already-stopped containers is
        kept (crun kill failure ignored); when timeout is given, wait that
        long for exit and escalate to KILL (podman stop -t semantics)."""
        canon, _meta = self.require(name)
        self._crun("kill", canon, signal_, check=False)
        if timeout is not None:
            if wait_until(lambda: self._raw_status(canon) != "running",
                          timeout, 0.1):
                return
            self._crun("kill", canon, "KILL", check=False)


    def delete(self, name: str):
        # The bundle, crun state and containers.json are all keyed by the
        # real name; a ps-shown hex id prefix must resolve first
        name, _meta = self.require(name)
        with self.state.locked():
            self.state.remove(name)  # first: a crash mid-teardown leaves an
            # orphan bundle (rediscoverable), not a ghost containers.json entry
            self._crun("delete", name, check=False)
            # A failed start leaves crun state dirs that make later runs fail
            # with "cannot open status file"
            shutil.rmtree(os.path.join(self.run_root, "crun-root", name),
                          ignore_errors=True)
            bundle = os.path.join(self.bundles, name)
            # non-host network: kill the netns keeper first (deleting the netns
            # makes pasta exit on its own)
            if os.path.isdir(bundle):
                try:
                    meta = _meta or {}
                    keeper = meta.get("keeper")
                    if keeper and keeper.get("pid"):
                        # best-effort invoker teardown before the keeper dies
                        user_nets = net.load_networks(self.run_root)
                        net_cfg = user_nets.get(meta.get("network") or "")
                        if meta.get("net_driver") == "cni":
                            net.cni_del(net_cfg, keeper, name)
                        elif meta.get("net_driver") == "netavark" and net_cfg:
                            net.netavark_teardown(net_cfg, keeper, name)
                        net.stop_keeper(keeper["pid"])
                except (OSError, ValueError):
                    pass
                subprocess.run(["umount", os.path.join(bundle, "rootfs")], capture_output=True)
                shutil.rmtree(bundle, ignore_errors=True)
        # The shared-netns network's aardvark entries sync with the container
        # deletion; the hosts managed block is refreshed too
        _net = _meta.get("network") if _meta else None
        self.refresh_dns_all(networks=[_net] if _net and _net != "host" else None)


    def set_network(self, name: str, network: str):
        """network connect/disconnect (stopped containers only): update the
        meta's network."""
        meta = self.get(name)
        if not meta:
            raise NoSuchContainerError(name)
        name = meta.get("name") or name
        if self.status(name) == "running":
            raise RuntimeError_(
                f"cannot change network of running container: {name} "
                f"(stop it first)")
        _old_net = meta.get("network")
        meta["network"] = network
        self.state.put_container(name, meta)
        _nets = sorted({n for n in (_old_net, network) if n and n != "host"})
        self.refresh_dns_all(networks=_nets or None)


    def rename(self, old: str, new: str):
        """Rename a stopped container: sync the bundle dir, crun state and
        the state files. If moving the bundle fails after the state entry
        was renamed, roll the entry back."""
        meta = self.get(old)
        if not meta:
            raise NoSuchContainerError(old)
        old = meta.get("name") or old
        if self.status(old) == "running":
            raise RuntimeError_(f"cannot rename running container: {old}")
        with self.state.locked():
            try:
                renamed = self.state.rename_entry(old, new)
            except KeyError as e:
                if e.args and e.args[0] == new:
                    raise RuntimeError_(f"container name already in use: {new}")
                raise NoSuchContainerError(old)
            old_bundle = os.path.join(self.bundles, old)
            new_bundle = os.path.join(self.bundles, new)
            moved = False
            try:
                if os.path.isdir(old_bundle):
                    os.rename(old_bundle, new_bundle)
                    moved = True
            except OSError as e:
                if moved:
                    try:
                        os.rename(new_bundle, old_bundle)
                    except OSError:
                        pass
                try:
                    self.state.rename_entry(new, old)
                except Exception:
                    pass
                raise RuntimeError_(f"rename {old} -> {new} failed: {e}")
            old_state = os.path.join(self.run_root, "crun-root", old)
            if os.path.isdir(old_state):
                try:
                    os.rename(old_state,
                              os.path.join(self.run_root, "crun-root", new))
                except OSError:
                    shutil.rmtree(old_state, ignore_errors=True)
