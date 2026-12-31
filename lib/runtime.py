"""podwisp runtime layer: OCI runtime abstraction (crun by default) +
container lifecycle + state management.

Layout (run_root, default ~/.local/run/podwisp):
    bundles/<name>/config.json   OCI runtime config
    bundles/<name>/rootfs        overlayfs merged mount point (while running)
    bundles/<name>/upper/        container writable layer
    bundles/<name>/meta.json     podwisp metadata (image, mounts, network, labels)
    containers.json              global container table {name: meta}
"""

import json
import os
import shutil
import subprocess
import sys
import time
from shlex import join as shlex_join

from lib import net
from lib.state import ContainerState
from lib.store import Store
from lib.util import overlay_opts, shq, wait_until


class Runtime_(Exception):
    pass


class RuntimeError_(Exception):
    pass


def copy_host_resolv(rootfs: str) -> None:
    """Copy the host /etc/resolv.conf into the container root filesystem.

    alpine/musl images often ship no usable resolver config (build-time apk
    and in-container npm would fail DNS); podman hands the host resolv.conf
    to containers by default — this aligns with that behavior.
    """
    try:
        with open("/etc/resolv.conf", "rb") as f:
            data = f.read()
    except OSError:
        return
    if not data.strip():
        return
    try:
        etc = os.path.join(rootfs, "etc")
        os.makedirs(etc, exist_ok=True)
        with open(os.path.join(etc, "resolv.conf"), "w") as f:
            f.write(data.decode("utf-8", "replace"))
    except OSError:
        pass


def no_such_container_msg(name: str) -> str:
    """Podman-style message for a missing container (shared by CLI and lib)."""
    return (f'no container with name or ID "{name}" found: no such container')


class NoSuchContainerError(RuntimeError_):
    """Missing container: CLI maps to podman-style Error + exit 125,
    the HTTP server maps to 404. Subclasses RuntimeError_ so existing
    generic handlers keep working."""

    def __init__(self, name: str):
        super().__init__(no_such_container_msg(name))
        self.container = name


class ContainerRuntime:
    """Unified wrapper over any OCI runtime (crun/runc/youki/krun)."""

    _probe_cache = {}  # run_root -> bool, for long-lived processes (serve)

    def __init__(self, runtime: str = "crun", run_root: str = None, store: Store = None):
        self.runtime = runtime
        self.run_root = os.path.expanduser(run_root or "~/.local/share/podwisp/run")
        self.store = store
        self.bundles = os.path.join(self.run_root, "bundles")
        os.makedirs(self.bundles, exist_ok=True)
        self.state = ContainerState(self.run_root)
        self.containers_file = self.state.path
        self.state.import_legacy_bundles(self.bundles)
        self.overlay_ok = self._probe_overlay_cached()

    # ---------- Metadata ----------

    def _load_containers(self) -> dict:
        return self.state.load()

    def _save_containers(self, ctrs: dict):
        self.state.save(ctrs)

    def _meta_path(self, name: str) -> str:
        return os.path.join(self.bundles, name, "meta.json")

    def log_path(self, name: str) -> str:
        """Persistent container stdout/stderr (podman logs source)."""
        return os.path.join(self.bundles, self._canon(name), "container.log")

    def _file_state_info(self, cname: str):
        """Read crun-root/<name>/status directly (no subprocess).

        The status file is what `crun state` itself reads, but crun also
        re-checks the init pid: a file saying "running" whose pid is dead
        or a zombie is really stopped. Returns None on any miss/parse
        failure so callers fall back to the subprocess."""
        path = os.path.join(self.run_root, "crun-root", cname, "status")
        try:
            with open(path) as f:
                st = json.load(f)
            status = (st.get("status") or "unknown").lower()
            pid = int(st.get("pid") or 0)
        except (OSError, ValueError, AttributeError):
            return None
        if status == "running" and pid:
            try:
                with open(f"/proc/{pid}/stat") as f:
                    if f.read().rsplit(") ", 1)[-1].split(" ", 1)[0] == "Z":
                        status = "stopped"
            except OSError:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    status = "stopped"
                except PermissionError:
                    pass  # exists, owned by someone else
                except OSError:
                    status = "stopped"
        return {"status": status, "pid": pid}

    def _raw_status(self, cname: str) -> str:
        """Container status for a real name: status file first, else crun."""
        info = self._file_state_info(cname)
        if info is not None:
            return info["status"]
        try:
            ret = self._crun("state", cname)
            return json.loads(ret.stdout).get("status", "unknown").lower()
        except (RuntimeError_, json.JSONDecodeError):
            return "unknown"

    def _running_set(self, ctrs: dict) -> set:
        return {n for n in ctrs if self._raw_status(n) == "running"}

    def refresh_hosts_files(self, ctrs=None, running=None):
        """Container DNS (host-network path): write the names/aliases of the
        group's running containers -> 127.0.0.1 into each container upper's
        /etc/hosts managed block. Fully refreshed after create and start;
        user-defined networks use aardvark-dns instead."""
        if ctrs is None:
            ctrs = self._load_containers()
        if running is None:
            running = self._running_set(ctrs)
        entries = []
        for cname, meta in ctrs.items():
            if meta.get("network", "host") != "host" or cname not in running:
                continue
            entries.append(("127.0.0.1", [cname] + list(meta.get("aliases") or [])))
        sig = tuple((cname, tuple(ns)) for _ip, ns in entries
                    for cname in ns[:1]) + tuple(
            (ip, tuple(ns)) for ip, ns in entries)
        if getattr(self, "_hosts_sig", None) == sig:
            return  # same running host entries as last refresh in-process
        self._hosts_sig = sig
        begin = "# podwisp-dns-begin"
        end = "# podwisp-dns-end"
        for cname, meta in ctrs.items():
            if meta.get("network", "host") != "host":
                continue
            hosts_path = os.path.join(self.bundles, cname, "upper", "etc", "hosts")
            try:
                base = ""
                if os.path.isfile(hosts_path):
                    with open(hosts_path) as f:
                        base = f.read()
                kept, in_block = [], False
                for line in base.splitlines():
                    if line.strip() == begin:
                        in_block = True
                        continue
                    if line.strip() == end:
                        in_block = False
                        continue
                    if not in_block:
                        kept.append(line)
                block = [begin] + [f"{ip} {' '.join(ns)}" for ip, ns in entries] \
                    + [end]
                content = "\n".join(kept + block) + "\n"
                if content != base:  # skip pointless rewrites (mtime churn)
                    os.makedirs(os.path.dirname(hosts_path), exist_ok=True)
                    with open(hosts_path, "w") as f:
                        f.write(content)
            except OSError:
                continue

    def refresh_network_dns(self, netname: str = None, ctrs=None, running=None):
        """Sync the user network's aardvark config (shared-netns fallback
        path): running containers (containers.json + bundle meta, two
        sources) -> one config file per network, hot-reloaded via SIGHUP.
        The netavark path maintains its own config on every setup."""
        nets = net.load_networks(self.run_root)
        if netname is None:
            targets = list(nets)
        elif isinstance(netname, (list, tuple, set)):
            targets = list(netname)
        else:
            targets = [netname]
        if ctrs is None:
            ctrs = self._load_containers()
        # merge bundle metas not yet in containers.json (one directory scan)
        merge_added = []
        if os.path.isdir(self.bundles):
            for fname in os.listdir(self.bundles):
                if fname in ctrs:
                    continue
                mpath = os.path.join(self.bundles, fname, "meta.json")
                if os.path.isfile(mpath):
                    try:
                        with open(mpath) as f:
                            ctrs[fname] = json.load(f)
                        merge_added.append(fname)
                    except (OSError, ValueError):
                        pass
        if running is None:
            running = self._running_set(ctrs)
        elif merge_added:
            # bundle-only containers were not in the caller's sweep
            running = running | {n for n in merge_added
                                 if self._raw_status(n) == "running"}
        for nname in targets:
            if nname not in nets:
                continue
            entries = [(cname, [cname] + list(meta.get("aliases") or []))
                       for cname, meta in ctrs.items()
                       if meta.get("network") == nname and cname in running]
            net.refresh_aardvark(self.run_root, nname, entries)

    def refresh_dns_all(self, netname=None, networks="all"):
        """One snapshot + one status sweep feeding both DNS refreshes
        (previously each reloaded containers.json and re-ran crun state
        for every container). networks: "all" (default), a network name
        or list of names to refresh, or None for hosts-only."""
        ctrs = self._load_containers()
        running = self._running_set(ctrs)
        if networks == "all":
            targets = netname
        else:
            targets = networks
        if targets is not None:
            self.refresh_network_dns(targets, ctrs=dict(ctrs), running=running)
        self.refresh_hosts_files(ctrs, running)

    @staticmethod
    def _resolve_from(name: str, ctrs: dict):
        if name in ctrs:
            return ctrs[name]
        # Unique prefix match for the podman-like ids shown by ps (12/64 hex
        # of sha256(name)); plain names never prefix-resolve, so a typo can
        # never hit an unintended container
        if len(name) >= 12 and all(c in "0123456789abcdef" for c in name):
            import hashlib
            hits = [k for k in ctrs
                    if hashlib.sha256(k.encode()).hexdigest().startswith(name)]
            if len(hits) == 1:
                return ctrs[hits[0]]
        return None

    def get(self, name: str, ctrs=None):
        if ctrs is None:
            ctrs = self._load_containers()
        return self._resolve_from(name, ctrs)

    def get_shared(self, name: str):
        """Read-only meta lookup via the state cache (no deepcopy).
        The returned dict is shared — callers must not mutate it."""
        return self._resolve_from(name, self.state.peek())

    def require(self, name: str):
        """(canon_name, meta) for a ref, or raise NoSuchContainerError.
        One state load serves the exact-match and hex-prefix lookups."""
        ctrs = self._load_containers()
        if name in ctrs:
            return name, ctrs[name]
        canon = self._canon(name, ctrs)
        if canon in ctrs:
            return canon, ctrs[canon]
        raise NoSuchContainerError(name)

    def _canon(self, name: str, ctrs=None) -> str:
        """Real container name for a ref: exact match, else the unique hex
        id prefix shown by ps. Bundle/crun-state paths are keyed by it."""
        # Fast path: an existing bundle dir named exactly `name` proves it
        # is already canonical (bundle dirs are keyed by container name),
        # skipping the state load entirely — this keeps per-container
        # status loops O(1) instead of deepcopying the whole table.
        if ctrs is None and os.path.isdir(os.path.join(self.bundles, name)):
            return name
        if ctrs is None:
            ctrs = self._load_containers()
        if name in ctrs:
            return name
        if len(name) >= 12 and all(c in "0123456789abcdef" for c in name):
            import hashlib
            hits = [k for k in ctrs
                    if hashlib.sha256(k.encode()).hexdigest().startswith(name)]
            if len(hits) == 1:
                return hits[0]
        return name

    def list(self):
        return self._load_containers()

    # ---------- Bundle construction ----------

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
        ovl = overlay_opts(f"{self.store.image_dir(meta['image'])}/rootfs",
                           f"{bundle}/upper", f"{bundle}/work")
        if self.overlay_ok:
            inner = (f"mount -t overlay overlay -o {shq(ovl)} "
                     f"{shq(bundle + '/rootfs')} "
                     f"&& exec {shlex_join(wrapped)}")
            return ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c", inner]
        inner = f"exec {shlex_join(wrapped)}"
        return ["sh", "-c", inner]

    def _probe_overlay_cached(self) -> bool:
        """Overlay probe result: in-process cache, then a run_root marker
        file (survives across CLI invocations), else probe for real.
        PODWISP_FORCE_PROBE=1 bypasses both caches."""
        key = os.path.realpath(self.run_root)
        if os.environ.get("PODWISP_FORCE_PROBE"):
            ok = self._probe_overlay()
            self._probe_cache[key] = ok
            return ok
        if key in self._probe_cache:
            return self._probe_cache[key]
        marker = os.path.join(self.run_root, ".overlay-probe")
        try:
            with open(marker) as f:
                cached = f.read().strip()
            if cached in ("ok", "fail"):
                self._probe_cache[key] = cached == "ok"
                return self._probe_cache[key]
        except OSError:
            pass
        ok = self._probe_overlay()
        self._probe_cache[key] = ok
        try:
            from lib.util import atomic_write_bytes
            atomic_write_bytes(marker, b"ok" if ok else b"fail")
        except OSError:
            pass
        return ok

    def _probe_overlay(self) -> bool:
        """Probe whether this environment supports overlay mounting inside a
        user-ns (the upperdir filesystem has limitations)."""
        import tempfile
        base = os.path.join(self.run_root, ".probe")
        os.makedirs(os.path.join(base, "u"), exist_ok=True)
        os.makedirs(os.path.join(base, "w"), exist_ok=True)
        os.makedirs(os.path.join(base, "m"), exist_ok=True)
        ret = subprocess.run(
            ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c",
             f"mount -t overlay overlay -o lowerdir={base}/l,upperdir={base}/u,"
             f"workdir={base}/w,userxattr {base}/m 2>/dev/null; "
             f"rc=$?; umount {base}/m 2>/dev/null; exit $rc"],
            capture_output=True,
        )
        # A missing lowerdir also errors, so retry once with /bin as the lower
        if ret.returncode != 0:
            ret = subprocess.run(
                ["unshare", "--user", "--map-root-user", "--mount", "--", "sh", "-c",
                 f"mount -t overlay overlay -o lowerdir=/bin,upperdir={base}/u,"
                 f"workdir={base}/w,userxattr {base}/m && umount {base}/m"],
                capture_output=True,
            )
        return ret.returncode == 0

    def _write_config_json(self, bundle: str, image_cfg: dict, args: dict):
        """Merge the image config with run flags to produce OCI config.json."""
        cfg = image_cfg.get("config", {}) or {}
        env = list(cfg.get("Env") or [])
        env.extend(args.get("env") or [])
        entrypoint = list(cfg.get("Entrypoint") or [])
        if args.get("entrypoint"):
            # explicit override: accept both "sh -c" strings and the JSON-ish
            # list form podman-compose passes ("[sh, -c]")
            val = args["entrypoint"].strip()
            if val.startswith("[") and val.endswith("]"):
                import json as _json
                try:
                    entrypoint = _json.loads(val)
                except _json.JSONDecodeError:
                    entrypoint = [p.strip().strip("'\"")
                                  for p in val[1:-1].split(",") if p.strip()]
            else:
                import shlex as _shlex
                entrypoint = _shlex.split(val)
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

        # Pre-create mount destinations in the overlay upper so that bind
        # mounts to paths missing in the image rootfs (e.g. file configs)
        # resolve at runtime
        upper = os.path.join(bundle, "upper")
        for m in args.get("mounts") or []:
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

        # podman/docker default capability set for the root container
        default_caps = [
            "CAP_CHOWN", "CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_FSETID",
            "CAP_KILL", "CAP_SETGID", "CAP_SETUID", "CAP_SETPCAP",
            "CAP_NET_BIND_SERVICE", "CAP_NET_RAW", "CAP_SYS_CHROOT",
            "CAP_MKNOD", "CAP_AUDIT_WRITE", "CAP_SETFCAP",
        ]
        cap_lists = {k: default_caps for k in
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
        with open(os.path.join(bundle, "config.json"), "w") as f:
            json.dump(spec, f, indent=2)

    # ---------- Lifecycle ----------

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

        user_nets = net.load_networks(self.run_root)
        if args.get("network") in user_nets and self.overlay_ok:
            # user-defined bridge network: keeper mounts the overlay and holds
            # the netns; the netavark/CNI invoker wires the interface and owns
            # port forwarding
            net_cfg = user_nets[args["network"]]
            merged = os.path.join(bundle, "rootfs")
            os.makedirs(merged, exist_ok=True)
            state = os.path.join(self.run_root, "netns", name)
            keeper = None
            netavark_ok = False
            if net_cfg["driver"] in ("netavark", "bridge") and \
                    os.path.isfile(net._bin("netavark")):
                try:
                    # netavark must run inside the container's user ns (a
                    # host-side setns into a foreign user ns is denied), so
                    # the setup command is chained into the keeper itself
                    nv_cmd = net.netavark_prepare(net_cfg, name,
                                                  args.get("ports", []),
                                                  state)
                    keeper = net.start_keeper(
                        self.run_root, name,
                        {"lower": self.store.image_dir(image_id) + "/rootfs",
                         "upper": os.path.join(bundle, "upper"),
                         "work": os.path.join(bundle, "work"),
                         "merged": merged},
                        netavark_cmd=nv_cmd)
                    out = os.path.join(state, "netavark-out.json")

                    def _nv_done():
                        # True also when the keeper died (wait_until then
                        # returns and the exists-check below raises)
                        if keeper["pid"] and not os.path.exists(
                                f"/proc/{keeper['pid']}"):
                            return True
                        return os.path.exists(out)

                    wait_until(_nv_done, 5, 0.1)
                    if not os.path.exists(out):
                        try:
                            with open(os.path.join(state, "netavark.log")) as f:
                                err = f.read().strip()
                        except OSError:
                            err = "no output"
                        raise RuntimeError_(
                            f"netavark setup failed: {err or 'keeper exited'}")
                    # aardvark: netavark setup already wrote the DNS config
                    # and started aardvark (-a); the container resolv.conf
                    # points at its dns_server_ips (gateway IPs)
                    with open(out) as f:
                        dns_ips = (json.load(f).get("dns_server_ips") or [])
                    if not dns_ips:
                        raise RuntimeError_("netavark output has no "
                                            "dns_server_ips")
                    with open(os.path.join(bundle, "upper", "etc",
                                           "resolv.conf"), "w") as f:
                        f.write("".join(f"nameserver {ip}\n" for ip in dns_ips))
                    netavark_ok = True
                except (RuntimeError_, OSError, ValueError) as e:
                    # setns denied in nested sandboxes etc.: fall back to
                    # shared netns + aardvark
                    import sys as _sys
                    print(f"podwisp: netavark setup unavailable ({e}); "
                          f"falling back to shared netns + aardvark-dns",
                          file=_sys.stderr)
                    if keeper and keeper.get("pid"):
                        net.stop_keeper(keeper["pid"])
                    keeper = None
                    netavark_ok = False
            if not netavark_ok:
                # Shared-netns fallback: one netns per network (a network-
                # scoped DNS server resident on 127.0.0.1:53). Containers do
                # NOT declare the netns in config.json (crun's open of ns
                # files gets EPERM in nested sandboxes); the start script
                # setns's first, then crun — processes inherit the netns
                dns_pid_file = os.path.join(self.run_root, "netns",
                                            f"net-{args['network']}",
                                            "aardvark.pid")
                force = not net.netns_joinable_from_nsd(self.run_root,
                                                        dns_pid_file)
                try:
                    net.refresh_aardvark(self.run_root, args["network"], [],
                                         force=force)
                except net.NetworkError as e:
                    # aardvark unavailable (e.g. its child cannot run in a
                    # nested sandbox) -> degrade to host networking + hosts
                    # injection (the verified path), containers stay usable
                    print(f"podwisp: {e}; falling back to host networking "
                          f"+ hosts injection", file=sys.stderr)
                    args["network"] = "host"
                else:
                    if force:
                        # The other containers joined the old netns which
                        # died with the old server -> restart them all to
                        # rejoin the new netns (best-effort, failures do not
                        # block creation)
                        for cname, m in self._load_containers().items():
                            if (cname != name
                                    and m.get("network") == args["network"]
                                    and m.get("net_driver") == "shared"
                                    and self.status(cname) == "running"):
                                try:
                                    self.stop(cname)
                                    self.start(cname)
                                except Exception:
                                    pass
                    args["ns"] = None
                    args["net_driver"] = "shared"
                    with open(os.path.join(bundle, "upper", "etc",
                                           "resolv.conf"), "w") as f:
                        f.write("nameserver 127.0.0.1\n")
            if keeper and netavark_ok:
                args["ns"] = keeper
                args["net_driver"] = net_cfg["driver"]
        elif self.overlay_ok and args.get("network", "host") == "host":
            # host network: the overlay is mounted at startup inside the
            # unshare user+mount ns
            merged = os.path.join(bundle, "rootfs")
            os.makedirs(merged, exist_ok=True)
            args["ns"] = None
        elif self.overlay_ok:
            # non-host network: a netns keeper holds user+mount+net ns with the
            # overlay mounted; the container joins via config.json ns paths
            merged = os.path.join(bundle, "rootfs")
            os.makedirs(merged, exist_ok=True)
            keeper = net.start_keeper(
                self.run_root, name,
                {"lower": self.store.image_dir(image_id) + "/rootfs",
                 "upper": os.path.join(bundle, "upper"),
                 "work": os.path.join(bundle, "work"),
                 "merged": merged})
            args["ns"] = keeper
        else:
            # Overlay unsupported in this environment (upperdir FS limits):
            # fall back to copying the rootfs
            rootfs_src = self.store.image_dir(image_id) + "/rootfs"
            shutil.copytree(rootfs_src, os.path.join(bundle, "rootfs"),
                            symlinks=True, dirs_exist_ok=True)
            copy_host_resolv(os.path.join(bundle, "rootfs"))
            args["ns"] = None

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
            self.state.insert_container(self.bundles, name, meta)
        except KeyError:
            shutil.rmtree(bundle, ignore_errors=True)
            raise RuntimeError_(f"container {name} already exists")
        self.refresh_dns_all(networks=meta["network"]
                              if meta.get("net_driver") == "shared" else None)
        return name

    def _crun_cmd(self, *cmd_args) -> list:
        """crun global flags: state dir points to a user-writable path (rootless)."""
        return [self.runtime, "--root", os.path.join(self.run_root, "crun-root"), *cmd_args]

    def _crun(self, *cmd_args, check=True):
        ret = subprocess.run(self._crun_cmd(*cmd_args), capture_output=True, text=True)
        if check and ret.returncode != 0:
            raise RuntimeError_(
                f"{self.runtime} {' '.join(cmd_args[:2])}: {ret.stderr.strip() or ret.stdout.strip()}")
        return ret

    def start(self, name: str):
        """Start the container. Everything runs inside nsd (the shared user
        ns): joining keeper netns from the host is denied, and the full uid
        map lets images chown to non-root users (redis uid 999)."""
        import shlex as _shlex
        import time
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
            dns_pid_file = os.path.join(self.run_root, "netns",
                                        f"net-{meta['network']}",
                                        "aardvark.pid")
            if not net.netns_joinable_from_nsd(self.run_root, dns_pid_file):
                net.refresh_aardvark(self.run_root, meta["network"],
                                     [(name, [name] + list(meta.get("aliases")
                                                           or []))],
                                     force=True)
                # The other containers joined the old netns which died with
                # the old server -> restart them all to rejoin the new netns
                # (this container then starts normally)
                for cname, m in self._load_containers().items():
                    if (cname != name
                            and m.get("network") == meta["network"]
                            and m.get("net_driver") == "shared"
                            and self.status(cname) == "running"):
                        self.stop(cname)
                        self.start(cname)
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
                ovl = overlay_opts(
                    f"{self.store.image_dir(meta['image'])}/rootfs",
                    f"{bundle}/upper", f"{bundle}/work")
                script_lines.append(
                    f"mount -t overlay overlay -o {shq(ovl)} "
                    f"{shq(bundle + '/rootfs')} || exit 1")
        else:
            # host network: mount the overlay inside nsd before crun
            script_lines.append(
                f"mount -t overlay overlay -o " +
                shq(overlay_opts(f"{self.store.image_dir(meta['image'])}/rootfs",
                                 f"{bundle}/upper", f"{bundle}/work")) +
                f" {shq(bundle + '/rootfs')} || exit 1")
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
            pid_file = os.path.join(self.run_root, "netns",
                                    f"net-{meta['network']}", "aardvark.pid")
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
        self.state.put_container(self.bundles, name, meta)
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

    def state_info(self, name: str) -> dict:
        """{"status": ..., "pid": ...} from the status file when present,
        else one crun state call (shared by status() and inspect)."""
        canon = self._canon(name)
        info = self._file_state_info(canon)
        if info is not None:
            return info
        try:
            ret = self._crun("state", canon)
            st = json.loads(ret.stdout)
            return {"status": (st.get("status") or "unknown").lower(),
                    "pid": int(st.get("pid") or 0)}
        except (RuntimeError_, json.JSONDecodeError, ValueError, AttributeError):
            return {"status": "unknown", "pid": 0}

    def status(self, name: str) -> str:
        return self.state_info(name)["status"]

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
                    with open(os.path.join(bundle, "meta.json")) as f:
                        meta = json.load(f)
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
        self.state.put_container(self.bundles, name, meta)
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
                self.state.write_meta(self.bundles, new, renamed)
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

    def exec(self, name: str, command: list, env=None, workdir=None) -> int:
        """exec: rebuild the container's mount view (overlay + binds inside an
        unshare) and run the command via chroot.

        crun exec is not used: the container init lives in a mount ns inside a
        user-ns, and a host-side crun exec setns gets Permission denied. The
        chroot approach has no such limitation.
        """
        meta = self.get(name)
        if not meta:
            print(f"Error: {no_such_container_msg(name)}", file=sys.stderr)
            return 125
        # A ps-shown hex id prefix may have resolved here; the bundle, crun
        # state and netns paths are all keyed by the real container name
        name = meta.get("name") or name
        bundle = os.path.join(self.bundles, name)
        rootfs = os.path.join(bundle, "rootfs")
        if not os.path.isdir(rootfs):
            # containers.json still knows the container but its bundle is
            # gone (wiped state): fail clearly instead of leaking the chroot
            # helper's traceback
            print(f"Error: container state missing ({rootfs}); state may have "
                  f'been wiped — recreate with "podwisp run"', file=sys.stderr)
            return 125
        workdir = workdir or meta.get("cwd") or "/"

        # Env: image Env + exec env (the latter wins)
        env_map = {}
        if meta.get("image"):
            img_env = (self.store.image_config(meta["image"])
                       .get("config", {}) or {}).get("Env") or []
            for kv in img_env:
                k, _, v = kv.partition("=")
                env_map[k] = v
        for kv in env or []:
            k, _, v = kv.partition("=")
            env_map[k] = v
        env_map.setdefault("PATH", "/usr/local/sbin:/usr/local/bin:"
                           "/usr/sbin:/usr/bin:/sbin:/bin")

        lines = []
        if self.overlay_ok and meta.get("image"):
            img_dir = self.store.image_dir(meta["image"])
            ovl = overlay_opts(f"{img_dir}/rootfs",
                               f"{bundle}/upper", f"{bundle}/work")
            lines.append(
                f"mount -t overlay overlay -o {ovl} {rootfs} || "
                "{ echo 'podwisp: exec: overlay mount failed' >&2; exit 125; }")
        # Replay bind mounts: mounted at the destination inside the rootfs
        # (visible after chroot)
        for m in meta.get("mounts", []):
            dst = rootfs + m["destination"]
            lines.append(f"mkdir -p {shlex_quote(dst)} 2>/dev/null")
            opt = ",ro" if not m.get("rw") else ""
            lines.append(f"mount --bind -o bind{opt} {shlex_quote(m['source'])} "
                         f"{shlex_quote(dst)} 2>/dev/null")

        # chroot is executed by python3 (the host may lack a chroot binary):
        # os.chroot -> chdir -> resolve absolute path inside the container -> execve
        py = ("import os,sys,json;"
              "root=sys.argv[1];wd=sys.argv[2];envm=json.loads(sys.argv[3]);"
              "cmd=sys.argv[4:];"
              "os.chroot(root);"
              "os.chdir(wd) if os.path.isdir(wd) else os.chdir('/');"
              "a=cmd[0];"
              "a=[d.rstrip('/')+'/'+a for d in envm.get('PATH','').split(':')"
              " if os.path.isfile(d.rstrip('/')+'/'+a)] or cmd;"
              "os.execve(a[0],cmd,envm)")
        inner = ("; ".join(lines) + "; " if lines else "") + \
            (f"exec python3 -c {shlex_quote(py)} {shlex_quote(rootfs)} "
             f"{shlex_quote(workdir)} {shlex_quote(json.dumps(env_map))} "
             f"{shlex_join(command)}")
        cmd = ["unshare", "--user", "--map-root-user", "--mount",
               "--", "sh", "-c", inner]
        if meta.get("net_driver") == "shared":
            # Pre-check: the DNS server may have died with nsd/churn -> if
            # un-joinable, force-restart it
            pid_file = os.path.join(self.run_root, "netns",
                                    f"net-{meta['network']}", "aardvark.pid")
            if not net.netns_joinable_from_nsd(self.run_root, pid_file):
                net.refresh_aardvark(self.run_root, meta["network"],
                                     [(name, [name])], force=True)
            # Shared netns: the host side cannot setns (the network belongs
            # to nsd's user-ns) -> nsenter into the network netns inside nsd
            # before executing; output goes to a log file and a done-marker
            # carries the exit code back
            state = os.path.join(self.run_root, "netns", name)
            os.makedirs(state, exist_ok=True)
            script_path = os.path.join(state, "exec.sh")
            log_path = script_path + ".log"
            done = script_path + ".done"
            try:
                os.unlink(done)
            except OSError:
                pass
            with open(script_path, "w") as f:
                f.write("NS_PID=$(cat " + pid_file + "); "
                        "nsenter --net=/proc/$NS_PID/ns/net -- "
                        "unshare --user --map-root-user --mount -- sh -c "
                        + shlex_quote(inner) + "\n"
                        "echo $? > " + done + "\n")
            net.run_in_nsd(self.run_root, script_path, log_path)
            code = 1
            if wait_until(lambda: os.path.exists(done), 60, 0.1):
                try:
                    code = int(open(done).read().strip())
                except (OSError, ValueError):
                    code = 1
            try:
                sys.stdout.write(open(log_path).read())
            except OSError:
                pass
            return code
        # Serving (remote) execution needs the child output relayed to the client
        if getattr(self, "capture_output", False):
            ret = subprocess.run(cmd, capture_output=True, text=True)
            if ret.stdout:
                sys.stdout.write(ret.stdout)
            if ret.stderr:
                sys.stderr.write(ret.stderr)
            return ret.returncode
        # Local path: inherited stdio (interactive sessions work without a
        # pty since the child shares the real terminal). Forward SIGINT/
        # SIGTERM to the child so podwisp stays alive to reap it and return
        # the real exit code — the terminal's group SIGINT would otherwise
        # kill podwisp first and lose it.
        import signal
        proc = subprocess.Popen(cmd)

        def _forward(signum, _frame):
            try:
                proc.send_signal(signum)
            except ProcessLookupError:
                pass

        old_int = signal.signal(signal.SIGINT, _forward)
        old_term = signal.signal(signal.SIGTERM, _forward)
        try:
            return proc.wait()
        finally:
            signal.signal(signal.SIGINT, old_int)
            signal.signal(signal.SIGTERM, old_term)


shlex_quote = shq
