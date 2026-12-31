"""podwisp network layer.

Modes:
    host        Inherit the host network namespace (no netns)
    none        Own netns, no external connectivity
    pasta       (default) netns keeper + pasta --netns attach (podman-style),
                supports -p port mapping
    netavark    Multi-container bridge + aardvark-dns (future work)
    cni         containernetworking-plugins invoker (future work)

Design note (measured in this nested environment):
    Running pasta *inside* an unshare user-ns breaks the tap setup (the
    container netns only has lo). Therefore we use the podman model: a
    host-side keeper process holds user+mount+net namespaces, pasta attaches
    with --netns/--userns to configure networking, and the crun container
    joins the same namespaces via config.json paths.
"""

import json
import os
import shutil
import subprocess

from lib.util import overlay_opts, shq, wait_until

# Overlay mounting needs user+mount ns; non-host networks additionally need net ns
_KEEPER_UNSHARE = ["unshare", "--user", "--map-root-user", "--mount", "--net"]


def parse_ports(port_args) -> list:
    """Parse -p/--publish arguments -> pasta forwarding arguments.

    SPEC syntax (pasta -t): [ADDR/]HOST_PORT:CONTAINER_PORT[/PROTO]
    Supports 8080:80, 127.0.0.1:8080:80, 53:53/udp, dynamic -p 80 (auto port).
    """
    pasta_args = []
    for p in port_args or []:
        proto = ""
        spec = p
        if "/" in spec and spec.rsplit("/", 1)[1] in ("udp", "tcp"):
            spec, proto = spec.rsplit("/", 1)
            proto = f"/{proto}"
        parts = spec.split(":")
        if len(parts) == 1:
            # Dynamic port: container port -> auto-assigned host port
            pasta_args += ["-t", f"auto:{parts[0]}"]
        elif len(parts) == 2:
            # pasta SPEC: HOST_PORT:CONTAINER_PORT
            pasta_args += ["-t", f"{parts[0]}:{parts[1]}{proto}"]
        else:
            host_ip, host_port, ctr_port = parts[-3], parts[-2], parts[-1]
            pasta_args += ["-t", f"{host_ip}/{host_port}:{ctr_port}{proto}"]
    return pasta_args


def _subuid_range(conf_path: str, uid: int):
    """Return the subuid/subgid range start for the invoking user, or None."""
    import pwd
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        return None
    try:
        with open(conf_path) as f:
            for line in f:
                parts = line.split(":")
                if len(parts) >= 3 and parts[0] == user:
                    return int(parts[1])
    except OSError:
        pass
    return None


def _nsd_state(run_root: str) -> str:
    return os.path.join(run_root, "nsd")


def start_nsd(run_root: str) -> dict:
    """Start (or reuse) the per-run_root namespace daemon.

    nsd holds ONE user+mount namespace shared by everything that must
    cooperate: netns keepers, crun container starts and netavark/pasta
    wiring. Joining a foreign user ns from the host is impossible without
    privileges (setns: Permission denied), so nsd executes those pieces via
    a fifo command channel instead — the podman rootless model, where all
    containers share a single user namespace.

    The full uid range is mapped (--map-users=auto) so processes inside can
    chown to any container user (e.g. redis uid 999); falls back to
    --map-root-user on older util-linux.
    """
    import time
    state = _nsd_state(run_root)
    os.makedirs(state, exist_ok=True)
    pid_file = os.path.join(state, "pid")
    fifo = os.path.join(state, "cmd.fifo")
    if os.path.exists(pid_file):
        try:
            with open(pid_file) as f:
                pid = int(f.read().strip())
            os.kill(pid, 0)
            return {"pid": pid, "fifo": fifo}
        except (OSError, ValueError):
            pass
    if os.path.exists(fifo):
        os.unlink(fifo)
    os.mkfifo(fifo)
    sh_path = os.path.join(state, "nsd.sh")
    ready_file = os.path.join(state, "ready")
    with open(sh_path, "w") as f:
        # grep reads the content: /proc files stat as size 0, so [ -s ] lies
        f.write("until grep -q . /proc/self/uid_map; do sleep 0.1; done\n"
                f"exec 3<> {fifo}\n"
                f"echo ready > {ready_file}\n"
                "while read -r line <&3; do\n"
                "    eval \"$line\" &\n"
                "done\n")
    try:
        os.unlink(ready_file)
    except OSError:
        pass
    import time
    proc = subprocess.Popen(
        ["unshare", "--user", "--mount", "sh", sh_path],
        stdout=DEVNULL, stderr=DEVNULL, start_new_session=True)
    pid = proc.pid  # unshare execs the shell: same pid, inside the new userns
    uid = os.getuid()
    subuid = _subuid_range("/etc/subuid", uid)
    subgid = _subuid_range("/etc/subgid", uid)
    for helper, map_file, sub_start in (("newuidmap", "uid_map", subuid),
                                        ("newgidmap", "gid_map", subgid)):
        setgroups = "/proc/%d/setgroups" % pid
        try:
            with open(setgroups, "w") as f:
                f.write("deny\n")
        except OSError:
            pass
        if sub_start is not None:
            subprocess.run([helper, str(pid), "0", str(uid), "1",
                            "1", str(sub_start), "65536"], check=False)
        else:
            subprocess.run([helper, str(pid), "0", str(uid), "1"], check=False)
        # wait until the map lands
        def _map_landed():
            try:
                with open(f"/proc/{pid}/{map_file}") as f:
                    return bool(f.read().strip())
            except OSError:
                return False
        wait_until(_map_landed, 5, 0.1)
    # nsd serves commands only after it holds the fifo open (exec 3<>);
    # without this handshake, early fifo writes would be lost with the
    # pipe buffer when no reader fd exists
    wait_until(lambda: os.path.exists(ready_file), 5, 0.1)
    with open(pid_file, "w") as f:
        f.write(str(pid))
    return {"pid": pid, "fifo": fifo}


def run_in_nsd(run_root: str, script_path: str, log_path: str):
    """Execute a script file inside nsd's namespaces (fire and forget)."""
    nsd = start_nsd(run_root)
    # O_RDWR: a fifo opened for write alone blocks until a reader appears;
    # read-write never blocks and rides the pipe buffer
    fd = os.open(nsd["fifo"], os.O_RDWR)
    try:
        os.write(fd, f"sh {script_path} > {log_path} 2>&1 &\n".encode())
    finally:
        os.close(fd)


def start_keeper(run_root: str, name: str, ovl_opts: dict,
                 netavark_cmd: str = None) -> dict:
    """Start a netns keeper inside nsd: mounts the overlay and (netavark
    mode) creates the container netns as a child, then wires it.

    Returns {"pid", "netns", "userns", "mntns", "state", "merged"}.
    """
    import time
    state = os.path.join(run_root, "netns", name)
    os.makedirs(state, exist_ok=True)
    nsd = start_nsd(run_root)
    # stale pid/result files from a previous container of the same name
    for stale in ("netns.pid", "netavark-out.json", "netavark.log"):
        try:
            os.unlink(os.path.join(state, stale))
        except OSError:
            pass
    mount_cmd = (f"mount -t overlay overlay -o "
                 f"{shq(overlay_opts(ovl_opts['lower'], ovl_opts['upper'], ovl_opts['work']))} {shq(ovl_opts['merged'])}")
    if netavark_cmd:
        script = (
            f"{mount_cmd} || exit 1\n"
            f"unshare --net -- sleep infinity &\n"
            f"CPID=$!\n"
            f"echo $CPID > {shq(os.path.join(state, 'netns.pid'))}\n"
            f"{netavark_cmd}\n"
            f"wait $CPID 2>/dev/null\n"
            f"exec sleep infinity\n"
        )
    else:
        script = f"{mount_cmd}\nexec sleep infinity\n"
    script_path = os.path.join(state, "keeper.sh")
    with open(script_path, "w") as f:
        f.write(script)
    run_in_nsd(run_root, script_path, os.path.join(state, "keeper.out"))
    netns = f"/proc/{nsd['pid']}/ns/net"
    if netavark_cmd:
        # netns comes from the child created inside nsd; poll for it
        pid_file = os.path.join(state, "netns.pid")
        _found = {}

        def _netns_ready():
            try:
                with open(pid_file) as f:
                    cpid = f.read().strip()
            except OSError:
                return False
            if cpid:
                _found["netns"] = f"/proc/{cpid}/ns/net"
                return True
            return False
        wait_until(_netns_ready, 5, 0.1)
        netns = _found.get("netns", netns)
    return {
        "pid": nsd["pid"],
        "netns": netns,
        "userns": f"/proc/{nsd['pid']}/ns/user",
        "mntns": f"/proc/{nsd['pid']}/ns/mnt",
        "state": state,
        "merged": ovl_opts["merged"],
    }


def dns_config_dir(run_root: str, netname: str) -> str:
    d = os.path.join(run_root, "dns", netname)
    os.makedirs(d, exist_ok=True)
    return d


def netns_joinable_from_nsd(run_root: str, pid_file: str) -> bool:
    """Probe whether a netns is joinable from the nsd context.

    After an nsd restart its user-ns changes: the old DNS server's netns is
    owned by the old user-ns, so setns from inside nsd gets EPERM — while the
    host-side /proc ns file open is unrestricted, which fools liveness
    checks. Hence the real test must run inside nsd.
    """
    import time
    try:
        with open(pid_file) as f:
            sp = f.read().strip()
    except OSError:
        return False
    if not sp:
        return False
    state = os.path.dirname(pid_file)
    probe = os.path.join(state, "join-probe.sh")
    with open(probe, "w") as f:
        f.write(f"nsenter --net=/proc/{sp}/ns/net -- true 2>/dev/null "
                "&& echo JOIN-OK\n")
    log = probe + ".log"
    try:
        os.unlink(log)
    except OSError:
        pass
    run_in_nsd(run_root, probe, log)

    def _joined():
        try:
            with open(log) as f:
                return "JOIN-OK" in f.read()
        except OSError:
            return False
    return wait_until(_joined, 3, 0.1)


def refresh_aardvark(run_root: str, netname: str, entries, port: int = 53,
                     force: bool = False):
    """Write the network DNS config (aardvark text format) and keep aardvark
    resident in the shared netns (127.0.0.1:<port>; containers point at it
    via resolv.conf).

    entries: [(container_id, [names...])] — running containers only.
    Config changes hot-reload via SIGHUP (aardvark-native).
    """
    import time
    import signal
    d = dns_config_dir(run_root, netname)
    lines = ["127.0.0.1"]
    for cid, names in entries:
        # <id> <ipv4> <ipv6 empty = two spaces> <comma-separated names>
        lines.append(f"{cid} 127.0.0.1  {','.join(names)}")
    with open(os.path.join(d, netname), "w") as f:
        f.write("\n".join(lines) + "\n")

    state = os.path.join(run_root, "netns", f"net-{netname}")
    os.makedirs(state, exist_ok=True)
    pid_file = os.path.join(state, "aardvark.pid")
    if force:
        # Force restart: after an nsd restart the old server's netns belongs
        # to the old user-ns and is un-joinable from nsd
        try:
            with open(pid_file) as f:
                os.kill(int(f.read().strip()), signal.SIGKILL)
        except (OSError, ValueError):
            pass
        try:
            os.unlink(pid_file)
        except OSError:
            pass
    pid = None
    if os.path.isfile(pid_file):
        try:
            with open(pid_file) as f:
                pid = int(f.read().strip())
            # Alive only if the ns file opens (a zombie's ns file open gets
            # EPERM)
            fd = os.open(f"/proc/{pid}/ns/net", os.O_RDONLY)
            os.close(fd)
            os.kill(pid, 0)
        except (OSError, ValueError):
            pid = None
    if pid:
        try:
            os.kill(pid, signal.SIGHUP)
            return {"netns": f"/proc/{pid}/ns/net", "pid": pid}
        except OSError:
            pid = None
    aar = _bin("aardvark-dns")
    script = os.path.join(state, "aardvark.sh")
    with open(script, "w") as f:
        # netns ownership is key: unshare --net inside nsd's user-ns so the
        # new netns is owned by that user-ns → mapped root can bind 53
        # (binding in the host netns is denied); containers share nsd's
        # user-ns and can setns into it. pasta provides outbound
        # connectivity for the netns (aardvark upstream forwarding) and stays
        # resident.
        _inner = (f"ip link set lo up 2>/dev/null || true; "
                  f"echo $$ > {shq(pid_file)}; "
                  f"exec {shq(aar)} --config {shq(d)} --port {port} run")
        f.write(f"unshare --net -- sh -c {shq(_inner)} &\n"
                "sleep 0.5\n"
                "NP=$(cat " + shq(pid_file) + ")\n"
                "pasta --netns /proc/$NP/ns/net --no-pidns --config-net "
                ">/dev/null 2>&1 &\n"
                "wait\n")
    run_in_nsd(run_root, script, os.path.join(state, "aardvark.log"))
    _pid = {}

    def _aardvark_up():
        try:
            with open(pid_file) as f:
                cand = int(f.read().strip())
            fd = os.open(f"/proc/{cand}/ns/net", os.O_RDONLY)
            os.close(fd)
            os.kill(cand, 0)
        except (OSError, ValueError):
            _pid["v"] = None
            return False
        _pid["v"] = cand
        return True
    wait_until(_aardvark_up, 2.5, 0.1)
    pid = _pid.get("v")
    if pid:
        # Grace liveness confirmation: when aardvark's child fails, the main
        # process exits ~2s later and leaves a zombie whose
        # /proc/<pid>/ns/net makes container setns fail with EPERM; trust
        # the pid only if it survives the grace period — poll so a dead or
        # zombie pid fails fast instead of always sleeping the full grace
        _dead = {}

        def _aardvark_died():
            try:
                with open(f"/proc/{pid}/stat") as f:
                    if f.read().rsplit(") ", 1)[-1].split(" ", 1)[0] == "Z":
                        _dead["v"] = True
                        return True
                os.kill(pid, 0)
            except (OSError, ValueError, IndexError):
                _dead["v"] = True
                return True
            return False
        wait_until(_aardvark_died, 2.5, 0.1)
        if _dead.get("v"):
            pid = None
    if pid:
        return {"netns": f"/proc/{pid}/ns/net", "pid": pid, "impl": "aardvark"}
    raise NetworkError(
        f"aardvark-dns failed to start for network {netname} "
        f"(need podman's aardvark-dns; see "
        f"{os.path.join(state, 'aardvark.log')})")


def wait_netns_ready(netns_path: str, timeout: float = 3.0) -> bool:
    return wait_until(lambda: os.path.exists(netns_path), timeout, 0.1) \
        or os.path.exists(netns_path)


def pasta_attach(netns: str, userns: str, ports: list, log_path: str = None):
    """Attach pasta to an existing netns (daemonizes, lives with the netns).

    The daemonized child inherits the pipes, so use Popen + poll:
    still running = attached; exited non-zero = failed.
    stderr goes to log_path when provided (for diagnostics).
    """
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        err = open(log_path, "w")
    else:
        err = DEVNULL
    proc = subprocess.Popen(
        ["pasta", "--netns", netns, "--userns", userns,
         "--config-net", *parse_ports(ports)],
        stdout=DEVNULL, stderr=err, start_new_session=True,
    )
    if log_path:
        err.close()
    import time
    time.sleep(1.0)  # give pasta time to configure the netns
    rc = proc.poll()
    if rc is None or rc == 0:
        return  # still forwarding in the background, or exited cleanly
    detail = ""
    if log_path and os.path.exists(log_path):
        with open(log_path, "r", errors="replace") as f:
            detail = f.read()[-400:]
    raise RuntimeError(f"pasta attach failed: exit {rc} {detail}")


def stop_keeper(pid: int):
    """Kill the keeper: deleting the netns makes pasta exit as well."""
    import signal
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


DEVNULL = subprocess.DEVNULL


def wrap_network_cmd(network: str, crun_args: list, ports: list) -> list:
    """Wrap the crun start command per network mode (pasta command mode).

    Returns the full argv (executed inside the user-ns).
    --no-pidns: prevents the crun container from dying with the parent
    process under pasta's private PID ns.
    """
    if network == "host":
        return crun_args
    if network == "none":
        return ["unshare", "--net", "--", *crun_args]
    if network != "pasta":
        # user-defined bridge network: the netns comes from config paths
        # (wired by the netavark/CNI invoker), no wrapping needed here
        return crun_args
    pasta_args = ["--no-pidns", "--config-net", *parse_ports(ports)]
    return ["pasta", *pasta_args, "--", *crun_args]


# ---------- User-defined networks (netavark / CNI backends) ----------

class NetworkError(Exception):
    pass


def networks_path(run_root: str) -> str:
    return os.path.join(run_root, "networks.json")


def load_networks(run_root: str) -> dict:
    path = networks_path(run_root)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def save_networks(run_root: str, nets: dict):
    path = networks_path(run_root)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(nets, f, indent=2)
    os.replace(tmp, path)


def create_network(run_root: str, name: str, subnet: str = None,
                   driver: str = "bridge") -> dict:
    """Register a user-defined network. Subnet auto-allocates 10.<n>.0.0/24."""
    nets = load_networks(run_root)
    if name in nets:
        raise NetworkError(f"network {name} already exists")
    if not subnet:
        used = {n.get("subnet", "").split(".")[1] for n in nets.values()}
        for i in range(10, 255):
            if str(i) not in used:
                subnet = f"10.{i}.0.0/24"
                break
        if not subnet:
            raise NetworkError("no free subnet in 10.x.0.0/24 range")
    cfg = {"name": name, "driver": driver, "subnet": subnet,
           "gateway": subnet.rsplit(".", 2)[0] + ".1"}
    nets[name] = cfg
    save_networks(run_root, nets)
    return cfg


# Distribution packages may install outside PATH (e.g. /usr/lib/podman)
_BIN_DIRS = ["/usr/lib/podman", "/usr/libexec/podman", "/usr/local/libexec/podman"]


def _bin(binary: str) -> str:
    """Resolve a helper binary from PATH or known podman lib dirs."""
    found = shutil.which(binary)
    if found:
        return found
    for d in _BIN_DIRS:
        p = os.path.join(d, binary)
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return binary


def _ensure_binary(binary: str):
    found = shutil.which(binary) or any(
        os.path.isfile(os.path.join(d, binary)) for d in _BIN_DIRS)
    if not found:
        raise NetworkError(
            f"{binary} not found in PATH — install it (or its package) to use "
            f"this network backend; 'pasta' remains the default rootless path")


def start_netns_holder(run_root: str, name: str) -> dict:
    """Start a per-container netns holder for bridge-mode containers.

    netavark/CNI wire the interface into this netns; the container then joins
    it via config.json ns paths (same mechanism as the pasta keeper).
    """
    state = os.path.join(run_root, "netns", name)
    os.makedirs(state, exist_ok=True)
    log = open(os.path.join(state, "holder.log"), "w")
    proc = subprocess.Popen(["unshare", "--user", "--map-root-user", "--net",
                             "sleep", "infinity"],
                            stdout=DEVNULL, stderr=log,
                            start_new_session=True)
    log.close()
    return {"pid": proc.pid,
            "netns": f"/proc/{proc.pid}/ns/net",
            "userns": f"/proc/{proc.pid}/ns/user",
            "mntns": f"/proc/{proc.pid}/ns/mnt"}


def _netavark_port_mapping(spec: str, as_int: bool, host_ip=None,
                           with_range: bool = False) -> dict:
    """One -p spec -> netavark port_mapping entry. Protocol comes from the
    /proto suffix on the container side (previously both paths hardcoded
    tcp, so udp publishes were wrong)."""
    host, sep, cont = spec.rpartition(":")
    if not sep:
        host, cont = "", spec
    proto = "tcp"
    if "/" in cont:
        cont, _, proto = cont.partition("/")
    def val(v):
        if not as_int:
            return v
        try:
            return int(v)
        except ValueError:
            return v
    m = {}
    if host_ip is not None:
        m["host_ip"] = host_ip
    m["host_port"] = val(host)
    m["container_port"] = val(cont)
    m["protocol"] = proto.lower() or "tcp"
    if with_range:
        m["range"] = 1
    return m


def _netavark_request(net_cfg, container_name, netns, ports,
                      int_ports=False, host_ip=None, with_range=False,
                      extra=None) -> dict:
    """The one netavark setup request shape (prepare in-keeper and the
    direct setup invoker differ only in port typing/extra fields)."""
    request = {
        "name": net_cfg["name"],
        "container_id": container_name,
        "netns": netns,
        "networks": {net_cfg["name"]: {
            "interface_name": f"pod{container_name[:6]}"[:12],
            "subnets": [{"subnet": net_cfg["subnet"],
                         "gateway": net_cfg["gateway"]}],
            "static_ips": None,
        }},
        "port_mappings": [_netavark_port_mapping(p, int_ports, host_ip,
                                                  with_range)
                          for p in ports or []],
    }
    if extra:
        request.update(extra)
    return request


def netavark_prepare(net_cfg: dict, container_name: str, ports: list,
                     state_dir: str) -> str:
    """Write the netavark setup request and return the in-keeper shell
    command that runs `netavark setup` against the container netns.

    The request's netns path is materialised inside the keeper (where the
    child netns pid is known) via the __NETNS_PID__ placeholder.
    """
    request = _netavark_request(
        net_cfg, container_name, "__NETNS_PID__", ports,
        int_ports=True, host_ip="", with_range=True,
        extra={"container_name": container_name, "network_info": {}})
    request_path = os.path.join(state_dir, "netavark-in.json")
    os.makedirs(state_dir, exist_ok=True)  # the caller may not have created netns/<name>/
    with open(request_path, "w") as f:
        json.dump(request, f)
    nv, aa = _bin("netavark"), _bin("aardvark-dns")
    out = os.path.join(state_dir, "netavark-out.json")
    err = os.path.join(state_dir, "netavark.log")
    return (f'sed "s|__NETNS_PID__|$CPID|" {shq(request_path)} > {shq(request_path + ".final")} && '
            f"{shq(nv)} --rootless true -f {shq(request_path + '.final')} -a {shq(aa)} "
            f"setup /proc/$CPID/ns/net > {shq(out)} 2> {shq(err)}")


def netavark_setup(net_cfg: dict, holder: dict, container_name: str,
                   ports: list) -> dict:
    """Invoke `netavark setup` for a container netns.

    netavark wires the bridge/veth and assigns an address; aardvark-dns is
    managed by netavark when the network includes a dns server. Returns the
    parsed result JSON (contains the assigned address).
    """
    _ensure_binary("netavark")
    request = _netavark_request(net_cfg, container_name,
                                holder["netns"], ports)
    request_path = os.path.join(holder.get("state") or
                                os.path.dirname(holder["netns"]),
                                "netavark-in.json")
    with open(request_path, "w") as f:
        json.dump(request, f)
    # netavark CLI: global options before the subcommand; config JSON comes
    # from -f (or stdin); the netns path is the positional arg of setup
    aardvark = _bin("aardvark-dns")
    ret = subprocess.run(
        [_bin("netavark"), "--rootless", "true", "-f", request_path,
         "-a", aardvark, "setup", holder["netns"]],
        capture_output=True, text=True,
    )
    if ret.returncode != 0:
        raise NetworkError(f"netavark setup failed: {ret.stderr.strip() or ret.stdout.strip()}")
    try:
        return json.loads(ret.stdout or "{}")
    except ValueError:
        return {}


def netavark_teardown(net_cfg: dict, holder: dict, container_name: str):
    """Invoke `netavark teardown` (best effort)."""
    subprocess.run([_bin("netavark"), "--rootless", "true",
                    "-a", _bin("aardvark-dns"),
                    "teardown", holder["netns"]],
                   capture_output=True, text=True)


def cni_add(net_cfg: dict, holder: dict, container_name: str, ports: list) -> dict:
    """Standard CNI ADD invocation (loopback -> bridge -> host-local IPAM).

    Returns the CNI result JSON (contains the assigned IP).
    """
    _ensure_binary("bridge")
    cni_bin_dir = os.environ.get("CNI_PATH", "/opt/cni/bin")
    conf = {
        "cniVersion": "1.0.0",
        "name": net_cfg["name"],
        "plugins": [
            {"type": "loopback"},
            {"type": "bridge", "bridge": "podwisp0", "isGateway": True,
             "ipMasq": True, "ipam": {
                 "type": "host-local", "subnet": net_cfg["subnet"],
                 "gateway": net_cfg["gateway"]}},
            {"type": "portmap", "capabilities": {"portMappings": True}},
        ],
    }
    env = dict(os.environ,
               CNI_COMMAND="ADD", CNI_CONTAINERID=container_name,
               CNI_NETNS=holder["netns"], CNI_IFNAME="eth0",
               CNI_PATH=cni_bin_dir)
    ret = subprocess.run(
        ["bridge"], env=env,
        input=json.dumps(conf), capture_output=True, text=True,
    )
    if ret.returncode != 0:
        raise NetworkError(f"CNI ADD failed: {ret.stderr.strip()}")
    return json.loads(ret.stdout or "{}")


def cni_del(net_cfg: dict, holder: dict, container_name: str):
    """Standard CNI DEL invocation (best effort)."""
    if not shutil.which("bridge"):
        return
    cni_bin_dir = os.environ.get("CNI_PATH", "/opt/cni/bin")
    env = dict(os.environ,
               CNI_COMMAND="DEL", CNI_CONTAINERID=container_name,
               CNI_NETNS=holder["netns"], CNI_IFNAME="eth0",
               CNI_PATH=cni_bin_dir)
    subprocess.run(["bridge"], env=env, capture_output=True,
                   input=json.dumps({"cniVersion": "1.0.0", "name": net_cfg["name"]}),
                   text=True)
