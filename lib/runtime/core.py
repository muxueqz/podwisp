"""ContainerRuntime core: state, metadata lookup, status, overlay probe."""

import json
import os
import subprocess

from lib import net
from lib.state import ContainerState
from lib.store import Store

from .common import NoSuchContainerError, RuntimeError_
from .exec import ExecMixin
from .lifecycle import LifecycleMixin


class ContainerRuntime(LifecycleMixin, ExecMixin):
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


    def _load_containers(self) -> dict:
        return self.state.load()


    def _save_containers(self, ctrs: dict):
        self.state.save(ctrs)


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
            status = (st.get("status") or "").lower()
            pid = int(st.get("pid") or 0)
        except (OSError, ValueError, AttributeError):
            return None
        # Newer crun status files omit "status": derive it from the init pid
        if not status:
            status = "running" if pid else "stopped"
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
        if running is None:
            running = self._running_set(ctrs)
        for nname in targets:
            if nname not in nets:
                continue
            members = [(cname, meta) for cname, meta in ctrs.items()
                       if meta.get("network") == nname and cname in running]
            entries = [(cname, [cname] + list(meta.get("aliases") or []))
                       for cname, meta in members]
            ports = [p for _cname, meta in members
                     for p in (meta.get("ports") or [])]
            net.refresh_aardvark(self.run_root, nname, entries, ports=ports)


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


    def _crun_cmd(self, *cmd_args) -> list:
        """crun global flags: state dir points to a user-writable path (rootless)."""
        return [self.runtime, "--root", os.path.join(self.run_root, "crun-root"), *cmd_args]


    def _crun(self, *cmd_args, check=True):
        ret = subprocess.run(self._crun_cmd(*cmd_args), capture_output=True, text=True)
        if check and ret.returncode != 0:
            raise RuntimeError_(
                f"{self.runtime} {' '.join(cmd_args[:2])}: {ret.stderr.strip() or ret.stdout.strip()}")
        return ret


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


    def _write_config_json(self, bundle: str, image_cfg: dict, args: dict):
        """Merge the image config with run flags to produce OCI config.json."""
        from . import oci
        oci.write_config(bundle, image_cfg, args)
